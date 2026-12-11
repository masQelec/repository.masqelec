"""One independent preventive PVR cycle, separated from network delivery."""
import hashlib
import os
from pathlib import Path
import re
import time
import threading
import uuid

from lib import pvr_config, pvr_dvr, pvr_http, pvr_incidents, pvr_telemetry as metrics
from lib import status_messages, tvheadend_boot as boot, tvheadend_lifecycle


DVR_MESSAGES = {
    "DVR_CORRECTO": "Perfil DVR verificado. Sin cambios.",
    "DVR_GUARDADO": "Directorio DVR corregido a /storage/recordings. Verificando persistencia.",
    "DVR_PERSISTENCIA_PENDIENTE": "Directorio DVR correcto en la API. Persistencia aún sin confirmar.",
    "DVR_LECTURA_PENDIENTE": "Guardado del directorio DVR pendiente de confirmar en la API.",
    "DVR_ACTIVIDAD_PENDIENTE": "Corrección DVR aplazada por actividad, grabaciones inminentes o comprobación incompleta.",
    "DVR_PERMISOS_PENDIENTES": "Corrección DVR aplazada. Identidad, permisos o servicio sin confirmar.",
    "DVR_DESTINO_PENDIENTE": "Corrección DVR aplazada. /storage/recordings no está disponible para escribir.",
    "DVR_BLOQUEO_PENDIENTE": "Corrección DVR aplazada por mantenimiento de Tvheadend.",
    "DVR_PROFILE_UNKNOWN": "No se pudo identificar el perfil DVR predeterminado.",
    "DVR_API_PENDIENTE": "No se pudo confirmar la configuración DVR mediante la API.",
}
UNAVAILABLE = "desconocido"


def read_boot_id(path=Path("/proc/sys/kernel/random/boot_id")):
    try:
        return uuid.UUID(path.read_text().strip()).hex
    except (OSError, ValueError):
        return None


def show(value):
    return UNAVAILABLE if value is None else str(value)


def mib(value, scale=1024**2):
    return None if value is None else str(value // scale) + " MiB"


def storage_summary(volume):
    result = volume.get("state", UNAVAILABLE)
    severity = metrics.storage_severity(volume)
    if severity in ("bajo", "crítico"):
        result += " · espacio " + severity
    if "total" in volume:
        total, used, free = (volume[key] for key in ("total", "used", "available"))
        result += f" · {mib(total)} total / {mib(used)} ocupado / {mib(free)} libre ({100 * free / total:.1f} %)"
    return result


def display_path(path):
    if path == "":
        return "vacía"
    if path is None:
        return UNAVAILABLE
    if (len(path) <= 144 and re.fullmatch(r"/[\w/ .()\-]*", path) and "//" not in path
            and not re.search(r"(?:^|/)\.|token|secret|credencial|password|authorized_keys|\b[0-9a-f]{16,}\b",
                              path, re.IGNORECASE)):
        return path
    return "ruta no mostrada"


def last_exit(state):
    code, status = (metrics.integer(state.get(key)) for key in ("ExecMainCode", "ExecMainStatus"))
    if code == 1:
        return "código " + show(status)
    if code in (2, 3):
        return "señal " + show(status) + (" con volcado" if code == 3 else "")
    result = state.get("Result")
    if result in ("exit-code", "signal", "core-dump", "timeout", "watchdog", "oom-kill", "start-limit-hit"):
        return result
    return None


def count_restarts(previous, boot_id, counter, now, muted):
    if not boot_id or counter is None:
        return None, False
    if (not isinstance(previous, dict) or previous.get("boot") != boot_id
            or any(type(previous.get(key)) is not int or previous[key] < 0
                   for key in ("counter", "unexpected", "window", "since"))):
        return {"boot": boot_id, "counter": counter, "unexpected": 0, "window": 0, "since": 0}, False
    change = max(0, counter - previous["counter"])
    result = dict(previous, counter=counter)
    if not 0 <= now - result["since"] <= 900:
        result.update(window=0, since=0)
    if change and not muted:
        result["unexpected"] += change
        result["window"] += change
        result["since"] = now
    return result, bool(change and not muted)


class PvrMonitor:
    def __init__(self, *, profile, rpc, abort, logger, alerts, platform, cloud_version,
                 convergence, upload):
        self.rpc = rpc
        self._stop = threading.Event()
        self.abort = lambda: self._stop.is_set() or abort()
        self.log = logger
        self.alerts = alerts
        self.platform = platform
        self.cloud_version = cloud_version
        self.convergence = convergence
        self.upload = upload
        self.started = time.monotonic()
        self.reported = None
        self.last_proc = None
        self.last_planned = False
        self.memory = metrics.MemoryTrend()
        self.boot_id = read_boot_id()
        self.journal = pvr_incidents.Incidents(Path(profile) / "pvr-monitor.json",
                                              lock_path=Path("/run/masqelec-pvr-monitor.lock"))

    def stop(self):
        self._stop.set()

    def get(self, endpoint, **kwargs):
        if self.abort():
            return False, 0, None, ""
        return pvr_http._tvh_api_get_json(endpoint, **kwargs)

    def post(self, endpoint, form, **kwargs):
        if self.abort():
            return False, 0, ""
        return pvr_http._tvh_api_post_form(endpoint, form, **kwargs)

    def repair(self, process, profile):
        def unsafe():
            if self.abort() or os.path.lexists(boot.TRANSACTION_ROOT):
                return True
            try:
                return not tvheadend_lifecycle.no_pending_job(metrics.systemctl) or (
                    tvheadend_boot_pid() != process.pid
                    or metrics.tvheadend_health.process_token(process.pid, process.executable)[:2] != process.identity
                )
            except (OSError, RuntimeError, ValueError):
                return True

        try:
            with tvheadend_lifecycle.Lifecycle(boot.TRANSACTION_ROOT).locked():
                status = pvr_dvr.repair(self.get, self.post, self.rpc, profile=profile,
                                        uid=process.uid, unsafe=unsafe)
        except tvheadend_lifecycle.LifecycleError:
            status = "DVR_BLOQUEO_PENDIENTE"
        except (OSError, RuntimeError, ValueError):
            status = "DVR_API_PENDIENTE"
        self.log.state("pvr-dvr-repair", DVR_MESSAGES[status], module="PVR")
        if status == "DVR_GUARDADO":
            return profile[0], pvr_dvr.DESTINATION
        return profile

    def tick(self):
        if self.abort() or not self.journal.acquire():
            return
        now = int(time.time())
        state = metrics.unit()
        proc = metrics.process(metrics.integer(state.get("MainPID")))
        pending = metrics.planned(now)
        planned = pending or self.last_planned
        self.last_planned = pending
        counter = metrics.integer(state.get("NRestarts"))
        restarts, unexpected = count_restarts(self.journal.state.get("restarts"), self.boot_id,
                                              counter, now, planned)
        metadata = {"restarts": restarts} if restarts is not None else {}
        termination = last_exit(state)
        if unexpected and not termination and not self.abort():
            termination = metrics.journal_exit()
        if termination and self.boot_id:
            metadata["exit"] = {"boot": self.boot_id, "reason": termination}
        identity = proc.identity if proc else None
        changed = identity != self.last_proc
        if changed and self.last_proc is not None and not self.abort():
            change = (planned if planned else
                      "reinicio automático" if unexpected else "cambio de proceso sin causa confirmada")
            self.log.write_log("Tvheadend. " + change.capitalize() + ".", module="PVR")
        self.last_proc = identity

        answered, subscriptions = self.api(proc)
        active = errors = None
        profile = None
        if answered and not self.abort():
            active, _, errors = pvr_dvr.recording_status(self.get, now)
            if not errors and not self.abort():
                errors = metrics.recent_recording_errors(self.get, now)
            if not self.abort():
                try:
                    profile = pvr_dvr.load_profile(self.get)
                    if proc and not planned:
                        profile = self.repair(proc, profile)
                except (OSError, ValueError, pvr_config.ConfigError):
                    self.log.state("pvr-dvr-repair", DVR_MESSAGES["DVR_PROFILE_UNKNOWN"], module="PVR")
        if self.abort():
            return

        path = profile[1] if profile else None
        system, dvr = self.storage(path, metadata)
        try:
            mem = metrics.fields(metrics.PROC / "meminfo")
        except OSError:
            mem = {}
        available = metrics.measurement(mem, "MemAvailable", "kB")
        total = metrics.measurement(mem, "MemTotal", "kB")
        target = self.platform.target if self.platform else None
        anomaly = self.memory.observe(target, proc, available, total, subscriptions)
        online = bool(proc or state.get("ActiveState") in ("active", "activating"))
        startup = time.monotonic() - self.started < 180
        critical = [metrics.storage_severity(volume) for volume in (system, dvr)]
        destination = dvr.get("state")
        observations = {
            "reinicios": None if restarts is None else restarts["window"] >= 2,
            "memoria": anomaly,
            "api": None if not online else not answered,
            "espacio": True if "crítico" in critical else
                       False if critical[0] and critical[1] else None,
            "destino": None if path is None else destination not in ("disponible", "lleno"),
            "grabacion": None if errors is None else errors > 0,
        }
        transitions = self.journal.update(metadata, observations, muted=planned or startup)
        try:
            if self.abort():
                return
            if transitions or changed or self.reported is None or now - self.reported >= 900:
                self.report(proc, state, restarts, answered, subscriptions, active, available, path, system, dvr)
                self.reported = now
            pvr_incidents.announce(self.log, self.alerts, transitions)
        finally:
            self.journal.release_delivery()

    def api(self, proc):
        if proc is None or self.abort():
            return False, None
        ok, code, data, _ = pvr_dvr.short_api(self.get, "status/subscriptions")
        total = data.get("totalCount", data.get("total")) if isinstance(data, dict) else None
        return (True, total) if ok and code == 200 and type(total) is int and total >= 0 else (False, None)

    def storage(self, path, metadata):
        system = pvr_dvr.probe("/storage")
        dvr = {}
        if path and not self.abort():
            key = hashlib.sha256(path.encode("utf-8", "surrogatepass")).hexdigest()
            previous = self.journal.state.get("destination")
            mount = previous.get("mount", "") if isinstance(previous, dict) and previous.get("path") == key else ""
            if not isinstance(mount, str) or not re.fullmatch(r"[a-f0-9]{64}", mount):
                mount = ""
            dvr = system if path == "/storage" else pvr_dvr.probe(path, mount)
            if "mount" in dvr:
                metadata["destination"] = {"path": key, "mount": dvr["mount"]}
        elif path == "":
            dvr = {"state": "ruta vacía"}
        for label, volume in (("general", system), ("DVR", dvr)):
            severity = metrics.storage_severity(volume)
            if severity in ("bajo", "crítico"):
                self.log.state("pvr-storage-" + label, f"Almacenamiento {label}. Espacio {severity}.",
                               "WARNING", module="PVR")
            elif severity == "normal":
                self.log.clear_state("pvr-storage-" + label)
        return system, dvr

    def report(self, proc, state, restarts, api, subs, active, available, path, system, disk):
        if self.abort():
            return
        tvh, hts = metrics.versions(proc, self.rpc, self.platform)
        platform = self.platform
        architecture = platform.target if platform else None
        firmware = (platform.coreelec_build or platform.coreelec_version) if platform else None
        port = metrics.htsp() if proc and not self.abort() else None
        self.log.write_log(f"Cloud {show(self.cloud_version)} · Firmware {show(firmware)} · {show(architecture)}"
                           f" · Tvheadend {show(tvh)} ({show(proc.origin if proc else None)})"
                           f" · pvr.hts: {show(hts)}.", module="PVR")
        exit_cache = self.journal.state.get("exit")
        reason = (exit_cache.get("reason") if isinstance(exit_cache, dict)
                  and exit_cache.get("boot") == self.boot_id else None)
        self.log.write_log(f"API {'disponible' if api else 'sin confirmar'} · HTSP "
                           f"{show(None if port is None else 'disponible' if port else 'sin respuesta')}"
                           f" · PID {show(proc.pid if proc else None)} · activo {show(proc.uptime if proc else None)} s"
                           f" · NRestarts {show(metrics.integer(state.get('NRestarts')))}"
                           f" · inesperados observados {show(restarts['unexpected'] if restarts else None)}"
                           f" · última salida {show(reason)}.", module="PVR")
        if proc:
            self.log.write_log(f"Memoria Tvheadend RSS {show(mib(proc.rss, 1024))}"
                               f" · virtual {show(mib(proc.size, 1024))} · pico {show(mib(proc.peak, 1024))}"
                               f" · hilos {show(proc.threads)} · sistema libre {show(mib(available, 1024))}.", module="PVR")
        self.log.write_log(f"Almacenamiento /storage · {storage_summary(system)}."
                           f" DVR {display_path(path)} · {storage_summary(disk)}.", module="PVR")
        counts, limit = metrics.inventory(self.get, self.abort) if api else ({}, None)
        convergence = self.convergence()
        self.log.write_log(f"IPTV {show(limit)} · suscripciones {show(subs)} · grabaciones activas {show(active)}"
                           f" · convergencia {status_messages.describe(convergence) if convergence else UNAVAILABLE}"
                           " · " + " · ".join(f"{key} {show(counts.get(key))}" for key in metrics.COUNTERS) + ".",
                           module="PVR")

    def deliver(self):
        if self.abort():
            return
        seq = self.journal.pending()
        identity = self.log.report_identity() if seq is not None else None
        name = identity.filename() if identity else None
        if not name:
            return
        from lib import log_records

        snapshot = self.log.create_log_snapshot(alert_records=(
            log_records.record("Informe extraordinario de mantenimiento PVR.", "INFO", "PVR"),
        ))
        if snapshot is None:
            return
        try:
            self.log.archive_report(snapshot, identity, incident=True)
            if self.upload(snapshot, "log", "masqelec/log/incidencias/" + name):
                self.journal.delivered(seq)
                self.log.write_log("Informe extraordinario PVR enviado a OneDrive.", module="REPORT")
        finally:
            os.unlink(snapshot)


def tvheadend_boot_pid():
    return metrics.integer(metrics.unit().get("MainPID"))
