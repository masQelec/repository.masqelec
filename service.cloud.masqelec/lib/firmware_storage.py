# -*- coding: utf-8 -*-
"""Almacenamiento privado de firmware KodiELEC.

No contiene conexiones remotas ni ejecuta reinicios.
La entrega real permanece deshabilitada durante
el desarrollo del nuevo actualizador.
"""

import fcntl
import os
import stat
import tempfile

from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path

from lib import firmware_policy as policy
from lib import firmware_package as package


MIB = 1024 * 1024

STORAGE_RESERVE_BYTES = 128 * MIB
FLASH_RESERVE_BYTES = 32 * MIB

PRODUCTION_ROOT = Path(
    "/storage/.kodi/userdata/addon_data/"
    "service.cloud.masqelec/firmware"
)

PRODUCTION_UPDATE = Path("/storage/.update")


class FirmwareStorageError(RuntimeError):
    """Operacion de almacenamiento no segura."""


@dataclass(frozen=True)
class SpaceDecision:

    available_bytes: int
    required_bytes: int

    @property
    def allowed(self):

        return (
            self.available_bytes
            >= self.required_bytes
        )


class FirmwareLockBusy(FirmwareStorageError):
    """Otro descriptor mantiene el bloqueo exclusivo."""

def diagnostic_code(error):
    # Expose only short internal reason codes, never paths or OS exception text.
    if len(error.args) == 1 and isinstance(error.args[0], str):
        code = error.args[0]
        if 3 <= len(code) <= 72 and code.isascii() and all(
            c in "ABCDEFGHIJKLMNOPQRSTUVWXYZ_0123456789" for c in code
        ):
            return code
    return type(error).__name__


def require(condition, code):

    if not condition:
        raise FirmwareStorageError(code)


def nonnegative_integer(value):

    return (
        type(value) is int
        and value >= 0
    )


def positive_integer(value):

    return (
        type(value) is int
        and value > 0
    )


def sync_directory(path):

    fd = os.open(
        path,
        os.O_RDONLY
        | os.O_DIRECTORY
        | os.O_NOFOLLOW,
    )

    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def validate_directory(path, *, private=False):

    path = Path(path)

    require(
        path.is_absolute()
        and path.resolve() == path,
        "UNSAFE_DIRECTORY_PATH",
    )

    info = path.lstat()

    require(
        stat.S_ISDIR(info.st_mode)
        and info.st_uid == os.geteuid(),
        "UNSAFE_DIRECTORY",
    )

    if private:

        require(
            stat.S_IMODE(info.st_mode) == 0o700,
            "UNSAFE_PRIVATE_DIRECTORY_MODE",
        )

    else:

        require(
            not info.st_mode & 0o022,
            "UNSAFE_DIRECTORY_MODE",
        )

    return path


def create_private_directory(path):

    path = Path(path)

    validate_directory(path.parent)

    if not os.path.lexists(path):

        path.mkdir(mode=0o700)

        sync_directory(path.parent)

    return validate_directory(
        path,
        private=True,
    )


def available_bytes(path):

    info = os.statvfs(path)

    return info.f_bavail * info.f_frsize


def storage_requirement(
    package_bytes,
    extracted_bytes,
    *,
    downloaded=False,
):

    require(
        positive_integer(package_bytes)
        and positive_integer(extracted_bytes)
        and extracted_bytes < package_bytes
        and type(downloaded) is bool,
        "INVALID_STORAGE_REQUIREMENT",
    )

    return (
        (0 if downloaded else package_bytes)
        + extracted_bytes
        + STORAGE_RESERVE_BYTES
    )


def check_storage_space(
    free_bytes,
    package_bytes,
    extracted_bytes,
    *,
    downloaded=False,
):

    require(
        nonnegative_integer(free_bytes),
        "INVALID_AVAILABLE_SPACE",
    )

    return SpaceDecision(
        available_bytes=free_bytes,
        required_bytes=storage_requirement(
            package_bytes,
            extracted_bytes,
            downloaded=downloaded,
        ),
    )


def check_flash_space(
    free_bytes,
    old_kernel_bytes,
    old_system_bytes,
    new_kernel_bytes,
    new_system_bytes,
):

    require(
        nonnegative_integer(free_bytes)
        and all(
            positive_integer(value)
            for value in (
                old_kernel_bytes,
                old_system_bytes,
                new_kernel_bytes,
                new_system_bytes,
            )
        ),
        "INVALID_FLASH_REQUIREMENT",
    )

    # El instalador nativo sustituye primero KERNEL
    # y posteriormente SYSTEM. Debe haber espacio
    # suficiente en ambas fases, no solo al final.

    after_kernel_growth = (
        new_kernel_bytes
        - old_kernel_bytes
    )

    final_growth = (
        new_kernel_bytes
        + new_system_bytes
        - old_kernel_bytes
        - old_system_bytes
    )

    required = (
        max(
            0,
            after_kernel_growth,
            final_growth,
        )
        + FLASH_RESERVE_BYTES
    )

    return SpaceDecision(
        available_bytes=free_bytes,
        required_bytes=required,
    )


class FirmwareWorkspace:

    def __init__(
        self,
        root,
        update_directory,
        *,
        laboratory=False,
    ):

        self.root = Path(root)
        self.update_directory = Path(
            update_directory
        )

        self.laboratory = laboratory

        require(
            type(laboratory) is bool,
            "INVALID_EXECUTION_MODE",
        )

        if laboratory:

            require(
                self.root.is_absolute()
                and self.update_directory.is_absolute()
                and self.root.resolve() == self.root
                and self.update_directory.resolve()
                == self.update_directory
                and self.root.parent
                == self.update_directory.parent
                and self.root
                != self.update_directory
                and self.root.parent != Path("/")
                and not self.root.is_relative_to(
                    Path("/storage")
                )
                and not self.update_directory.is_relative_to(
                    Path("/storage")
                ),
                "UNSAFE_LABORATORY_PATHS",
            )

        else:

            require(
                policy.RUNTIME_ENABLED is True,
                "FIRMWARE_RUNTIME_DISABLED",
            )

            require(
                self.root == PRODUCTION_ROOT
                and self.update_directory
                == PRODUCTION_UPDATE,
                "INVALID_PRODUCTION_PATHS",
            )

        self._lock_fd = None

    @property
    def workspace(self):

        return self.root / "workspace"

    @property
    def state(self):

        return self.root / "state"

    @property
    def lock_path(self):

        return self.root / "firmware.lock"

    def initialize(self):

        create_private_directory(self.root)

        create_private_directory(
            self.workspace
        )

        create_private_directory(self.state)

        validate_directory(
            self.update_directory
        )

        self.verify_same_filesystem()

    def verify_same_filesystem(self):

        source = validate_directory(
            self.workspace,
            private=True,
        )

        destination = validate_directory(
            self.update_directory
        )

        require(
            source.stat().st_dev
            == destination.stat().st_dev,
            "CROSS_FILESYSTEM_HANDOFF",
        )

    @contextmanager
    def locked(self):

        require(
            self._lock_fd is None,
            "FIRMWARE_ALREADY_LOCKED",
        )

        validate_directory(
            self.root,
            private=True,
        )

        fd = os.open(
            self.lock_path,
            os.O_RDWR
            | os.O_CREAT
            | os.O_NOFOLLOW
            | os.O_NONBLOCK,
            0o600,
        )

        acquired = False

        try:

            info = os.fstat(fd)

            require(
                stat.S_ISREG(info.st_mode)
                and info.st_uid == os.geteuid()
                and info.st_nlink == 1
                and stat.S_IMODE(info.st_mode)
                == 0o600,
                "UNSAFE_FIRMWARE_LOCK",
            )

            try:

                fcntl.flock(
                    fd,
                    fcntl.LOCK_EX
                    | fcntl.LOCK_NB,
                )

            except BlockingIOError:

                raise FirmwareLockBusy(
                    "FIRMWARE_LOCK_BUSY"
                ) from None

            acquired = True

            require(
                package.file_identity(
                    self.lock_path.lstat()
                )
                == package.file_identity(
                    os.fstat(fd)
                ),
                "FIRMWARE_LOCK_REPLACED",
            )

            sync_directory(self.root)

            self._lock_fd = fd

            yield self

        finally:

            self._lock_fd = None

            try:

                if acquired:

                    fcntl.flock(
                        fd,
                        fcntl.LOCK_UN,
                    )

            finally:

                os.close(fd)

    def require_lock(self):

        require(
            self._lock_fd is not None,
            "FIRMWARE_LOCK_REQUIRED",
        )

        require(
            package.file_identity(
                self.lock_path.lstat()
            )
            == package.file_identity(
                os.fstat(self._lock_fd)
            ),
            "FIRMWARE_LOCK_REPLACED",
        )

    def new_candidate(self):

        self.require_lock()

        validate_directory(
            self.workspace,
            private=True,
        )

        directory = Path(
            tempfile.mkdtemp(
                prefix="candidate-",
                dir=self.workspace,
            )
        )

        validate_directory(
            directory,
            private=True,
        )

        sync_directory(self.workspace)

        return directory

    def validate_candidate_path(self, path):

        path = Path(path)

        require(
            path.is_absolute()
            and path.parent.parent
            == self.workspace
            and path.parent.name.startswith(
                "candidate-"
            ),
            "UNSAFE_CANDIDATE_PATH",
        )

        validate_directory(
            self.workspace,
            private=True,
        )

        validate_directory(
            path.parent,
            private=True,
        )

        info = path.lstat()

        require(
            stat.S_ISREG(info.st_mode)
            and info.st_uid == os.geteuid()
            and info.st_nlink == 1
            and not info.st_mode & 0o077,
            "UNSAFE_CANDIDATE_FILE",
        )

        return path

    def require_empty_update_directory(self):

        validate_directory(
            self.update_directory
        )

        # No borrar ni sustituir contenido desconocido.
        require(
            not any(
                self.update_directory.iterdir()
            ),
            "NATIVE_UPDATE_DIRECTORY_NOT_EMPTY",
        )

    def handoff(
        self,
        path,
        publication,
        *,
        authorized=False,
    ):

        require(
            authorized is True,
            "FIRMWARE_HANDOFF_NOT_AUTHORIZED",
        )

        # P331A solo permite entregas de laboratorio.
        # La autorizacion de produccion se incorporara
        # con el diario persistente y el coordinador.

        require(
            policy.execution_mode_allowed(
                self.laboratory
            ),
            "PRODUCTION_HANDOFF_NOT_IMPLEMENTED",
        )

        self.require_lock()

        if not self.laboratory:

            require(
                self.root == PRODUCTION_ROOT
                and self.update_directory
                == PRODUCTION_UPDATE,
                "INVALID_PRODUCTION_HANDOFF_PATHS",
            )

        self.verify_same_filesystem()

        self.require_empty_update_directory()

        require(
            publication.enabled is True,
            "RELEASE_DISABLED",
        )

        path = self.validate_candidate_path(path)

        initial = package.file_identity(
            path.lstat()
        )

        result = package.validate_package(
            path,
            publication,
        )

        require(
            package.file_identity(path.lstat())
            == initial,
            "CANDIDATE_CHANGED",
        )

        space = check_storage_space(
            available_bytes(self.workspace),
            publication.package.size_bytes,
            publication.package.extracted_bytes,
            downloaded=True,
        )

        require(
            space.allowed,
            "INSUFFICIENT_STORAGE_SPACE",
        )

        destination = (
            self.update_directory
            / result.filename
        )

        fd = os.open(
            path,
            os.O_RDONLY
            | os.O_NOFOLLOW
            | os.O_NONBLOCK,
        )

        try:

            require(
                package.file_identity(
                    os.fstat(fd)
                )
                == initial,
                "CANDIDATE_CHANGED",
            )

            os.fsync(fd)

            self.require_lock()

            self.require_empty_update_directory()

            # Una entrega mediante enlace duro es
            # atomica y no permite sobrescribir un
            # destino existente. No copia los datos.
            #
            # La recuperacion ante interrupciones
            # entre link y unlink se implementara
            # antes de autorizar produccion.

            os.link(
                path,
                destination,
                follow_symlinks=False,
            )

            sync_directory(
                self.update_directory
            )

            os.unlink(path)

            sync_directory(path.parent)

            observed = destination.lstat()
            original = os.fstat(fd)

            require(
                observed.st_dev
                == original.st_dev
                and observed.st_ino
                == original.st_ino
                and observed.st_nlink == 1
                and observed.st_size
                == result.size_bytes,
                "HANDOFF_IDENTITY_MISMATCH",
            )

            os.fsync(fd)

        finally:

            os.close(fd)

        return destination
