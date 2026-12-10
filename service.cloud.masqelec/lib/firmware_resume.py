# -*- coding: utf-8 -*-
"""Recuperacion prioritaria de transacciones.

P334C2: exclusivamente laboratorio.
No descarga firmware ni solicita reinicios.
"""

import os

from dataclasses import dataclass
from pathlib import Path

from lib import firmware_finalize as finalize
from lib import firmware_handoff_cancel as cancel
from lib import firmware_install as install
from lib import firmware_policy as policy
from lib import firmware_post_boot as post
from lib import firmware_recovery as recovery
from lib import firmware_retirement as retirement
from lib import firmware_storage as storage
from lib import firmware_transaction as tx


NO_TRANSACTION = "NO_TRANSACTION"
VERIFIED_CANDIDATE = "VERIFIED_CANDIDATE"
CANDIDATE_RECOVERED = "CANDIDATE_RECOVERED"
TRANSACTION_ARCHIVED = "TRANSACTION_ARCHIVED"

BLOCKED = "BLOCKED"

WAITING_REBOOT = post.WAITING_REBOOT

WAITING_SUPERSEDING_RELEASE = (
    "WAITING_SUPERSEDING_RELEASE"
)

REBOOT_REASONS = frozenset({
    install.REBOOT_REQUEST_INTENT,
    install.REBOOT_REQUEST_ACCEPTED,
    install.REBOOT_REQUEST_UNKNOWN,
})

PRE_REQUEST_PHASES = frozenset({
    tx.HANDOFF_INTENT,
    tx.STAGED,
})


class FirmwareResumeError(RuntimeError):
    """Recuperacion no autorizada o incoherente."""


@dataclass(frozen=True)
class ResumeResult:

    status: str
    reason: str = ""
    candidate: Path | None = None

    @property
    def allow_discovery(self):

        # Solo se permite descubrir publicaciones
        # cuando no existe una transaccion activa.
        return self.status == NO_TRANSACTION


def require(condition, code):

    if not condition:

        raise FirmwareResumeError(code)


class FirmwareResume:

    def __init__(
        self,
        journal,
        installer,
        finalizer,
        *,
        superseding_release_provider=None,
    ):

        require(
            isinstance(
                journal,
                tx.FirmwareTransaction,
            )
            and policy.execution_mode_allowed(
                journal.manager.laboratory
            ),
            "PRODUCTION_RESUME_DISABLED",
        )

        require(
            isinstance(
                installer,
                install.FirmwareInstaller,
            )
            and installer.journal is journal,
            "INVALID_RESUME_INSTALLER",
        )

        require(
            isinstance(
                finalizer,
                finalize.FirmwareFinalizer,
            )
            and finalizer.journal is journal,
            "INVALID_RESUME_FINALIZER",
        )

        self.journal = journal
        self.manager = journal.manager

        self.installer = installer
        self.finalizer = finalizer

        self.io = installer.io

        self.cancellation = (
            installer.cancellation
        )

        self.retirement = (
            installer.retirement
        )

        self.superseding_release_provider = (
            superseding_release_provider
        )

    def shutdown_allows_recovery(self):

        readiness = self.installer.check_reboot_readiness()

        return readiness.status not in (
            "DEFERRED_SHUTDOWN_PENDING",
            "DEFERRED_REBOOT_STATE_UNAVAILABLE",
        )

    def pending_reboot_result(self, data):

        readiness = self.installer.check_reboot_readiness()

        # Ninguna de estas respuestas demuestra
        # que una orden anterior fuese rechazada.

        return ResumeResult(
            WAITING_REBOOT,
            data["reason"] + ":" + readiness.status,
        )

    def resume_local_cancellation(
        self,
        reason,
    ):

        data = self.journal.read()

        path = self.journal.candidate_path(
            data
        )

        result = self.cancellation.cancel(
            reason,
            reboot_not_requested_or_rejected=True,
            authorized=True,
        )

        require(
            result == "LOCAL_CANCELLATION_COMPLETE",
            "CANCELLATION_NOT_CONFIRMED",
        )

        self.manager.require_empty_update_directory()

        self.installer.archive_local_cancellation(
            authorized=True
        )

        require(
            not os.path.lexists(
                self.journal.path
            ),
            "CANCELLATION_ARCHIVE_INCOMPLETE",
        )

        return ResumeResult(
            CANDIDATE_RECOVERED,
            reason,
            path,
        )

    def resume_superseded(self, observed):

        data = self.journal.read()
        reason = data["reason"]

        require(
            data["phase"] == tx.BLOCKED
            and reason in retirement.WITHDRAWAL_REASONS,
            "INVALID_SUPERSESSION_CONTEXT",
        )

        if reason in retirement.ARCHIVABLE_WITHDRAWAL_REASONS:

            if observed.destination != recovery.ABSENT:

                return ResumeResult(
                    BLOCKED,
                    "CONFIRMED_WITHDRAWAL_HAS_NATIVE_PACKAGE",
                )

        else:

            # No confundir un TAR consumido durante
            # el arranque con un TAR retirado.

            if observed.origin_boot_id != observed.current_boot_id:

                return ResumeResult(
                    BLOCKED,
                    "SUPERSESSION_BOOT_CHANGED",
                )

            if (
                observed.destination != recovery.ABSENT
                and not self.shutdown_allows_recovery()
            ):

                return ResumeResult(
                    WAITING_REBOOT,
                    "NATIVE_SHUTDOWN_UNCERTAIN",
                )

            if self.superseding_release_provider is None:

                return ResumeResult(
                    WAITING_SUPERSEDING_RELEASE,
                    "SUPERSESSION_EVIDENCE_REQUIRED",
                )

            try:

                release = self.superseding_release_provider()

            except Exception:

                release = None

            if release is None:

                return ResumeResult(
                    WAITING_SUPERSEDING_RELEASE,
                    "SUPERSESSION_EVIDENCE_UNAVAILABLE",
                )

            result = self.retirement.withdraw(
                release,
                authorized=True,
            )

            require(
                result == "WITHDRAWAL_COMPLETE",
                "SUPERSESSION_NOT_CONFIRMED",
            )

        self.manager.require_empty_update_directory()

        storage.sync_directory(
            self.manager.update_directory
        )

        require(
            self.journal.read()["reason"]
            in retirement.ARCHIVABLE_WITHDRAWAL_REASONS,
            "WITHDRAWAL_CONFIRMATION_REQUIRED",
        )

        self.retirement.archive(
            authorized=True
        )

        return ResumeResult(
            TRANSACTION_ARCHIVED,
            retirement.WITHDRAWAL_REASON,
        )

    def resume_post_boot(self):

        result = self.finalizer.resolve(
            authorized=True
        )

        if result.status in (
            post.COMPLETED,
            post.FAILED,
        ):

            self.finalizer.archive(
                authorized=True
            )

            return ResumeResult(
                TRANSACTION_ARCHIVED,
                result.status,
            )

        return ResumeResult(
            result.status,
            result.reason,
        )

    def resume_terminal(
        self,
        data,
        observed,
    ):

        phase = data["phase"]
        reason = data["reason"]

        if phase in (
            tx.COMPLETED,
            tx.FAILED,
        ):

            self.finalizer.archive(
                authorized=True
            )

            return ResumeResult(
                TRANSACTION_ARCHIVED,
                phase,
            )

        if phase == tx.CANCELLED:

            self.retirement.archive(
                authorized=True
            )

            return ResumeResult(
                TRANSACTION_ARCHIVED,
                phase,
            )

        if (
            phase == tx.BLOCKED
            and reason
            in cancel.ALLOWED_REASONS
        ):

            if (
                observed.origin_boot_id
                != observed.current_boot_id
            ):

                return ResumeResult(
                    BLOCKED,
                    "LOCAL_CANCELLATION_BOOT_CHANGED",
                )

            if not self.shutdown_allows_recovery():

                return ResumeResult(
                    WAITING_REBOOT,
                    "NATIVE_SHUTDOWN_UNCERTAIN",
                )

            return self.resume_local_cancellation(
                reason
            )

        if (
            phase == tx.BLOCKED
            and reason
            in retirement.WITHDRAWAL_REASONS
        ):

            return self.resume_superseded(
                observed
            )

        return ResumeResult(
            BLOCKED,
            "TERMINAL_STATE_REQUIRES_REVIEW",
        )

    def resume(
        self,
        *,
        authorized=False,
    ):

        require(
            authorized is True,
            "RESUME_NOT_AUTHORIZED",
        )

        self.manager.require_lock()

        storage.validate_directory(
            self.manager.state,
            private=True,
        )

        # La ausencia de diario no autoriza
        # ignorar contenido del instalador nativo.

        if not os.path.lexists(
            self.journal.path
        ):

            self.manager.require_empty_update_directory()

            return ResumeResult(
                NO_TRANSACTION
            )

        data = self.journal.read()

        observed = self.io.observe()

        require(
            self.journal.read() == data,
            "RESUME_TRANSACTION_CHANGED",
        )

        # Los estados terminales pueden incluir
        # cancelaciones interrumpidas con TAR visible.
        # No aplicarles directamente la decision
        # generica de recuperacion.

        if observed.unknown_update_entries:

            return ResumeResult(
                BLOCKED,
                "BLOCK_UNKNOWN_UPDATE_CONTENT",
            )

        if (
            observed.candidate
            in (
                recovery.INVALID,
                recovery.UNKNOWN,
            )
            or observed.destination
            in (
                recovery.INVALID,
                recovery.UNKNOWN,
            )
        ):

            return ResumeResult(
                BLOCKED,
                "BLOCK_UNVERIFIED_FILES",
            )

        if (
            observed.candidate == recovery.MATCH
            and observed.destination == recovery.MATCH
            and not observed.same_inode
        ):

            return ResumeResult(
                BLOCKED,
                "BLOCK_DISTINCT_DUPLICATE_FILES",
            )

        if data["phase"] in tx.TERMINAL_STATES:

            return self.resume_terminal(
                data,
                observed,
            )

        decision = recovery.recover_decision(
            observed
        )

        if decision.startswith("BLOCK_"):

            return ResumeResult(
                BLOCKED,
                decision,
            )

        if data["phase"] == tx.VERIFIED:

            if decision == "REVALIDATE_CANDIDATE":

                return ResumeResult(
                    VERIFIED_CANDIDATE,
                    "CANDIDATE_REQUIRES_REVALIDATION",
                    self.journal.candidate_path(data),
                )

            return ResumeResult(
                BLOCKED,
                decision,
            )

        if (
            observed.origin_boot_id
            != observed.current_boot_id
        ):

            return self.resume_post_boot()

        if (
            data["phase"] == tx.STAGED
            and data["reason"] in (install.USER_REBOOT_DEFERRED, install.AUTO_REBOOT_WAITING)
        ):
            require(decision == "RECOVER_STAGED_PACKAGE", "INVALID_DEFERRED_STAGE")
            if self.shutdown_allows_recovery():
                refreshed = self.installer.refresh_authorization(self.journal.publication(data))
                if refreshed.status == "RELEASE_SUPERSEDED":
                    return ResumeResult(refreshed.status)
                if data["reason"] == install.AUTO_REBOOT_WAITING and refreshed.status != "AUTHORIZED":
                    return ResumeResult(WAITING_REBOOT, refreshed.status)
            elif data["reason"] == install.AUTO_REBOOT_WAITING:
                return ResumeResult(WAITING_REBOOT, "NATIVE_SHUTDOWN_UNCERTAIN")
            return ResumeResult(WAITING_REBOOT, data["reason"])

        if data["phase"] in PRE_REQUEST_PHASES:

            require(
                decision in (
                    "RECHECK_INSTALL_AUTHORIZATION",
                    "RECOVER_INTERRUPTED_HANDOFF",
                    "RECOVER_STAGED_PACKAGE",
                ),
                "UNEXPECTED_PRE_REQUEST_CONTEXT",
            )

            # Estas fases son anteriores a la
            # intencion persistente de reinicio.
            #
            # Recuperar el candidato y volver
            # a evaluar en un ciclo posterior.

            if not self.shutdown_allows_recovery():

                return ResumeResult(
                    WAITING_REBOOT,
                    "NATIVE_SHUTDOWN_UNCERTAIN",
                )

            return self.resume_local_cancellation(
                cancel.ABORT_BEFORE_REQUEST
            )

        if data["phase"] == tx.REBOOT_PENDING:

            if data["reason"] not in REBOOT_REASONS:

                return ResumeResult(
                    BLOCKED,
                    "UNKNOWN_REBOOT_JOURNAL_REASON",
                )

            # Una intencion persistente puede
            # corresponder a una orden ejecutada.
            # Nunca repetirla ni asumir rechazo.

            return self.pending_reboot_result(data)

        return ResumeResult(
            BLOCKED,
            "UNHANDLED_TRANSACTION_CONTEXT",
        )
