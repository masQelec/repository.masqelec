# -*- coding: utf-8 -*-
"""
rclone_utils.py — utilidades para rclone (safe I/O y progreso sin --stats)

Optimizado para Google Drive:
- Conservador en E/S (transfers=1, bwlimit, buffers, pacer).
- Reintentos ×5 con backoff exponencial.
- Cancelación fiable (SIGTERM → SIGKILL, kill a grupo).
- Progreso estable por “pesos” de ficheros (delegado al caller) + avance por bytes local.
- Evita depender de --stats; usa lsjson opcionalmente y sondea tamaño local del archivo.
- Los comandos se registran en DEBUG sin argumentos ni destinos.

Notas:
- Si `lsjson` falla (cuotas/ratelimit), intentamos igualmente la descarga.
- Para evitar cuelgues, no se consume stdout/stderr (redirigidos a DEVNULL).
"""

import os
import time
import shutil
import subprocess
import json
import signal
from typing import List, Dict, Tuple, Callable, Optional

from lib import log_utils

# ---------- Config por defecto ----------
RCLONE_BIN_CANDIDATES = [
    "/storage/.config/rclone/rclone",
    "/storage/.opt/bin/rclone",
    "/usr/bin/rclone",
    "/usr/local/bin/rclone",
]

RCLONE_TIMEOUT = 900              # seg por intento
RCLONE_RETRIES = 5                # intentos totales
RCLONE_BACKOFF_BASE = 3           # seg, backoff exponencial: 3, 6, 12, 24...

# Flags BASE (prudentes y amistosas con Drive)
RCLONE_ARGS_BASE = [
    "--transfers=1",
    "--bwlimit=8M",
    "--buffer-size=4M",
    "--multi-thread-streams=0",
    "--drive-chunk-size=4M",
]

RCLONE_ARGS_COPY_EXTRA: List[str] = [
    # Flags extra backend-específicos si los necesitas.
]

# ---------- Logging helpers ----------
def _upload_reason(error):
    if error in ("quota exceeded", "daily limit exceeded"):
        return "cuota del proveedor agotada"
    if error.startswith("timeout"):
        return "tiempo de espera agotado"
    if error.startswith("verificación remota"):
        return "verificación remota fallida"
    return "transferencia rechazada"


# ---------- Helpers ----------
def _which(cmd: str) -> str:
    from shutil import which
    return which(cmd) or ""

def which_rclone() -> str:
    for p in RCLONE_BIN_CANDIDATES:
        if os.path.exists(p) and os.access(p, os.X_OK):
            return p
    p = _which("rclone")
    if p:
        return p
    raise FileNotFoundError("No se encontró rclone en rutas conocidas ni en $PATH")

def _maybe_wrap_ionice_nice(cmd_list: List[str]) -> List[str]:
    ion = _which("ionice")
    nic = _which("nice")
    wrapped = cmd_list
    if ion:
        wrapped = [ion, "-c2", "-n7"] + wrapped
    if nic:
        wrapped = [nic, "-n", "19"] + wrapped
    return wrapped

def _is_drive_quota_error(stderr_text: str) -> bool:
    s = (stderr_text or "").lower()
    return ("ratelimitexceeded" in s) or ("quota exceeded" in s)

def _is_drive_daily_limit(stderr_text: str) -> bool:
    s = (stderr_text or "").lower()
    return ("daily limit" in s) or ("user rate limit exceeded" in s)

def _select_tmp_dir() -> str:
    for d in ("/dev/shm", "/tmp", "/storage/.update"):
        try:
            os.makedirs(d, exist_ok=True)
            if os.access(d, os.W_OK):
                return d
        except Exception:
            pass
    return "/tmp"

def _copy_atomic(src: str, dst_dir: str) -> bool:
    try:
        os.makedirs(dst_dir, exist_ok=True)
        dst = os.path.join(dst_dir, os.path.basename(src))
        shutil.copy2(src, dst)
        return True
    except Exception as e:
        log_utils.write_log(f"Preparación de copia: {type(e).__name__}.", "DEBUG", module="RCLONE")
        return False

def safe_rmtree(path: str):
    try:
        if path and os.path.exists(path):
            shutil.rmtree(path, ignore_errors=True)
    except Exception as e:
        log_utils.write_log(f"[rmtree] {path}: {e}", "ERROR", module="RCLONE")

def _terminate_proc_tree(proc: subprocess.Popen, name: str = "rclone"):
    """Termina el proceso con SIGTERM y, si no sale, SIGKILL (grupo si existe)."""
    try:
        if proc.poll() is not None:
            return
        killed_group = False
        try:
            pgid = os.getpgid(proc.pid)
            os.killpg(pgid, signal.SIGTERM)
            killed_group = True
        except Exception:
            try:
                proc.terminate()
            except Exception:
                pass
        try:
            proc.wait(timeout=5)
        except Exception:
            try:
                if killed_group:
                    os.killpg(os.getpgid(proc.pid), signal.SIGKILL)
                else:
                    proc.kill()
            except Exception:
                pass
    except Exception as e:
        log_utils.write_log(f"[terminate] error terminando {name}: {e}", "WARNING", module="RCLONE")


# ---------- API: inspección remota ----------
def stat_remote(remote: str, remote_path: str, *, timeout=None) -> dict:
    """
    Comprueba si existe remote:remote_path -> {exists: True/False/None, size:int, error?:str}
    exists=None indica estado indeterminado (p.ej. rate limit).
    """
    try:
        rclone = which_rclone()
        dirname = os.path.dirname(remote_path).rstrip("/")
        basename = os.path.basename(remote_path)
        target = f"{remote}:{dirname}" if dirname else f"{remote}:"

        if timeout is not None:
            base = [rclone, "lsjson", f"{remote}:{remote_path}", "--stat"] + RCLONE_ARGS_BASE
        else:
            base = [rclone, "lsjson", target, "--files-only", "--fast-list"] + RCLONE_ARGS_BASE
        cmd = _maybe_wrap_ionice_nice(base)
        proc = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=RCLONE_TIMEOUT if timeout is None else timeout)

        if proc.returncode == 0 and proc.stdout:
            try:
                items = json.loads(proc.stdout.decode("utf-8", "ignore"))
            except Exception:
                items = []
            if timeout is not None:
                items = [items] if isinstance(items, dict) else []
            for it in items:
                if it.get("Name") == basename and not it.get("IsDir", False):
                    return {"exists": True, "size": int(it.get("Size", 0))}
            return {"exists": False, "size": 0}
        else:
            stderr = proc.stderr.decode("utf-8", "ignore")
            if _is_drive_quota_error(stderr):
                return {"exists": None, "size": 0, "error": "quota"}
            if _is_drive_daily_limit(stderr):
                return {"exists": None, "size": 0, "error": "daily"}
            return {"exists": None, "size": 0, "error": stderr.strip()}
    except Exception as e:
        log_utils.write_log(f"Consulta remota fallida: {type(e).__name__}.", "DEBUG", module="RCLONE")
        return {"exists": None, "size": 0, "error": "err"}


# ---------- API: progreso “por lista” (Drive-friendly) ----------
def copy_selected_remote_files_with_progress(
    remote: str,
    remote_dir: str,
    rel_paths: List[str],
    staging_dir: str,
    *,
    on_progress_per_file: Optional[Callable[[str, float, str], None]] = None,  # (rel, pct0..100, msg)
    on_file_done: Optional[Callable[[str], None]] = None,
    is_canceled: Optional[Callable[[], bool]] = None,
) -> bool:
    """
    Descarga secuencialmente archivos concretos a 'staging_dir'.
    Devuelve False si hubo cancelación o falló un obligatorio.
    """
    if on_progress_per_file is None:
        on_progress_per_file = lambda rel, pct, msg="": None
    if on_file_done is None:
        on_file_done = lambda rel: None
    if is_canceled is None:
        is_canceled = lambda: False

    try:
        rclone = which_rclone()
    except FileNotFoundError as e:
        log_utils.write_log(str(e), "ERROR", module="RCLONE")
        return False

    os.makedirs(staging_dir, exist_ok=True)

    def _classify(rp: str) -> Tuple[int, bool]:
        rp_l = f"/{rp}".lower()
        if "/myvideos" in rp_l:
            return (0, True)   # prioridad 0, obligatorio
        if rp_l.endswith("/thumbnails.zip") or rp_l == "thumbnails.zip":
            return (2, False)  # prioridad 2, opcional
        if "/textures" in rp_l:
            return (1, False)  # prioridad 1, opcional
        return (3, False)

    rel_paths_sorted = sorted(rel_paths, key=lambda p: _classify(p)[0])

    # Pre-stat (mejor esfuerzo). Si falla, seguimos con tamaños desconocidos.
    sizes: Dict[str, int] = {}
    for rp in rel_paths_sorted:
        full_remote = f"{remote_dir.rstrip('/')}/{rp}"
        st = stat_remote(remote, full_remote)
        if st.get("exists") is True:
            sizes[rp] = int(st.get("size") or 0)
        else:
            sizes[rp] = 0

    for rp in rel_paths_sorted:
        _, required = _classify(rp)
        remote_spec = f"{remote}:{remote_dir.rstrip('/')}/{rp}"
        local_path = os.path.join(staging_dir, rp)
        os.makedirs(os.path.dirname(local_path), exist_ok=True)
        target_size = max(0, int(sizes.get(rp, 0)))

        # Si pre-stat dice ausente y es opcional → omitir
        if target_size == 0 and not required and sizes.get(rp, 0) == 0:
            log_utils.write_log(f"[rclone copy list] Omitiendo opcional (stat ausente): {rp}", module="RCLONE")
            continue

        backoff = RCLONE_BACKOFF_BASE
        success = False

        for attempt in range(1, RCLONE_RETRIES + 1):
            if is_canceled():
                log_utils.write_log("[rclone copy list] cancelado por usuario.", "INFO", module="RCLONE")
                return False

            # limpiar parcial anterior
            try:
                if os.path.exists(local_path):
                    os.remove(local_path)
            except Exception:
                pass

            cmd = [rclone, "copyto", remote_spec, local_path] + RCLONE_ARGS_BASE + ["--no-traverse"]
            cmd = _maybe_wrap_ionice_nice(cmd)
            log_utils.write_log(f"Descarga por lista: intento {attempt}/{RCLONE_RETRIES}.", "DEBUG", module="RCLONE")

            try:
                proc = subprocess.Popen(
                    cmd,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    start_new_session=True
                )
            except Exception as e:
                log_utils.write_log(f"[rclone copy list] error lanzando rclone: {e}", "ERROR", module="RCLONE")
                break

            last_local = 0

            while True:
                if is_canceled():
                    _terminate_proc_tree(proc, name="rclone(copyto)")
                    log_utils.write_log("[rclone copy list] cancelado durante copyto.", "INFO", module="RCLONE")
                    return False

                rc = proc.poll()
                try:
                    cur = os.path.getsize(local_path) if os.path.exists(local_path) else 0
                except Exception:
                    cur = last_local
                if cur < last_local:
                    cur = last_local
                last_local = cur

                if target_size > 0:
                    pct_file = min(100.0, (cur * 100.0) / float(target_size))
                    on_progress_per_file(
                        rp, pct_file,
                        f"Descargando {os.path.basename(rp)}… {cur/1_000_000:.1f}/{target_size/1_000_000:.1f} MB"
                    )
                else:
                    on_progress_per_file(rp, 50.0, f"Descargando {os.path.basename(rp)}…")

                if rc is not None:
                    if rc == 0 and os.path.exists(local_path) and os.path.getsize(local_path) > 0:
                        on_progress_per_file(rp, 100.0, f"Completado {os.path.basename(rp)}")
                        on_file_done(rp)
                        success = True
                    else:
                        level = "WARNING" if not required else "ERROR"
                        log_utils.write_log(f"[rclone copy list] rc={rc} al copiar {rp}", level, module="RCLONE")
                    break

                time.sleep(0.35)

            if success:
                break

            time.sleep(backoff)
            backoff *= 2

        if not success:
            if required:
                log_utils.write_log(f"[rclone copy list] FALLO definitivo en obligatorio: {rp}", "ERROR", module="RCLONE")
                return False
            else:
                try:
                    if os.path.exists(local_path):
                        os.remove(local_path)
                except Exception:
                    pass
                log_utils.write_log(f"[rclone copy list] omitido (opcional, fallo persistente): {rp}", "WARNING", module="RCLONE")

    return True


# ---------- API básicos (compatibilidad) ----------
def sync_remote_dir(remote: str,
                    remote_dir: str,
                    local_dir: str,
                    includes: Optional[List[str]] = None,
                    excludes: Optional[List[str]] = None,
                    dry_run: bool = False,
                    delete_excluded: bool = False) -> bool:
    """
    Sincroniza un directorio remoto -> local usando `rclone sync`.
    """
    try:
        rclone = which_rclone()
    except FileNotFoundError as e:
        log_utils.write_log(str(e), "ERROR", module="RCLONE")
        return False

    try:
        os.makedirs(local_dir, exist_ok=True)
    except Exception as e:
        log_utils.write_log(f"[rclone sync] no se pudo crear destino {local_dir}: {e}", "ERROR", module="RCLONE")
        return False

    src_spec = f"{remote}:{remote_dir.rstrip('/')}"
    dst_spec = local_dir

    cmd = [rclone, "sync", src_spec, dst_spec] + RCLONE_ARGS_BASE + [
        "--fast-list",
        "--use-server-modtime",
        "--modify-window=2s",
        "--track-renames",
        "--delete-after",
    ]

    if includes:
        for pat in includes:
            cmd += ["--filter", f"+ {pat}"]
    if excludes:
        for pat in excludes:
            cmd += ["--filter", f"- {pat}"]
    if includes and not excludes:
        cmd += ["--filter", "- **"]
    if delete_excluded:
        cmd.append("--delete-excluded")
    if dry_run:
        cmd.append("--dry-run")

    cmd = _maybe_wrap_ionice_nice(cmd)

    last_err = ""
    for attempt in range(1, RCLONE_RETRIES + 1):
        if attempt > 1:
            time.sleep(RCLONE_BACKOFF_BASE * (2 ** (attempt - 2)))
        try:
            log_utils.write_log(f"Sincronización: intento {attempt}/{RCLONE_RETRIES}.", "DEBUG", module="RCLONE")
            proc = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=RCLONE_TIMEOUT)
            rc = proc.returncode
            out = proc.stdout.decode("utf-8", "ignore")
            err = proc.stderr.decode("utf-8", "ignore")

            if rc == 0:
                log_utils.write_log("Sincronización completada.", module="RCLONE")
                return True

            if _is_drive_quota_error(err):
                last_err = "quota exceeded"
            elif _is_drive_daily_limit(err):
                last_err = "daily limit exceeded"
            else:
                last_err = err.strip() or out.strip()
            log_utils.write_log(f"Sincronización: intento {attempt}/{RCLONE_RETRIES} fallido.", "WARNING", module="RCLONE")

        except subprocess.TimeoutExpired:
            last_err = f"timeout {RCLONE_TIMEOUT}s"
            log_utils.write_log(f"Sincronización: intento {attempt}/{RCLONE_RETRIES} fallido.", "WARNING", module="RCLONE")
        except Exception as e:
            last_err = f"excepción: {e}"
            log_utils.write_log(f"Sincronización: intento {attempt}/{RCLONE_RETRIES} fallido.", "WARNING", module="RCLONE")

    log_utils.write_log(f"Sincronización fallida tras {RCLONE_RETRIES} intentos: {_upload_reason(last_err)}.", "ERROR", module="RCLONE")
    return False


def copy_remote_to_tmp_then_move(remote: str, remote_path: str, final_dir: str) -> bool:
    """
    Copia remote:remote_path → tmp_dir → final_dir (validación mínima).
    Loguea fielmente en 2 pasos (solo rutas):
      1) remoto -> tmp_dir
      2) tmp_file -> final_dir
    """
    tmp_dir = _select_tmp_dir()
    os.makedirs(final_dir, exist_ok=True)
    os.makedirs(tmp_dir, exist_ok=True)

    try:
        rclone = which_rclone()
    except FileNotFoundError as e:
        log_utils.write_log(str(e), "ERROR", module="RCLONE")
        return False

    tmp_file = os.path.join(tmp_dir, os.path.basename(remote_path))
    final_file = os.path.join(final_dir, os.path.basename(remote_path))

    base = [rclone, "copy", f"{remote}:{remote_path}", tmp_dir,
            "--no-traverse"] + RCLONE_ARGS_BASE + RCLONE_ARGS_COPY_EXTRA

    last_err = ""
    try:
        for attempt in range(1, RCLONE_RETRIES + 1):
            if attempt > 1:
                time.sleep(RCLONE_BACKOFF_BASE * (2 ** (attempt - 2)))
            try:
                cmd = _maybe_wrap_ionice_nice(base)

                # Paso 1 (remoto -> tmp_dir)
                log_utils.write_log(f"Descarga: intento {attempt}/{RCLONE_RETRIES}.", "DEBUG", module="RCLONE")

                proc = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=RCLONE_TIMEOUT)
                if proc.returncode == 0:
                    if os.path.exists(tmp_file) and os.path.getsize(tmp_file) > 0:
                        # Paso 2 (tmp_file -> final_dir)
                        log_utils.write_log("Preparando copia local.", "DEBUG", module="RCLONE")

                        if _copy_atomic(tmp_file, final_dir):
                            if os.path.exists(final_file) and os.path.getsize(final_file) > 0:
                                try:
                                    os.remove(tmp_file)
                                except Exception:
                                    pass
                                log_utils.write_log("Descarga verificada.", module="RCLONE")
                                return True
                        last_err = "archivo final inválido"
                    else:
                        last_err = "tmp vacío"
                else:
                    stderr = proc.stderr.decode("utf-8", "ignore")
                    if _is_drive_quota_error(stderr):
                        last_err = "quota exceeded"
                    elif _is_drive_daily_limit(stderr):
                        last_err = "daily limit exceeded"
                    else:
                        last_err = stderr.strip()
                    log_utils.write_log(f"Descarga: intento {attempt}/{RCLONE_RETRIES} fallido.", "WARNING", module="RCLONE")

            except subprocess.TimeoutExpired:
                last_err = f"timeout {RCLONE_TIMEOUT}s"
                log_utils.write_log(f"Descarga: intento {attempt}/{RCLONE_RETRIES} fallido.", "WARNING", module="RCLONE")
            except Exception as e:
                last_err = f"excepción: {e}"
                log_utils.write_log(f"Descarga: intento {attempt}/{RCLONE_RETRIES} fallido.", "WARNING", module="RCLONE")

        log_utils.write_log(f"Descarga fallida tras {RCLONE_RETRIES} intentos: {_upload_reason(last_err)}.", "ERROR", module="RCLONE")
        return False

    finally:
        try:
            if os.path.exists(tmp_file):
                os.remove(tmp_file)
        except Exception:
            pass


def copy_to_tmp_then_move_remote(src_path: str, remote: str, remote_path: str,
                                 keep_tmp: bool = False, restore_on_fail: bool = True, *,
                                 timeout=None, attempts=None, quiet_failure=False) -> bool:
    """
    Copia src_path → tmp_dir → remote:remote_path (copyto).
    Retorna True si el objeto remoto final existe y tiene tamaño > 0.
    """
    failure_level = "WARNING" if quiet_failure else "ERROR"
    deadline = timeout if timeout is not None else RCLONE_TIMEOUT
    attempts = RCLONE_RETRIES if attempts is None else attempts
    module = "REPORT" if remote == "log" else "RCLONE"
    operation = "Subida de informe" if module == "REPORT" else "Subida"
    incident = "subida" if module == "REPORT" else None
    if not os.path.exists(src_path) or os.path.getsize(src_path) <= 0:
        log_utils.write_log(f"{operation}: archivo de origen inválido.", failure_level, module=module, incident=incident)
        return False

    src_name = os.path.basename(src_path)
    tmp_dir = _select_tmp_dir()
    os.makedirs(tmp_dir, exist_ok=True)

    try:
        rclone = which_rclone()
    except FileNotFoundError as e:
        log_utils.write_log(f"{operation}: rclone no disponible.", failure_level, module=module, incident=incident)
        return False

    tmp_file = os.path.join(tmp_dir, src_name)
    dest_spec = f"{remote}:{remote_path}"

    if not _copy_atomic(src_path, tmp_dir):
        log_utils.write_log(f"{operation}: no se pudo preparar la copia.", failure_level, module=module, incident=incident)
        return False

    base = [rclone, "copyto", tmp_file, dest_spec,
            "--no-traverse"] + RCLONE_ARGS_BASE + RCLONE_ARGS_COPY_EXTRA

    uploaded = False
    last_err = ""

    for attempt in range(1, attempts + 1):
        if attempt > 1:
            time.sleep(RCLONE_BACKOFF_BASE * (2 ** (attempt - 2)))
        try:
            cmd = _maybe_wrap_ionice_nice(base)
            log_utils.write_log(f"{operation}: intento {attempt}/{attempts}.", "DEBUG", module=module)

            proc = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=deadline)

            if proc.returncode == 0:
                st = (stat_remote(remote, remote_path) if timeout is None
                      else stat_remote(remote, remote_path, timeout=timeout))
                if st.get("exists") and st.get("size", 0) > 0 and (
                        timeout is None or st["size"] == os.path.getsize(tmp_file)):
                    uploaded = True
                    break
                else:
                    last_err = f"verificación remota fallida: {st}"
                    log_utils.write_log(f"{operation}: intento {attempt}/{attempts} fallido.", "WARNING", module=module)
            else:
                stderr = proc.stderr.decode("utf-8", "ignore")
                if _is_drive_quota_error(stderr):
                    last_err = "quota exceeded"
                elif _is_drive_daily_limit(stderr):
                    last_err = "daily limit exceeded"
                else:
                    last_err = stderr.strip()
                log_utils.write_log(f"{operation}: intento {attempt}/{attempts} fallido.", "WARNING", module=module)

        except subprocess.TimeoutExpired:
            last_err = f"timeout {deadline}s"
            log_utils.write_log(f"{operation}: intento {attempt}/{attempts} fallido.", "WARNING", module=module)
        except Exception as e:
            last_err = f"excepción: {e}"
            log_utils.write_log(f"{operation}: intento {attempt}/{attempts} fallido.", "WARNING", module=module)

    if uploaded:
        if module != "REPORT":
            log_utils.write_log("Subida verificada.", module=module)
        if not keep_tmp and os.path.exists(tmp_file):
            try:
                os.remove(tmp_file)
            except Exception:
                pass
        return True

    if restore_on_fail:
        try:
            if not os.path.exists(src_path) and os.path.exists(tmp_file):
                _copy_atomic(tmp_file, os.path.dirname(src_path))
        except Exception as e:
            log_utils.exception(f"{operation}: no se pudo restaurar el origen.", module=module, incident=incident)

    try:
        if os.path.exists(tmp_file):
            os.remove(tmp_file)
    except Exception:
        pass

    log_utils.write_log(f"{operation} fallida tras {attempts} intentos: {_upload_reason(last_err)}.",
                        failure_level, module=module, incident=incident)
    return False

def upload_pvr_incident(src_path, remote, remote_path):
    return copy_to_tmp_then_move_remote(src_path, remote, remote_path, restore_on_fail=False,
                                        timeout=8, attempts=1, quiet_failure=True)
