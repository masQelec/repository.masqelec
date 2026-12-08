# -*- coding: utf-8 -*-
"""Proveedor de solicitud de reinicio mediante logind.

No utiliza shell ni reinicios alternativos.
Nunca vuelve a solicitar un reinicio ambiguo.
"""

import threading

from lib import firmware_install as install
from lib import firmware_policy as policy
from lib import firmware_reboot as reboot
from lib import firmware_transaction as tx


REQUEST_TIMEOUT_SECONDS = 10


class FirmwareRebootProviderError(RuntimeError):
    """Solicitud de reinicio no autorizada."""


class LogindRebootRequest:

    def __init__(
        self,
        journal,
        *,
        reader,
        abort_requested,
    ):

        if not (
            isinstance(
                journal,
                tx.FirmwareTransaction,
            )
            and journal.manager.laboratory is False
            and policy.production_enabled()
        ):

            raise FirmwareRebootProviderError(
                "REAL_REBOOT_DISABLED"
            )

        if not (
            isinstance(
                reader,
                (reboot.DBusReadOnly, reboot.ExternalDBusReader),
            )
            and callable(abort_requested)
        ):

            raise FirmwareRebootProviderError(
                "INVALID_REBOOT_PROVIDER_CONTEXT"
            )

        self.journal = journal
        self.manager = journal.manager
        self.reader = reader
        self.abort_requested = abort_requested

        self.attempted_transactions = set()

        self.lock = threading.Lock()

    def aborted(self):

        try:

            return self.abort_requested() is not False

        except Exception:

            return True

    def request(self):

        if not policy.production_enabled():

            return install.UNKNOWN

        if not self.lock.acquire(blocking=False):

            return install.UNKNOWN

        try:

            return self.request_locked()

        finally:

            self.lock.release()

    def request_locked(self):

        if not policy.production_enabled():

            return install.UNKNOWN

        try:

            self.manager.require_lock()

            data = self.journal.read()

            if not (
                data["phase"] == tx.REBOOT_PENDING
                and data["reason"]
                == install.REBOOT_REQUEST_INTENT
                and data["origin_boot_id"]
                == tx.read_boot_id()
            ):

                return install.UNKNOWN

            transaction_id = data["transaction_id"]

            if transaction_id in (
                self.attempted_transactions
            ):

                return install.UNKNOWN

            release = self.journal.publication(data)

            self.journal.require_current_release(
                release
            )

        except Exception:

            return install.UNKNOWN

        # No se solicita nada si D-Bus es incierto
        # o si existe un apagado independiente.

        decision = self.reader.decision()

        if decision.status in (
            reboot.PENDING,
            reboot.UNAVAILABLE,
        ):

            return install.UNKNOWN

        if not decision.allowed:

            return install.REJECTED

        if self.aborted():

            return install.REJECTED

        if isinstance(self.reader, reboot.ExternalDBusReader):
            try:
                if self.journal.read() != data:
                    return install.UNKNOWN
                if self.aborted():
                    return install.REJECTED
                self.attempted_transactions.add(transaction_id)
                return self.reader.request(self.journal, data)
            except Exception:
                return install.UNKNOWN

        bus = None

        try:

            bus = self.reader.dbus.SystemBus(
                private=True
            )

            # Obtener una referencia al propietario
            # unico, sin recurrir a shell.

            owner = self.reader.get_name_owner(
                bus,
                reboot.LOGIN_SERVICE,
                reboot.QUERY_TIMEOUT_SECONDS,
            )

            snapshot = self.reader.read_snapshot(
                bus
            )

            if str(
                self.reader.get_name_owner(
                    bus,
                    reboot.LOGIN_SERVICE,
                    reboot.QUERY_TIMEOUT_SECONDS,
                )
            ) != str(owner):

                return install.UNKNOWN

            decision = reboot.evaluate_snapshot(
                snapshot
            )

            if decision.status in (
                reboot.PENDING,
                reboot.UNAVAILABLE,
            ):

                return install.UNKNOWN

            if not decision.allowed:

                return install.REJECTED

            if self.aborted():

                return install.REJECTED

            if not policy.production_enabled():

                return install.UNKNOWN

            # Confirmar que no ha cambiado el diario
            # antes de la llamada irreversible.

            if self.journal.read() != data:

                return install.UNKNOWN

            self.attempted_transactions.add(
                transaction_id
            )

            # Desde este punto, cualquier excepcion
            # es resultado desconocido, no rechazo.

            response = bus.call_blocking(
                str(owner),
                reboot.LOGIN_PATH,
                reboot.LOGIN_IFACE,
                "Reboot",
                "b",
                (
                    self.reader.dbus.Boolean(False),
                ),
                timeout=REQUEST_TIMEOUT_SECONDS,
            )

            if response is None:

                return install.ACCEPTED

            return install.UNKNOWN

        except Exception:

            return install.UNKNOWN

        finally:

            if bus is not None:

                try:

                    bus.close()

                except Exception:

                    pass
