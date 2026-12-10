# -*- coding: utf-8 -*-
"""Integracion del actualizador en el servicio Cloud.

Un unico trabajador por instancia del servicio.
Sin dependencia del ajuste historico auto_update.
"""

from lib import status_messages
from lib import firmware_coordinator as coordinator
from lib import firmware_policy as policy
from lib import firmware_worker as worker


class FirmwareServiceError(RuntimeError):
    """Integracion de firmware no valida."""


class FirmwareService:

    def __init__(
        self,
        *,
        monitor,
        library_lock,
        pvr_lock,
        logger,
    ):

        if not (
            callable(logger)
            and callable(monitor.abortRequested)
            and library_lock is not pvr_lock
        ):

            raise FirmwareServiceError(
                "INVALID_FIRMWARE_SERVICE_CONTEXT"
            )

        self.monitor = monitor
        self.library_lock = library_lock
        self.pvr_lock = pvr_lock
        self.logger = logger

        self.last_result = None
        self.lock_busy_since = None

        self.worker = worker.FirmwareWorker(
            coordinator_factory=self.build,
            abort_requested=monitor.abortRequested,
            laboratory=False,
        )

    def build(self):

        if not policy.production_enabled():

            raise FirmwareServiceError(
                "FIRMWARE_RUNTIME_DISABLED"
            )

        return coordinator.build_production_cycle(
            self.monitor,
            library_lock=self.library_lock,
            pvr_lock=self.pvr_lock,
        )

    def tick(self):

        result = self.worker.tick()

        if result.status == worker.DEFERRED_INTERVAL:

            return result

        status = result.status
        if status == "FIRMWARE_LOCK_BUSY":
            now = self.worker.clock()
            if self.lock_busy_since is None:
                self.lock_busy_since = now
            elif now - self.lock_busy_since >= 300:
                status = "FIRMWARE_LOCK_PERSISTENT"
        else:
            self.lock_busy_since = None

        observation = (
            status,
            result.reason,
        )

        # Evitar repetir en el log el mismo
        # estado cada minuto.

        if observation != self.last_result:

            level = (
                "WARNING"
                if status in (
                    worker.INITIALIZATION_FAILED,
                    worker.CYCLE_FAILED,
                    "CYCLE_ERROR",
                    "FIRMWARE_LOCK_PERSISTENT",
                )
                else "INFO"
            )

            if (result.status in ("FAILED", "ROLLBACK_FAILED", "RECOVERY_FAILED", "MANUAL_RECOVERY_REQUIRED")
                    or result.status == "TRANSACTION_ARCHIVED" and result.reason == "FAILED"):
                level = "ERROR"
            message = "Firmware. " + status_messages.describe(status)
            if result.reason in status_messages.GENERAL and result.reason != result.status:
                message += " " + status_messages.describe(result.reason)

            elif result.reason and result.reason != result.status:
                message += f" Código de diagnóstico: {result.reason}."

            self.logger(message, level)

            self.last_result = observation

        return result


def create_firmware_worker(
    *,
    monitor,
    library_lock,
    pvr_lock,
    logger,
    worker_factory,
):

    if not policy.production_enabled():

        logger(
            "Firmware: director deshabilitado "
            "durante la preparacion de la release.",
            "INFO",
        )

        return None

    if monitor.abortRequested():

        return None

    service = FirmwareService(
        monitor=monitor,
        library_lock=library_lock,
        pvr_lock=pvr_lock,
        logger=logger,
    )

    return worker_factory(
        "periodic_firmware_tick",
        service.tick,
        monitor,
        interval=policy.INSTALL_CHECK_SECONDS,
    )
