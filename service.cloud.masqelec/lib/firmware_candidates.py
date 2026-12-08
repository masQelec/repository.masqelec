# -*- coding: utf-8 -*-
"""Propiedad y limpieza selectiva de candidatos.

P332C2B: exclusivamente laboratorio.
No recorre ni modifica el directorio nativo.
No utiliza borrado recursivo.
"""

import os
import re
import stat
import uuid

from pathlib import Path

from lib import firmware_package as package
from lib import firmware_policy as policy
from lib import firmware_state as state
from lib import firmware_storage as storage


CANDIDATE_SCHEMA = 1

TRANSFERRING = "TRANSFERRING"
READY = "READY"
DISPOSABLE = "DISPOSABLE"

PHASES = frozenset({
    TRANSFERRING,
    READY,
    DISPOSABLE,
})

KINDS = frozenset({
    "manifest",
    "signature",
    "package",
})

NAME_PATTERN = re.compile(
    r"candidate-[A-Za-z0-9_-]{1,128}"
)

FILE_PATTERN = re.compile(
    r"[A-Za-z0-9_][A-Za-z0-9_.-]{0,254}"
)

FIELDS = frozenset({
    "schema",
    "candidate",
    "kind",
    "filename",
    "phase",
    "boot_id",
    "device",
    "inode",
})


class FirmwareCandidateError(RuntimeError):
    """Candidato desconocido o no eliminable."""


def require(condition, code):

    if not condition:

        raise FirmwareCandidateError(code)


def valid_boot_id(value):

    if type(value) is not str:

        return False

    try:

        return str(uuid.UUID(value)) == value

    except ValueError:

        return False


def read_boot_id():

    try:

        with open(
            "/proc/sys/kernel/random/boot_id",
            "r",
            encoding="ascii",
        ) as stream:

            value = stream.read(128).strip()

    except (OSError, UnicodeError):

        raise FirmwareCandidateError(
            "CANDIDATE_BOOT_ID_UNAVAILABLE"
        ) from None

    require(
        valid_boot_id(value),
        "INVALID_CANDIDATE_BOOT_ID",
    )

    return value


class CandidateRegistry:

    def __init__(self, manager):

        require(
            isinstance(
                manager,
                storage.FirmwareWorkspace,
            )
            and policy.execution_mode_allowed(
                manager.laboratory
            ),
            "PRODUCTION_CANDIDATES_DISABLED",
        )

        self.manager = manager

    @property
    def directory(self):

        return (
            self.manager.state
            / "candidates"
        )

    def require_context(self):

        self.manager.require_lock()

        storage.validate_directory(
            self.manager.state,
            private=True,
        )

        storage.validate_directory(
            self.manager.workspace,
            private=True,
        )

    def initialize(self):

        self.require_context()

        directory = (
            storage.create_private_directory(
                self.directory
            )
        )

        storage.sync_directory(
            directory.parent
        )

        return directory

    def record_path(self, name):

        require(
            type(name) is str
            and NAME_PATTERN.fullmatch(name)
            is not None,
            "INVALID_CANDIDATE_NAME",
        )

        return (
            self.directory
            / (name + ".json")
        )

    def validate(self, data):

        require(
            type(data) is dict
            and set(data) == FIELDS,
            "INVALID_CANDIDATE_RECORD",
        )

        require(
            type(data["schema"]) is int
            and data["schema"]
            == CANDIDATE_SCHEMA,
            "INVALID_CANDIDATE_SCHEMA",
        )

        self.record_path(
            data["candidate"]
        )

        require(
            type(data["kind"]) is str
            and data["kind"] in KINDS,
            "INVALID_CANDIDATE_KIND",
        )

        filename = data["filename"]

        require(
            type(filename) is str
            and FILE_PATTERN.fullmatch(filename)
            is not None,
            "INVALID_CANDIDATE_FILENAME",
        )

        expected = {
            "manifest": policy.MANIFEST_NAME,
            "signature": policy.SIGNATURE_NAME,
        }

        if data["kind"] in expected:

            require(
                filename
                == expected[data["kind"]],
                "INVALID_METADATA_FILENAME",
            )

        else:

            require(
                filename.startswith("CoreELEC-")
                and filename.endswith(".tar"),
                "INVALID_FIRMWARE_FILENAME",
            )

        require(
            type(data["phase"]) is str
            and data["phase"] in PHASES,
            "INVALID_CANDIDATE_PHASE",
        )

        require(
            valid_boot_id(data["boot_id"]),
            "INVALID_CANDIDATE_BOOT_ID",
        )

        require(
            type(data["device"]) is int
            and data["device"] >= 0
            and type(data["inode"]) is int
            and data["inode"] > 0,
            "INVALID_CANDIDATE_DIRECTORY_ID",
        )

        return data

    def read(self, name):

        self.require_context()

        storage.validate_directory(
            self.directory,
            private=True,
        )

        data = self.validate(
            state.decode_state(
                state.read_private_file(
                    self.record_path(name)
                )
            )
        )

        require(
            data["candidate"] == name,
            "CANDIDATE_RECORD_CONTEXT_MISMATCH",
        )

        return data

    def create(self, kind, filename):

        self.initialize()

        require(
            len(self.inventory())
            < policy.MAX_REGISTERED_CANDIDATES,
            "CANDIDATE_CAPACITY_EXHAUSTED",
        )

        require(
            type(kind) is str and kind in KINDS,
            "INVALID_CANDIDATE_KIND",
        )

        require(
            type(filename) is str
            and FILE_PATTERN.fullmatch(filename)
            is not None,
            "INVALID_CANDIDATE_FILENAME",
        )

        expected = {
            "manifest": policy.MANIFEST_NAME,
            "signature": policy.SIGNATURE_NAME,
        }

        if kind in expected:

            require(
                filename == expected[kind],
                "INVALID_METADATA_FILENAME",
            )

        else:

            require(
                filename.startswith("CoreELEC-")
                and filename.endswith(".tar"),
                "INVALID_FIRMWARE_FILENAME",
            )

        if kind == "package":

            require(
                len(self.inventory())
                < policy.MAX_REGISTERED_CANDIDATES - 2,
                "CANDIDATE_CAPACITY_EXHAUSTED",
            )

        directory = (
            self.manager.new_candidate()
        )

        info = directory.lstat()

        data = {
            "schema": CANDIDATE_SCHEMA,
            "candidate": directory.name,
            "kind": kind,
            "filename": filename,
            "phase": TRANSFERRING,
            "boot_id": read_boot_id(),
            "device": info.st_dev,
            "inode": info.st_ino,
        }

        self.validate(data)

        state.atomic_write_state(
            self.record_path(directory.name),
            data,
            create=True,
        )

        return directory

    def verify_directory(self, data):

        directory = (
            self.manager.workspace
            / data["candidate"]
        )

        storage.validate_directory(
            directory,
            private=True,
        )

        info = directory.lstat()

        require(
            info.st_dev == data["device"]
            and info.st_ino == data["inode"],
            "CANDIDATE_DIRECTORY_REPLACED",
        )

        return directory

    def inspect_entries(self, data):

        directory = (
            self.verify_directory(data)
        )

        result = []

        for path in directory.iterdir():

            # No eliminar archivos parciales de
            # nombre desconocido. Las variantes
            # de rclone deben verificarse primero.
            require(
                path.name == data["filename"],
                "UNKNOWN_CANDIDATE_ENTRY",
            )

            info = path.lstat()

            require(
                stat.S_ISREG(info.st_mode)
                and info.st_uid == os.geteuid()
                and info.st_nlink == 1
                and not info.st_mode & 0o077,
                "UNSAFE_CANDIDATE_ENTRY",
            )

            result.append(
                (
                    path,
                    package.file_identity(info),
                )
            )

        return directory, result

    def mark_ready(self, name):

        data = self.read(name)

        require(
            data["phase"] == TRANSFERRING,
            "CANDIDATE_NOT_TRANSFERRING",
        )

        require(
            data["boot_id"] == read_boot_id(),
            "CANDIDATE_BOOT_CHANGED",
        )

        directory, files = (
            self.inspect_entries(data)
        )

        require(
            len(files) == 1
            and files[0][0].stat().st_size > 0,
            "CANDIDATE_OUTPUT_MISSING",
        )

        data["phase"] = READY

        state.atomic_write_state(
            self.record_path(name),
            data,
        )

        return data

    def protect_active_transaction(self, name):

        # Importacion local para evitar un ciclo
        # entre transporte, estado y transacciones.
        from lib import firmware_transaction as tx

        path = (
            self.manager.state
            / "transaction.json"
        )

        if not os.path.lexists(path):

            return

        data = state.decode_state(
            state.read_private_file(path)
        )

        require(
            type(data) is dict
            and set(data) == tx.FIELDS
            and type(data["candidate"]) is str
            and NAME_PATTERN.fullmatch(
                data["candidate"]
            ) is not None
            and type(data["phase"]) is str
            and data["phase"] in tx.ALL_STATES,
            "UNKNOWN_TRANSACTION_CONTEXT",
        )

        # Tambien protege diarios terminales
        # todavia pendientes de archivo.
        require(
            data["candidate"] != name,
            "ACTIVE_TRANSACTION_CANDIDATE",
        )

    def mark_disposable(
        self,
        name,
        *,
        authorized=False,
    ):

        require(
            authorized is True,
            "CANDIDATE_DISPOSAL_NOT_AUTHORIZED",
        )

        data = self.read(name)

        self.protect_active_transaction(name)

        require(
            data["phase"] in (
                READY,
                DISPOSABLE,
            )
            or (
                data["phase"] == TRANSFERRING
                and data["boot_id"]
                != read_boot_id()
            ),
            "TRANSFER_MAY_STILL_BE_RUNNING",
        )

        self.inspect_entries(data)

        data["phase"] = DISPOSABLE

        state.atomic_write_state(
            self.record_path(name),
            data,
        )

        return data


    def discard_stopped_transfer(
        self,
        name,
        destination,
        *,
        authorized=False,
    ):
        """Retira una transferencia propia ya terminada.

        El llamador debe acreditar que no existe
        ningun proceso de transferencia activo.
        """

        self.require_context()

        require(
            authorized is True,
            "TRANSFER_DISPOSAL_NOT_AUTHORIZED",
        )

        data = self.read(name)

        self.protect_active_transaction(name)

        require(
            data["phase"] == TRANSFERRING
            and data["boot_id"] == read_boot_id(),
            "INVALID_STOPPED_TRANSFER_CONTEXT",
        )

        expected = (
            self.manager.workspace
            / name
            / data["filename"]
        )

        require(
            Path(destination) == expected,
            "STOPPED_TRANSFER_DESTINATION_MISMATCH",
        )

        # Conserva las comprobaciones existentes:
        # inode, dispositivo, propietario, permisos,
        # enlaces y ausencia de archivos desconocidos.

        self.inspect_entries(data)

        data["phase"] = DISPOSABLE

        state.atomic_write_state(
            self.record_path(name),
            data,
        )

        return self.cleanup(
            name,
            authorized=True,
        )

    def cleanup(
        self,
        name,
        *,
        authorized=False,
    ):

        require(
            authorized is True,
            "CANDIDATE_CLEANUP_NOT_AUTHORIZED",
        )

        data = self.read(name)

        require(
            data["phase"] == DISPOSABLE,
            "CANDIDATE_NOT_DISPOSABLE",
        )

        self.protect_active_transaction(name)

        record = self.record_path(name)

        state.sync_file_directory(record)

        directory = (
            self.manager.workspace / name
        )

        if os.path.lexists(directory):

            directory, files = (
                self.inspect_entries(data)
            )

            # Prevalidar todo antes de eliminar.
            for path, identity in files:

                require(
                    package.file_identity(
                        path.lstat()
                    ) == identity,
                    "CANDIDATE_ENTRY_CHANGED",
                )

            self.protect_active_transaction(name)
            self.manager.require_lock()
            self.verify_directory(data)

            for path, identity in files:

                require(
                    package.file_identity(
                        path.lstat()
                    ) == identity,
                    "CANDIDATE_ENTRY_CHANGED",
                )

                path.unlink()

            storage.sync_directory(directory)

            # rmdir nunca elimina contenido
            # desconocido ni subdirectorios.
            directory.rmdir()

        storage.sync_directory(
            self.manager.workspace
        )

        require(
            self.read(name) == data,
            "CANDIDATE_RECORD_CHANGED",
        )

        record.unlink()

        storage.sync_directory(
            self.directory
        )

        return "CANDIDATE_REMOVED"

    def cleanup_completed(self, journal):
        """Retire only empty or absent candidates backed by verified history."""
        from lib import firmware_transaction as tx

        self.require_context()
        require(isinstance(journal, tx.FirmwareTransaction)
                and journal.manager is self.manager,
                "INVALID_HISTORY_CONTEXT")
        history = self.manager.state / "history"
        if not os.path.lexists(history):
            return ()
        storage.validate_directory(history, private=True)
        inventory = self.inventory()
        removed = []
        for entry in sorted(history.iterdir()):
            if entry.suffix != ".json" or not tx.validate_uuid(entry.stem):
                continue
            try:
                raw = state.decode_state(state.read_private_file(entry))
                if not isinstance(raw, dict):
                    continue
                name = raw.get("candidate")
                if not isinstance(name, str) or inventory.get(name) not in (READY, DISPOSABLE):
                    continue
                if raw.get("phase") != tx.COMPLETED:
                    continue
                data = journal.validate(raw)
                require(data["transaction_id"] == entry.stem
                        and data["reason"] == "FIRMWARE_AND_SERVICES_VERIFIED",
                        "INVALID_COMPLETED_HISTORY")
                self.protect_active_transaction(name)
                record = self.read(name)
                publication = journal.publication(data).publication
                require(record["kind"] == "package"
                        and record["filename"] == publication.package.filename,
                        "HISTORY_CANDIDATE_MISMATCH")
                directory = self.manager.workspace / name
                if os.path.lexists(directory):
                    _, files = self.inspect_entries(record)
                    require(not files, "COMPLETED_CANDIDATE_NOT_EMPTY")
                self.manager.require_lock()
                self.protect_active_transaction(name)
                require(self.read(name) == record, "CANDIDATE_RECORD_CHANGED")
                if record["phase"] == READY:
                    record["phase"] = DISPOSABLE
                    state.atomic_write_state(self.record_path(name), record)
                if self.cleanup(name, authorized=True) == "CANDIDATE_REMOVED":
                    removed.append(name)
                    inventory.pop(name, None)
            except (OSError, RuntimeError, ValueError):
                continue
        return tuple(removed)

    def cleanup_inactive(self):

        self.require_context()

        removed = []

        for name, phase in self.inventory().items():

            if phase not in PHASES:

                continue

            try:

                record = self.read(name)

                self.protect_active_transaction(name)

                directory = (
                    self.manager.workspace / name
                )

                if phase == DISPOSABLE:

                    pass

                elif phase == TRANSFERRING:

                    if record["boot_id"] == read_boot_id():

                        continue

                    self.mark_disposable(
                        name,
                        authorized=True,
                    )

                elif phase == READY:

                    if not os.path.lexists(directory):

                        # Sin evidencia del directorio
                        # original, preservar el registro.
                        continue

                    _, files = self.inspect_entries(
                        record
                    )

                    if (
                        record["kind"] == "package"
                        and files
                    ):

                        continue

                    self.mark_disposable(
                        name,
                        authorized=True,
                    )

                if self.cleanup(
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

    def inventory(self):

        self.require_context()

        result = {}

        if not os.path.lexists(self.directory):

            records = set()

        else:

            storage.validate_directory(
                self.directory,
                private=True,
            )

            records = {
                entry.stem
                for entry in self.directory.iterdir()
                if entry.suffix == ".json"
                and NAME_PATTERN.fullmatch(
                    entry.stem
                )
            }

        names = {
            entry.name
            for entry
            in self.manager.workspace.iterdir()
        }

        for name in sorted(
            names | records
        ):

            if name not in records:

                result[name] = (
                    "UNREGISTERED_PRESERVED"
                )

                continue

            try:

                data = self.read(name)

                if name in names:

                    self.verify_directory(data)

                result[name] = data["phase"]

            except (
                OSError,
                RuntimeError,
                ValueError,
            ):

                result[name] = (
                    "INVALID_RECORD_PRESERVED"
                )

        return result
