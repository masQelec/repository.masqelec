# -*- coding: utf-8 -*-
"""Comparacion estricta de versiones de firmware.

La version base, la compilacion y la secuencia de
publicacion son conceptos independientes.

Sin dependencias de Kodi ni operaciones de IO.
"""

import re

from datetime import datetime
from dataclasses import dataclass


COMPONENT = r"(?:0|[1-9][0-9]{0,3})"

VERSION_PATTERN = re.compile(
    COMPONENT + r"(?:\." + COMPONENT + r"){1,2}"
)

ADDON_VERSION_PATTERN = re.compile(
    COMPONENT + r"(?:\." + COMPONENT + r"){2,3}"
)

BUILD_PATTERN = re.compile(r"[0-9]{14}")

DEVEL_PATTERN = re.compile(
    r"(?P<version>"
    + COMPONENT
    + r"(?:\."
    + COMPONENT
    + r"){1,2})"
    + r"-[A-Za-z][A-Za-z0-9]*_devel_"
    + r"(?P<build>[0-9]{14})"
)

UPDATE_AVAILABLE = "UPDATE_AVAILABLE"
UP_TO_DATE = "UP_TO_DATE"
LOCAL_NEWER = "LOCAL_NEWER"
LOCAL_BUILD_UNKNOWN = "LOCAL_BUILD_UNKNOWN"


class FirmwareVersionError(ValueError):
    """Version o compilacion no valida."""


@dataclass(frozen=True)
class FirmwareIdentity:
    version: str
    build: str | None = None

    def __post_init__(self):
        parse_version(self.version)

        if self.build is not None:
            parse_build(self.build)


def parse_version(value):
    """Normaliza dos o tres componentes numericos."""

    if (
        type(value) is not str
        or VERSION_PATTERN.fullmatch(value) is None
    ):
        raise FirmwareVersionError(
            "INVALID_FIRMWARE_VERSION"
        )

    parts = tuple(int(part) for part in value.split("."))

    return parts + (0,) * (3 - len(parts))


def parse_addon_version(value):

    if (
        type(value) is not str
        or ADDON_VERSION_PATTERN.fullmatch(value) is None
    ):
        raise FirmwareVersionError(
            "INVALID_ADDON_VERSION"
        )

    parts = tuple(int(part) for part in value.split("."))

    return parts + (0,) * (4 - len(parts))


def parse_build(value):
    """Valida una fecha de compilacion YYYYMMDDHHMMSS."""

    if (
        type(value) is not str
        or BUILD_PATTERN.fullmatch(value) is None
    ):
        raise FirmwareVersionError("INVALID_BUILD")

    try:
        datetime.strptime(value, "%Y%m%d%H%M%S")
    except ValueError:
        raise FirmwareVersionError(
            "INVALID_BUILD"
        ) from None

    return value


def addon_version_allowed(installed, minimum):

    return (
        parse_addon_version(installed)
        >= parse_addon_version(minimum)
    )


def identity_from_os_release(version_id, version):
    """Interpreta VERSION_ID y VERSION sin ejecutar shell.

    Una compilacion desconocida nunca se inventa.
    """

    normalized = parse_version(version_id)

    if type(version) is not str or not version:
        raise FirmwareVersionError(
            "INVALID_OS_RELEASE_VERSION"
        )

    if len(version) > 256:
        raise FirmwareVersionError(
            "INVALID_OS_RELEASE_VERSION"
        )

    match = DEVEL_PATTERN.fullmatch(version)

    if match is None:
        return FirmwareIdentity(version_id)

    embedded_version = parse_version(
        match.group("version")
    )

    if embedded_version != normalized:
        raise FirmwareVersionError(
            "OS_RELEASE_VERSION_MISMATCH"
        )

    return FirmwareIdentity(
        version_id,
        match.group("build"),
    )


def decide_update(local, remote):
    """Compara firmware instalado y candidato autorizado.

    No autoriza descargas, instalaciones ni reinicios.
    """

    if not (
        isinstance(local, FirmwareIdentity)
        and isinstance(remote, FirmwareIdentity)
    ):
        raise FirmwareVersionError(
            "INVALID_FIRMWARE_IDENTITY"
        )

    if remote.build is None:
        raise FirmwareVersionError(
            "REMOTE_BUILD_REQUIRED"
        )

    installed = parse_version(local.version)
    candidate = parse_version(remote.version)

    if candidate > installed:
        return UPDATE_AVAILABLE

    if candidate < installed:
        return LOCAL_NEWER

    if local.build is None:
        return LOCAL_BUILD_UNKNOWN

    if remote.build > local.build:
        return UPDATE_AVAILABLE

    if remote.build < local.build:
        return LOCAL_NEWER

    return UP_TO_DATE
