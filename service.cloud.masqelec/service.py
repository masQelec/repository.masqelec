# -*- coding: utf-8 -*-
"""
service.py — Flujo por fases + control de hilos (Kodi 20/21 Omega compatible)

Fase 1 (bloqueante y SIEMPRE): start_cloud_storage()
Fase 2 (secuencial): mantenimiento inicial de biblioteca y configuracion
Tareas periódicas:
  - Firmware: gestion exclusiva del director Cloud.
  - UpdateLibrary (silencioso) cada X horas si inactivo, con red y montajes OK.
  - CleanLibrary  (silencioso) cada Y horas si inactivo, con red y montajes OK.

Parada limpia: xbmc.Monitor.waitForAbort()
"""
import os
import errno
import sys
import threading
import traceback
import json
import time

import xbmc
import xbmcgui

import urllib.request
import urllib.parse

# Resolver cloud antes de importar consumidores.
from lib import constants
from lib import cloud_version_routes as cloud_routes
try:
    cloud_routes.initialize_runtime_route(
        constants,
        getattr(xbmc, "executeJSONRPC", None),
    )
except cloud_routes.CloudVersionError as exc:
    from lib import early_log, log_records

    event = log_records.record(f"Inicio bloqueado: {exc}", "ERROR", "CLOUD")
    xbmc.log(f"[Cloud masQelec] [{event.module}] {event.message}", xbmc.LOGERROR)
    early_log.emit(event.message, event.level, module=event.module, journal=False)
    raise SystemExit(1)

from lib import log_utils
from lib import jsonrpc_utils
from lib import rclone_utils
from lib.cloud_storage import start_cloud_storage
from lib import firmware_service, pvr_monitor
from lib.update_library import update_library
from lib.update_pvr import update_pvr
from lib.jsonrpc_utils import get_library_stats, get_installed_addons_filtered, format_addons_for_log
from lib.fix_settings import fix_skin_home_menu_visibility_and_reload
from lib import utils
from lib import device_utils
from lib import telegram_utils
from lib import tvheadend_platform
from lib import core_catalog
from lib import rclone_token_sync
from lib import rclone_two_mount_rollout
from lib import rclone_two_mount_health
from lib import rclone_two_mount_startup_stage
from lib import rclone_two_mount_boot_guard
from lib import rclone_two_mount_autostart
from lib import rclone_two_mount_master_runtime
from lib import rclone_two_mount_client_worker

# ---- Config constante ----
SLEEP_INTERVAL_SECS = 10
RETRY_BACKOFF_SECS = 30
CHECK_TICK_SECS    = 60  # cada cuánto evaluar condiciones

REQUIRED_RCLONE_MOUNTS = [
    ("users_library_1:tvshows", "/storage/.mnt/tvshows/1"),
    ("users_library_1:movies",  "/storage/.mnt/videos/1"),
    ("users_library_2:tvshows", "/storage/.mnt/tvshows/2"),
    ("users_library_2:movies",  "/storage/.mnt/videos/2"),
]

LIST_TIMEOUT = 2.0  # segundos

LOG_FILE = log_utils.LOG_FILE

# ---- Estado global de planificación ----
_last_update_ts   = 0.0
_last_clean_ts    = 0.0
_next_clean_check = 0.0
_clean_pending    = False
_clean_probe      = None
_clean_probe_context = None
_clean_storage_failures = 0
_clean_sample_start = {"movies": 0, "episodes": 0}
_last_pvrcheck_ts = None
_last_pvr_convergence = None
_last_pvr_attempt_ts = None
_PVR_RETRY_SECS = 300
_last_iptv_limit_attempt_ts = None
_pvr_startup_finished_ts = None

_LIBRARY_LOCK = threading.Lock()
_PVR_LOCK     = threading.Lock()

# ---------- Circuit breaker / cooldown por tarea ----------
_TASK_FAILS = {"pvr": 0, "update": 0, "clean": 0}
_TASK_COOLDOWN_UNTIL = {"pvr": 0.0, "update": 0.0, "clean": 0.0}

_TASK_FAIL_THRESHOLD = 3          # fallos consecutivos antes de enfriar
_TASK_COOLDOWN_SECS  = 60 * 60    # 60 min de enfriamiento
_TASK_MODULE = {"pvr": "PVR", "update": "LIBRARY", "clean": "LIBRARY"}

def _task_is_in_cooldown(name: str) -> bool:
    until = float(_TASK_COOLDOWN_UNTIL.get(name, 0.0) or 0.0)
    return time.time() < until

def _task_mark_success(name: str):
    _TASK_FAILS[name] = 0
    _TASK_COOLDOWN_UNTIL[name] = 0.0
    log_utils.resolved(_TASK_MODULE[name], name)

def _task_mark_failure(name: str, where: str, exc_text: str, *, log_error=True):
    _TASK_FAILS[name] = int(_TASK_FAILS.get(name, 0) or 0) + 1
    fails = _TASK_FAILS[name]
    reason = exc_text.rstrip().splitlines()[-1] if exc_text.strip() else "sin detalle"
    if log_error:
        log_utils.write_log(f"{where}: {reason}", "ERROR", module=_TASK_MODULE[name], incident=name)
    if exc_text:
        log_utils.write_log(exc_text, "DEBUG", module=_TASK_MODULE[name])

    if fails >= _TASK_FAIL_THRESHOLD:
        _TASK_COOLDOWN_UNTIL[name] = time.time() + _TASK_COOLDOWN_SECS
        log(
            f"Tarea '{name}' entra en cooldown {int(_TASK_COOLDOWN_SECS/60)} min tras {fails} fallos consecutivos.",
            "WARNING",
            module="CLOUD",
        )

def _log_metrics_snapshot() -> None:
    """Vuelca un resumen corto de métricas (sin spam)."""
    try:
        tasks = ["cloud_storage", "updater", "catalog", "library", "pvr", "clean"]
        parts = []
        for t in tasks:
            m = utils.metrics_get(t)
            if not m:
                continue
            lr = m.get("last_result")
            dt = m.get("last_duration_sec")
            ts = m.get("last_run_ts")
            if ts:
                ago = int(time.time() - int(ts))
                parts.append(f"{t}={lr} ({ago}s, {dt:.1f}s)" if isinstance(dt,(int,float)) else f"{t}={lr} ({ago}s)")
            else:
                parts.append(f"{t}={lr}")
        if parts:
            log_utils.write_log("Estado tareas: " + " | ".join(parts), "DEBUG", module="CLOUD")
    except Exception:
        return

class StoppableWorker(threading.Thread):
    """Hilo que ejecuta una función y respeta abortRequested()."""
    def __init__(self, name, target, monitor, interval=0, run_once=False, on_close=None, on_stop=None):
        super().__init__(name=name, daemon=True)
        self._target_fn = target
        self._on_close = on_close
        self._on_stop = on_stop
        self._monitor   = monitor
        self._interval  = max(0, int(interval))
        self._run_once  = bool(run_once)
        self.first_tick_done = threading.Event()
        self._stop_requested = threading.Event()

    def stop(self):
        self._stop_requested.set()
        if self._on_stop is not None:
            self._on_stop()

    def _wait(self, seconds):
        deadline = time.monotonic() + seconds
        while not self._monitor.abortRequested():
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return False
            if self._stop_requested.wait(min(remaining, 0.25)):
                break
        return True

    def run(self):
        log(
            f"Hilo '{self.name}' iniciado "
            f"(run_once={self._run_once}, intervalo={self._interval}s)",
            "DEBUG",
            module="CLOUD",
        )
        try:
            while not self._stop_requested.is_set() and not self._monitor.abortRequested():
                try:
                    try:
                        self._target_fn()
                    finally:
                        self.first_tick_done.set()
                except Exception:
                    log_utils.exception(f"Falló el trabajador {self.name}.", module="CLOUD")
                    if self._wait(RETRY_BACKOFF_SECS):
                        break

                if self._run_once:
                    break

                if self._interval > 0 and self._wait(self._interval):
                    break
        finally:
            if self._on_close is not None:
                self._on_close()
            log(f"Hilo '{self.name}' finalizado", "DEBUG", module="CLOUD")

def log(msg, level="INFO", *, module="CLOUD"):
    log_utils.write_log(msg, level, module=module)

def view_log():
    """Abre el log en un cuadro de texto."""
    if not os.path.exists(LOG_FILE):
        xbmcgui.Dialog().ok(utils.ADDON_NAME, "No hay log disponible")
        return
    try:
        contenido = log_utils.read_log_preview()
        xbmcgui.Dialog().textviewer(utils.addon.getLocalizedString(30007), contenido)
    except Exception as e:
        xbmcgui.Dialog().ok(utils.ADDON_NAME, f"Error al abrir log: {e}")

# ---------- Lectura segura de ajustes ----------
def _get_bool_setting(key: str, default: bool) -> bool:
    fn = getattr(utils, "get_bool", None)
    if callable(fn):
        try:
            return bool(fn(key, default))
        except Exception as e:
            log_utils.write_log(f"Excepción ignorada en service.py: {e}", "DEBUG", module="CLOUD")
    try:
        import xbmcaddon
        addon = xbmcaddon.Addon()
        return addon.getSettingBool(key)
    except Exception:
        return default

def _get_int_setting(key: str, default: int) -> int:
    fn = getattr(utils, "get_int", None)
    if callable(fn):
        try:
            return int(fn(key, default))
        except Exception as e:
            log_utils.write_log(f"Excepción ignorada en service.py: {e}", "DEBUG", module="CLOUD")
    try:
        import xbmcaddon
        addon = xbmcaddon.Addon()
        val = addon.getSetting(key)
        return int(val) if str(val).isdigit() else default
    except Exception:
        return default

def _hours_to_secs(h: int) -> int:
    try:
        h = max(0, int(h))
    except Exception:
        h = 0
    return h * 3600

def _load_pvr_prefs() -> dict:
    return {
        "update_enabled":      _get_bool_setting("pvr_update_enabled", True),
        "update_period_hours": max(0, _get_int_setting("pvr_update_period_hours", 12)),
    }

def _load_library_prefs() -> dict:
    """
    Ajustes relevantes (con defaults):
      - update_library (bool maestro)
      - lib_update_on_start (bool)
      - lib_update_period_hours (0–24)
      - lib_clean_enabled (bool)
      - lib_clean_period_hours (0–24)
    """
    return {
        "update_enabled":       _get_bool_setting("update_library", True),
        "update_on_start":      _get_bool_setting("lib_update_on_start", True),
        "update_period_hours":  max(0, _get_int_setting("lib_update_period_hours", 6)),
        "clean_enabled":        _get_bool_setting("lib_clean_enabled", True),
        "clean_period_hours":   max(0, _get_int_setting("lib_clean_period_hours", 12)),
    }

def _safe_listdir(path: str, timeout: float = LIST_TIMEOUT):
    """
    Ejecuta os.listdir(path) en un hilo para evitar bloqueos.
    Si pasa del timeout, devuelve None.
    """
    result = {"items": None}

    def runner():
        try:
            result["items"] = os.listdir(path)
        except Exception:
            result["items"] = None

    t = threading.Thread(target=runner, daemon=True)
    t.start()
    t.join(timeout)

    return result["items"]

def _unescape_mount(s: str) -> str:
    """
    /proc/mounts escapa algunos caracteres (espacio, tab, newline, backslash).
    """
    if not isinstance(s, str):
        return s
    return (
        s.replace("\\040", " ")
         .replace("\\011", "\t")
         .replace("\\012", "\n")
         .replace("\\134", "\\")
    )

def _two_mounts_ready() -> bool:
    """Valida la nueva arquitectura sin exigir 4 FUSE en rutas legacy."""
    try:
        with open("/proc/self/mountinfo", "r", encoding="utf-8") as stream:
            entries = stream.read(1024 * 1024 + 1)
        if len(entries) > 1024 * 1024:
            return False
        if not rclone_two_mount_health.check_two_fuse_four_bind(entries):
            issue = rclone_two_mount_health.explain_two_mount_failure(entries)
            log_utils.state("rclone-mounts", "Topología de almacenamiento incompleta. " + issue,
                            "WARNING", module="RCLONE")
            return False
        log_utils.state("rclone-mounts", "Topología de montajes verificada: 2 FUSE y 4 bind.",
                        module="RCLONE")
        # MASTER/CLIENTES: no enumerar OneDrive para comprobar montaje.
        # check_two_fuse_four_bind valida las seis entradas y fsroot exacto
        # usando solo información del kernel, sin os.listdir/FUSE I/O.
        return True
    except Exception:
        log("_two_mounts_ready: fallo leyendo mountinfo", "WARNING", module="RCLONE")
        return False


def _mounts_ready() -> bool:
    """
    Verifica las rutas rclone usando la tabla de montajes del kernel.

    No hace os.listdir/stat sobre OneDrive: en CLIENTES la biblioteca usa
    los STRM locales y los remotos sólo se leen al reproducir. Mountinfo
    acredita estructura montada, NO salud de red ni contenido disponible.
    """
    if rclone_two_mount_boot_guard.recovery_required(
            feature_allowed=getattr(
                constants, "RCLONE_TWO_MOUNT_FEATURE_ALLOWED", False)):
        log("_mounts_ready: transición interrumpida; escaneo remoto/local bloqueado",
            "ERROR", module="RCLONE")
        return False
    mode = rclone_two_mount_rollout.mode(
        getattr(constants, "RCLONE_TWO_MOUNT_FEATURE_ALLOWED", False)
    )
    if mode == "unsafe":
        log("_mounts_ready: marcador de migración inválido o no autorizado",
            "ERROR", module="RCLONE")
        return False
    if mode == "active":
        return _two_mounts_ready()

    try:
        try:
            with open("/proc/mounts", "r") as f:
                lines = f.readlines()
        except Exception as e:
            log_utils.exception("No se pudo leer el estado de los montajes.", module="RCLONE")
            return False

        rclone_mounts = []
        for line in lines:
            if "fuse.rclone" not in line:
                continue
            parts = line.split()
            if len(parts) < 3:
                continue

            src = _unescape_mount(parts[0])
            target = _unescape_mount(parts[1])
            fstype = parts[2]

            if fstype == "fuse.rclone":
                rclone_mounts.append((src, target))

        if not rclone_mounts:
            log_utils.state("rclone-mounts", "No hay montajes FUSE activos.", "WARNING", module="RCLONE")
            return False

        required_targets = {t for _, t in REQUIRED_RCLONE_MOUNTS}
        mounted_targets  = {t for _, t in rclone_mounts}

        missing = required_targets - mounted_targets
        if missing:
            mount_names = ("series de la cuenta 1", "películas de la cuenta 1",
                           "series de la cuenta 2", "películas de la cuenta 2")
            labels = [label for label, (_, target) in zip(mount_names, REQUIRED_RCLONE_MOUNTS) if target in missing]
            log_utils.state("rclone-mounts", "Montajes FUSE pendientes de " + ", ".join(labels) + ".",
                            "WARNING", module="RCLONE")
            return False

        # Sin listados remotos (4 rutas por comprobación). El sistema
        # declarará montado un FUSE aunque una lectura remota falle:
        # pruebas de red/contenido son responsabilidad de sondas explícitas.
        return True

    except Exception as e:
        log_utils.exception("Falló la comprobación de los montajes.", module="RCLONE")
        return False

# ------------- Tareas silenciosas JSON-RPC -------------
class _LibraryCleanMonitor(xbmc.Monitor):
    def __init__(self):
        super().__init__()
        self.started = False
        self.result = None

    def onNotification(self, sender, method, data):
        if sender != "xbmc":
            return
        if method == "VideoLibrary.OnCleanStarted":
            self.started = True
        elif self.started and method == "VideoLibrary.OnCleanResult":
            try:
                self.result = json.loads(data).get("status")
            except (TypeError, ValueError, AttributeError):
                self.result = "unknown"
        elif self.started and method == "VideoLibrary.OnCleanFinished" and self.result is None:
            self.result = "unknown"


def _library_available():
    try:
        return not any(xbmc.getCondVisibility(condition) for condition in (
            "Player.Playing", "Player.Paused", "Library.IsCleaningVideo", "Library.IsScanningVideo",
        )) and not xbmc.Player().isPlaying()
    except Exception:
        return False


def clean_library_silent(timeout_start=5, timeout_total=30*30):
    mon = _LibraryCleanMonitor()
    if mon.abortRequested() or not _library_available():
        log_utils.state("clean", "Limpieza aplazada por reproducción u otra operación de biblioteca.",
                        module="LIBRARY")
        return "deferred"

    started = time.monotonic()
    try:
        if jsonrpc_utils.jsonrpc_call("VideoLibrary.Clean", {"showdialogs": False}) != "OK":
            return "failed"
    except Exception:
        log_utils.exception("Falló la solicitud de limpieza.", level="DEBUG", module="LIBRARY")
        return "failed"

    log("Solicitud de limpieza aceptada.", module="LIBRARY")
    deadline = started + timeout_start
    while not mon.started and time.monotonic() < deadline:
        if mon.waitForAbort(.25):
            return "deferred"
    if not mon.started:
        return "unknown"

    log("Limpieza iniciada.", module="LIBRARY")
    while mon.result is None and time.monotonic() - started < timeout_total:
        if mon.waitForAbort(.25):
            return "deferred"
    if mon.result == "completed":
        log(f"Limpieza finalizada en {time.monotonic() - started:.1f} s.", module="LIBRARY")
    return mon.result or "unknown"


def _sample_master_library():
    paths = []
    for key, method in (("movies", "GetMovies"), ("episodes", "GetEpisodes")):
        start = _clean_sample_start[key]
        reply = jsonrpc_utils.jsonrpc_call(
            "VideoLibrary." + method, {"properties": ["file"], "limits": {"start": start, "end": start + 8}}
        )
        limits = reply["limits"]
        _clean_sample_start[key] = limits["end"] if limits["end"] < limits["total"] else 0
        paths.extend(row["file"] for row in reply.get(key, []) if row.get("file"))
    return paths


def _check_clean_storage(sample, monitor):
    # A stalled FUSE request can outlive the wait. Keep at most one probe alive.
    global _clean_probe, _clean_probe_context
    if _clean_probe is not None and _clean_probe.is_alive():
        return None
    roots = tuple(target for _, target in REQUIRED_RCLONE_MOUNTS)
    context = ["", "", None]
    _clean_probe_context = context
    result = []
    cancelled = threading.Event()

    def probe():
        try:
            for index, root in enumerate(roots, 1):
                if cancelled.is_set():
                    return
                context[:2] = index, "lectura del montaje"
                with os.scandir(root) as items:
                    next(items, None)
            missing = False
            for path in sample:
                if cancelled.is_set():
                    return
                path = os.path.normpath(path)
                root = next((target for target in roots if path.startswith(target + "/")), None)
                if root is None:
                    continue
                context[:2] = roots.index(root) + 1, "comprobación de una entrada"
                try:
                    os.stat(path)
                except FileNotFoundError:
                    # Only a successful listing inside the mount proves absence.
                    child = path
                    while child != root and not cancelled.is_set():
                        parent = os.path.dirname(child)
                        context[1] = "lectura de la carpeta contenedora"
                        try:
                            with os.scandir(parent) as items:
                                missing |= not any(item.name == os.path.basename(child) for item in items)
                            break
                        except FileNotFoundError:
                            if parent == root:
                                raise
                            child = parent
            result.append(missing)
        except OSError as error:
            context[2] = error.errno

    _clean_probe = threading.Thread(target=probe, daemon=True, name="library_mount_probe")
    _clean_probe.start()
    try:
        deadline = time.monotonic() + LIST_TIMEOUT
        while _clean_probe.is_alive() and time.monotonic() < deadline:
            if monitor.waitForAbort(.1):
                return None
        return result[0] if result and not _clean_probe.is_alive() else None
    finally:
        cancelled.set()


def _run_library_clean(monitor, client, prefs):
    global _last_clean_ts, _next_clean_check, _clean_pending, _clean_storage_failures
    if monitor.abortRequested() or not _library_available():
        log_utils.state("clean", "Limpieza aplazada por reproducción u otra operación de biblioteca.",
                        module="LIBRARY")
        return False
    if _task_is_in_cooldown("clean"):
        return False

    sample = [] if client or _clean_pending else _sample_master_library()
    missing = _check_clean_storage(sample, monitor)
    if missing is None:
        if not monitor.abortRequested():
            _clean_storage_failures += 1
            index, operation, error = _clean_probe_context or (None, None, None)
            mounts = ("series de la cuenta 1", "películas de la cuenta 1",
                      "series de la cuenta 2", "películas de la cuenta 2")
            mount = mounts[index - 1] if index else "montaje por identificar"
            reason = errno.errorcode.get(error, "error de lectura") if error else "tiempo de espera agotado"
            duration = "persiste" if _clean_storage_failures >= 3 else "temporal"
            log_utils.state("clean", f"Limpieza aplazada por fallo de acceso {duration} en {mount}. "
                            f"{operation or 'comprobación de acceso'} ({reason}).",
                            "WARNING" if _clean_storage_failures >= 3 else "INFO", module="LIBRARY")
        return False
    _clean_storage_failures = 0
    if client and not _clean_pending:
        try:
            delta = core_catalog.verify_catalog_db_vs_fs(strict=True)
        except (OSError, RuntimeError, TypeError, ValueError):
            log_utils.state("clean", "Limpieza aplazada: catálogo local sin verificar.",
                            "WARNING", module="LIBRARY")
            return False
        missing = int(delta["total"]["extra"]) > 0
    if monitor.abortRequested():
        return False

    if not (_clean_pending or missing):
        log_utils.state("clean", "Limpieza omitida: no se detectaron entradas sobrantes.", module="LIBRARY")
        _next_clean_check = time.monotonic() + _hours_to_secs(prefs["clean_period_hours"])
        return True

    _clean_pending = True
    log_utils.state("clean", "Limpieza pendiente por entradas sobrantes.", module="LIBRARY")
    result = clean_library_silent()
    if result == "completed":
        _last_clean_ts = time.time()
        _next_clean_check = time.monotonic() + _hours_to_secs(prefs["clean_period_hours"])
        _clean_pending = False
        log_utils.clear_state("clean")
        _task_mark_success("clean")
        return True
    if result == "failed":
        _task_mark_failure("clean", "Limpieza de biblioteca", "Kodi rechazó la solicitud o la limpieza falló.")
    elif result != "deferred":
        log_utils.state("clean", "Resultado de limpieza sin confirmar. Se comprobará de nuevo.",
                        "WARNING", module="LIBRARY")
    return False


def update_library_silent(timeout_start=5, timeout_total=30*30):
    if not _library_available():
        return False
    payload = {
        "jsonrpc": "2.0",
        "id": 2,
        "method": "VideoLibrary.Scan",
        "params": {"showdialogs": True}
    }

    try:
        raw = xbmc.executeJSONRPC(json.dumps(payload))
        resp = json.loads(raw) if raw else {}
    except Exception as e:
        log_utils.exception("No se pudo solicitar el escaneo de biblioteca.", module="LIBRARY")
        return False

    if isinstance(resp, dict) and resp.get("error"):
        log("Kodi rechazó la solicitud de escaneo.", "ERROR", module="LIBRARY")
        return False

    mon = xbmc.Monitor()

    waited = 0
    while not mon.abortRequested() and waited < timeout_start:
        if xbmc.getCondVisibility("Library.IsScanningVideo"):
            break
        mon.waitForAbort(0.25)
        waited += 0.25

    if not xbmc.getCondVisibility("Library.IsScanningVideo"):
        log(f"No se observó el inicio del escaneo en {timeout_start} s.", module="LIBRARY")
        return False

    waited = 0
    while xbmc.getCondVisibility("Library.IsScanningVideo") and not mon.abortRequested() and waited < timeout_total:
        mon.waitForAbort(1)
        waited += 1

    if mon.abortRequested():
        log("AbortRequested mientras escaneaba.",  "INFO", module="LIBRARY")
        return False

    if xbmc.getCondVisibility("Library.IsScanningVideo"):
        log(f"No se confirmó el final del escaneo en {timeout_total} s.", module="LIBRARY")
        return False

    return True

# --- NUEVO: Verificación DB vs FS (solo clientes) ---
def _client_verify_db_vs_fs() -> dict:
    try:
        res = core_catalog.verify_catalog_db_vs_fs()
        tot = (res or {}).get("total") or {}
        missing = int(tot.get("missing", 0) or 0)
        extra   = int(tot.get("extra", 0) or 0)
        log_utils.state("catalog-db-fs", f"Catálogo DB/FS: {missing} ausentes y {extra} adicionales.", module="CATALOG")
        return res
    except Exception:
        log_utils.exception("Falló la comprobación DB/FS del catálogo.", module="CATALOG")
        return {"total": {"missing": 0, "extra": 0}}

# ---------- Subida de log post-workers ----------
def _upload_log():
    snapshot = None
    try:
        log("Subiendo informe de arranque.", module="REPORT")
        snapshot = log_utils.create_log_snapshot(startup_summary=True)
        if snapshot is None:
            log("Informe no disponible.", module="REPORT")
            return

        report_identity = log_utils.report_identity()
        destination_filename = report_identity.filename()
        if destination_filename is None:
            log("No se pudo identificar una interfaz física para enviar el informe.", "WARNING", module="REPORT")
            return
        log_utils.archive_report(snapshot, report_identity)
        ok = rclone_utils.copy_to_tmp_then_move_remote(
            snapshot,
            "log",
            f"masqelec/log/{destination_filename}",
        )
        if ok:
            log("Informe enviado correctamente.", module="REPORT")
            log_utils.resolved("REPORT", "subida")
    except Exception:
        log_utils.exception("No se pudo enviar el informe de arranque.",
                            module="REPORT", incident="subida")
    finally:
        if snapshot is not None:
            try:
                os.unlink(snapshot)
            except OSError:
                pass

# Primera ejecución y reintento diferido cuando Kodi está reproduciendo.
# Hasta activar los gates de release, tick devuelve DISABLED sin IO.
_rclone_v2_autostart_last = None


def _rclone_v2_autostart_worker():
    global _rclone_v2_autostart_last
    try:
        status = rclone_two_mount_autostart.tick(xbmc.executeJSONRPC)
        # Only after the v2 engine proved 2 FUSE + 4 binds and retired
        # legacy, strip duplicate OneDrive sections from rclone.conf.
        # account1/2.conf remain the ONLY active OneDrive token writers.
        if status in ("ACTIVE_VERIFIED_LEGACY_RETIRED",
                      "ACTIVE_CLEAN_ALREADY"):
            from lib import rclone_two_mount_config_split as split
            compact = split.retire_once(
                authorized=True, health_verified=True)
            if compact not in ("CLEANED", "ALREADY_CLEAN"):
                log_utils.mount_status("rclone-config", "Configuración de montajes", compact)
            elif compact == "CLEANED":
                log_utils.mount_status("rclone-config", "Configuración de montajes", "ONEDRIVE_ISOLATED")
        # Lista cerrada para no volcar tokens/errores de procesos externos.
        if status not in rclone_two_mount_autostart._STATUSES:
            status = "BLOCKED_LOCAL_ERROR"
        if status != _rclone_v2_autostart_last:
            _rclone_v2_autostart_last = status
            if status not in ("DISABLED", "ACTIVE_CLEAN_ALREADY"):
                log_utils.mount_status("rclone-arranque", "Montajes", status)
    except Exception:
        if _rclone_v2_autostart_last != "BLOCKED_LOCAL_ERROR":
            _rclone_v2_autostart_last = "BLOCKED_LOCAL_ERROR"
            log_utils.mount_status("rclone-arranque", "Montajes", "BLOCKED_LOCAL_ERROR")


def _rclone_v2_oauth_worker():
    """Account-scoped v2 sync only after the local layout is ACTIVE."""
    if (getattr(constants, "RCLONE_TWO_MOUNT_FEATURE_ALLOWED", False)
            is not True):
        return
    if rclone_two_mount_rollout.mode(True) != "active":
        return
    try:
        role = device_utils.get_device_role()
        if (role == "MASTER"
                and getattr(constants,
                            "RCLONE_TWO_MOUNT_MASTER_SYNC_ENABLED",
                            False) is True):
            details = []
            result = rclone_two_mount_master_runtime.run_once(
                release_authorized=True, report=details.append)
            log_utils.mqc2_status(result, details[0] if details else None)
        elif (role == "CLIENT"
                and getattr(constants,
                            "RCLONE_TWO_MOUNT_CLIENT_RECOVERY_ENABLED",
                            False) is True):
            result = rclone_two_mount_client_worker.tick(
                xbmc.executeJSONRPC, authorized=True, role=role)
            log_utils.mount_status("rclone-oauth-cliente", "Credenciales del cliente", result)
    except Exception:
        log_utils.mount_status("rclone-oauth", "Credenciales de almacenamiento", "BLOCKED_WORKER_ERROR")


# ------------- FASES -------------
def _phase1_cloud_storage_blocking(monitor: xbmc.Monitor):
    log("Preparando almacenamiento Cloud.", module="RCLONE")
    try:
        start_cloud_storage()
    except Exception:
        log_utils.exception("No se pudo completar la fase de almacenamiento.", module="RCLONE")
    # Staging local de 2 FUSE + 4 bind: sólo cuando la bandera específica
    # esté autorizada. La habilitacion depende de los flags de release.
    if getattr(constants, "RCLONE_TWO_MOUNT_STAGING_ENABLED", False) is True:
        try:
            stage_result = rclone_two_mount_startup_stage.stage_on_startup(
                staging_enabled=True)
            # Sólo marcadores cerrados, nunca rutas, excepciones o credenciales.
            if stage_result not in ("disabled",):
                log_utils.mount_status("rclone-preparación", "Preparación de montajes", stage_result)
        except Exception:
            # La fase de staging NO debe interrumpir el servicio legado.
            log_utils.mount_status("rclone-preparación", "Preparación de montajes", "BLOCKED_LOCAL_ERROR")
    log("Fase de almacenamiento finalizada.", module="RCLONE")
    if monitor.abortRequested():
        raise SystemExit

# ---------- WRAPPERS ONE-SHOT (FASE 2) ----------
def _fix_settings_wrapper():
    try:
        fix_skin_home_menu_visibility_and_reload(log_summary=True)
    except Exception:
        log_utils.exception("No se pudieron aplicar los ajustes opcionales.", level="WARNING", module="SYSTEM")


def _update_library_wrapper():
    global _last_update_ts
    try:
        prefs = _load_library_prefs()
        if prefs["update_enabled"] and prefs["update_on_start"]:
            log("Iniciando la actualización de la biblioteca.", module="LIBRARY")
            if _LIBRARY_LOCK.acquire(blocking=False):
                try:
                    update_library()
                    _last_update_ts = time.time()
                finally:
                    _LIBRARY_LOCK.release()
            else:
                log("Omitiendo update_library al inicio: ya hay una operación de biblioteca en curso.", "DEBUG", module="LIBRARY")
        else:
            log("Actualización de biblioteca al inicio desactivada por ajustes", module="LIBRARY")
    except Exception:
        log_utils.exception("Falló la actualización inicial de la biblioteca.", module="LIBRARY")

def _run_pvr_cycle(*, limit_only=False):

    global _last_pvrcheck_ts, _last_pvr_convergence
    global _last_pvr_attempt_ts, _last_iptv_limit_attempt_ts

    if not _PVR_LOCK.acquire(blocking=False):
        return

    attempted = False

    try:

        limit_only = limit_only or _task_is_in_cooldown("pvr")
        if limit_only:
            if (_last_iptv_limit_attempt_ts is not None
                    and time.monotonic() - _last_iptv_limit_attempt_ts < _PVR_RETRY_SECS):
                return
            attempted = True
            update_pvr(limit_only=True)
            return

        attempted = True
        _last_pvr_attempt_ts = time.monotonic()
        result = update_pvr()
        steps = result.get("steps", {})
        if "convergence" in steps or "playlist" in steps:
            _last_pvr_convergence = steps.get("convergence")

        status = result.get("status")

        if status == "OK":

            _last_pvrcheck_ts = time.monotonic()

            _task_mark_success("pvr")

        elif status != "DEFERRED":

            _task_mark_failure(
                "pvr",
                "Mantenimiento PVR",
                "" if result.get("failures") else "sin detalle",
                log_error=not result.get("failures"),
            )

    except Exception as error:

        _task_mark_failure(
            "pvr",
            "Mantenimiento PVR",
            type(error).__name__,
        )

    finally:

        if attempted:
            _last_iptv_limit_attempt_ts = time.monotonic()
            if not limit_only:
                _last_pvr_attempt_ts = _last_iptv_limit_attempt_ts

        _PVR_LOCK.release()


def _update_pvr_wrapper():

    global _pvr_startup_finished_ts

    try:

        _run_pvr_cycle(limit_only=not _get_bool_setting("update_pvr", True))

    finally:

        _pvr_startup_finished_ts = time.monotonic()

def _startup_maintenance_wrapper(monitor):
    global _last_update_ts

    try:
        if monitor.abortRequested() or not utils.is_online() or not _mounts_ready():
            log_utils.state("library-startup", "Mantenimiento inicial aplazado: red o almacenamiento no disponible.",
                            "WARNING", module="LIBRARY")
            return

        prefs = _load_library_prefs()
        client = utils.is_client()
        if not _LIBRARY_LOCK.acquire(blocking=False):
            return
        try:
            if client:
                core_catalog.sync_catalog_https()
            if monitor.abortRequested():
                return
            if prefs["clean_enabled"] and not _run_library_clean(monitor, client, prefs):
                return
            if monitor.abortRequested():
                return
            if prefs["update_enabled"] and prefs["update_on_start"]:
                if update_library_silent():
                    _last_update_ts = time.time()
                    log("Escaneo de biblioteca completado.", module="LIBRARY")
                else:
                    log_utils.state("scan", "Escaneo inicial sin finalización confirmada.", module="LIBRARY")
            else:
                _last_update_ts = time.time()
            if not monitor.abortRequested() and not client:
                core_catalog.generate_catalog()
                if not monitor.abortRequested():
                    utils.load_catalog_github()
        finally:
            _LIBRARY_LOCK.release()
    except Exception:
        log_utils.exception("Falló el mantenimiento inicial de biblioteca.", module="LIBRARY")


# ---------- Workers periódicos ----------
def _periodic_pvr_worker():

    if _pvr_startup_finished_ts is None:
        return

    prefs = _load_pvr_prefs()
    period = _hours_to_secs(prefs["update_period_hours"])
    now = time.monotonic()
    maintenance_due = (
        prefs["update_enabled"] and period > 0
        and (_last_pvr_attempt_ts is not None or now - _pvr_startup_finished_ts >= period)
        and (_last_pvr_attempt_ts is None or now - _last_pvr_attempt_ts >= _PVR_RETRY_SECS)
        and (_last_pvrcheck_ts is None or now - _last_pvrcheck_ts >= period)
    )
    _run_pvr_cycle(limit_only=not maintenance_due)


def _periodic_update_worker():
    global _last_update_ts
    prefs = _load_library_prefs()
    if not prefs["update_enabled"] or (prefs["clean_enabled"] and _clean_pending):
        return

    period_secs = _hours_to_secs(prefs["update_period_hours"])
    if period_secs <= 0:
        return

    now = time.time()
    if (now - _last_update_ts) < period_secs:
        return

    if not utils.is_online():
        log_utils.state("scan", "Escaneo aplazado: sin conexión.", "WARNING", module="LIBRARY")
        return
    if not utils.kodi_is_idle():
        log_utils.state("scan", "Escaneo aplazado: Kodi ocupado.", "INFO", module="LIBRARY")
        return
    if not _mounts_ready():
        log_utils.state("scan", "Escaneo aplazado: montajes no disponibles.", "WARNING", module="LIBRARY")
        return

    if _task_is_in_cooldown("update"):
        log_utils.state("scan", "Escaneo aplazado: pausa tras fallos.", "WARNING", module="LIBRARY")
        return

    if _LIBRARY_LOCK.acquire(blocking=False):
        log_utils.clear_state("scan")
        success = True
        try:
            if utils.is_client():
                log("Comprobación de catálogo remoto.", "DEBUG", module="CATALOG")
                applied = False
                try:
                    applied = bool(core_catalog.sync_catalog_https())
                except Exception:
                    log_utils.exception("Falló la sincronización del catálogo.", module="CATALOG")
                    applied = False

                if not applied:
                    verify = _client_verify_db_vs_fs()
                    tot = (verify or {}).get("total") or {}
                    missing = int(tot.get("missing", 0) or 0)
                    extra   = int(tot.get("extra", 0) or 0)

                    if (missing > 0) or (extra > 0):
                        log_utils.write_log("Cliente: DB↔FS desfasado (sin cambios remotos) → Scan", "INFO", module="LIBRARY")
                        log("Solicitando el escaneo periódico de biblioteca.", module="LIBRARY")
                        if update_library_silent():
                            _last_update_ts = time.time()
                            log("Escaneo de biblioteca finalizado.", module="LIBRARY")
                    else:
                        log_utils.write_log("Cliente: catálogo al día y DB↔FS OK → se omite Scan", "INFO", module="LIBRARY")
                    return

                log_utils.write_log("Cliente: catálogo actualizado → se ejecuta Scan", "INFO", module="LIBRARY")
                log("Solicitando el escaneo periódico de biblioteca.", module="LIBRARY")
                if update_library_silent():
                    _last_update_ts = time.time()
                    log("Escaneo de biblioteca finalizado.", module="LIBRARY")

            else:
                log("Solicitando el escaneo periódico de biblioteca.", module="LIBRARY")
                if update_library_silent():
                    _last_update_ts = time.time()
                    log("Escaneo de biblioteca finalizado.", module="LIBRARY")
                log("Preparando publicación del catálogo.", module="CATALOG")
                core_catalog.generate_catalog()
                utils.load_catalog_github()

        except Exception:
            success = False
            _task_mark_failure("update", "Error en UpdateLibrary periódico", traceback.format_exc())
        finally:
            if success:
                _task_mark_success("update")
            _LIBRARY_LOCK.release()
    else:
        log_utils.state("scan", "Escaneo aplazado: otra tarea en curso.", "INFO", module="LIBRARY")

def _periodic_clean_worker():
    prefs = _load_library_prefs()
    if not prefs["clean_enabled"] or prefs["clean_period_hours"] <= 0:
        return
    if time.monotonic() < _next_clean_check or not _LIBRARY_LOCK.acquire(blocking=False):
        return
    try:
        monitor = xbmc.Monitor()
        if monitor.abortRequested() or not utils.is_online() or not _mounts_ready():
            log_utils.state("clean", "Limpieza aplazada: red o montajes no disponibles.",
                            "WARNING", module="LIBRARY")
            return
        client = utils.is_client()
        if client and not _clean_pending and _library_available():
            core_catalog.sync_catalog_https()
        _run_library_clean(monitor, client, prefs)
    except Exception:
        _task_mark_failure("clean", "Falló el mantenimiento de biblioteca", traceback.format_exc())
    finally:
        _LIBRARY_LOCK.release()


# ------------- MAIN SERVICE -------------
def _refresh_report_identity(emit=False):
    identity = device_utils.log_network_inventory(
        utils.get_net_info(), utils.get_zerotier_ids(require_unique=True), emit=emit,
    )
    log_utils.set_report_identity(identity)


def _stop_workers(workers):
    for worker in workers:
        worker.stop()
    deadline = time.monotonic() + 3
    for worker in workers:
        if worker.ident is not None:
            worker.join(timeout=max(0, deadline - time.monotonic()))
    pending = [worker.name for worker in workers if worker.is_alive()]
    if pending:
        log("Cierre pendiente de operaciones en curso: " + ", ".join(pending) + ".",
            "WARNING", module="CLOUD")
    else:
        log("Trabajadores de Cloud finalizados.", module="CLOUD")


def run_service():
    monitor = xbmc.Monitor()

    if len(sys.argv) > 1 and sys.argv[1] == "viewlog":
        view_log()
        sys.exit()

    role = utils.get_device_role()
    role_label = {"MASTER": "MASTER", "CLIENT": "CLIENTE"}.get(role, "rol no disponible")
    try:
        platform = tvheadend_platform.detect()
        system = f"{platform.target} · firmware {platform.coreelec_build}"
    except (OSError, ValueError):
        system = "plataforma o firmware no disponible"
    version = utils.addon.getAddonInfo("version")
    identity = f"{role_label} · {system} · Cloud {version}"
    _refresh_report_identity(emit=True)
    alerts = telegram_utils.ErrorAlerts(identity)
    try:
        alerts.start()
        log_utils.set_alert_sink(alerts)
    except RuntimeError:
        log("No se pudo iniciar el trabajador de alertas.", "WARNING", module="TELEGRAM")
    workers = []
    try:
        log(f"Cloud {version}. Inicio del servicio.", module="CLOUD")
        log(f"{role_label} · {system}", module="SYSTEM")
        try:
            fs = os.statvfs("/storage")
            log(f"Espacio disponible: {fs.f_frsize * fs.f_bavail // (1024 * 1024)} MiB.", module="SYSTEM")
        except OSError:
            log("Espacio disponible: no comprobado.", "DEBUG", module="SYSTEM")
        log_utils.import_early_boot()
        _run_service(monitor, role, alerts, workers)
    except Exception:
        log_utils.exception("El servicio terminó antes de completar la operación.", module="CLOUD")
        raise
    finally:
        _stop_workers(workers)
        log_utils.set_alert_sink(None)
        alerts.close()


def _run_service(monitor, role, alerts, workers):
    started = time.monotonic()

    name  = "0"
    major = "0"
    minor = "0"
    kodi_version = jsonrpc_utils.get_kodi_version()
    if isinstance(kodi_version, dict):
        name  = kodi_version.get("name",  name)
        major = kodi_version.get("major", major)
        minor = kodi_version.get("minor", minor)
        name = name.strip() if isinstance(name, str) else ""
        label = "Kodi" if name.casefold() in ("", "0", "kodi") else f"Kodi ({name})"
        log(f"{label} {major}.{minor}.", module="SYSTEM")

    pvr_startup = StoppableWorker(
        "pvr_update_once",
        _update_pvr_wrapper,
        monitor,
        run_once=True,
    )

    workers.append(pvr_startup)
    pvr_startup.start()

    try:
        try:
            platform = tvheadend_platform.detect()
        except (OSError, ValueError):
            platform = None
        health = pvr_monitor.PvrMonitor(
            profile=log_utils.PROFILE_PATH, rpc=xbmc.executeJSONRPC, abort=monitor.abortRequested,
            logger=log_utils, alerts=alerts, platform=platform, cloud_version=utils.addon.getAddonInfo("version"),
            convergence=lambda: _last_pvr_convergence, upload=rclone_utils.upload_pvr_incident,
        )
        for worker in (
            StoppableWorker("pvr_preventivo", health.tick, monitor, interval=60,
                            on_close=health.journal.close, on_stop=health.stop),
            StoppableWorker("pvr_informe_extraordinario", health.deliver, monitor, interval=60),
        ):
            workers.append(worker)
            worker.start()
    except Exception:
        log_utils.exception("No se pudo iniciar el mantenimiento preventivo PVR.", module="PVR")

    pvr_periodic = StoppableWorker(
        "periodic_pvr_tick",
        _periodic_pvr_worker,
        monitor,
        interval=CHECK_TICK_SECS,
    )

    if not monitor.abortRequested():
        workers.append(pvr_periodic)
        pvr_periodic.start()

    _phase1_cloud_storage_blocking(monitor)
    if not monitor.abortRequested():
        _rclone_v2_autostart_worker()

    while pvr_startup.is_alive() and not monitor.abortRequested():
        monitor.waitForAbort(0.25)

    oneshot_sequence = [
        ("fix_settings_once",   _fix_settings_wrapper),
        ("library_update_once", _update_library_wrapper),
        ("startup_maintenance", lambda: _startup_maintenance_wrapper(monitor)),
    ]

    log("Iniciando mantenimiento de arranque.", module="CLOUD")

    for name, fn in oneshot_sequence:
        if monitor.abortRequested():
            log("Arranque interrumpido por el cierre de Kodi.", module="CLOUD")
            break
        try:
            t = StoppableWorker(name, fn, monitor, run_once=True)
            workers.append(t)
            t.start()
            while t.is_alive() and not monitor.abortRequested():
                monitor.waitForAbort(0.25)
        except Exception:
            log_utils.exception("No se pudo ejecutar una tarea de arranque.", module="CLOUD")

    if monitor.abortRequested():
        return

    log("Fase de mantenimiento finalizada.", module="CLOUD")

    try:
        stats = get_library_stats()

        total_movies   = int(stats.get("total_movies", 0))
        total_tvshows  = int(stats.get("total_tvshows", 0))
        total_sets     = int(stats.get("total_movie_sets", 0))
        total_episodes = int(stats.get("total_episodes", 0))

        log(f"Biblioteca: {total_movies} películas, {total_tvshows} series.", module="LIBRARY")
        log(f"Sagas: {total_sets}; episodios: {total_episodes}.", "DEBUG", module="LIBRARY")
    except Exception:
        log_utils.exception("Estadísticas de biblioteca no disponibles.",
                            level="WARNING", module="LIBRARY")

    try:
        ALLOW = [
            "service.tvheadend43",
            "pvr.hts",
            "service.cloud.masqelec",
        ]

        addons = get_installed_addons_filtered(ALLOW, include_missing=True)
        versions = [f"{item['id']}: {item['version'] or 'no disponible'}" for item in addons]
        if versions:
            log("Versiones: " + " · ".join(versions), module="ADDONS")
        else:
            log("Versiones de addons no disponibles.", module="ADDONS")
        for line in format_addons_for_log(addons):
            log(line, "DEBUG", module="ADDONS")

    except Exception:
        log("Inventario de addons no disponible.", "WARNING", module="ADDONS")


    workers_periodic = [
        StoppableWorker("periodic_clean_tick", _periodic_clean_worker, monitor, interval=CHECK_TICK_SECS),
        StoppableWorker("periodic_update_tick", _periodic_update_worker, monitor, interval=CHECK_TICK_SECS),
        StoppableWorker("periodic_rclone_v2_cutover", _rclone_v2_autostart_worker, monitor, interval=CHECK_TICK_SECS),
        StoppableWorker("periodic_rclone_v2_oauth", _rclone_v2_oauth_worker, monitor, interval=3600),
        StoppableWorker("periodic_rclone_token_tick", rclone_token_sync.tick, monitor, interval=CHECK_TICK_SECS),
    ]
    workers_periodic.append(StoppableWorker(
        "periodic_report_identity", _refresh_report_identity, monitor, interval=300,
    ))
    firmware_thread = None
    try:
        firmware_thread = (
            firmware_service.create_firmware_worker(
                monitor=monitor,
                library_lock=_LIBRARY_LOCK,
                pvr_lock=_PVR_LOCK,
                logger=log_utils.logger("FIRMWARE"),
                worker_factory=StoppableWorker,
            )
        )

        if firmware_thread is not None:
            workers_periodic.append(firmware_thread)

    except Exception:
        log_utils.exception("No se pudo preparar el trabajador de firmware.", module="FIRMWARE")


    workers.extend(workers_periodic)
    for w in workers_periodic:
        try:
            w.start()
        except Exception:
            log_utils.exception("No se pudo iniciar una tarea periódica.", module="CLOUD")


    if not monitor.abortRequested():
        log(f"Trabajadores periódicos iniciados: {sum(w.is_alive() for w in workers_periodic + [pvr_periodic])}.", module="CLOUD")

        # Capturar el primer resultado sin retrasar
        # indefinidamente el informe de arranque.
        if firmware_thread is not None:
            deadline = time.monotonic() + 5.0

            while not firmware_thread.first_tick_done.is_set():
                if monitor.abortRequested():
                    break

                remaining = deadline - time.monotonic()

                if remaining <= 0:
                    log("Primera comprobación en curso.", module="FIRMWARE")
                    break

                if monitor.waitForAbort(min(0.1, remaining)):
                    break

        if not monitor.abortRequested():
            log(f"Fases de arranque finalizadas en {time.monotonic() - started:.1f} s.",
                module="CLOUD")
            try:
                _upload_log()
            except Exception:
                log_utils.exception("No se pudo iniciar la transferencia del informe.", module="REPORT")

    while not monitor.abortRequested():
        if monitor.waitForAbort(SLEEP_INTERVAL_SECS):
            break

    log("Cerrando el servicio Cloud.", module="CLOUD")

if __name__ == "__main__":
    run_service()

