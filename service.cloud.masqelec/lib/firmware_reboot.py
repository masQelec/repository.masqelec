# -*- coding: utf-8 -*-
"""Control conservador de solicitudes de reinicio.

P334D2C3A:
- Consultas reales D-Bus exclusivamente de lectura.
- Solicitud de reinicio mediante proveedor simulado.
- Sin fallback a reboot, systemctl o Kodi.
"""

from dataclasses import dataclass

from lib import firmware_install as install
from lib import firmware_policy as policy


LOGIN_SERVICE = "org.freedesktop.login1"
LOGIN_PATH = "/org/freedesktop/login1"
LOGIN_IFACE = "org.freedesktop.login1.Manager"

SYSTEMD_SERVICE = "org.freedesktop.systemd1"
SYSTEMD_PATH = "/org/freedesktop/systemd1"
SYSTEMD_IFACE = "org.freedesktop.systemd1.Manager"

PROPERTIES = "org.freedesktop.DBus.Properties"

QUERY_TIMEOUT_SECONDS = 5

NO_SCHEDULE_TIMESTAMP = (1 << 64) - 1

READY = "REBOOT_READY"
PENDING = "REBOOT_OR_SHUTDOWN_PENDING"
DENIED = "REBOOT_NOT_PERMITTED"
INHIBITED = "REBOOT_INHIBITED"
BUSY = "SYSTEM_BUSY"
UNAVAILABLE = "REBOOT_STATE_UNAVAILABLE"


class FirmwareRebootError(RuntimeError):
    """Contexto de reinicio no autorizado."""


@dataclass(frozen=True)
class Inhibitor:

    what: str
    mode: str


@dataclass(frozen=True)
class RebootSnapshot:

    capability: str
    preparing: bool
    scheduled_action: str
    scheduled_timestamp: int
    system_state: str
    jobs: tuple
    inhibitors: tuple


@dataclass(frozen=True)
class RebootDecision:

    status: str

    @property
    def allowed(self):

        return self.status == READY


def require(condition, code):

    if not condition:

        raise FirmwareRebootError(code)


def evaluate_snapshot(snapshot):

    """Evalua evidencia, no solicita reinicios."""

    if not isinstance(snapshot, RebootSnapshot):

        return RebootDecision(UNAVAILABLE)

    if not (
        type(snapshot.capability) is str
        and snapshot.capability in (
            "yes", "no", "challenge", "na"
        )
        and type(snapshot.preparing) is bool
        and type(snapshot.scheduled_action) is str
        and type(snapshot.scheduled_timestamp) is int
        and 0 <= snapshot.scheduled_timestamp
        <= NO_SCHEDULE_TIMESTAMP
        and type(snapshot.system_state) is str
        and type(snapshot.jobs) is tuple
        and type(snapshot.inhibitors) is tuple
    ):

        return RebootDecision(UNAVAILABLE)

    for job in snapshot.jobs:

        if type(job) is not str or not job:

            return RebootDecision(UNAVAILABLE)

    for inhibitor in snapshot.inhibitors:

        if not (
            isinstance(inhibitor, Inhibitor)
            and type(inhibitor.what) is str
            and inhibitor.what
            and type(inhibitor.mode) is str
            and inhibitor.mode in ("block", "delay")
        ):

            return RebootDecision(UNAVAILABLE)

    if snapshot.preparing:

        return RebootDecision(PENDING)

    if snapshot.scheduled_action:

        return RebootDecision(PENDING)

    if (
        snapshot.scheduled_timestamp
        != NO_SCHEDULE_TIMESTAMP
    ):

        # No interpretar un estado inconsistente
        # como ausencia de apagado programado.

        return RebootDecision(UNAVAILABLE)

    if snapshot.system_state == "stopping":

        return RebootDecision(PENDING)

    shutdown_units = {
        "shutdown.target",
        "reboot.target",
        "poweroff.target",
        "halt.target",
        "kexec.target",
        "soft-reboot.target",
        "final.target",
        "systemd-reboot.service",
        "systemd-poweroff.service",
        "systemd-halt.service",
        "systemd-kexec.service",
        "systemd-soft-reboot.service",
    }

    if shutdown_units.intersection(snapshot.jobs):

        return RebootDecision(PENDING)

    if snapshot.capability != "yes":

        return RebootDecision(DENIED)

    for inhibitor in snapshot.inhibitors:

        if "shutdown" in inhibitor.what.split(":"):

            return RebootDecision(INHIBITED)

    if (
        snapshot.system_state != "running"
        or snapshot.jobs
    ):

        return RebootDecision(BUSY)

    return RebootDecision(READY)


class DBusReadOnly:

    """Adaptador real de consultas.

    Esta clase no expone ninguna operacion de
    reinicio, apagado o cancelacion.
    """

    def __init__(self, dbus_module=None):

        if dbus_module is None:

            import dbus as dbus_module

        self.dbus = dbus_module

    def snapshot(self):

        dbus = self.dbus

        bus = dbus.SystemBus(private=True)

        try:

            return self.read_snapshot(bus)

        finally:

            bus.close()

    def get_name_owner(self, bus, service, timeout):

        owner = bus.call_blocking(
            "org.freedesktop.DBus",
            "/org/freedesktop/DBus",
            "org.freedesktop.DBus",
            "GetNameOwner",
            "s",
            (service,),
            timeout=timeout,
        )

        require(
            isinstance(owner, self.dbus.String)
            and str(owner).startswith(":"),
            "INVALID_DBUS_OWNER",
        )

        return owner

    def read_snapshot(self, bus):

        dbus = self.dbus
        timeout = QUERY_TIMEOUT_SECONDS

        login_owner = str(
            self.get_name_owner(bus, LOGIN_SERVICE, timeout)
        )

        systemd_owner = str(
            self.get_name_owner(bus, SYSTEMD_SERVICE, timeout)
        )

        require(
            login_owner.startswith(":")
            and systemd_owner.startswith(":"),
            "INVALID_DBUS_OWNER",
        )

        # Utilizar los propietarios unicos.
        # No aceptar silenciosamente una sustitucion
        # del servicio durante la observacion.

        login = bus.get_object(
            login_owner,
            LOGIN_PATH,
            introspect=False,
        )

        systemd = bus.get_object(
            systemd_owner,
            SYSTEMD_PATH,
            introspect=False,
        )

        lm = dbus.Interface(
            login, LOGIN_IFACE
        )

        lp = dbus.Interface(
            login, PROPERTIES
        )

        sm = dbus.Interface(
            systemd, SYSTEMD_IFACE
        )

        sp = dbus.Interface(
            systemd, PROPERTIES
        )

        capability = lm.CanReboot(
            timeout=timeout
        )

        preparing = lp.Get(
            LOGIN_IFACE,
            "PreparingForShutdown",
            timeout=timeout,
        )

        scheduled = lp.Get(
            LOGIN_IFACE,
            "ScheduledShutdown",
            timeout=timeout,
        )

        inhibitors = lm.ListInhibitors(
            timeout=timeout
        )

        system_state = sp.Get(
            SYSTEMD_IFACE,
            "SystemState",
            timeout=timeout,
        )

        jobs = sm.ListJobs(
            timeout=timeout
        )

        require(
            isinstance(capability, dbus.String)
            and isinstance(preparing, dbus.Boolean)
            and isinstance(system_state, dbus.String)
            and isinstance(scheduled, dbus.Struct)
            and len(scheduled) == 2
            and isinstance(scheduled[0], dbus.String)
            and isinstance(scheduled[1], dbus.UInt64)
            and isinstance(inhibitors, dbus.Array)
            and isinstance(jobs, dbus.Array),
            "INVALID_DBUS_RESPONSE",
        )

        normalized_inhibitors = []

        for item in inhibitors:

            require(
                isinstance(item, dbus.Struct)
                and len(item) == 6
                and all(
                    isinstance(value, dbus.String)
                    for value in item[:4]
                )
                and isinstance(item[4], dbus.UInt32)
                and isinstance(item[5], dbus.UInt32),
                "INVALID_DBUS_INHIBITOR",
            )

            normalized_inhibitors.append(
                Inhibitor(
                    str(item[0]),
                    str(item[3]),
                )
            )

        normalized_jobs = []

        for item in jobs:

            require(
                isinstance(item, dbus.Struct)
                and len(item) == 6
                and isinstance(item[0], dbus.UInt32)
                and isinstance(item[1], dbus.String)
                and isinstance(item[2], dbus.String)
                and isinstance(item[3], dbus.String)
                and isinstance(item[4], dbus.ObjectPath)
                and isinstance(item[5], dbus.ObjectPath),
                "INVALID_DBUS_JOB",
            )

            normalized_jobs.append(
                str(item[1])
            )

        preparing_after = lp.Get(
            LOGIN_IFACE,
            "PreparingForShutdown",
            timeout=timeout,
        )

        require(
            isinstance(
                preparing_after,
                dbus.Boolean,
            ),
            "INVALID_DBUS_SHUTDOWN_STATE",
        )

        require(
            str(self.get_name_owner(bus, LOGIN_SERVICE, timeout)) == login_owner
            and str(self.get_name_owner(bus, SYSTEMD_SERVICE, timeout)) == systemd_owner,
            "DBUS_SERVICE_OWNER_CHANGED",
        )

        return RebootSnapshot(
            capability=str(capability),
            preparing=bool(
                preparing or preparing_after
            ),
            scheduled_action=str(scheduled[0]),
            scheduled_timestamp=int(scheduled[1]),
            system_state=str(system_state),
            jobs=tuple(normalized_jobs),
            inhibitors=tuple(normalized_inhibitors),
        )

    def decision(self):

        try:

            return evaluate_snapshot(
                self.snapshot()
            )

        except Exception:

            return RebootDecision(UNAVAILABLE)


class ExternalDBusReader:
    """Fixed isolated helper; no dbus import in the Kodi interpreter."""

    def decision(self):
        import subprocess
        from pathlib import Path

        try:
            result = subprocess.run(
                ["/usr/bin/python3", "-I", "-B",
                 str(Path(__file__).resolve().with_name("firmware_dbus_helper.py"))],
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                timeout=15,
                check=False,
                env={"PATH": "/usr/bin:/bin", "LANG": "C"},
            )
            if result.returncode == 0:
                for status in (READY, PENDING, DENIED, INHIBITED, BUSY, UNAVAILABLE):
                    if result.stdout == (status + "\n").encode("ascii"):
                        return RebootDecision(status)
        except Exception:
            pass
        return RebootDecision(UNAVAILABLE)


    def request(self, journal, data):
        """Pass the already-held flock to the child, never reacquire it."""
        import hashlib
        import os
        import subprocess
        from pathlib import Path
        from lib import firmware_state as state

        try:
            journal.manager.require_lock()
            if journal.read() != data:
                return install.UNKNOWN
            fd = journal.manager._lock_fd
            raw = state.read_private_file(journal.path)
            if state.decode_state(raw) != data:
                return install.UNKNOWN
            digest = hashlib.sha256(raw).hexdigest()
            result = subprocess.run(
                ["/usr/bin/python3", "-I", "-B",
                 str(Path(__file__).resolve().with_name("firmware_dbus_helper.py")),
                 "request", str(fd), digest, str(os.getpid())],
                pass_fds=(fd,),
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                timeout=25,
                check=False,
                env={"PATH": "/usr/bin:/bin", "LANG": "C"},
            )
            if result.returncode == 0:
                for status in (install.ACCEPTED, install.REJECTED, install.UNKNOWN):
                    if result.stdout == (status + "\n").encode("ascii"):
                        return status
        except Exception:
            pass
        return install.UNKNOWN


class RebootAdapter:

    """Clasificacion de resultados en laboratorio.

    El proveedor de solicitud debe ser simulado.
    No se conecta a ningun metodo real de reinicio.
    """

    def __init__(
        self,
        *,
        snapshot_provider,
        request_provider,
        abort_requested,
        laboratory=False,
    ):

        require(
            laboratory is True
            and policy.RUNTIME_ENABLED is False,
            "PRODUCTION_REBOOT_DISABLED",
        )

        require(
            callable(snapshot_provider)
            and callable(request_provider)
            and callable(abort_requested),
            "INVALID_REBOOT_PROVIDER",
        )

        self.snapshot_provider = snapshot_provider
        self.request_provider = request_provider
        self.abort_requested = abort_requested

        self.attempted = False
        self.last_decision = None

    def aborted(self):

        try:

            return self.abort_requested() is not False

        except Exception:

            return True

    def request(self):

        require(
            policy.RUNTIME_ENABLED is False,
            "PRODUCTION_REBOOT_DISABLED",
        )

        if self.attempted:

            return install.UNKNOWN

        try:

            decision = evaluate_snapshot(
                self.snapshot_provider()
            )

        except Exception:

            decision = RebootDecision(UNAVAILABLE)

        self.last_decision = decision

        # No retirar un paquete cuando ya existe
        # un apagado o reinicio independiente
        # potencialmente en curso.

        if decision.status in (
            PENDING,
            UNAVAILABLE,
        ):

            return install.UNKNOWN

        if not decision.allowed:

            return install.REJECTED

        if self.aborted():

            return install.REJECTED

        # Desde este punto no se puede asumir
        # que una excepcion equivale a rechazo.

        self.attempted = True

        try:

            response = self.request_provider()

        except Exception:

            return install.UNKNOWN

        if response is None:

            # Contrato de un metodo D-Bus sin
            # valor de retorno y finalizado con exito.

            return install.ACCEPTED

        return install.UNKNOWN
