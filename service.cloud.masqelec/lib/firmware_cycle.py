# -*- coding: utf-8 -*-
"""Coordinador del ciclo de mantenimiento de firmware.

P334C3B: exclusivamente laboratorio.
Sin hilos propios ni proveedores reales de reinicio.
"""

import math
import time

from dataclasses import dataclass

from lib import firmware_install as install
from lib import firmware_policy as policy
from lib import firmware_prepare as prepare
from lib import firmware_resume as resume
from lib import firmware_transaction as tx
from lib import firmware_version as version


REMOTE_RETRY_SECONDS = 300

DEFERRED_ABORT = "DEFERRED_ABORT"
DEFERRED_INTERVAL = "DEFERRED_INTERVAL"
DEFERRED_LOCAL_IDENTITY = "DEFERRED_LOCAL_IDENTITY"
DEFERRED_REMOTE = "DEFERRED_REMOTE"
CYCLE_ERROR = "CYCLE_ERROR"


class FirmwareCycleError(RuntimeError):
    """Contexto de ciclo no autorizado."""


@dataclass(frozen=True)
class CycleResult:

    status: str
    reason: str = ""

    next_delay_seconds: int = (
        policy.INSTALL_CHECK_SECONDS
    )


def require(condition, code):

    if not condition:

        raise FirmwareCycleError(code)


class FirmwareCycle:

    def __init__(
        self,
        journal,
        *,
        preparer,
        recovery,
        installer,
        release_provider,
        identity_provider,
        addon_version_provider,
        abort_requested,
        clock=time.monotonic,
        ui=None,
    ):

        require(
            isinstance(journal, tx.FirmwareTransaction)
            and policy.execution_mode_allowed(
                journal.manager.laboratory
            ),
            "PRODUCTION_CYCLE_DISABLED",
        )

        for component, expected in (
            (preparer, prepare.FirmwarePrepare),
            (recovery, resume.FirmwareResume),
            (installer, install.FirmwareInstaller),
        ):

            require(
                isinstance(component, expected)
                and component.journal is journal,
                "INVALID_CYCLE_COMPONENT",
            )

        require(
            recovery.installer is installer,
            "RECOVERY_INSTALLER_CONTEXT_MISMATCH",
        )

        self.ui = ui
        self.journal = journal
        self.manager = journal.manager

        self.preparer = preparer
        self.recovery = recovery
        self.installer = installer

        self.release_provider = release_provider
        self.identity_provider = identity_provider
        self.addon_version_provider = (
            addon_version_provider
        )

        self.abort_requested = abort_requested
        self.clock = clock

        self.next_discovery = 0.0
        self.next_install = 0.0

        self.last_clock = None

    def now(self):

        value = self.clock()

        require(
            type(value) in (float, int)
            and math.isfinite(value)
            and value >= 0,
            "INVALID_MONOTONIC_CLOCK",
        )

        require(
            self.last_clock is None
            or value >= self.last_clock,
            "MONOTONIC_CLOCK_REGRESSION",
        )

        self.last_clock = value

        return value

    def aborted(self):

        try:

            return self.abort_requested() is not False

        except Exception:

            return True

    def local_context(self):

        try:

            identity = self.identity_provider()
            addon_version = self.addon_version_provider()

            if not isinstance(
                identity,
                version.FirmwareIdentity,
            ):

                return None

            version.parse_version(identity.version)

            if identity.build is not None:

                version.parse_build(identity.build)

            version.parse_addon_version(
                addon_version
            )

            return identity, addon_version

        except Exception:

            return None

    def deferred_interval(self, deadline):

        remaining = max(
            1,
            math.ceil(deadline - self.now()),
        )

        return CycleResult(
            DEFERRED_INTERVAL,
            next_delay_seconds=min(
                remaining,
                policy.INSTALL_CHECK_SECONDS,
            ),
        )

    def run_locked(self):

        self.manager.require_lock()

        if self.aborted():

            return CycleResult(DEFERRED_ABORT)

        # Recuperacion siempre antes de consultar
        # publicaciones nuevas o iniciar instalaciones.

        recovered = self.recovery.resume(
            authorized=True
        )

        require(
            isinstance(recovered, resume.ResumeResult),
            "INVALID_RECOVERY_RESULT",
        )

        if self.ui is not None and recovered.status == resume.TRANSACTION_ARCHIVED:
            if recovered.reason == "COMPLETED":
                self.ui.notify("KodiELEC actualizado y verificado correctamente.")
            elif recovered.reason == "FAILED":
                self.ui.notify("No se ha podido verificar la actualización de KodiELEC.")

        if recovered.status == resume.TRANSACTION_ARCHIVED:
            self.preparer.registry.cleanup_completed(self.journal)

        if recovered.status in (
            resume.CANDIDATE_RECOVERED,
            resume.TRANSACTION_ARCHIVED,
        ):

            self.next_discovery = (
                self.now()
                + policy.INSTALL_CHECK_SECONDS
            )

            return CycleResult(
                recovered.status,
                recovered.reason,
            )

        if recovered.status == resume.VERIFIED_CANDIDATE:

            return self.install_pending()

        if not recovered.allow_discovery:

            return CycleResult(
                recovered.status,
                recovered.reason,
                300 if recovered.reason == install.USER_REBOOT_DEFERRED
                else policy.INSTALL_CHECK_SECONDS,
            )

        # Recover consumed candidate records before another network transfer.
        self.preparer.registry.cleanup_completed(self.journal)
        return self.discover()

    def install_pending(self):

        if self.now() < self.next_install:

            return self.deferred_interval(
                self.next_install
            )

        self.next_install = (
            self.now()
            + policy.INSTALL_CHECK_SECONDS
        )

        if self.aborted():

            return CycleResult(DEFERRED_ABORT)

        context = self.local_context()

        if context is None:

            return CycleResult(
                DEFERRED_LOCAL_IDENTITY
            )

        identity, addon_version = context

        result = self.installer.install(
            identity,
            addon_version,
            authorized=True,
        )

        require(
            isinstance(result, install.InstallResult),
            "INVALID_INSTALL_RESULT",
        )

        return CycleResult(
            result.status,
            result.detail,
            300 if result.status in (install.USER_REBOOT_DEFERRED, "DEFERRED_DOWNLOAD_CONSENT") else policy.INSTALL_CHECK_SECONDS,
        )

    def discover(self):

        if self.now() < self.next_discovery:

            return self.deferred_interval(
                self.next_discovery
            )

        if self.aborted():

            return CycleResult(DEFERRED_ABORT)

        context = self.local_context()

        if context is None:

            self.next_discovery = (
                self.now() + REMOTE_RETRY_SECONDS
            )

            return CycleResult(
                DEFERRED_LOCAL_IDENTITY
            )

        identity, addon_version = context

        # Establecer primero el intervalo de error.
        # Una excepcion no debe provocar un bucle
        # continuo de descargas.

        self.next_discovery = (
            self.now() + REMOTE_RETRY_SECONDS
        )

        try:

            release = self.release_provider()

            if release is None:

                return CycleResult(DEFERRED_REMOTE)

            self.journal.registry.authenticate(
                release,
                self.journal.key,
            )

        except Exception:

            return CycleResult(DEFERRED_REMOTE)

        if self.aborted():

            return CycleResult(DEFERRED_ABORT)

        result = self.preparer.prepare(
            release,
            identity,
            addon_version,
            authorized=True,
        )

        require(
            isinstance(result, prepare.PrepareResult),
            "INVALID_PREPARATION_RESULT",
        )

        if result.prepared:

            self.next_install = (
                self.now()
                + policy.INSTALL_CHECK_SECONDS
            )

            self.next_discovery = (
                self.now()
                + policy.CHECK_INTERVAL_SECONDS
            )

        elif result.status not in (
            prepare.DEFERRED_ABORT,
            prepare.DEFERRED_CANDIDATE_CAPACITY,
        ):

            self.next_discovery = (
                self.now()
                + policy.CHECK_INTERVAL_SECONDS
            )

        return CycleResult(result.status)

    def run_cycle(self, *, authorized=False):

        require(
            authorized is True,
            "CYCLE_NOT_AUTHORIZED",
        )

        require(
            policy.execution_mode_allowed(
                self.manager.laboratory
            ),
            "PRODUCTION_CYCLE_DISABLED",
        )

        self.now()

        try:

            with self.manager.locked():

                return self.run_locked()

        except Exception as error:

            # No borrar el diario ni reiniciar el
            # estado como respuesta a una excepcion.

            return CycleResult(
                CYCLE_ERROR,
                type(error).__name__,
            )
