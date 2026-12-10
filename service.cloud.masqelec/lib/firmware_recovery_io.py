# -*- coding: utf-8 -*-
"""Observacion y recuperacion fisica de firmware.

P332C1: operaciones limitadas al laboratorio.
No descarga, no reinicia ni instala firmware.
"""

import hmac
import os
import stat

from dataclasses import dataclass
from pathlib import Path

from lib import firmware_package as package
from lib import firmware_recovery as recovery
from lib import firmware_state as state
from lib import firmware_storage as storage
from lib import firmware_transaction as tx
from lib import firmware_policy as policy


class FirmwareRecoveryError(RuntimeError):
    """Recuperacion fisica no segura."""


@dataclass(frozen=True)
class FileEvidence:

    status: str
    device: int | None = None
    inode: int | None = None
    links: int | None = None
    identity: tuple | None = None


def require(condition, code):

    if not condition:

        raise FirmwareRecoveryError(code)


def inspect_file(
    path,
    publication,
):

    """Comprueba identidad y SHA256 sin modificar.

    A diferencia del validador ordinario, admite
    provisionalmente dos enlaces duros.

    La pareja de enlaces se valida posteriormente.
    """

    path = Path(path)

    try:

        if not os.path.lexists(path):

            return FileEvidence(
                recovery.ABSENT
            )

        storage.validate_directory(
            path.parent
        )

        before = path.lstat()

        if not (
            stat.S_ISREG(before.st_mode)
            and before.st_uid == os.geteuid()
            and before.st_nlink in (1, 2)
            and stat.S_IMODE(before.st_mode)
            == 0o600
            and before.st_size
            == publication.package.size_bytes
        ):

            return FileEvidence(
                recovery.INVALID
            )

        fd = os.open(
            path,
            os.O_RDONLY
            | os.O_NOFOLLOW
            | os.O_NONBLOCK,
        )

        with os.fdopen(fd, "rb") as stream:

            opened = os.fstat(
                stream.fileno()
            )

            identity = package.file_identity(
                before
            )

            if (
                package.file_identity(opened)
                != identity
                or opened.st_nlink
                != before.st_nlink
            ):

                return FileEvidence(
                    recovery.INVALID
                )

            digest = package.sha256_stream(
                stream
            )

            if not hmac.compare_digest(
                digest,
                publication.package.sha256,
            ):

                return FileEvidence(
                    recovery.INVALID
                )

            after = os.fstat(
                stream.fileno()
            )

            current = path.lstat()

            if not (
                package.file_identity(after)
                == identity
                and package.file_identity(current)
                == identity
                and after.st_nlink
                == before.st_nlink
                and current.st_nlink
                == before.st_nlink
            ):

                return FileEvidence(
                    recovery.INVALID
                )

        return FileEvidence(
            status=recovery.MATCH,
            device=before.st_dev,
            inode=before.st_ino,
            links=before.st_nlink,
            identity=identity,
        )

    except (
        OSError,
        storage.FirmwareStorageError,
    ):

        return FileEvidence(
            recovery.UNKNOWN
        )


class RecoveryIO:

    def __init__(self, journal):

        require(
            isinstance(
                journal,
                tx.FirmwareTransaction,
            )
            and policy.execution_mode_allowed(
                journal.manager.laboratory
            ),
            "PRODUCTION_RECOVERY_DISABLED",
        )

        self.journal = journal
        self.manager = journal.manager

    def observe(self):

        self.manager.require_lock()

        self.manager.verify_same_filesystem()

        data = self.journal.read()

        release = self.journal.publication(
            data
        )

        publication = release.publication

        candidate_path = (
            self.journal.candidate_path(data)
        )

        destination_path = (
            self.journal.destination_path(data)
        )

        storage.validate_directory(
            self.manager.workspace,
            private=True,
        )

        if os.path.lexists(
            candidate_path.parent
        ):

            storage.validate_directory(
                candidate_path.parent,
                private=True,
            )

        storage.validate_directory(
            self.manager.update_directory
        )

        candidate = inspect_file(
            candidate_path,
            publication,
        )

        destination = inspect_file(
            destination_path,
            publication,
        )

        entries = set(
            self.manager.update_directory.iterdir()
        )

        unknown_entries = bool(
            entries - {destination_path}
        )

        same_inode = (
            candidate.status == recovery.MATCH
            and destination.status
            == recovery.MATCH
            and candidate.device
            == destination.device
            and candidate.inode
            == destination.inode
        )

        candidate_status = candidate.status
        destination_status = destination.status

        # Dos enlaces solo son aceptables si
        # corresponden exactamente a nuestras dos
        # ubicaciones conocidas.
        if same_inode:

            if not (
                candidate.links == 2
                and destination.links == 2
            ):

                candidate_status = (
                    recovery.INVALID
                )

                destination_status = (
                    recovery.INVALID
                )

                same_inode = False

        else:

            if (
                candidate.status
                == recovery.MATCH
                and candidate.links != 1
            ):

                candidate_status = (
                    recovery.INVALID
                )

            if (
                destination.status
                == recovery.MATCH
                and destination.links != 1
            ):

                destination_status = (
                    recovery.INVALID
                )

        return recovery.RecoveryObservation(
            phase=data["phase"],
            origin_boot_id=data["origin_boot_id"],
            current_boot_id=tx.read_boot_id(),
            candidate=candidate_status,
            destination=destination_status,
            same_inode=same_inode,
            unknown_update_entries=unknown_entries,
        )

    def decision(self):

        return recovery.recover_decision(
            self.observe()
        )

    def complete_interrupted_handoff(
        self,
        *,
        authorized=False,
    ):

        """Finaliza una entrega ya iniciada.

        No crea nuevas entregas. Solo retira el
        enlace privado duplicado cuando ambos
        enlaces han sido identificados.

        No reinicia el sistema.
        """

        require(
            authorized is True,
            "RECOVERY_NOT_AUTHORIZED",
        )

        self.manager.require_lock()

        data = self.journal.read()

        require(
            data["phase"] == tx.HANDOFF_INTENT,
            "INVALID_RECOVERY_PHASE",
        )

        observation = self.observe()

        require(
            recovery.recover_decision(
                observation
            ) == "RECOVER_INTERRUPTED_HANDOFF",
            "INTERRUPTED_HANDOFF_NOT_CONFIRMED",
        )

        release = self.journal.publication(
            data
        )

        self.journal.require_current_release(
            release
        )

        candidate = self.journal.candidate_path(
            data
        )

        destination = (
            self.journal.destination_path(
                data
            )
        )

        first = inspect_file(
            candidate,
            release.publication,
        )

        second = inspect_file(
            destination,
            release.publication,
        )

        require(
            first.status == recovery.MATCH
            and second.status == recovery.MATCH
            and first.identity == second.identity
            and first.links == 2
            and second.links == 2,
            "RECOVERY_FILE_IDENTITY_MISMATCH",
        )

        require(
            set(
                self.manager.update_directory.iterdir()
            ) == {destination},
            "UNKNOWN_UPDATE_CONTENT",
        )

        require(
            tx.read_boot_id()
            == data["origin_boot_id"],
            "RECOVERY_BOOT_CONTEXT_CHANGED",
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
                ) == second.identity,
                "RECOVERY_FILE_CHANGED",
            )

            # Asegurar la persistencia del enlace
            # de destino antes de retirar el origen.
            os.fsync(fd)

            storage.sync_directory(
                self.manager.update_directory
            )

            self.manager.require_lock()

            require(
                package.file_identity(
                    candidate.lstat()
                ) == first.identity
                and package.file_identity(
                    destination.lstat()
                ) == second.identity,
                "RECOVERY_FILE_CHANGED",
            )

            require(
                candidate.lstat().st_nlink == 2
                and destination.lstat().st_nlink
                == 2,
                "RECOVERY_LINK_COUNT_CHANGED",
            )

            candidate.unlink()

            storage.sync_directory(
                candidate.parent
            )

            require(
                destination.lstat().st_nlink
                == 1
                and os.fstat(fd).st_nlink == 1
                and destination.lstat().st_ino
                == os.fstat(fd).st_ino
                and destination.lstat().st_dev
                == os.fstat(fd).st_dev,
                "RECOVERY_FINAL_IDENTITY_MISMATCH",
            )

            os.fsync(fd)

        finally:

            os.close(fd)

        return self.adopt_staged_package(
            authorized=True
        )

    def adopt_staged_package(
        self,
        *,
        authorized=False,
    ):

        """Reconoce una entrega ya completada."""

        require(
            authorized is True,
            "RECOVERY_NOT_AUTHORIZED",
        )

        self.manager.require_lock()

        data = self.journal.read()

        require(
            data["phase"] == tx.HANDOFF_INTENT,
            "INVALID_RECOVERY_PHASE",
        )

        require(
            self.decision()
            == "RECOVER_STAGED_PACKAGE",
            "STAGED_PACKAGE_NOT_CONFIRMED",
        )

        release = self.journal.publication(
            data
        )

        self.journal.require_current_release(
            release
        )

        destination = (
            self.journal.destination_path(
                data
            )
        )

        result = package.validate_package(
            destination,
            release.publication,
        )

        require(
            result.kernel_sha256
            == data["kernel_sha256"]
            and result.system_sha256
            == data["system_sha256"],
            "STAGED_COMPONENT_DIGEST_MISMATCH",
        )

        storage.sync_directory(
            self.manager.update_directory
        )

        state.sync_file_directory(
            self.journal.path
        )

        require(
            self.decision()
            == "RECOVER_STAGED_PACKAGE",
            "RECOVERY_CONTEXT_CHANGED",
        )

        return self.journal.advance(
            tx.HANDOFF_INTENT,
            tx.STAGED,
            {
                "USER_STAGE_AUTHORIZED": "USER_REBOOT_DEFERRED",
                "AUTO_STAGE_AUTHORIZED": "AUTO_REBOOT_WAITING",
            }.get(data["reason"], "STAGED_PACKAGE_RECOVERED"),
            authorized=True,
        )
