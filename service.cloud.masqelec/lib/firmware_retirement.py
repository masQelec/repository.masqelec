# -*- coding: utf-8 -*-
"""Retirada y archivo seguro de transacciones.

P332C2A: exclusivamente laboratorio.
No realiza descargas, instalaciones ni reinicios.
No elimina directorios completos.
"""

import hashlib
import os

from lib import firmware_package as package
from lib import firmware_policy as policy
from lib import firmware_recovery as recovery
from lib import firmware_recovery_io as recovery_io
from lib import firmware_state as state
from lib import firmware_storage as storage
from lib import firmware_transaction as tx


WITHDRAWAL_REASON = "RELEASE_SUPERSEDED"

PRIVATE_WITHDRAWAL_REASON = (
    "RELEASE_SUPERSEDED_PRIVATE"
)

CONFIRMED_WITHDRAWAL_REASON = (
    "RELEASE_WITHDRAWAL_CONFIRMED"
)

ARCHIVABLE_WITHDRAWAL_REASONS = frozenset({
    PRIVATE_WITHDRAWAL_REASON,
    CONFIRMED_WITHDRAWAL_REASON,
})

WITHDRAWAL_REASONS = (
    ARCHIVABLE_WITHDRAWAL_REASONS
    | {WITHDRAWAL_REASON}
)

WITHDRAWABLE_PHASES = frozenset({
    tx.VERIFIED,
    tx.HANDOFF_INTENT,
    tx.STAGED,
})


class FirmwareRetirementError(RuntimeError):
    """Retirada o archivo no autorizado."""


def require(condition, code):

    if not condition:

        raise FirmwareRetirementError(code)


class FirmwareRetirement:

    def __init__(self, journal):

        require(
            isinstance(
                journal,
                tx.FirmwareTransaction,
            )
            and policy.execution_mode_allowed(
                journal.manager.laboratory
            ),
            "PRODUCTION_RETIREMENT_DISABLED",
        )

        self.journal = journal
        self.manager = journal.manager

        self.io = recovery_io.RecoveryIO(
            journal
        )

    @property
    def archive_directory(self):

        return (
            self.manager.state / "history"
        )

    def verify_supersession(
        self,
        data,
        newer_release,
    ):

        """Exige una publicacion posterior autenticada.

        La publicacion nueva debe estar registrada
        como la ultima conocida por el director.
        """

        previous = self.journal.publication(
            data
        )

        publication, digest = (
            self.journal.registry.authenticate(
                newer_release,
                self.journal.key,
            )
        )

        require(
            publication.release_sequence
            > previous.publication.release_sequence,
            "SUPERSEDING_SEQUENCE_REQUIRED",
        )

        current = self.journal.registry.read()

        require(
            current["highest_sequence"]
            == publication.release_sequence
            and current["manifest_sha256"]
            == digest,
            "SUPERSEDING_RELEASE_NOT_CURRENT",
        )

        # La publicacion exacta anterior ya no es
        # la autorizacion vigente, incluso si la
        # nueva mantiene el mismo paquete.
        state.sync_file_directory(
            self.journal.registry.path
        )

        return previous.publication

    def confirm_withdrawal(self, data):

        self.manager.require_lock()

        require(
            self.journal.read() == data
            and data["phase"] == tx.BLOCKED
            and data["reason"] == WITHDRAWAL_REASON,
            "WITHDRAWAL_CONFIRMATION_CONTEXT_CHANGED",
        )

        require(
            tx.read_boot_id() == data["origin_boot_id"],
            "WITHDRAWAL_BOOT_CHANGED",
        )

        self.manager.require_empty_update_directory()

        storage.sync_directory(
            self.manager.update_directory
        )

        require(
            self.journal.read() == data
            and tx.read_boot_id() == data["origin_boot_id"],
            "WITHDRAWAL_CONFIRMATION_CONTEXT_CHANGED",
        )

        self.manager.require_empty_update_directory()

        confirmed = data.copy()

        confirmed["reason"] = (
            CONFIRMED_WITHDRAWAL_REASON
        )

        self.journal.validate(confirmed)

        state.atomic_write_state(
            self.journal.path,
            confirmed,
        )

        require(
            self.journal.read() == confirmed,
            "WITHDRAWAL_CONFIRMATION_NOT_PERSISTED",
        )

        return "WITHDRAWAL_COMPLETE"

    def withdraw(
        self,
        newer_release,
        *,
        authorized=False,
    ):

        """Retira solo el TAR de una transaccion conocida.

        Conserva el candidato privado, si existe.
        Una retirada interrumpida puede repetirse.
        """

        require(
            authorized is True,
            "WITHDRAWAL_NOT_AUTHORIZED",
        )

        self.manager.require_lock()

        data = self.journal.read()

        require(
            data["phase"] in WITHDRAWABLE_PHASES
            or (
                data["phase"] == tx.BLOCKED
                and data["reason"]
                in WITHDRAWAL_REASONS
            ),
            "INVALID_WITHDRAWAL_PHASE",
        )

        publication = self.verify_supersession(
            data,
            newer_release,
        )

        observation = self.io.observe()

        require(
            not observation.unknown_update_entries,
            "UNKNOWN_UPDATE_CONTENT",
        )

        require(
            observation.candidate
            in (
                recovery.ABSENT,
                recovery.MATCH,
            )
            and observation.destination
            in (
                recovery.ABSENT,
                recovery.MATCH,
            ),
            "UNVERIFIED_WITHDRAWAL_FILES",
        )

        require(
            not (
                observation.candidate
                == recovery.MATCH
                and observation.destination
                == recovery.MATCH
                and not observation.same_inode
            ),
            "DISTINCT_DUPLICATE_FILES",
        )

        if (
            data["phase"] == tx.BLOCKED
            and data["reason"]
            in ARCHIVABLE_WITHDRAWAL_REASONS
        ):

            require(
                observation.destination == recovery.ABSENT,
                "CONFIRMED_WITHDRAWAL_HAS_NATIVE_PACKAGE",
            )

            self.manager.require_empty_update_directory()

            storage.sync_directory(
                self.manager.update_directory
            )

            state.sync_file_directory(
                self.journal.path
            )

            return "WITHDRAWAL_COMPLETE"

        if data["phase"] == tx.VERIFIED:

            require(
                observation.destination
                == recovery.ABSENT,
                "UNAUTHORIZED_HANDOFF",
            )

            require(
                observation.candidate == recovery.MATCH,
                "PRIVATE_WITHDRAWAL_CANDIDATE_MISSING",
            )

            self.manager.require_empty_update_directory()

            storage.sync_directory(
                self.manager.update_directory
            )

            # VERIFIED acredita que no se ha
            # autorizado ninguna entrega.

            self.journal.advance(
                tx.VERIFIED,
                tx.BLOCKED,
                PRIVATE_WITHDRAWAL_REASON,
                authorized=True,
            )

            return "WITHDRAWAL_COMPLETE"

        else:

            require(
                observation.origin_boot_id
                == observation.current_boot_id,
                "WITHDRAWAL_BOOT_CHANGED",
            )

        destination = (
            self.journal.destination_path(
                data
            )
        )

        candidate = self.journal.candidate_path(
            data
        )

        # Registrar primero la retirada.
        # Si falla la persistencia, no tocar el TAR.
        if data["phase"] != tx.BLOCKED:

            data = self.journal.advance(
                data["phase"],
                tx.BLOCKED,
                WITHDRAWAL_REASON,
                authorized=True,
            )

        else:

            state.sync_file_directory(
                self.journal.path
            )

        # Verificar nuevamente despues de persistir.
        self.verify_supersession(
            data,
            newer_release,
        )

        observation = self.io.observe()

        require(
            not observation.unknown_update_entries
            and observation.candidate
            in (
                recovery.ABSENT,
                recovery.MATCH,
            )
            and observation.destination
            in (
                recovery.ABSENT,
                recovery.MATCH,
            ),
            "WITHDRAWAL_CONTEXT_CHANGED",
        )

        if observation.destination == recovery.ABSENT:

            return self.confirm_withdrawal(data)

        require(
            observation.origin_boot_id
            == observation.current_boot_id,
            "WITHDRAWAL_BOOT_CHANGED",
        )

        require(
            observation.candidate
            == recovery.ABSENT
            or observation.same_inode,
            "DISTINCT_DUPLICATE_FILES",
        )

        evidence = recovery_io.inspect_file(
            destination,
            publication,
        )

        require(
            evidence.status == recovery.MATCH,
            "WITHDRAWAL_IDENTITY_UNVERIFIED",
        )

        if observation.same_inode:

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
                "WITHDRAWAL_LINKS_CHANGED",
            )

        else:

            require(
                evidence.links == 1,
                "WITHDRAWAL_LINKS_CHANGED",
            )

        fd = os.open(
            destination,
            os.O_RDONLY
            | os.O_NOFOLLOW
            | os.O_NONBLOCK,
        )

        try:

            self.manager.require_lock()

            require(
                package.file_identity(
                    os.fstat(fd)
                ) == evidence.identity
                and package.file_identity(
                    destination.lstat()
                ) == evidence.identity
                and os.fstat(fd).st_nlink
                == evidence.links,
                "WITHDRAWAL_FILE_CHANGED",
            )

            if observation.same_inode:

                require(
                    package.file_identity(
                        candidate.lstat()
                    ) == evidence.identity
                    and candidate.lstat().st_nlink
                    == 2,
                    "WITHDRAWAL_LINKS_CHANGED",
                )

            require(
                set(
                    self.manager.update_directory
                    .iterdir()
                ) == {destination},
                "UNKNOWN_UPDATE_CONTENT",
            )

            require(
                tx.read_boot_id()
                == data["origin_boot_id"],
                "WITHDRAWAL_BOOT_CHANGED",
            )

            # Retirar exclusivamente el nombre que
            # conoce el instalador nativo.
            destination.unlink()

            storage.sync_directory(
                self.manager.update_directory
            )

            require(
                os.fstat(fd).st_nlink
                == evidence.links - 1,
                "WITHDRAWAL_LINK_COUNT_MISMATCH",
            )

            os.fsync(fd)

        finally:

            os.close(fd)

        self.manager.require_empty_update_directory()

        return self.confirm_withdrawal(data)

    def archive(
        self,
        *,
        authorized=False,
    ):

        """Archiva una transaccion terminal.

        Primero persiste el historial y despues
        elimina el diario activo.

        Si se interrumpe entre ambas operaciones,
        reconoce una copia de historial identica.
        """

        require(
            authorized is True,
            "ARCHIVE_NOT_AUTHORIZED",
        )

        self.manager.require_lock()

        data = self.journal.read()

        require(
            data["phase"] in tx.TERMINAL_STATES,
            "TRANSACTION_NOT_TERMINAL",
        )

        self.manager.require_empty_update_directory()

        observation = self.io.observe()

        require(
            recovery.recover_decision(
                observation
            ) == "TERMINAL_STATE",
            "UNSAFE_TERMINAL_TRANSACTION",
        )

        publication = (
            self.journal.publication(data)
            .publication
        )

        if data["phase"] == tx.FAILED:

            require(
                self.journal.registry.package_blocked(
                    publication.package.sha256
                ),
                "FAILED_PACKAGE_NOT_REGISTERED",
            )

            state.sync_file_directory(
                self.journal.registry.path
            )

        # Un estado BLOCKED posterior a una entrega
        # solo puede archivarse automaticamente
        # cuando procede de una retirada acreditada.
        if data["phase"] == tx.BLOCKED:

            require(
                data["reason"] in ARCHIVABLE_WITHDRAWAL_REASONS,
                "BLOCKED_TRANSACTION_REQUIRES_REVIEW",
            )

        directory = storage.create_private_directory(
            self.archive_directory
        )

        # Confirmar tambien la persistencia del
        # directorio si ya existia por un intento
        # anterior interrumpido.
        storage.sync_directory(directory.parent)

        destination = (
            directory
            / (
                data["transaction_id"]
                + ".json"
            )
        )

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

            storage.sync_directory(directory)

        else:

            state.atomic_write_state(
                destination,
                data,
                create=True,
            )

        require(
            state.decode_state(
                state.read_private_file(destination)
            ) == data,
            "ARCHIVE_VERIFICATION_FAILED",
        )

        storage.sync_directory(directory)

        # No retirar el diario si ha cambiado
        # desde el comienzo de la operacion.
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
