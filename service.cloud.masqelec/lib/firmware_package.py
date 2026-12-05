# -*- coding: utf-8 -*-
"""Validacion de paquetes TAR KodiELEC.

Solo lectura. No extrae archivos, no ejecuta scripts,
no instala firmware y no modifica /storage/.update.

El SHA256 esperado debe proceder de un manifiesto
previamente autenticado.
"""

import hashlib
import hmac
import os
import re
import stat
import tarfile

from dataclasses import dataclass
from pathlib import Path

from lib import firmware_manifest as manifest


CHUNK_BYTES = 1024 * 1024
MAX_MEMBERS = 4096
MAX_PATH_BYTES = 512
MAX_METADATA_BYTES = 4096

SAFE_COMPONENT = re.compile(
    r"[A-Za-z0-9_][A-Za-z0-9_.+-]*"
)

TARGET_FILES = frozenset({
    "KERNEL",
    "KERNEL.md5",
    "SYSTEM",
    "SYSTEM.md5",
})

ROOT_FILES = frozenset({
    "RELEASE",
    "README.md",
    "CHANGELOG",
})

REQUIRED_FILES = frozenset({
    "RELEASE",
    "target/KERNEL",
    "target/KERNEL.md5",
    "target/SYSTEM",
    "target/SYSTEM.md5",
    "3rdparty/bootloader/update.sh",
    "3rdparty/bootloader/canupdate.sh",
})

REQUIRED_DIRECTORIES = frozenset({
    "",
    "target",
    "3rdparty",
    "3rdparty/bootloader",
    "3rdparty/bootloader/device_trees",
})


class FirmwarePackageError(ValueError):
    """Paquete invalido o incompatible."""


@dataclass(frozen=True)
class PackageValidation:
    filename: str
    sha256: str
    size_bytes: int
    extracted_bytes: int
    kernel_bytes: int
    system_bytes: int
    kernel_sha256: str
    system_sha256: str
    kodi_commit: str
    regular_files: int
    directories: int


def require(condition, code):

    if not condition:
        raise FirmwarePackageError(code)


def file_identity(info):

    return (
        info.st_dev,
        info.st_ino,
        info.st_size,
        info.st_mtime_ns,
        info.st_ctime_ns,
    )


def sha256_stream(stream):

    digest = hashlib.sha256()

    while True:
        chunk = stream.read(CHUNK_BYTES)

        if not chunk:
            break

        digest.update(chunk)

    return digest.hexdigest()


def member_digests(archive, member):

    sha256 = hashlib.sha256()
    md5 = hashlib.md5()

    observed_bytes = 0

    with archive.extractfile(member) as stream:

        while True:
            chunk = stream.read(CHUNK_BYTES)

            if not chunk:
                break

            observed_bytes += len(chunk)

            sha256.update(chunk)
            md5.update(chunk)

    require(
        observed_bytes == member.size,
        "TRUNCATED_TAR_MEMBER",
    )

    return sha256.hexdigest(), md5.hexdigest()


def relative_name(name, root):

    require(
        type(name) is str
        and 0 < len(name) <= MAX_PATH_BYTES
        and name.isascii(),
        "UNSAFE_TAR_PATH",
    )

    parts = name.split("/")

    require(
        all(
            SAFE_COMPONENT.fullmatch(part)
            and part not in (".", "..")
            for part in parts
        ),
        "UNSAFE_TAR_PATH",
    )

    require(
        parts[0] == root,
        "WRONG_TAR_ROOT",
    )

    return "/".join(parts[1:])


def validate_location(relative, is_directory):

    if relative == "":

        require(
            is_directory,
            "INVALID_TAR_ROOT",
        )

        return

    if relative in ROOT_FILES:

        require(
            not is_directory,
            "INVALID_ROOT_FILE",
        )

        return

    parts = relative.split("/")

    if parts[0] == "target":

        if len(parts) == 1:

            require(
                is_directory,
                "INVALID_TARGET_DIRECTORY",
            )

        else:

            require(
                len(parts) == 2
                and parts[1] in TARGET_FILES
                and not is_directory,
                "UNEXPECTED_TARGET_ENTRY",
            )

        return

    if parts[0] == "licenses":

        require(
            (
                len(parts) == 1
                and is_directory
            )
            or (
                len(parts) == 2
                and not is_directory
                and parts[1].endswith(".txt")
            ),
            "UNEXPECTED_LICENSE_ENTRY",
        )

        return

    if parts[0] == "3rdparty":

        if len(parts) == 1:

            require(
                is_directory,
                "INVALID_THIRDPARTY_DIRECTORY",
            )

        else:

            require(
                parts[1] == "bootloader",
                "UNEXPECTED_THIRDPARTY_ENTRY",
            )

            if len(parts) == 2:

                require(
                    is_directory,
                    "INVALID_BOOTLOADER_DIRECTORY",
                )

        return

    raise FirmwarePackageError(
        "UNEXPECTED_TAR_ENTRY"
    )


def metadata_bytes(archive, member):

    require(
        0 < member.size <= MAX_METADATA_BYTES,
        "INVALID_METADATA_SIZE",
    )

    with archive.extractfile(member) as stream:

        raw = stream.read(MAX_METADATA_BYTES + 1)

    require(
        len(raw) == member.size,
        "TRUNCATED_METADATA",
    )

    return raw


def verify_md5(archive, files, name, actual):

    raw = metadata_bytes(
        archive,
        files[f"target/{name}.md5"],
    )

    pattern = (
        rb"([0-9a-f]{32})  target/"
        + name.encode("ascii")
        + rb"\n"
    )

    match = re.fullmatch(pattern, raw)

    require(
        match is not None,
        "INVALID_INTERNAL_MD5_FORMAT",
    )

    require(
        hmac.compare_digest(
            match.group(1).decode("ascii"),
            actual,
        ),
        "INTERNAL_MD5_MISMATCH",
    )


def verify_release(archive, member, root):

    raw = metadata_bytes(archive, member)

    try:
        text = raw.decode("ascii", "strict")

    except UnicodeError:

        raise FirmwarePackageError(
            "INVALID_RELEASE_METADATA"
        ) from None

    expected = root.removeprefix("CoreELEC-")

    pattern = (
        re.escape(expected)
        + r"\nKodi commit: ([0-9a-f]{40})\n"
    )

    match = re.fullmatch(pattern, text)

    require(
        match is not None,
        "RELEASE_METADATA_MISMATCH",
    )

    return match.group(1)


def inspect_archive(stream, publication):

    package = publication.package
    root = package.filename.removesuffix(".tar")

    files = {}
    directories = set()
    seen = set()

    total = 0

    # Solo TAR sin compresion.
    with tarfile.open(
        fileobj=stream,
        mode="r:",
    ) as archive:

        for index, member in enumerate(
            archive, start=1
        ):

            require(
                index <= MAX_MEMBERS,
                "TOO_MANY_TAR_MEMBERS",
            )

            # Solo tipos convencionales.
            require(
                member.type in (
                    tarfile.REGTYPE,
                    tarfile.AREGTYPE,
                    tarfile.DIRTYPE,
                ),
                "UNSUPPORTED_TAR_ENTRY_TYPE",
            )

            require(
                not member.pax_headers
                and not member.issparse(),
                "UNSUPPORTED_TAR_EXTENSION",
            )

            require(
                not member.mode & 0o7000,
                "UNSAFE_TAR_PERMISSIONS",
            )

            relative = relative_name(
                member.name, root
            )

            require(
                relative not in seen,
                "DUPLICATE_TAR_ENTRY",
            )

            seen.add(relative)

            validate_location(
                relative, member.isdir()
            )

            if member.isdir():

                require(
                    member.size == 0,
                    "INVALID_DIRECTORY_SIZE",
                )

                directories.add(relative)

            else:

                require(
                    type(member.size) is int
                    and member.size >= 0,
                    "INVALID_MEMBER_SIZE",
                )

                total += member.size

                require(
                    total <= package.extracted_bytes,
                    "EXTRACTED_SIZE_EXCEEDED",
                )

                files[relative] = member

        require(
            REQUIRED_FILES.issubset(files),
            "MISSING_REQUIRED_FILES",
        )

        require(
            REQUIRED_DIRECTORIES.issubset(
                directories
            ),
            "MISSING_REQUIRED_DIRECTORIES",
        )

        # Evitar conflictos entre archivo y directorio.
        for relative in seen:

            if relative == "":
                continue

            parts = relative.split("/")

            parent = "/".join(parts[:-1])

            require(
                parent in directories,
                "MISSING_OR_INVALID_PARENT",
            )

        require(
            any(
                name.startswith(
                    "3rdparty/bootloader/device_trees/"
                )
                and name.endswith(".dtb")
                and member.size > 0
                for name, member in files.items()
            ),
            "MISSING_DEVICE_TREES",
        )

        for name in (
            "3rdparty/bootloader/update.sh",
            "3rdparty/bootloader/canupdate.sh",
        ):

            require(
                files[name].size > 0,
                "EMPTY_BOOTLOADER_SCRIPT",
            )

        require(
            total == package.extracted_bytes,
            "EXTRACTED_SIZE_MISMATCH",
        )

        kernel = files["target/KERNEL"]
        system = files["target/SYSTEM"]

        require(
            kernel.size == package.kernel_bytes,
            "KERNEL_SIZE_MISMATCH",
        )

        require(
            system.size == package.system_bytes,
            "SYSTEM_SIZE_MISMATCH",
        )

        kodi_commit = verify_release(
            archive,
            files["RELEASE"],
            root,
        )

        # Verificar terminacion y relleno del TAR.
        archive_end = archive.offset

        stream.seek(archive_end)

        trailing = 0

        while True:

            chunk = stream.read(CHUNK_BYTES)

            if not chunk:
                break

            trailing += len(chunk)

            require(
                not any(chunk),
                "UNEXPECTED_TAR_TRAILING_DATA",
            )

        require(
            trailing >= 1024,
            "MISSING_TAR_END_MARKER",
        )

        kernel_sha, kernel_md5 = member_digests(
            archive, kernel
        )

        system_sha, system_md5 = member_digests(
            archive, system
        )

        verify_md5(
            archive, files, "KERNEL", kernel_md5
        )

        verify_md5(
            archive, files, "SYSTEM", system_md5
        )

        return PackageValidation(
            filename=package.filename,
            sha256=package.sha256,
            size_bytes=package.size_bytes,
            extracted_bytes=total,
            kernel_bytes=kernel.size,
            system_bytes=system.size,
            kernel_sha256=kernel_sha,
            system_sha256=system_sha,
            kodi_commit=kodi_commit,
            regular_files=len(files),
            directories=len(directories),
        )


def validate_package(path, publication):
    """Comprueba un TAR local sin extraerlo.

    La ruta debe pertenecer al workspace privado del
    actualizador. La entrega atomica se realiza en
    otro modulo.
    """

    require(
        isinstance(
            publication, manifest.FirmwareManifest
        ),
        "INVALID_PACKAGE_CONTEXT",
    )

    package = publication.package
    path = Path(path)

    require(
        path.name == package.filename,
        "PACKAGE_FILENAME_MISMATCH",
    )

    try:

        initial = path.lstat()

        require(
            stat.S_ISREG(initial.st_mode)
            and initial.st_nlink == 1,
            "UNSAFE_PACKAGE_FILE",
        )

        require(
            initial.st_size == package.size_bytes,
            "PACKAGE_SIZE_MISMATCH",
        )

        fd = os.open(
            path,
            os.O_RDONLY
            | os.O_NOFOLLOW
            | os.O_NONBLOCK,
        )

        with os.fdopen(fd, "rb") as stream:

            before = os.fstat(stream.fileno())

            require(
                stat.S_ISREG(before.st_mode)
                and before.st_nlink == 1
                and file_identity(before)
                == file_identity(initial),
                "PACKAGE_IDENTITY_CHANGED",
            )

            actual = sha256_stream(stream)

            require(
                hmac.compare_digest(
                    actual,
                    package.sha256,
                ),
                "PACKAGE_SHA256_MISMATCH",
            )

            stream.seek(0)

            result = inspect_archive(
                stream, publication
            )

            require(
                file_identity(
                    os.fstat(stream.fileno())
                )
                == file_identity(before),
                "PACKAGE_MODIFIED_DURING_VALIDATION",
            )

            require(
                file_identity(path.lstat())
                == file_identity(before),
                "PACKAGE_PATH_CHANGED",
            )

        return result

    except FirmwarePackageError:
        raise

    except (
        OSError,
        EOFError,
        tarfile.TarError,
        ValueError,
    ):

        raise FirmwarePackageError(
            "PACKAGE_READ_OR_TAR_ERROR"
        ) from None
