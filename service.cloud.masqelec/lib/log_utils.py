# -*- coding: utf-8 -*-
import collections
import functools
import os
from pathlib import Path
import tempfile
import sys
import threading
import traceback

import xbmc
import xbmcgui
import xbmcvfs

from lib import log_records
from lib import status_messages, utils

ADDON_ID = utils.ADDON_ID
ADDON_NAME = utils.ADDON_NAME
_addon = utils.addon
PROFILE_PATH = xbmcvfs.translatePath(_addon.getAddonInfo("profile"))
LOG_FILE = os.path.join(PROFILE_PATH, "service.log")
MAX_LOG_BYTES = 512 * 1024
_LOG_LOCK = threading.RLock()
_first_write_done = False
_recent = collections.deque(maxlen=120)
_states = collections.OrderedDict()
_totals = collections.Counter()
_alert_sink = None
_report_identity = log_records.ReportIdentity()


def is_enabled():
    try:
        return _addon.getSettingBool("activar_log")
    except Exception:
        return True


def kodi_loglevel(level):
    return {
        "DEBUG": getattr(xbmc, "LOGDEBUG", xbmc.LOGINFO),
        "INFO": xbmc.LOGINFO,
        "WARNING": getattr(xbmc, "LOGWARNING", xbmc.LOGINFO),
        "ERROR": xbmc.LOGERROR,
    }.get(level.upper(), xbmc.LOGINFO)


def _write_kodi(event):
    try:
        # Kodi adds its own timestamp and severity.
        xbmc.log(f"[{ADDON_NAME}] [{event.module}] {event.message}", kodi_loglevel(event.level))
    except Exception:
        pass


def _persist(line):
    global _first_write_done
    if not xbmcvfs.exists(PROFILE_PATH):
        xbmcvfs.mkdirs(PROFILE_PATH)
    try:
        size = os.path.getsize(LOG_FILE)
    except FileNotFoundError:
        size = 0
    data = (line + "\n").encode("utf-8")
    if size and (not _first_write_done or size + len(data) > MAX_LOG_BYTES):
        os.replace(LOG_FILE, LOG_FILE + ".1")
    fd = os.open(LOG_FILE, os.O_APPEND | os.O_CREAT | os.O_WRONLY | os.O_NOFOLLOW, 0o600)
    with os.fdopen(fd, "ab") as target:
        target.write(data)
    _first_write_done = True


def write_log(message, level="INFO", *, module="CLOUD", incident=None):
    """Record a sanitized event. The optional sink accepts in-memory events only."""
    _write_event(log_records.record(message, level, module), incident)


def write_local_network(message):
    """Write validated network inventory to the private service.log only."""
    event = log_records.record(log_records.NETWORK_SUMMARY, "INFO", "NETWORK")
    local = event._replace(message=log_records.LOCAL_NETWORK_PREFIX + message)
    _write_event(event, None, local)


def _write_event(event, incident, local=None):
    if local is None:
        _write_kodi(event)
    if event.level == "DEBUG":
        return
    line = event.line()
    with _LOG_LOCK:
        if local is None:
            _recent.append(line)
        _totals[event.level] += 1
        if is_enabled():
            try:
                _persist(local.line() if local else line)
            except Exception:
                _write_kodi(log_records.record("No se pudo guardar el registro local.", "WARNING"))
        sink = _alert_sink
    if event.level == "ERROR" and event.module != "TELEGRAM" and sink is not None:
        try:
            sink.offer(event, incident)
        except Exception:
            _write_kodi(log_records.record("No se pudo encolar la alerta.", "WARNING", "TELEGRAM"))


def logger(module):
    """Bind the module while retaining callback(message, level) compatibility."""
    return functools.partial(write_log, module=module)


def exception(message, *, module="CLOUD", level="ERROR", incident=None):
    write_log(message, level, module=module, incident=incident)
    frames = traceback.extract_tb(sys.exc_info()[2])
    if frames:
        details = " → ".join(f"{frame.name}:{frame.lineno}" for frame in frames[-12:])
        write_log(details, "DEBUG", module=module)


def state(key, message, level="INFO", *, module="CLOUD", incident=None):
    """Record transitions at their normal severity and unchanged polls in DEBUG."""
    event = log_records.record(message, level, module)
    with _LOG_LOCK:
        previous = _states.get(key)
        _states[key] = (event.level, event.message)
        _states.move_to_end(key)
        if len(_states) > 128:
            _states.popitem(last=False)
    write_log(event.message, "DEBUG" if previous == (event.level, event.message) else event.level,
              module=event.module, incident=incident)


def mqc2_status(status, detail=None):
    if status == "blocked_local_health" and detail in (
        "refresh_rotated", "probe_auth_failed", "probe_unavailable",
    ):
        status = detail
    level, message = status_messages.MASTER.get(
        status if isinstance(status, str) else "", ("WARNING", "Resultado de sincronización no reconocido.")
    )
    state("mqc2-master", message, level, module="RCLONE", incident="mqc2-master")
    if status in ("unchanged", "created_verified", "updated_verified"):
        resolved("RCLONE", "mqc2-master")


def mount_status(key, topic, status):
    level, message = status_messages.mount_status(status)
    state(key, f"{topic}. {message}", level, module="RCLONE", incident=key)


def clear_state(key):
    with _LOG_LOCK:
        _states.pop(key, None)


def totals():
    with _LOG_LOCK:
        return dict(_totals)


def set_alert_sink(sink):
    global _alert_sink
    with _LOG_LOCK:
        _alert_sink = sink


def resolved(module, incident):
    with _LOG_LOCK:
        sink = _alert_sink
    if sink is not None:
        sink.resolve(module, incident)


def notify(message, icon=xbmcgui.NOTIFICATION_INFO, time_ms=4000,
           also_log=True, level="INFO", *, module="CLOUD"):
    try:
        xbmcgui.Dialog().notification(ADDON_NAME, message, icon, time_ms)
    finally:
        if also_log:
            write_log(message, level, module=module)


def get_log_file_path():
    return LOG_FILE


def _read_log_tail(path):
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
        with os.fdopen(fd, "rb") as source:
            size = source.seek(0, os.SEEK_END)
            offset = max(0, size - MAX_LOG_BYTES)
            source.seek(offset)
            if offset:
                source.readline()
            return source.read(MAX_LOG_BYTES)
    except OSError:
        return b""


def _safe_lines(data):
    # Old logs can contain credentials. Ship recognized, sanitized records only.
    return [event.line() for line in data.decode("utf-8", "replace").splitlines()
            if (event := log_records.parse(line)) is not None
            and not (event.module == "NETWORK" and event.message == log_records.NETWORK_SUMMARY)]


def _log_lines(path):
    return _safe_lines(_read_log_tail(path))


def set_report_identity(identity):
    global _report_identity
    with _LOG_LOCK:
        _report_identity = identity


def report_identity():
    with _LOG_LOCK:
        return _report_identity


def report_filename():
    return report_identity().filename()


def create_log_snapshot(*, alert_records=(), startup_summary=False):
    """Copy bounded, complete records before network I/O."""
    with _LOG_LOCK:
        if startup_summary:
            errors, warnings = _totals.get("ERROR", 0), _totals.get("WARNING", 0)
            write_log(f"Registro hasta esta captura: {errors} errores y {warnings} advertencias. "
                      "Las tareas periódicas pueden seguir ejecutándose.", module="REPORT")
        enabled = is_enabled()
        if not alert_records and (not enabled or not os.path.isfile(LOG_FILE)):
            return None
        data = _read_log_tail(LOG_FILE) if enabled else b""
        if data and _first_write_done:
            # This session wrote and sanitized the entire current file.
            # Preserve the validated network fields and the exact record order.
            payload = data
        else:
            lines = _safe_lines(data) or (list(_recent) if alert_records else [])
            present = set(lines)
            lines.extend(item.line() for item in alert_records if item.line() not in present)
            payload = ("\n".join(lines) + "\n").encode("utf-8")
    fd, path = tempfile.mkstemp(prefix="masqelec-startup-", suffix=".log")
    try:
        with os.fdopen(fd, "wb") as target:
            target.write(payload)
        return path
    except BaseException:
        try:
            os.unlink(path)
        except OSError:
            pass
        raise


def archive_report(snapshot, identity, *, incident=False):
    """Keep the latest local copy under the same name used by both transports."""
    filename = identity.filename()
    if not filename:
        return
    from lib import firmware_storage

    folder = Path(PROFILE_PATH) / "informes"
    try:
        firmware_storage.create_private_directory(folder)
        if incident:
            folder /= "incidencias"
            firmware_storage.create_private_directory(folder)
        with open(snapshot, "rb") as source:
            payload = source.read(MAX_LOG_BYTES + 32768)
        path = folder / filename
        with tempfile.NamedTemporaryFile(dir=folder, prefix=".informe-", delete=False) as target:
            temporary = target.name
            try:
                target.write(payload)
                target.flush()
                os.fsync(target.fileno())
                target.close()
                with _LOG_LOCK:
                    if identity == _report_identity:
                        os.replace(temporary, path)
            finally:
                if os.path.exists(temporary):
                    os.unlink(temporary)
    except (OSError, ValueError, RuntimeError):
        state("informe-local", "No se pudo guardar la copia local del informe.", "WARNING", module="REPORT")



def read_log_preview():
    return "\n".join(_log_lines(LOG_FILE))[-4000:]


def import_early_boot():
    from lib import early_log

    for event in early_log.consume():
        message = event.message
        for label in ("Recuperación de montajes rclone", "Recuperación Tvheadend",
                      "Protección de Tvheadend", "Actualización protegida de pvr.hts"):
            prefix = label + ": "
            if message.startswith(prefix) and message[len(prefix):].rstrip(".").isupper():
                message = f"{label}. {status_messages.describe(message[len(prefix):].rstrip('.'))}"
                break
        write_log(f"Arranque temprano (hora registrada: {event.timestamp}): {message}",
                  event.level, module=event.module)
