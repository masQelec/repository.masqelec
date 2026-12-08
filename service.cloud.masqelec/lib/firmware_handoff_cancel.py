# -*- coding: utf-8 -*-
"""Cancelacion local de una entrega de firmware.

P333C1: exclusivamente laboratorio.
No solicita reinicios ni modifica dispositivos reales.
"""

import os

from lib import firmware_package as package
from lib import firmware_policy as policy
from lib import firmware_recovery as recovery
from lib import firmware_recovery_io as recovery_io
from lib import firmware_state as state
from lib import firmware_storage as storage
from lib import firmware_transaction as tx


ACTIVITY_CHANGED = "ACTIVITY_CHANGED_BEFORE_REBOOT"
REBOOT_REJECTED = "REBOOT_REQUEST_REJECTED"
ABORT_BEFORE_REQUEST = "ABORT_BEFORE_REBOOT_REQUEST"

ALLOWED_REASONS = frozenset({
    ACTIVITY_CHANGED,
    REBOOT_REJECTED,
    ABORT_BEFORE_REQUEST,
})

CANCELLABLE_PHASES = frozenset({
    tx.HANDOFF_INTENT,
    tx.STAGED,
    tx.REBOOT_PENDING,
})


class FirmwareHandoffCancelError(RuntimeError):
    """Cancelacion local no segura."""


def require(condition, code):

    if not condition:

        raise FirmwareHandoffCancelError(code)


class HandoffCancellation:

    def __init__(self, journal):

        require(
            isinstance(
                journal,
                tx.FirmwareTransaction,
            )
            and policy.execution_mode_allowed(
                journal.manager.laboratory
            ),
            "PRODUCTION_CANCELLATION_DISABLED",
        )

        self.journal = journal
        self.manager = journal.manager

        self.io = recovery_io.RecoveryIO(
            journal
        )

    def verify_context(self, data):

        observed = self.io.observe()

        require(
            observed.origin_boot_id
            == observed.current_boot_id,
            "CANCELLATION_BOOT_CHANGED",
        )

        require(
            not observed.unknown_update_entries,
            "UNKNOWN_UPDATE_CONTENT",
        )

        require(
            observed.candidate in (
                recovery.ABSENT,
                recovery.MATCH,
            )
            and observed.destination in (
                recovery.ABSENT,
                recovery.MATCH,
            ),
            "UNVERIFIED_CANCELLATION_FILES",
        )

        require(
            not (
                observed.candidate
                == recovery.MATCH
                and observed.destination
                == recovery.MATCH
                and not observed.same_inode
            ),
            "DISTINCT_DUPLICATE_FILES",
        )

        require(
            self.journal.read() == data,
            "CANCELLATION_CONTEXT_CHANGED",
        )

        return observed

    def cancel(
        self,
        reason,
        *,
        reboot_not_requested_or_rejected=False,
        authorized=False,
    ):

        """Retira una entrega local cancelada.

        El coordinador debe acreditar que no existe
        una solicitud de reinicio aceptada o incierta.

        Esta operacion no registra un fallo de
        instalacion ni invalida el SHA256 del paquete.
        """

        require(
            authorized is True,
            "CANCELLATION_NOT_AUTHORIZED",
        )

        require(
            reboot_not_requested_or_rejected
            is True,
            "REBOOT_OUTCOME_UNCERTAIN",
        )

        require(
            type(reason) is str
            and reason in ALLOWED_REASONS,
            "INVALID_CANCELLATION_REASON",
        )

        self.manager.require_lock()

        data = self.journal.read()

        require(
            data["phase"] in CANCELLABLE_PHASES
            or (
                data["phase"] == tx.BLOCKED
                and data["reason"] == reason
            ),
            "INVALID_CANCELLATION_PHASE",
        )

        observed = self.verify_context(data)

        publication = (
            self.journal.publication(data)
            .publication
        )

        candidate = self.journal.candidate_path(
            data
        )

        destination = (
            self.journal.destination_path(data)
        )

        # Persistir la cancelacion antes de modificar
        # el paquete entregado.
        if data["phase"] != tx.BLOCKED:

            data = self.journal.advance(
                data["phase"],
                tx.BLOCKED,
                reason,
                authorized=True,
            )

        else:

            state.sync_file_directory(
                self.journal.path
            )

        observed = self.verify_context(data)

        if observed.destination == recovery.ABSENT:

            # La ausencia del TAR nativo no demuestra
            # por si sola una recuperacion correcta.

            require(
                observed.candidate == recovery.MATCH,
                "CANCELLED_CANDIDATE_MISSING",
            )

            self.manager.validate_candidate_path(
                candidate
            )

            require(
                set(candidate.parent.iterdir())
                == {candidate},
                "UNEXPECTED_CANCELLED_CANDIDATE_CONTENT",
            )

            result = package.validate_package(
                candidate,
                publication,
            )

            require(
                result.kernel_sha256
                == data["kernel_sha256"]
                and result.system_sha256
                == data["system_sha256"],
                "CANCELLED_COMPONENT_DIGEST_MISMATCH",
            )

            self.manager.require_lock()

            require(
                self.journal.read() == data
                and tx.read_boot_id()
                == data["origin_boot_id"],
                "CANCELLATION_CONTEXT_CHANGED",
            )

            self.manager.require_empty_update_directory()

            storage.sync_directory(
                candidate.parent
            )

            storage.sync_directory(
                self.manager.update_directory
            )

            return "LOCAL_CANCELLATION_COMPLETE"

        evidence = recovery_io.inspect_file(
            destination,
            publication,
        )

        require(
            evidence.status == recovery.MATCH,
            "CANCELLATION_FILE_UNVERIFIED",
        )

        # Recuperar el candidato privado en lugar de
        # descargar nuevamente cientos de megabytes.
        #
        # Si ambos enlaces existen, comprobar que
        # pertenecen exactamente al mismo inodo.

        storage.validate_directory(
            candidate.parent,
            private=True,
        )

        if observed.same_inode:

            private = recovery_io.inspect_file(
                candidate,
                publication,
            )

            require(
                private.status == recovery.MATCH
                and private.identity
                == evidence.identity
                and private.links == 2
                and evidence.links == 2,
                "CANCELLATION_LINKS_CHANGED",
            )

        else:

            require(
                evidence.links == 1
                and not os.path.lexists(candidate),
                "CANCELLATION_LINKS_CHANGED",
            )

            require(
                not any(
                    candidate.parent.iterdir()
                ),
                "PRIVATE_CANDIDATE_NOT_EMPTY",
            )

        fd = os.open(
            destination,
            os.O_RDONLY
            | os.O_NOFOLLOW
            | os.O_NONBLOCK,
        )

        try:

            require(
                package.file_identity(
                    os.fstat(fd)
                ) == evidence.identity
                and package.file_identity(
                    destination.lstat()
                ) == evidence.identity,
                "CANCELLATION_FILE_CHANGED",
            )

            os.fsync(fd)

            if not observed.same_inode:

                self.manager.require_lock()

                require(
                    self.journal.read() == data
                    and tx.read_boot_id()
                    == data["origin_boot_id"],
                    "CANCELLATION_CONTEXT_CHANGED",
                )

                # No sobrescribir un candidato previo.
                os.link(
                    destination,
                    candidate,
                    follow_symlinks=False,
                )

            # Conservar primero una copia privada
            # durable del mismo inodo.

            os.fsync(fd)

            storage.sync_directory(
                candidate.parent
            )

            private = recovery_io.inspect_file(
                candidate,
                publication,
            )

            native = recovery_io.inspect_file(
                destination,
                publication,
            )

            require(
                private.status == recovery.MATCH
                and native.status == recovery.MATCH
                and private.identity
                == native.identity
                and private.links == 2
                and native.links == 2
                and package.file_identity(
                    os.fstat(fd)
                ) == native.identity,
                "CANCELLATION_PRIVATE_COPY_UNVERIFIED",
            )

            self.manager.require_lock()

            require(
                self.journal.read() == data
                and tx.read_boot_id()
                == data["origin_boot_id"],
                "CANCELLATION_CONTEXT_CHANGED",
            )

            require(
                set(
                    self.manager.update_directory
                    .iterdir()
                ) == {destination},
                "UNKNOWN_UPDATE_CONTENT",
            )

            require(
                package.file_identity(
                    candidate.lstat()
                ) == private.identity
                and package.file_identity(
                    destination.lstat()
                ) == native.identity
                and os.fstat(fd).st_nlink == 2,
                "CANCELLATION_FILE_CHANGED",
            )

            # Retirar exclusivamente el nombre
            # visible para el instalador nativo.

            destination.unlink()

            storage.sync_directory(
                self.manager.update_directory
            )

            require(
                os.fstat(fd).st_nlink == 1
                and candidate.lstat().st_nlink == 1
                and candidate.lstat().st_ino
                == os.fstat(fd).st_ino
                and candidate.lstat().st_dev
                == os.fstat(fd).st_dev,
                "CANCELLATION_FINAL_IDENTITY_MISMATCH",
            )

            os.fsync(fd)

        finally:

            os.close(fd)

        self.manager.require_empty_update_directory()

        result = package.validate_package(
            candidate,
            publication,
        )

        require(
            result.kernel_sha256
            == data["kernel_sha256"]
            and result.system_sha256
            == data["system_sha256"],
            "CANCELLED_COMPONENT_DIGEST_MISMATCH",
        )

        return "LOCAL_CANCELLATION_COMPLETE"
