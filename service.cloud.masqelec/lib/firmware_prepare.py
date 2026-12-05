# -*- coding: utf-8 -*-
"""Seleccion y preparacion de candidatos de firmware.

P334C3A: exclusivamente laboratorio.
No entrega firmware ni solicita reinicios.
"""

import os

from dataclasses import dataclass
from pathlib import Path

from lib import firmware_candidates as candidates
from lib import firmware_manifest as manifest
from lib import firmware_package as package
from lib import firmware_policy as policy
from lib import firmware_storage as storage
from lib import firmware_transaction as tx
from lib import firmware_transport as transport


MAX_REGISTERED_CANDIDATES = (
    policy.MAX_REGISTERED_CANDIDATES
)

PREPARED_REUSED = "PREPARED_REUSED"
PREPARED_DOWNLOADED = "PREPARED_DOWNLOADED"

DEFERRED_CANDIDATE_CAPACITY = (
    "DEFERRED_CANDIDATE_CAPACITY"
)

PACKAGE_BLOCKED = "PACKAGE_BLOCKED"

DEFERRED_ABORT = "DEFERRED_ABORT"


class FirmwarePrepareError(RuntimeError):
    """Preparacion de firmware no autorizada."""


@dataclass(frozen=True)
class PrepareResult:

    status: str
    candidate: Path | None = None

    @property
    def prepared(self):

        return self.status in (
            PREPARED_REUSED,
            PREPARED_DOWNLOADED,
        )


def require(condition, code):

    if not condition:

        raise FirmwarePrepareError(code)


class FirmwarePrepare:

    def __init__(
        self,
        journal,
        *,
        download_provider,
        abort_requested,
        download_consent=None,
    ):

        require(
            isinstance(
                journal,
                tx.FirmwareTransaction,
            )
            and policy.execution_mode_allowed(
                journal.manager.laboratory
            ),
            "PRODUCTION_PREPARATION_DISABLED",
        )

        self.journal = journal
        self.manager = journal.manager

        self.registry = (
            candidates.CandidateRegistry(
                self.manager
            )
        )

        self.download_consent = download_consent
        if not self.manager.laboratory:
            require(callable(download_consent), "DOWNLOAD_CONSENT_REQUIRED")

        self.download_provider = (
            download_provider
        )

        self.abort_requested = (
            abort_requested
        )

    def aborted(self):

        try:

            return (
                self.abort_requested()
                is not False
            )

        except Exception:

            return True

    def require_no_transaction(self):

        self.manager.require_lock()

        require(
            not os.path.lexists(
                self.journal.path
            ),
            "ACTIVE_TRANSACTION_EXISTS",
        )

        self.manager.require_empty_update_directory()

    def cleanup_obsolete(self, publication):

        self.require_no_transaction()

        removed = []

        for name, phase in (
            self.registry.inventory().items()
        ):

            if self.aborted():

                break

            if phase != candidates.READY:

                continue

            try:

                record = self.registry.read(name)

                if record["kind"] != "package":

                    continue

                if (
                    record["filename"]
                    == publication.package.filename
                ):

                    continue

                self.registry.mark_disposable(
                    name,
                    authorized=True,
                )

                if self.registry.cleanup(
                    name,
                    authorized=True,
                ) == "CANDIDATE_REMOVED":

                    removed.append(name)

            except (
                OSError,
                RuntimeError,
                ValueError,
            ):

                continue

        return tuple(removed)

    def reusable_candidate(
        self,
        publication,
    ):

        self.require_no_transaction()

        inventory = self.registry.inventory()

        for name, phase in inventory.items():

            if phase != candidates.READY:

                continue

            try:

                record = self.registry.read(
                    name
                )

                if (
                    record["kind"] != "package"
                    or record["filename"]
                    != publication.package.filename
                ):

                    continue

                self.registry.verify_directory(
                    record
                )

                path = (
                    self.manager.workspace
                    / name
                    / record["filename"]
                )

                path = (
                    self.manager
                    .validate_candidate_path(path)
                )

                require(
                    set(path.parent.iterdir())
                    == {path},
                    "UNEXPECTED_CANDIDATE_CONTENT",
                )

                package.validate_package(
                    path,
                    publication,
                )

                return path

            except (
                OSError,
                RuntimeError,
                ValueError,
            ):

                # No reutilizar contenido que
                # no haya sido verificado.
                #
                # Tampoco eliminarlo aqui.

                continue

        return None

    def cleanup_disposable(self):

        self.require_no_transaction()

        removed = []

        for name, phase in (
            self.registry.inventory().items()
        ):

            if self.aborted():

                break

            try:

                if phase == candidates.DISPOSABLE:

                    pass

                elif phase == candidates.TRANSFERRING:

                    record = self.registry.read(
                        name
                    )

                    if (
                        record["boot_id"]
                        == tx.read_boot_id()
                    ):

                        # Puede existir un proceso
                        # de transferencia activo.
                        continue

                    self.registry.mark_disposable(
                        name,
                        authorized=True,
                    )

                else:

                    continue

                result = self.registry.cleanup(
                    name,
                    authorized=True,
                )

                require(
                    result == "CANDIDATE_REMOVED",
                    "CANDIDATE_CLEANUP_UNCONFIRMED",
                )

                removed.append(name)

            except (
                OSError,
                RuntimeError,
                ValueError,
            ):

                # Preservar evidencia.
                # No utilizar limpieza recursiva.
                continue

        return tuple(removed)

    def validate_download(
        self,
        downloaded,
        publication,
    ):

        require(
            isinstance(
                downloaded,
                transport.DownloadedFirmware,
            )
            and downloaded.publication
            == publication,
            "INVALID_DOWNLOAD_RESULT",
        )

        path = self.manager.validate_candidate_path(
            downloaded.path
        )

        record = self.registry.read(
            path.parent.name
        )

        require(
            record["phase"] == candidates.READY
            and record["kind"] == "package"
            and record["filename"] == path.name
            and path.name
            == publication.package.filename,
            "DOWNLOAD_NOT_REGISTERED",
        )

        self.registry.verify_directory(record)

        require(
            set(path.parent.iterdir()) == {path},
            "UNEXPECTED_DOWNLOAD_CONTENT",
        )

        actual = package.validate_package(
            path,
            publication,
        )

        require(
            actual == downloaded.validation,
            "DOWNLOAD_VALIDATION_CHANGED",
        )

        return path

    def prepare(
        self,
        release,
        local_identity,
        addon_version,
        *,
        authorized=False,
    ):

        require(
            authorized is True,
            "PREPARATION_NOT_AUTHORIZED",
        )

        self.require_no_transaction()

        if self.aborted():

            return PrepareResult(
                DEFERRED_ABORT
            )

        publication, _ = (
            self.journal.registry.authenticate(
                release,
                self.journal.key,
            )
        )

        # Registrar tambien publicaciones
        # desactivadas o incompatibles.

        self.journal.registry.observe(
            release,
            self.journal.key,
        )

        self.registry.cleanup_inactive()

        self.cleanup_obsolete(publication)

        decision = manifest.evaluate_release(
            publication,
            local_identity,
            addon_version,
        )

        if decision != "UPDATE_AVAILABLE":

            return PrepareResult(decision)

        if self.journal.registry.package_blocked(
            publication.package.sha256
        ):

            return PrepareResult(
                PACKAGE_BLOCKED
            )

        self.journal.require_current_release(
            release
        )

        if self.download_consent is not None:
            if self.download_consent(release, local_identity) is not True:
                return PrepareResult("DEFERRED_DOWNLOAD_CONSENT")

        if self.aborted():
            return PrepareResult(DEFERRED_ABORT)

        path = self.reusable_candidate(
            publication
        )

        if path is not None:

            status = PREPARED_REUSED

        else:

            self.cleanup_disposable()

            if self.aborted():

                return PrepareResult(
                    DEFERRED_ABORT
                )

            inventory = self.registry.inventory()

            # Limitar tambien los directorios
            # desconocidos o no verificables.
            # Nunca eliminarlos para ganar espacio.

            if (
                len(inventory)
                >= max(
                    0,
                    MAX_REGISTERED_CANDIDATES - 2,
                )
            ):

                return PrepareResult(
                    DEFERRED_CANDIDATE_CAPACITY
                )

            self.require_no_transaction()

            downloaded = self.download_provider(
                release,
                local_identity,
                addon_version,
            )

            path = self.validate_download(
                downloaded,
                publication,
            )

            status = PREPARED_DOWNLOADED

        if self.aborted():

            return PrepareResult(
                DEFERRED_ABORT
            )

        self.require_no_transaction()

        self.journal.require_current_release(
            release
        )

        # Crear una nueva transaccion VERIFIED.
        # No realizar el handoff en este ciclo.

        data = self.journal.begin(
            path,
            release,
            tx.read_boot_id(),
            authorized=True,
        )

        require(
            data["phase"] == tx.VERIFIED
            and data["candidate"]
            == path.parent.name,
            "PREPARATION_NOT_PERSISTED",
        )

        return PrepareResult(
            status,
            path,
        )
