# -*- coding: utf-8 -*-
"""Planificacion del mantenimiento de firmware.

No crea hilos por si mismo.
No modifica configuracion de Kodi.
No realiza instalaciones sin un coordinador autorizado.
"""

import math
import time

from dataclasses import dataclass

from lib import firmware_cycle as cycle
from lib import firmware_policy as policy
from lib import firmware_storage as storage


DISABLED = "FIRMWARE_RUNTIME_DISABLED"
DEFERRED_ABORT = "DEFERRED_ABORT"
DEFERRED_INTERVAL = "DEFERRED_INTERVAL"
INITIALIZATION_FAILED = "FIRMWARE_INITIALIZATION_FAILED"
CYCLE_FAILED = "FIRMWARE_CYCLE_FAILED"

ERROR_RETRY_SECONDS = 300
MIN_DELAY_SECONDS = 1
MAX_DELAY_SECONDS = 6 * 3600


class FirmwareWorkerError(RuntimeError):
    """Configuracion invalida del trabajador."""


@dataclass(frozen=True)
class WorkerResult:

    status: str
    reason: str = ""
    next_delay_seconds: int = 60


def require(condition, code):

    if not condition:

        raise FirmwareWorkerError(code)


class FirmwareWorker:

    def __init__(
        self,
        *,
        coordinator_factory,
        abort_requested,
        laboratory=False,
        clock=time.monotonic,
    ):

        require(
            type(laboratory) is bool,
            "INVALID_WORKER_MODE",
        )

        for callback in (
            coordinator_factory,
            abort_requested,
            clock,
        ):

            require(
                callable(callback),
                "INVALID_WORKER_PROVIDER",
            )

        self.coordinator_factory = (
            coordinator_factory
        )

        self.abort_requested = abort_requested
        self.laboratory = laboratory
        self.clock = clock

        self.coordinator = None
        self.next_run = 0.0
        self.last_clock = None

    def now(self):

        value = self.clock()

        require(
            type(value) in (float, int)
            and math.isfinite(value)
            and value >= 0,
            "INVALID_WORKER_CLOCK",
        )

        require(
            self.last_clock is None
            or value >= self.last_clock,
            "WORKER_CLOCK_REGRESSION",
        )

        self.last_clock = value

        return value

    def aborted(self):

        try:

            return self.abort_requested() is not False

        except Exception:

            return True

    def schedule(self, delay):

        require(
            type(delay) is int
            and MIN_DELAY_SECONDS
            <= delay
            <= MAX_DELAY_SECONDS,
            "INVALID_WORKER_DELAY",
        )

        self.next_run = self.now() + delay

    def tick(self):

        # La puerta de ejecucion se comprueba antes
        # de crear el coordinador o acceder a disco.

        if not policy.execution_mode_allowed(
            self.laboratory
        ):

            return WorkerResult(DISABLED)

        if self.aborted():

            return WorkerResult(DEFERRED_ABORT)

        now = self.now()

        if now < self.next_run:

            remaining = max(
                1,
                math.ceil(self.next_run - now),
            )

            return WorkerResult(
                DEFERRED_INTERVAL,
                next_delay_seconds=min(
                    remaining,
                    policy.INSTALL_CHECK_SECONDS,
                ),
            )

        if self.coordinator is None:

            try:

                built = self.coordinator_factory()

                require(
                    isinstance(
                        built,
                        cycle.FirmwareCycle,
                    ),
                    "INVALID_WORKER_COORDINATOR",
                )

                require(
                    built.manager.laboratory
                    is self.laboratory,
                    "WORKER_COORDINATOR_MODE_MISMATCH",
                )

            except storage.FirmwareLockBusy:
                self.schedule(30)
                return WorkerResult("FIRMWARE_LOCK_BUSY", next_delay_seconds=30)

            except Exception as error:

                self.schedule(
                    ERROR_RETRY_SECONDS
                )

                return WorkerResult(
                    INITIALIZATION_FAILED,
                    storage.diagnostic_code(error),
                    ERROR_RETRY_SECONDS,
                )

            self.coordinator = built

        if self.aborted():

            return WorkerResult(DEFERRED_ABORT)

        if not policy.execution_mode_allowed(
            self.laboratory
        ):

            return WorkerResult(DISABLED)

        try:

            result = self.coordinator.run_cycle(
                authorized=True
            )

            require(
                isinstance(
                    result,
                    cycle.CycleResult,
                ),
                "INVALID_WORKER_CYCLE_RESULT",
            )

            self.schedule(
                result.next_delay_seconds
            )

        except Exception as error:

            self.schedule(
                ERROR_RETRY_SECONDS
            )

            return WorkerResult(
                CYCLE_FAILED,
                storage.diagnostic_code(error),
                ERROR_RETRY_SECONDS,
            )

        return WorkerResult(
            result.status,
            result.reason,
            result.next_delay_seconds,
        )
