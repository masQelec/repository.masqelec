# -*- coding: utf-8 -*-
"""Coordinacion de entrega y reinicio.

P333C2: exclusivamente laboratorio.
No contiene comandos de reinicio reales.
"""

from dataclasses import dataclass

from lib import firmware_activity as activity
from lib import firmware_handoff_cancel as cancel
from lib import firmware_manifest as manifest
from lib import firmware_package as package
from lib import firmware_policy as policy
from lib import firmware_recovery_io as recovery_io
from lib import firmware_retirement as retirement
from lib import firmware_state as state
from lib import firmware_storage as storage
from lib import firmware_transaction as tx
from lib import firmware_ui as prompt_ui


ACCEPTED = "ACCEPTED"
REJECTED = "REJECTED"
UNKNOWN = "UNKNOWN"

AUTO_REBOOT_WAITING = "AUTO_REBOOT_WAITING"
USER_REBOOT_DEFERRED = "USER_REBOOT_DEFERRED"
OFFER_REBOOT = "OFFER_REBOOT"
REBOOT_REQUEST_INTENT = "REBOOT_REQUEST_INTENT"
REBOOT_REQUEST_ACCEPTED = "REBOOT_REQUEST_ACCEPTED"
REBOOT_REQUEST_UNKNOWN = "REBOOT_REQUEST_UNKNOWN"

LOCAL_CANCEL_REASONS = cancel.ALLOWED_REASONS


class FirmwareInstallError(RuntimeError):
    """No se puede coordinar una instalacion segura."""


@dataclass(frozen=True)
class InstallResult:

    status: str
    detail: str = ""
    prompt: object = None


def require(condition, code):

    if not condition:

        raise FirmwareInstallError(code)


def activity_status(callback):

    try:

        result = callback()

        if not isinstance(
            result,
            activity.tvh.ActivityDecision,
        ):

            return activity.DEFERRED_ACTIVITY_UNKNOWN

        if result.allowed is True:

            return activity.IDLE

        if (
            type(result.status) is str
            and result.status
            and result.status != activity.IDLE
        ):

            return result.status

        return activity.DEFERRED_ACTIVITY_UNKNOWN

    except Exception:

        return activity.DEFERRED_ACTIVITY_UNKNOWN


def space_allowed(callback, publication):

    try:

        result = callback(publication)

        return (
            isinstance(
                result,
                storage.SpaceDecision,
            )
            and type(result.available_bytes) is int
            and type(result.required_bytes) is int
            and result.available_bytes >= 0
            and result.required_bytes > 0
            and result.allowed is True
        )

    except Exception:

        return False


class FirmwareInstaller:

    def __init__(
        self,
        journal,
        *,
        library_lock,
        pvr_lock,
        activity_check,
        flash_check,
        refresh_release,
        request_reboot,
        reboot_check,
        ui=None,
        explicit_activity_check=None,
    ):

        require(
            isinstance(
                journal,
                tx.FirmwareTransaction,
            )
            and policy.execution_mode_allowed(
                journal.manager.laboratory
            ),
            "PRODUCTION_INSTALL_DISABLED",
        )

        self.ui = ui
        self.explicit_activity_check = explicit_activity_check or activity_check
        if not journal.manager.laboratory:
            require(ui is not None and callable(explicit_activity_check), "INTERACTIVE_INSTALL_REQUIRED")
        self.journal = journal
        self.manager = journal.manager

        self.library_lock = library_lock
        self.pvr_lock = pvr_lock

        self.activity_check = activity_check
        self.flash_check = flash_check
        self.refresh_release = refresh_release
        require(
            callable(reboot_check),
            "INVALID_REBOOT_CHECK_PROVIDER",
        )

        self.reboot_check = reboot_check

        self.request_reboot = request_reboot

        self.io = recovery_io.RecoveryIO(
            journal
        )

        self.cancellation = (
            cancel.HandoffCancellation(
                journal
            )
        )

        self.retirement = (
            retirement.FirmwareRetirement(
                journal
            )
        )

    def persist_reboot_result(
        self,
        transaction_id,
        reason,
    ):

        self.manager.require_lock()

        data = self.journal.read()

        require(
            data["transaction_id"]
            == transaction_id
            and data["phase"]
            == tx.REBOOT_PENDING
            and data["reason"]
            == REBOOT_REQUEST_INTENT,
            "REBOOT_JOURNAL_CONTEXT_CHANGED",
        )

        require(
            reason in (
                REBOOT_REQUEST_ACCEPTED,
                REBOOT_REQUEST_UNKNOWN,
            ),
            "INVALID_REBOOT_RESULT",
        )

        data["reason"] = reason

        self.journal.validate(data)

        state.atomic_write_state(
            self.journal.path,
            data,
        )

        return self.journal.read()

    def cancel_local(self, reason):

        result = self.cancellation.cancel(
            reason,
            reboot_not_requested_or_rejected=True,
            authorized=True,
        )

        require(
            result == "LOCAL_CANCELLATION_COMPLETE",
            "LOCAL_CANCELLATION_NOT_CONFIRMED",
        )

        self.manager.require_empty_update_directory()

        return InstallResult(
            "LOCAL_CANCELLATION_COMPLETE",
            reason,
        )

    def refresh_authorization(
        self,
        release,
    ):

        try:

            observed = self.refresh_release()

            publication, digest = (
                self.journal.registry.authenticate(
                    observed,
                    self.journal.key,
                )
            )

            # Registrar tambien publicaciones
            # desactivadas antes de evaluarlas.
            self.journal.registry.observe(
                observed,
                self.journal.key,
            )

        except Exception as error:

            return InstallResult(
                "DEFERRED_REMOTE_AUTHORIZATION", storage.diagnostic_code(error),
            )

        if observed != release:

            if (
                publication.release_sequence
                > release.publication.release_sequence
            ):

                self.retirement.withdraw(
                    observed,
                    authorized=True,
                )

                return InstallResult(
                    "RELEASE_SUPERSEDED"
                )

            return InstallResult(
                "DEFERRED_REMOTE_AUTHORIZATION"
            )

        self.journal.require_current_release(
            release
        )

        return InstallResult("AUTHORIZED")

    def check_storage(self, publication):

        try:

            result = storage.check_storage_space(
                storage.available_bytes(
                    self.manager.workspace
                ),
                publication.package.size_bytes,
                publication.package.extracted_bytes,
                downloaded=True,
            )

            return result.allowed is True

        except Exception:

            return False

    def archive_local_cancellation(
        self,
        *,
        authorized=False,
    ):

        """Archiva cancelacion local ya completada.

        Conserva el candidato para una nueva
        transaccion. No desbloquea fallos reales.
        """

        require(
            authorized is True,
            "ARCHIVE_NOT_AUTHORIZED",
        )

        self.manager.require_lock()

        data = self.journal.read()

        require(
            data["phase"] == tx.BLOCKED
            and data["reason"]
            in LOCAL_CANCEL_REASONS,
            "NOT_A_LOCAL_CANCELLATION",
        )

        # La cancelacion debe haberse completado
        # y el candidato debe seguir siendo valido.

        self.manager.require_empty_update_directory()

        release = self.journal.publication(data)

        path = self.journal.candidate_path(data)

        path = self.manager.validate_candidate_path(
            path
        )

        result = package.validate_package(
            path,
            release.publication,
        )

        require(
            result.kernel_sha256
            == data["kernel_sha256"]
            and result.system_sha256
            == data["system_sha256"],
            "CANCELLED_COMPONENT_DIGEST_MISMATCH",
        )

        directory = storage.create_private_directory(
            self.manager.state / "history"
        )

        storage.sync_directory(directory.parent)

        destination = (
            directory
            / (data["transaction_id"] + ".json")
        )

        import os

        if os.path.lexists(destination):

            previous = state.decode_state(
                state.read_private_file(
                    destination
                )
            )

            self.journal.validate(previous)

            require(
                previous == data,
                "ARCHIVE_TRANSACTION_CONFLICT",
            )

        else:

            state.atomic_write_state(
                destination,
                data,
                create=True,
            )

        storage.sync_directory(directory)

        require(
            state.decode_state(
                state.read_private_file(
                    destination
                )
            ) == data,
            "ARCHIVE_VERIFICATION_FAILED",
        )

        self.manager.require_lock()

        require(
            self.journal.read() == data,
            "ARCHIVE_CONTEXT_CHANGED",
        )

        self.manager.require_empty_update_directory()

        self.journal.path.unlink()

        storage.sync_directory(
            self.manager.state
        )

        return destination

    def install(
        self,
        local_identity,
        addon_version,
        *,
        authorized=False,
    ):

        require(
            authorized is True,
            "INSTALL_NOT_AUTHORIZED",
        )

        self.manager.require_lock()

        data = self.journal.read()

        # Nunca repetir una solicitud de reinicio
        # desde una transaccion que ya ha avanzado.

        require(
            data["phase"] == tx.VERIFIED,
            "INSTALL_REQUIRES_VERIFIED_PHASE",
        )

        release = self.journal.publication(data)

        publication = release.publication

        self.journal.require_current_release(
            release
        )

        version_decision = (
            manifest.evaluate_release(
                publication,
                local_identity,
                addon_version,
            )
        )

        if version_decision != "UPDATE_AVAILABLE":

            return InstallResult(
                version_decision
            )

        if self.ui is not None:
            return self.stage_interactive(data, release)

        with activity.maintenance_exclusion(
            self.library_lock,
            self.pvr_lock,
        ) as exclusion:

            if not exclusion.allowed:

                return InstallResult(
                    exclusion.status
                )

            return self.install_locked(
                data,
                release,
            )

    def stage_interactive(self, data, release):
        publication = release.publication
        readiness = self.check_reboot_readiness()
        if readiness.status != "REBOOT_READY":
            return readiness
        refreshed = self.refresh_authorization(release)
        if refreshed.status != "AUTHORIZED":
            return refreshed
        self.manager.require_empty_update_directory()
        path = self.manager.validate_candidate_path(self.journal.candidate_path(data))
        validation = package.validate_package(path, publication)
        require(
            validation.kernel_sha256 == data["kernel_sha256"]
            and validation.system_sha256 == data["system_sha256"],
            "CANDIDATE_COMPONENT_DIGEST_MISMATCH",
        )
        if not self.check_storage(publication):
            return InstallResult("DEFERRED_STORAGE_SPACE")
        if not space_allowed(self.flash_check, publication):
            return InstallResult("DEFERRED_FLASH_SPACE")
        readiness = self.check_reboot_readiness()
        if readiness.status != "REBOOT_READY":
            return readiness
        require(self.journal.read() == data, "INSTALL_CONTEXT_CHANGED")
        self.journal.advance(
            tx.VERIFIED, tx.HANDOFF_INTENT, "AUTO_STAGE_AUTHORIZED",
            authorized=True,
        )
        try:
            self.manager.handoff(path, publication, authorized=True)
            data = self.io.adopt_staged_package(authorized=True)
            require(data["reason"] == AUTO_REBOOT_WAITING, "USER_STAGE_NOT_PERSISTED")
        except Exception:
            return InstallResult("HANDOFF_RECOVERY_REQUIRED")
        return self.offer_prepared(data, release)

    def offer_prepared(self, data, release):
        self.manager.require_lock()
        require(data["phase"] == tx.STAGED and data["reason"] == AUTO_REBOOT_WAITING,
                "INVALID_AUTO_PROMPT_CONTEXT")
        with activity.maintenance_exclusion(self.library_lock, self.pvr_lock) as exclusion:
            if not exclusion.allowed:
                return InstallResult(exclusion.status, AUTO_REBOOT_WAITING)
            observed = activity_status(self.activity_check)
            if observed != activity.IDLE:
                return InstallResult(observed, AUTO_REBOOT_WAITING)
            readiness = self.check_reboot_readiness()
            if readiness.status != "REBOOT_READY":
                return InstallResult(readiness.status, AUTO_REBOOT_WAITING)
            # If Kodi stops during the dialog, the staged TAR remains for a
            # normal boot. This transaction will never open a second dialog.
            data = self.mark_user_deferred(data)
        return InstallResult(OFFER_REBOOT, prompt=(data, release))

    def request_prompt_reboot(self, prompt, context, abort_requested, response):
        require(response in (prompt_ui.REBOOT_NOW, prompt_ui.TIMED_OUT), "INVALID_REBOOT_AUTHORIZATION")
        expected, release = prompt
        self.manager.require_lock()
        if abort_requested():
            return InstallResult("DEFERRED_ABORT")
        if not self.journal.path.is_file() or self.journal.read() != expected:
            return InstallResult("DEFERRED_REBOOT_CONTEXT_CHANGED")
        if context is None:
            return InstallResult("DEFERRED_LOCAL_IDENTITY")
        decision = manifest.evaluate_release(release.publication, *context)
        if decision != "UPDATE_AVAILABLE":
            return InstallResult(decision)
        return self.request_interactive_reboot(
            release, abort_requested=abort_requested, automatic=response == prompt_ui.TIMED_OUT,
        )

    def mark_user_deferred(self, data):
        require(
            self.journal.read() == data and data["phase"] == tx.STAGED,
            "INVALID_USER_STAGE_CONTEXT",
        )
        updated = dict(data, reason=USER_REBOOT_DEFERRED)
        self.journal.validate(updated)
        state.atomic_write_state(self.journal.path, updated)
        return self.journal.read()

    def request_interactive_reboot(self, release, *, abort_requested=lambda: False, automatic=False):
        publication = release.publication
        check_activity = self.activity_check if automatic else self.explicit_activity_check
        with activity.maintenance_exclusion(self.library_lock, self.pvr_lock) as exclusion:
            if not exclusion.allowed:
                return InstallResult(exclusion.status)
            data = self.journal.read()
            require(
                data["phase"] == tx.STAGED and data["reason"] == USER_REBOOT_DEFERRED,
                "INVALID_USER_REBOOT_CONTEXT",
            )
            observed = activity_status(check_activity)
            if observed != activity.IDLE:
                return InstallResult(observed)
            readiness = self.check_reboot_readiness()
            if readiness.status != "REBOOT_READY":
                return readiness
            refreshed = self.refresh_authorization(release)
            if refreshed.status != "AUTHORIZED":
                return refreshed
            if not self.check_storage(publication):
                return InstallResult("DEFERRED_STORAGE_SPACE")
            if not space_allowed(self.flash_check, publication):
                return InstallResult("DEFERRED_FLASH_SPACE")
            require(self.io.decision() == "RECOVER_STAGED_PACKAGE", "STAGED_PACKAGE_NOT_CONFIRMED")
            observed = activity_status(check_activity)
            if observed != activity.IDLE:
                return InstallResult(observed)
            readiness = self.check_reboot_readiness()
            if readiness.status != "REBOOT_READY":
                return readiness
            if abort_requested():
                return InstallResult("DEFERRED_ABORT")
            data = self.journal.advance(
                tx.STAGED, tx.REBOOT_PENDING, REBOOT_REQUEST_INTENT,
                authorized=True,
            )
            # Never repeat an ambiguous request. A definite rejection returns
            # to a durable waiting state without deleting the prepared TAR.
            try:
                if abort_requested() or activity_status(check_activity) != activity.IDLE:
                    outcome = REJECTED
                elif self.check_reboot_readiness().status != "REBOOT_READY":
                    outcome = REJECTED
                else:
                    outcome = self.request_reboot()
            except Exception:
                outcome = UNKNOWN
            if outcome == REJECTED:
                current = self.journal.read()
                require(current == data, "REBOOT_JOURNAL_CONTEXT_CHANGED")
                if self.native_shutdown_uncertain():
                    self.persist_reboot_result(data["transaction_id"], REBOOT_REQUEST_UNKNOWN)
                    return InstallResult(REBOOT_REQUEST_UNKNOWN)
                # The request is known not to have been accepted.
                self.journal.defer_rejected_user_reboot(data, authorized=True)
                return InstallResult(USER_REBOOT_DEFERRED)
            reason = REBOOT_REQUEST_ACCEPTED if outcome == ACCEPTED else REBOOT_REQUEST_UNKNOWN
            self.persist_reboot_result(data["transaction_id"], reason)
            return InstallResult(reason)

    def check_reboot_readiness(self):

        from lib import firmware_reboot as reboot

        try:

            observed = self.reboot_check()

        except Exception:

            return InstallResult(
                "DEFERRED_REBOOT_STATE_UNAVAILABLE"
            )

        if type(observed) is not reboot.RebootDecision:

            return InstallResult(
                "DEFERRED_REBOOT_STATE_UNAVAILABLE"
            )

        mapping = {
            reboot.READY: "REBOOT_READY",
            reboot.PENDING: "DEFERRED_SHUTDOWN_PENDING",
            reboot.DENIED: "DEFERRED_REBOOT_NOT_PERMITTED",
            reboot.INHIBITED: "DEFERRED_REBOOT_INHIBITED",
            reboot.BUSY: "DEFERRED_SYSTEM_BUSY",
            reboot.UNAVAILABLE:
                "DEFERRED_REBOOT_STATE_UNAVAILABLE",
        }

        if type(observed.status) is not str:

            return InstallResult(
                "DEFERRED_REBOOT_STATE_UNAVAILABLE"
            )

        return InstallResult(
            mapping.get(
                observed.status,
                "DEFERRED_REBOOT_STATE_UNAVAILABLE",
            )
        )

    def native_shutdown_uncertain(self):

        readiness = self.check_reboot_readiness()

        return readiness.status in (
            "DEFERRED_SHUTDOWN_PENDING",
            "DEFERRED_REBOOT_STATE_UNAVAILABLE",
        )

    def defer_native_shutdown(self):

        self.manager.require_lock()

        data = self.journal.read()

        if data["phase"] == tx.STAGED:

            self.journal.advance(
                tx.STAGED,
                tx.REBOOT_PENDING,
                REBOOT_REQUEST_UNKNOWN,
                authorized=True,
            )

        else:

            require(
                data["phase"] == tx.REBOOT_PENDING,
                "INVALID_NATIVE_SHUTDOWN_CONTEXT",
            )

            if data["reason"] == REBOOT_REQUEST_INTENT:

                self.persist_reboot_result(
                    data["transaction_id"],
                    REBOOT_REQUEST_UNKNOWN,
                )

        return InstallResult(
            REBOOT_REQUEST_UNKNOWN,
            "NATIVE_SHUTDOWN_UNCERTAIN",
        )

    def cancel_if_shutdown_safe(self, reason):

        self.manager.require_lock()

        if self.native_shutdown_uncertain():

            return self.defer_native_shutdown()

        return self.cancel_local(reason)

    def install_locked(
        self,
        data,
        release,
    ):

        publication = release.publication

        observed = activity_status(
            self.activity_check
        )

        if observed != activity.IDLE:

            return InstallResult(observed)

        readiness = self.check_reboot_readiness()

        if readiness.status != "REBOOT_READY":

            return readiness

        refreshed = self.refresh_authorization(
            release
        )

        if refreshed.status != "AUTHORIZED":

            return refreshed

        self.manager.require_empty_update_directory()

        path = self.journal.candidate_path(data)

        path = self.manager.validate_candidate_path(
            path
        )

        validation = package.validate_package(
            path,
            publication,
        )

        require(
            validation.kernel_sha256
            == data["kernel_sha256"]
            and validation.system_sha256
            == data["system_sha256"],
            "CANDIDATE_COMPONENT_DIGEST_MISMATCH",
        )

        if not self.check_storage(publication):

            return InstallResult(
                "DEFERRED_STORAGE_SPACE"
            )

        if not space_allowed(
            self.flash_check,
            publication,
        ):

            return InstallResult(
                "DEFERRED_FLASH_SPACE"
            )

        observed = activity_status(
            self.activity_check
        )

        if observed != activity.IDLE:

            return InstallResult(observed)

        readiness = self.check_reboot_readiness()

        if readiness.status != "REBOOT_READY":

            return readiness

        require(
            self.journal.read() == data,
            "INSTALL_CONTEXT_CHANGED",
        )

        data = self.journal.advance(
            tx.VERIFIED,
            tx.HANDOFF_INTENT,
            "INSTALL_AUTHORIZED",
            authorized=True,
        )

        # Una excepcion durante handoff puede
        # dejar una entrega parcial.
        # No asumir que no se ha entregado el TAR.

        try:

            self.manager.handoff(
                path,
                publication,
                authorized=True,
            )

            data = self.io.adopt_staged_package(
                authorized=True,
            )

        except Exception:

            return InstallResult(
                "HANDOFF_RECOVERY_REQUIRED"
            )

        readiness = self.check_reboot_readiness()

        if readiness.status in (
            "DEFERRED_SHUTDOWN_PENDING",
            "DEFERRED_REBOOT_STATE_UNAVAILABLE",
        ):

            return self.defer_native_shutdown()

        if readiness.status != "REBOOT_READY":

            return self.cancel_if_shutdown_safe(
                cancel.ABORT_BEFORE_REQUEST
            )

        # El instalador nativo ya puede ver el TAR.
        # No solicitar reinicio si ha cambiado
        # cualquiera de las condiciones.

        observed = activity_status(
            self.activity_check
        )

        if observed != activity.IDLE:

            return self.cancel_if_shutdown_safe(
                cancel.ACTIVITY_CHANGED
            )

        if not (
            self.check_storage(publication)
            and space_allowed(
                self.flash_check,
                publication,
            )
        ):

            return self.cancel_if_shutdown_safe(
                cancel.ABORT_BEFORE_REQUEST
            )

        self.journal.require_current_release(
            release
        )

        readiness = self.check_reboot_readiness()

        if readiness.status in (
            "DEFERRED_SHUTDOWN_PENDING",
            "DEFERRED_REBOOT_STATE_UNAVAILABLE",
        ):

            return self.defer_native_shutdown()

        if readiness.status != "REBOOT_READY":

            return self.cancel_if_shutdown_safe(
                cancel.ABORT_BEFORE_REQUEST
            )

        data = self.journal.advance(
            tx.STAGED,
            tx.REBOOT_PENDING,
            REBOOT_REQUEST_INTENT,
            authorized=True,
        )

        # Ultima comprobacion antes de invocar
        # el proveedor de reinicio simulado.

        observed = activity_status(
            self.activity_check
        )

        if observed != activity.IDLE:

            return self.cancel_if_shutdown_safe(
                cancel.ACTIVITY_CHANGED
            )

        readiness = self.check_reboot_readiness()

        if readiness.status in (
            "DEFERRED_SHUTDOWN_PENDING",
            "DEFERRED_REBOOT_STATE_UNAVAILABLE",
        ):

            return self.defer_native_shutdown()

        if readiness.status != "REBOOT_READY":

            return self.cancel_if_shutdown_safe(
                cancel.ABORT_BEFORE_REQUEST
            )

        try:

            outcome = self.request_reboot()

        except Exception:

            outcome = UNKNOWN

        if (
            type(outcome) is not str
            or outcome not in (
                ACCEPTED,
                REJECTED,
                UNKNOWN,
            )
        ):

            outcome = UNKNOWN

        if outcome == REJECTED:

            return self.cancel_if_shutdown_safe(
                cancel.REBOOT_REJECTED
            )

        reason = (
            REBOOT_REQUEST_ACCEPTED
            if outcome == ACCEPTED
            else REBOOT_REQUEST_UNKNOWN
        )

        # Si falla la persistencia, la intencion
        # anterior sigue siendo evidencia de una
        # solicitud potencialmente ejecutada.

        self.persist_reboot_result(
            data["transaction_id"],
            reason,
        )

        return InstallResult(
            reason
        )
