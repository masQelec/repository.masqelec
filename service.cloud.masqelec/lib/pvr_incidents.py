"""Small persistent incident journal and bounded report delivery queue."""
import collections
import fcntl
import os
from pathlib import Path
import stat
import threading
import time

from lib import log_records, pvr_native_playlist


POLICY = {
    "reinicios": (1, 2, "Reinicios automáticos inesperados repetidos de Tvheadend."),
    "memoria": (1, 3, "Crecimiento sostenido de memoria en Tvheadend."),
    "api": (3, 2, "Tvheadend sigue activo, pero su API local no responde."),
    "espacio": (2, 2, "Espacio crítico en /storage o en el volumen de grabaciones."),
    "destino": (4, 2, "Destino DVR inaccesible o sin capacidad de escritura."),
    "grabacion": (2, 2, "Tvheadend comunica errores recientes de grabación."),
}
RECOVERY = {
    "reinicios": "Incidencia recuperada. Tvheadend vuelve a permanecer estable.",
    "memoria": "Incidencia recuperada. El consumo de memoria vuelve a estabilizarse.",
    "api": "Incidencia recuperada. La API local de Tvheadend vuelve a responder.",
    "espacio": "Incidencia recuperada. El espacio disponible supera el umbral crítico.",
    "destino": "Incidencia recuperada. El destino DVR vuelve a estar disponible.",
    "grabacion": "Incidencia recuperada. Tvheadend ya no comunica errores recientes de grabación.",
}
SILENCE = 1800


class Incidents:
    def __init__(self, path, *, lock_path=None, now=time.time):
        self.path = Path(path)
        self.lock_path = lock_path or self.path.with_suffix(".lock")
        self.now = now
        self.lock = threading.Lock()
        self.owner = None
        self.state = {}
        self.votes = collections.defaultdict(int)
        self.upload_due = 0
        self.save_due = 0
        self.dirty = False
        self.delivery_ready = True

    def acquire(self):
        if self.owner is not None:
            return True
        fd = os.open(self.lock_path, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
        try:
            info = os.fstat(fd)
            if not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid() or info.st_mode & 0o077:
                raise PermissionError("Untrusted PVR monitor lock")
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            os.close(fd)
            return False
        except BaseException:
            os.close(fd)
            raise
        self.owner = fd
        try:
            value = pvr_native_playlist.read_private(self.path)
            self.state = value if value and value.get("schema") == 1 else {}
        except (OSError, ValueError):
            self.state = {}
        if not isinstance(self.state.get("causes"), dict):
            self.state["causes"] = {}
        self.state["schema"] = 1
        return True

    def close(self):
        with self.lock:
            if self.owner is not None:
                os.close(self.owner)
                self.owner = None

    def _save(self):
        if not self.dirty or self.now() < self.save_due:
            return
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            pvr_native_playlist.write_receipt(self.path, self.state)
            self.dirty = False
        except OSError:
            self.save_due = self.now() + 300

    def update(self, metadata, observations, *, muted):
        with self.lock:
            changed = False
            for key, value in metadata.items():
                if self.state.get(key) != value:
                    self.state[key] = value
                    changed = True
            transitions = []
            now = int(self.now())
            for key, value in observations.items():
                if muted or value is None:
                    self.votes[key] = 0
                    continue
                activate, recover, message = POLICY[key]
                count = self.votes[key]
                count = max(0, count) + 1 if value else min(0, count) - 1
                self.votes[key] = max(-recover, min(activate, count))
                causes = self.state["causes"]
                old = causes.get(key)
                old = old if isinstance(old, dict) else {}
                active = old.get("active") is True
                last = old.get("notice")
                quiet = type(last) is int and 0 <= now - last < SILENCE
                if count >= activate and not active and not quiet:
                    causes[key] = {"active": True, "notice": now}
                    transitions.append((key, False, message))
                elif count <= -recover and active:
                    causes[key] = {"active": False, "notice": now}
                    transitions.append((key, True, RECOVERY[key]))
            if transitions:
                seq = self.state.get("sequence")
                seq = seq + 1 if type(seq) is int and 0 <= seq < 2**53 else 1
                self.state["sequence"] = self.state["pending"] = seq
                self.delivery_ready = False
            self.dirty |= bool(changed or transitions)
            self._save()
            return transitions

    def release_delivery(self):
        with self.lock:
            self.delivery_ready = True

    def pending(self):
        with self.lock:
            number = self.state.get("pending")
            if (self.owner is not None and self.delivery_ready and type(number) is int
                    and self.now() >= self.upload_due):
                self.upload_due = self.now() + 600
                return number
        return None

    def delivered(self, seq):
        with self.lock:
            if self.owner is not None and self.state.get("pending") == seq:
                self.state.pop("pending")
                self.dirty = True
                self._save()


def announce(log, alerts, transitions):
    for key, recovered, text in transitions:
        incident = "preventivo-" + key
        if recovered:
            log.resolved("PVR", incident)
            log.write_log(text, module="PVR")
            alerts.offer_recovery(log_records.record(text, "INFO", "PVR"), incident + "-recuperación")
        else:
            log.write_log(text, "ERROR", module="PVR", incident=incident)
