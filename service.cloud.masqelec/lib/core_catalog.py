# -*- coding: utf-8 -*-
import os
import re
import time
import json
import shutil
import tempfile
import errno
import hashlib
import zipfile
import calendar
from datetime import datetime
import urllib.parse
import urllib.request
import urllib.error

from lib import log_utils
from lib import utils
from lib import constants
from lib import catalog_safety
from lib import master_catalog_safety
from lib import catalog_workspace
import xbmc

# ==========================
# CONFIG
# ==========================
RAW_BASE = f"{constants.CLOUD_RAW_BASE}/catalog"

CATALOG_ROOT = "/storage/"
EXPORT_DIR   = "/storage/.catalog"
ZIP_NAME     = "catalog.zip"
VER_NAME     = "catalog.version"

MOVIES_DIR   = os.path.join(CATALOG_ROOT, "videos")
TV_DIR       = os.path.join(CATALOG_ROOT, "tvshows")

LOCAL_STATE_DIR = "/storage/.kodi/userdata/addon_data/service.cloud.masqelec"
LOCAL_VER_PATH  = os.path.join(LOCAL_STATE_DIR, VER_NAME)

TMP_DIR     = "/tmp/catalog_sync"
TMP_ZIP     = os.path.join(TMP_DIR, ZIP_NAME)
STAGING_DIR = os.path.join(TMP_DIR, "staging")

LOCK_PATH   = "/tmp/catalog_sync.lock"

HTTP_TIMEOUT = 30
USER_AGENT = "KodiCatalogClient/1.0"

# Empaquetar y versionar
MAKE_ZIP = True

# Progreso
PROGRESS_MOVIES_EVERY = 500
PROGRESS_EPISODES_EVERY = 1000

# Prefijos reales de TVShows en tu BD
TV_MOUNT_PREFIXES = (
    "/storage/.mnt/tvshows/1/",
    "/storage/.mnt/tvshows/2/",
)

# ==========================
# VERSION PARSE (utc + hash)
# ==========================
_UTC_RE = re.compile(r"\butc=([0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}Z)\b")
_HASH64_RE = re.compile(r"\b([0-9a-fA-F]{64})\b")

def _parse_utc(ver_text: str):
    """
    Devuelve epoch UTC (int) si puede extraer utc=... (Z).
    Si no puede, devuelve None.
    """
    if not ver_text:
        return None
    m = _UTC_RE.search(ver_text)
    if not m:
        return None
    try:
        dt = datetime.strptime(m.group(1), "%Y-%m-%dT%H:%M:%SZ")  # naive UTC
        return int(calendar.timegm(dt.timetuple()))
    except Exception:
        return None

def _version_hash(ver_text: str) -> str:
    """
    Primer token (hash sha256 64 hex) si existe.
    """
    if not ver_text:
        return ""
    tok = ver_text.split()[0].strip()
    if re.fullmatch(r"[0-9a-fA-F]{64}", tok):
        return tok.lower()
    m = _HASH64_RE.search(ver_text)
    return (m.group(1).lower() if m else "")

def _is_remote_newer(remote_ver: str, local_ver: str) -> bool:
    """
    Regla principal: comparar utc=...
      - si remote_utc > local_utc => True (sync)
      - si remote_utc <= local_utc => False

    Fallbacks:
      - si local no tiene utc y remoto sí => True
      - si remoto no tiene utc y local sí => False
      - si ninguno tiene utc => compara hash; si cambia => True
    """
    r_utc = _parse_utc(remote_ver)
    l_utc = _parse_utc(local_ver)

    if r_utc is not None and l_utc is not None:
        return r_utc > l_utc

    if r_utc is not None and l_utc is None:
        return True

    if l_utc is not None and r_utc is None:
        return False

    r_hash = _version_hash(remote_ver)
    l_hash = _version_hash(local_ver)
    if r_hash and l_hash:
        return r_hash != l_hash

    return (remote_ver or "").strip() != (local_ver or "").strip()

# ==========================
# RPC / UTIL
# ==========================
def rpc(method, params=None):
    payload = {"jsonrpc": "2.0", "id": 1, "method": method}
    if params is not None:
        payload["params"] = params
    r = xbmc.executeJSONRPC(json.dumps(payload))
    data = json.loads(r)
    if "error" in data:
        raise RuntimeError(f"RPC error: {data['error']}")
    return data.get("result", {})

def safe_name(s: str) -> str:
    s = (s or "").strip()
    s = re.sub(r'[\\/:*?"<>|]+', "_", s)
    s = re.sub(r"\s+", " ", s)
    return s[:180].rstrip()

def write_text(path, txt):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8", newline="\n") as f:
        f.write(txt)

def wipe_strm_only():
    """Borra solo .strm dentro del catálogo."""
    for root in (MOVIES_DIR, TV_DIR):
        if not os.path.isdir(root):
            continue
        for base, dirs, files in os.walk(root):
            for fn in files:
                if fn.endswith(".strm"):
                    try:
                        os.remove(os.path.join(base, fn))
                    except Exception:
                        pass

def _normalize_kodi_path(p: str) -> str:
    """
    Normaliza rutas tipo file:// y separadores.
    """
    p = (p or "").strip()
    if p.startswith("file://"):
        p = urllib.parse.unquote(p[len("file://"):])
    return p.replace("\\", "/")

def _clone_mtime_from_video(video_path: str, strm_path: str):
    """
    Clona el mtime del vídeo real al .strm
    """
    try:
        vp = _normalize_kodi_path(video_path)
        st = os.stat(vp)
        os.utime(strm_path, (st.st_mtime, st.st_mtime))
    except Exception as e:
        log_utils.write_log(f"No se pudo clonar fecha: video={video_path} -> strm={strm_path} ({e})", module="CATALOG")

def _extract_show_folder_from_db_path(fpath: str):
    """
    Extrae la carpeta de serie desde la ruta real en BD.
    """
    p = _normalize_kodi_path(fpath)
    for pref in TV_MOUNT_PREFIXES:
        if p.startswith(pref):
            rel = p[len(pref):].lstrip("/")
            if not rel:
                return None
            return rel.split("/", 1)[0].strip() or None
    return None

def _read_old_version_hash(ver_path: str):
    """
    Lee el hash viejo desde catalog.version.
    Formato esperado: "<sha256>  strm_files=...  utc=..."
    Devuelve hash (str) o None si no existe/no es válido.
    """
    try:
        if not os.path.isfile(ver_path):
            return None
        with open(ver_path, "r", encoding="utf-8", errors="replace") as f:
            line = (f.readline() or "").strip()
        if not line:
            return None
        old = line.split()[0].strip()
        if re.fullmatch(r"[0-9a-fA-F]{64}", old):
            return old.lower()
        return None
    except Exception:
        return None

# ==========================
# BUILD STRM
# ==========================
def build_movies_strm(output_dir=None):
    res = rpc("VideoLibrary.GetMovies", {
        "properties": ["title", "year", "file"],
        "sort": {"method": "title", "order": "ascending"},
        "limits": {"start": 0, "end": 200000},
    })
    if not isinstance(res, dict):
        raise RuntimeError("Respuesta GetMovies inválida")
    movies = res.get("movies", []) or []
    if not isinstance(movies, list):
        raise RuntimeError("GetMovies devolvió datos incorrectos")
    limits = res.get("limits") or {}
    if isinstance(limits, dict) and int(limits.get("total") or 0) > len(movies):
        raise RuntimeError("GetMovies devolvió respuesta parcial; se conserva catálogo anterior")
    if output_dir is None:
        output_dir = MOVIES_DIR

    n = 0
    for m in movies:
        fpath = (m.get("file") or "").strip()
        if not fpath:
            continue

        title = safe_name(m.get("title", ""))
        year = m.get("year")
        base = f"{title} ({year})" if year else title
        base = safe_name(base)

        strm = os.path.join(output_dir, base + ".strm")
        write_text(strm, fpath + "\n")

        _clone_mtime_from_video(fpath, strm)

        n += 1
        if n % PROGRESS_MOVIES_EVERY == 0:
            log_utils.write_log(f"Películas .strm generadas: {n}", "DEBUG", module="CATALOG")

    log_utils.write_log(f"Películas total .strm: {n}", module="CATALOG")

def build_tv_strm(output_dir=None):
    res = rpc("VideoLibrary.GetEpisodes", {
        "properties": ["title", "file", "showtitle", "season", "episode"],
        "sort": {"method": "title", "order": "ascending"},
        "limits": {"start": 0, "end": 2000000},
    })
    if not isinstance(res, dict):
        raise RuntimeError("Respuesta GetEpisodes inválida")
    eps = res.get("episodes", []) or []
    if not isinstance(eps, list):
        raise RuntimeError("GetEpisodes devolvió datos incorrectos")
    limits = res.get("limits") or {}
    if isinstance(limits, dict) and int(limits.get("total") or 0) > len(eps):
        raise RuntimeError("GetEpisodes devolvió respuesta parcial; se conserva catálogo anterior")
    if output_dir is None:
        output_dir = TV_DIR

    total = 0
    fallback = 0

    for e in eps:
        fpath = (e.get("file") or "").strip()
        if not fpath:
            continue

        season = int(e.get("season") or 0)
        epno   = int(e.get("episode") or 0)
        ep_title = safe_name(e.get("title") or f"S{season:02d}E{epno:02d}")

        show_folder = _extract_show_folder_from_db_path(fpath)
        if not show_folder:
            fallback += 1
            show_folder = safe_name(e.get("showtitle") or "Unknown Show")

        show_dir = os.path.join(output_dir, safe_name(show_folder))
        season_dir = os.path.join(show_dir, f"Season {season:02d}")
        os.makedirs(season_dir, exist_ok=True)

        base = safe_name(f"S{season:02d}E{epno:02d} - {ep_title}")
        strm = os.path.join(season_dir, base + ".strm")
        write_text(strm, fpath + "\n")

        _clone_mtime_from_video(fpath, strm)

        total += 1
        if total % PROGRESS_EPISODES_EVERY == 0:
            log_utils.write_log(f"Episodios .strm generados: {total} (fallback={fallback})", "DEBUG", module="CATALOG")

    log_utils.write_log(f"Episodios total .strm: {total} (fallback={fallback})", module="CATALOG")

# ==========================
# VERSION / ZIP
# ==========================
def compute_version_hash(root):
    """Hash histórico del conjunto STRM: rutas relativas ordenadas + contenido."""
    return catalog_safety.compute_catalog_hash(root)

def make_zip(src_root, out_zip):
    os.makedirs(os.path.dirname(out_zip), exist_ok=True)
    with zipfile.ZipFile(out_zip, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=6) as z:
        for base, dirs, fns in os.walk(src_root):
            for fn in fns:
                if fn.endswith(".strm"):
                    full = os.path.join(base, fn)
                    arc  = os.path.relpath(full, src_root).replace("\\", "/")
                    z.write(full, arc)

def generate_catalog():
    """Genera en /tmp cuando hay espacio, valida y publica desde /storage.

    La fase de aplicación conserva backups persistentes. El ZIP y VERSION
    finales se escriben con reemplazo atómico dentro de su FS de destino.
    """
    os.makedirs(EXPORT_DIR, exist_ok=True)
    if not acquire_lock():
        raise RuntimeError("Catálogo MASTER: operación concurrente bloqueada")

    workdir = None
    backup_root = None
    preserve_recovery = False
    try:
        ver_path = os.path.join(EXPORT_DIR, VER_NAME)
        old_hash = _read_old_version_hash(ver_path)
        chosen = catalog_workspace.select_staging_base(
            preferred="/tmp", fallback=EXPORT_DIR
        )
        bases = [chosen]
        if os.path.abspath(chosen) != os.path.abspath(EXPORT_DIR):
            bases.append(EXPORT_DIR)

        # Solo repetir generación en /storage si /tmp se agota.
        # Ningún STRM activo se modifica antes de completar esta fase.
        for base in bases:
            try:
                workdir = tempfile.mkdtemp(prefix=".catalog-build-", dir=base)
                stage_root = os.path.join(workdir, "content")
                staged_movies = os.path.join(stage_root, "videos")
                staged_tv = os.path.join(stage_root, "tvshows")
                os.makedirs(staged_movies, exist_ok=True)
                os.makedirs(staged_tv, exist_ok=True)
                log_utils.write_log(
                    f"MASTER: staging catálogo en {base}; STRM activos intactos",
                    module="CATALOG",
                )
                build_movies_strm(output_dir=staged_movies)
                build_tv_strm(output_dir=staged_tv)

                new_hash, count = compute_version_hash(stage_root)
                if count <= 0:
                    raise RuntimeError(
                        "Catálogo generado vacío; se conserva el anterior"
                    )

                stamp = datetime.utcnow().strftime("%Y-%m-%dT%H:%M:%SZ")
                new_version = f"{new_hash}  strm_files={count}  utc={stamp}\n"
                if catalog_safety.verify_staging(stage_root, new_version) != count:
                    raise RuntimeError("Verificación de staging MASTER fallida")

                changed = not (old_hash and old_hash == new_hash)
                staged_zip = os.path.join(workdir, ZIP_NAME)
                if changed:
                    if not MAKE_ZIP:
                        raise RuntimeError("VERSION requiere catalog.zip")
                    make_zip(stage_root, staged_zip)
                    catalog_safety.verify_zip_manifest(staged_zip, new_version)
                break
            except OSError as exc:
                if exc.errno != errno.ENOSPC or os.path.abspath(base) == os.path.abspath(EXPORT_DIR):
                    raise
                log_utils.write_log(
                    "MASTER: /tmp agotado durante generación; reintentando en /storage",
                    "WARNING",
                    module="CATALOG",
                )
                if workdir:
                    shutil.rmtree(workdir, ignore_errors=True)
                workdir = None
                continue
        else:
            raise RuntimeError("No se pudo crear staging del catálogo")

        # Backup persistente SIEMPRE en /storage, nunca en /tmp.
        backup_root = tempfile.mkdtemp(
            prefix=".catalog-rollback-", dir=EXPORT_DIR
        )
        copied, deleted = master_catalog_safety.apply_staged_catalog(
            stage_root, CATALOG_ROOT, backup_root
        )
        log_utils.write_log(
            f"MASTER: catálogo local aplicado: copiados={copied} eliminados={deleted}",
            module="CATALOG",
        )

        if changed:
            # La copia temporal de publicación se crea dentro de /storage;
            # no se usa os.replace() directamente entre FS diferentes.
            catalog_workspace.publish_file_atomic(
                staged_zip, os.path.join(EXPORT_DIR, ZIP_NAME)
            )
            version_temp = os.path.join(workdir, VER_NAME)
            write_text(version_temp, new_version)
            catalog_workspace.publish_file_atomic(version_temp, ver_path)
            log_utils.write_log(
                f"MASTER: catálogo preparado: hash={new_hash} STRM={count}",
                module="CATALOG",
            )
        else:
            log_utils.write_log(
                f"MASTER: sin cambios ({new_hash}); se conserva cualquier ZIP pendiente",
                module="CATALOG",
            )
        return bool(changed)
    except Exception as exc:
        if "rollback INCOMPLETO" in str(exc):
            preserve_recovery = True
            log_utils.write_log(
                f"MASTER: recuperación pendiente; respaldos conservados en {backup_root}",
                "ERROR",
                module="CATALOG",
            )
        raise
    finally:
        if workdir:
            shutil.rmtree(workdir, ignore_errors=True)
        if backup_root and not preserve_recovery:
            shutil.rmtree(backup_root, ignore_errors=True)
        release_lock()


# ==========================
# LOCK
# ==========================
def _pid_alive(pid: int) -> bool:
    if pid <= 1:
        return False
    try:
        os.kill(pid, 0)
        return True
    except Exception:
        return False

def acquire_lock() -> bool:
    """
    Lock simple por fichero con PID.
    - Si existe y PID vive -> no entra.
    - Si existe y PID muerto -> limpia y entra.
    """
    try:
        if os.path.exists(LOCK_PATH):
            try:
                with open(LOCK_PATH, "r", encoding="utf-8") as f:
                    txt = (f.read() or "").strip()
                old_pid = int(txt) if txt.isdigit() else -1
            except Exception:
                old_pid = -1

            if old_pid > 0 and _pid_alive(old_pid):
                log_utils.write_log("Actualización aplazada porque ya hay otra operación de catálogo.", "INFO", module="CATALOG")
                return False

            log_utils.write_log("Se ha reemplazado una reserva de catálogo que ya no era válida.", "WARNING", module="CATALOG")
            try:
                os.remove(LOCK_PATH)
            except Exception:
                pass

        with open(LOCK_PATH, "w", encoding="utf-8", newline="\n") as f:
            f.write(str(os.getpid()) + "\n")
        return True
    except Exception as e:
        log_utils.write_log(f"No se pudo crear lock: {e}", "ERROR", module="CATALOG")
        return False

def release_lock():
    try:
        if os.path.exists(LOCK_PATH):
            os.remove(LOCK_PATH)
    except Exception:
        pass

# ==========================
# HELPERS
# ==========================
def _url(base, name):
    return base.rstrip("/") + "/" + name

def _http_get_text(url):
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    with urllib.request.urlopen(req, timeout=HTTP_TIMEOUT) as r:
        return r.read().decode("utf-8", "replace").strip()

def _http_download(url, dest):
    """Descarga HTTP reutilizando la función común atómica (tmp + replace)."""
    os.makedirs(os.path.dirname(dest), exist_ok=True)
    ok = utils.download_atomic(dest, url, retries=2, timeout=HTTP_TIMEOUT, tmp_suffix=".part")
    if not ok:
        raise RuntimeError(f"No se pudo descargar {url}")


def _collect_strm(root):
    """
    Devuelve dict: relpath -> sha256
    relpath relativo a root
    """
    out = {}
    if not os.path.isdir(root):
        return out
    for base, _, files in os.walk(root):
        for fn in files:
            if fn.endswith(".strm"):
                full = os.path.join(base, fn)
                rel = os.path.relpath(full, root).replace("\\", "/")
                out[rel] = utils._sha256(full)
    return out

def _safe_zip_members(zf):
    """
    Seguridad ZIP:
    - sin rutas absolutas
    - sin ..
    - solo .strm
    - solo videos/ y tvshows/
    """
    members = []
    for name in zf.namelist():
        if name.endswith("/"):
            continue
        n = name.replace("\\", "/").lstrip("/")
        if ".." in n.split("/"):
            raise RuntimeError(f"ZIP inseguro: {name}")
        if not n.endswith(".strm"):
            continue
        if not (n.startswith("videos/") or n.startswith("tvshows/")):
            continue
        members.append(n)
    return members

def _atomic_copy(src, dst):
    os.makedirs(os.path.dirname(dst), exist_ok=True)

    try:
        st = os.stat(src)
        src_mtime = st.st_mtime
    except Exception:
        src_mtime = None

    tmp = dst + ".tmp"
    shutil.copy2(src, tmp)
    os.replace(tmp, dst)

    if src_mtime is not None:
        try:
            os.utime(dst, (src_mtime, src_mtime))
        except Exception as e:
            log_utils.write_log(f"No se pudo clonar mtime en {dst}: {e}", "DEBUG", module="CATALOG")

def _extract_zip_with_mtime(zip_path: str, dest_dir: str) -> int:
    """
    Extrae el ZIP en dest_dir (solo .strm seguros) y fija el mtime de cada .strm
    según la fecha almacenada en el ZIP (ZipInfo.date_time).

    Devuelve SIEMPRE un int: número de .strm extraídos (0 si ninguno).
    """
    extracted = 0

    os.makedirs(dest_dir, exist_ok=True)

    with zipfile.ZipFile(zip_path, "r") as zf:
        members = _safe_zip_members(zf) or []
        if not members:
            return 0

        for m in members:
            zf.extract(m, dest_dir)
            try:
                zi = zf.getinfo(m)
                epoch = time.mktime(zi.date_time + (0, 0, -1))
                p = os.path.join(dest_dir, m.replace("/", os.sep))
                os.utime(p, (epoch, epoch))
            except Exception:
                pass

            extracted += 1

    return extracted

def _cleanup_empty_dirs(root):
    if not os.path.isdir(root):
        return
    for base, dirs, files in os.walk(root, topdown=False):
        if not dirs and not files:
            try:
                os.rmdir(base)
            except Exception:
                pass

def _read_local_version() -> str:
    """
    Devuelve el texto completo de catalog.version (string).
    Si no existe, devuelve "".
    """
    try:
        if not os.path.isfile(LOCAL_VER_PATH):
            return ""
        with open(LOCAL_VER_PATH, "r", encoding="utf-8", errors="replace") as f:
            return (f.read() or "").strip()
    except Exception:
        return ""

def _write_local_version(ver_text: str):
    """
    Escribe atómico el texto completo de catalog.version (string).
    """
    ver_text = (ver_text or "").strip()
    try:
        os.makedirs(os.path.dirname(LOCAL_VER_PATH), exist_ok=True)
    except Exception:
        pass

    tmp = LOCAL_VER_PATH + ".tmp"
    with open(tmp, "w", encoding="utf-8", newline="\n") as f:
        f.write(ver_text + "\n")
        f.flush()
        os.fsync(f.fileno())

    os.replace(tmp, LOCAL_VER_PATH)

    # Opcional: verificación ligera
    try:
        with open(LOCAL_VER_PATH, "r", encoding="utf-8", errors="replace") as f:
            chk = (f.read() or "").strip()
        if chk != ver_text:
            log_utils.write_log(
                f"WARNING: catalog.version no coincide tras escritura (len={len(ver_text)} vs len={len(chk)})",
                "WARNING",
                module="CATALOG",
            )
    except Exception:
        pass


def _cleanup_tmp_best_effort():
    try:
        if os.path.exists(TMP_ZIP):
            os.remove(TMP_ZIP)
    except Exception:
        pass
    try:
        shutil.rmtree(STAGING_DIR, ignore_errors=True)
    except Exception:
        pass

# ==========================
# VERIFY: DB (Kodi) vs FS (.strm)
# ==========================
def verify_catalog_db_vs_fs(sample_limit: int = 50, *, strict=False) -> dict:
    """
    Compara:
      - FS: .strm en MOVIES_DIR y TV_DIR
      - DB: entries de Kodi cuyo "file" apunta a esos .strm

    Retorna:
      {
        "total": {"missing": int, "extra": int, "fs": int, "db": int},
        "missing_samples": [...],  # FS - DB
        "extra_samples":   [...],  # DB - FS
      }
    """
    # FS
    def list_local_paths(root):
        def failed(error):
            raise error

        # Deletion decisions only need names. Propagate unreadable directories.
        return [os.path.relpath(os.path.join(base, name), root)
                for base, _, names in os.walk(root, onerror=failed)
                for name in names if name.endswith(".strm")]

    collect = list_local_paths if strict else _collect_strm
    fs_movies = collect(MOVIES_DIR)
    fs_tv = collect(TV_DIR)

    fs_keys = set()
    for rel in fs_movies:
        fs_keys.add("videos/" + rel)
    for rel in fs_tv:
        fs_keys.add("tvshows/" + rel)

    # DB (solo "file")
    db_keys = set()

    try:
        res = rpc("VideoLibrary.GetMovies", {
            "properties": ["file"],
            "limits": {"start": 0, "end": 300000},
        })
        for m in (res.get("movies", []) or []):
            p = _normalize_kodi_path(m.get("file") or "")
            if not p:
                continue
            if p.startswith(_normalize_kodi_path(MOVIES_DIR) + "/") and p.endswith(".strm"):
                rel = p[len(_normalize_kodi_path(MOVIES_DIR) + "/"):]
                db_keys.add("videos/" + rel)
    except Exception as e:
        if strict:
            raise
        log_utils.write_log("No se pudo consultar la lista de películas.", "ERROR", module="CATALOG")

    try:
        res = rpc("VideoLibrary.GetEpisodes", {
            "properties": ["file"],
            "limits": {"start": 0, "end": 3000000},
        })
        for ep in (res.get("episodes", []) or []):
            p = _normalize_kodi_path(ep.get("file") or "")
            if not p:
                continue
            if p.startswith(_normalize_kodi_path(TV_DIR) + "/") and p.endswith(".strm"):
                rel = p[len(_normalize_kodi_path(TV_DIR) + "/"):]
                db_keys.add("tvshows/" + rel)
    except Exception as e:
        if strict:
            raise
        log_utils.write_log("No se pudo consultar la lista de episodios.", "ERROR", module="CATALOG")

    missing = sorted(fs_keys - db_keys)
    extra   = sorted(db_keys - fs_keys)

    return {
        "total": {
            "missing": int(len(missing)),
            "extra": int(len(extra)),
            "fs": int(len(fs_keys)),
            "db": int(len(db_keys)),
        },
        "missing_samples": missing[:max(0, int(sample_limit))],
        "extra_samples": extra[:max(0, int(sample_limit))],
    }

# ==========================
# SYNC (CAMBIO: compara por utc)
# ==========================
def sync_catalog_https() -> bool:
    """
    Sincroniza catálogo desde RAW_BASE si remoto es más nuevo.
    Devuelve:
      - True  => se aplicaron cambios en disco (copias y/o borrados) y se guardó version local
      - False => no se aplicó nada (al día / error / lock / remoto inválido)
    """
    # Circuit breaker (evita bucles cuando el remoto está caído o corrupto)
    if not utils.cb_should_run("catalog"):
        if utils.cb_should_log_cooldown("catalog"):
            log_utils.state("catalog-cooldown", "Sincronización aplazada: pausa tras fallos.", module="CATALOG")
        return False

    start_ts = time.time()

    if not acquire_lock():
        return False

    try:
        ver_url = _url(RAW_BASE, VER_NAME)
        zip_url = _url(RAW_BASE, ZIP_NAME)

        log_utils.write_log("Comprobando versión remota…", "DEBUG", module="CATALOG")

        try:
            remote_ver = _http_get_text(ver_url)
        except urllib.error.HTTPError as e:
            log_utils.write_log(f"HTTP error leyendo version: {e}", "ERROR", module="CATALOG")
            utils.cb_note_failure("catalog", max_fails=3, cooldown_sec=3600)
            utils.metrics_note("catalog", False, time.time() - start_ts, {"reason": "http_version"})
            return False
        except Exception as e:
            log_utils.write_log(f"Error leyendo version remota: {e}", "ERROR", module="CATALOG")
            utils.cb_note_failure("catalog", max_fails=3, cooldown_sec=3600)
            utils.metrics_note("catalog", False, time.time() - start_ts, {"reason": "read_version"})
            return False

        local_ver = _read_local_version()

        if not _is_remote_newer(remote_ver, local_ver):
            log_utils.write_log(
                f"Catálogo al día. local_utc={_parse_utc(local_ver)} remoto_utc={_parse_utc(remote_ver)}",
                module="CATALOG",
            )
            utils.cb_note_success("catalog")
            utils.metrics_note("catalog", True, time.time() - start_ts, {"applied": 0, "reason": "up_to_date"})
            return False

        remote_hash = _version_hash(remote_ver)
        if not remote_hash:
            log_utils.write_log("catalog.version remoto inválido (sin hash64). No aplico nada.", "ERROR", module="CATALOG")
            return False

        log_utils.write_log(
            f"Versión remota MÁS NUEVA detectada -> sincronizando. "
            f"local_utc={_parse_utc(local_ver)} remoto_utc={_parse_utc(remote_ver)}",
            module="CATALOG",
        )

        # Preparar TMP/staging
        try:
            os.makedirs(TMP_DIR, exist_ok=True)
            shutil.rmtree(STAGING_DIR, ignore_errors=True)
            os.makedirs(STAGING_DIR, exist_ok=True)
        except Exception as e:
            log_utils.write_log(f"No se pudo preparar staging: {e}", "ERROR", module="CATALOG")
            utils.cb_note_failure("catalog", max_fails=3, cooldown_sec=3600)
            utils.metrics_note("catalog", False, time.time() - start_ts, {"reason": "prepare_staging"})
            return False

        # Descargar ZIP
        try:
            log_utils.write_log("Descargando catalog.zip…", "DEBUG", module="CATALOG")
            _http_download(zip_url, TMP_ZIP)
        except Exception as e:
            log_utils.write_log(f"Error descargando ZIP: {e}", "ERROR", module="CATALOG")
            utils.cb_note_failure("catalog", max_fails=3, cooldown_sec=3600)
            utils.metrics_note("catalog", False, time.time() - start_ts, {"reason": "download_zip"})
            return False

        # Rechazar ZIPs con rutas anómalas, duplicados o tamaños peligrosos
        # antes de escribir ningún archivo en el área de staging.
        try:
            archive_count = catalog_safety.validate_catalog_zip(TMP_ZIP)
            log_utils.write_log(f"ZIP validado: {archive_count} archivos STRM", module="CATALOG")
        except Exception as e:
            log_utils.write_log(f"ZIP rechazado por validación: {e}", "ERROR", module="CATALOG")
            utils.cb_note_failure("catalog", max_fails=3, cooldown_sec=3600)
            utils.metrics_note("catalog", False, time.time() - start_ts, {"reason": "zip_safety"})
            return False

        # Extraer ZIP en staging + fijar mtime desde ZipInfo
        try:
            log_utils.write_log("Extrayendo ZIP en staging (preservando fechas)…", "DEBUG", module="CATALOG")
            n = _extract_zip_with_mtime(TMP_ZIP, STAGING_DIR)
            if not n:
                log_utils.write_log("ZIP no contiene .strm válidos (videos/ o tvshows/).", "ERROR", module="CATALOG")
                utils.cb_note_failure("catalog", threshold=3, cooldown_sec=3600)
                utils.metrics_note("catalog", False, time.time() - start_ts, {"reason": "zip_no_strm"})
                return False

            log_utils.write_log(f"ZIP extraído: {n} archivos .strm", module="CATALOG")
        except Exception as e:
            log_utils.write_log(f"Error extrayendo ZIP: {e}", "ERROR", module="CATALOG")
            utils.cb_note_failure("catalog", max_fails=3, cooldown_sec=3600)
            utils.metrics_note("catalog", False, time.time() - start_ts, {"reason": "extract_zip"})
            return False

        # Calcular estado staging
        staged = _collect_strm(STAGING_DIR)
        if not staged:
            log_utils.write_log("Staging vacío tras extraer. No aplico.", "ERROR", module="CATALOG")
            return False

        # El hash del manifest corresponde a la concatenación de los STRM,
        # NO al hash binario del ZIP. Rechazar antes de borrar/copiar.
        try:
            verified_count = catalog_safety.verify_staging(STAGING_DIR, remote_ver)
            if verified_count != archive_count or len(staged) != verified_count:
                raise ValueError("Número de STRM distinto entre ZIP, staging y manifest")
        except Exception as e:
            log_utils.write_log(f"Catálogo rechazado por integridad: {e}", "ERROR", module="CATALOG")
            utils.cb_note_failure("catalog", max_fails=3, cooldown_sec=3600)
            utils.metrics_note("catalog", False, time.time() - start_ts, {"reason": "manifest_mismatch"})
            return False

        # Estado local
        local_movies = _collect_strm(MOVIES_DIR)
        local_tv     = _collect_strm(TV_DIR)

        local_all = {}
        for rel, h in local_movies.items():
            local_all["videos/" + rel] = h
        for rel, h in local_tv.items():
            local_all["tvshows/" + rel] = h

        staged_keys = set(staged.keys())
        local_keys  = set(local_all.keys())

        to_delete = sorted(local_keys - staged_keys)
        to_apply  = sorted(staged_keys)

        # Un cambio de catálogo legítimo puede requerir más borrados, pero
        # no se ejecuta automáticamente hasta revisar ese caso.
        try:
            catalog_safety.validate_deletions(len(local_keys), len(to_delete))
        except ValueError as e:
            log_utils.write_log(f"Sincronización detenida: {e}", "ERROR", module="CATALOG")
            utils.cb_note_failure("catalog", max_fails=3, cooldown_sec=3600)
            utils.metrics_note("catalog", False, time.time() - start_ts, {"reason": "delete_fence"})
            return False

        # Asegurar carpetas base
        try:
            os.makedirs(MOVIES_DIR, exist_ok=True)
            os.makedirs(TV_DIR, exist_ok=True)
        except Exception as e:
            log_utils.write_log(f"No se pudieron crear carpetas base del catálogo: {e}", "ERROR", module="CATALOG")
            return False

        # Añadir / actualizar ANTES de borrar. Si falla una sola copia,
        # la versión local no se actualiza y el siguiente intento puede reparar.
        changed = 0
        copy_errors = 0
        for rel in to_apply:
            src = os.path.join(STAGING_DIR, rel.replace("/", os.sep))
            if rel.startswith("videos/"):
                dst = os.path.join(MOVIES_DIR, rel[len("videos/"):])
            elif rel.startswith("tvshows/"):
                dst = os.path.join(TV_DIR, rel[len("tvshows/"):])
            else:
                continue

            old_hash = local_all.get(rel)
            new_hash = staged.get(rel)
            if old_hash == new_hash and os.path.isfile(dst):
                continue
            try:
                _atomic_copy(src, dst)
                changed += 1
            except Exception as exc:
                copy_errors += 1
                log_utils.exception(f"No se pudo copiar un archivo STRM ({type(exc).__name__}).",
                                    level="DEBUG", module="CATALOG")

        if copy_errors:
            log_utils.write_log(
                f"Sincronización incompleta: {copy_errors} fallos de copia; se conservan los STRM existentes.",
                "ERROR",
                module="CATALOG",
            )
            utils.cb_note_failure("catalog", max_fails=3, cooldown_sec=3600)
            utils.metrics_note("catalog", False, time.time() - start_ts, {"reason": "copy_error"})
            return False

        # Eliminar obsoletos solo después de verificar el catálogo y copiar.
        deleted = 0
        delete_errors = 0
        if to_delete:
            log_utils.write_log(f"Eliminando {len(to_delete)} .strm obsoletos…", module="CATALOG")
        for rel in to_delete:
            if rel.startswith("videos/"):
                dst = os.path.join(MOVIES_DIR, rel[len("videos/"):])
            elif rel.startswith("tvshows/"):
                dst = os.path.join(TV_DIR, rel[len("tvshows/"):])
            else:
                continue
            if os.path.isfile(dst):
                try:
                    os.remove(dst)
                    deleted += 1
                except Exception as exc:
                    delete_errors += 1
                    log_utils.exception(f"No se pudo borrar un archivo STRM ({type(exc).__name__}).",
                                        level="DEBUG", module="CATALOG")

        if delete_errors:
            log_utils.write_log(
                f"Sincronización incompleta: {delete_errors} fallos de borrado; no se guarda catalog.version.",
                "ERROR",
                module="CATALOG",
            )
            utils.cb_note_failure("catalog", max_fails=3, cooldown_sec=3600)
            utils.metrics_note("catalog", False, time.time() - start_ts, {"reason": "delete_error"})
            return False

        _cleanup_empty_dirs(MOVIES_DIR)
        _cleanup_empty_dirs(TV_DIR)

        # Guardar version local (atómico)
        _write_local_version(remote_ver)

        applied_any = (changed > 0) or (deleted > 0)

        log_utils.write_log(
            f"Sincronización completada: aplicados={changed}, eliminados={deleted}, total_remoto={len(staged)}",
            module="CATALOG",
        )

        utils.cb_note_success("catalog")
        utils.metrics_note("catalog", True, time.time() - start_ts, {"applied": int(changed), "deleted": int(deleted)})
        return applied_any

    finally:
        _cleanup_tmp_best_effort()
        release_lock()

