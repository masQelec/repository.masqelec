# -*- coding: utf-8 -*-
"""Contrato estricto de publicaciones KodiELEC.

El manifiesto no controla rutas ni claves publicas.
No descarga ni instala firmware.
"""

import json
import re

from dataclasses import dataclass

from lib import firmware_policy as policy
from lib import firmware_version as version
from lib import firmware_signature as signature


MAX_MANIFEST_BYTES = signature.MAX_MANIFEST_BYTES
MAX_PACKAGE_BYTES = 2 * 1024**3
MAX_EXTRACTED_BYTES = 2 * 1024**3
MAX_SOURCE_VERSIONS = 32
MAX_RELEASE_SEQUENCE = 2**63 - 1

DISTRIBUTION = "KodiELEC"

SHA256_PATTERN = re.compile(r"[0-9a-f]{64}")
BUILD_ID_PATTERN = re.compile(r"[0-9a-f]{40}")

ROOT_FIELDS = frozenset({
    "schema",
    "distribution",
    "kodi_generation",
    "enabled",
    "target",
    "device",
    "architecture",
    "release_sequence",
    "version",
    "build",
    "build_id",
    "minimum_addon_version",
    "source_versions",
    "package",
})

GENERATION_ROOT_FIELDS = (
    ROOT_FIELDS - {"source_versions"}
)

PACKAGE_FIELDS = frozenset({
    "filename",
    "sha256",
    "size_bytes",
    "kernel_bytes",
    "system_bytes",
    "extracted_bytes",
})


class FirmwareManifestError(ValueError):
    """Publicacion invalida o incompatible."""


@dataclass(frozen=True)
class FirmwarePackage:
    filename: str
    sha256: str
    size_bytes: int
    kernel_bytes: int
    system_bytes: int
    extracted_bytes: int


@dataclass(frozen=True)
class FirmwareManifest:
    schema: int
    distribution: str
    kodi_generation: int
    enabled: bool
    target: str
    device: str
    architecture: str
    release_sequence: int
    version: str
    build: str
    build_id: str
    minimum_addon_version: str
    source_versions: tuple | None
    package: FirmwarePackage

    @property
    def identity(self):

        return version.FirmwareIdentity(
            self.version, self.build, self.build_id
        )


def require(condition, code):

    if not condition:
        raise FirmwareManifestError(code)


def valid_integer(value, minimum, maximum):

    return (
        type(value) is int
        and minimum <= value <= maximum
    )


def unique_object(pairs):

    result = {}

    for name, value in pairs:

        require(
            name not in result,
            "DUPLICATE_JSON_FIELD",
        )

        result[name] = value

    return result


def invalid_constant(_):

    raise FirmwareManifestError(
        "INVALID_JSON_CONSTANT"
    )


def decode_manifest(raw):

    require(
        type(raw) is bytes
        and 0 < len(raw) <= MAX_MANIFEST_BYTES,
        "INVALID_MANIFEST_SIZE",
    )

    try:
        return json.loads(
            raw.decode("utf-8", "strict"),
            object_pairs_hook=unique_object,
            parse_constant=invalid_constant,
        )

    except (
        UnicodeError,
        json.JSONDecodeError,
        RecursionError,
        ValueError,
    ) as exc:

        if isinstance(exc, FirmwareManifestError):
            raise

        raise FirmwareManifestError(
            "INVALID_MANIFEST_JSON"
        ) from None


def parse_manifest(raw, target):
    """Valida estructura.

    Esta funcion aislada NO autentica una publicacion.
    El consumidor remoto debe usar authenticate_manifest.
    """

    route = policy.route_for_target(target)
    data = decode_manifest(raw)

    require(
        type(data) is dict
        and "schema" in data,
        "INVALID_MANIFEST_FIELDS",
    )

    require(
        type(data["schema"]) is int
        and data["schema"] in policy.SUPPORTED_MANIFEST_SCHEMAS,
        "UNSUPPORTED_MANIFEST_SCHEMA",
    )

    expected_fields = (
        ROOT_FIELDS
        if data["schema"] == policy.MANIFEST_SCHEMA
        else GENERATION_ROOT_FIELDS
    )

    require(
        set(data) == expected_fields,
        "INVALID_MANIFEST_FIELDS",
    )

    require(
        data["distribution"] == DISTRIBUTION,
        "WRONG_DISTRIBUTION",
    )

    require(
        type(data["kodi_generation"]) is int
        and data["kodi_generation"]
        == int(route.generation),
        "WRONG_FIRMWARE_GENERATION",
    )

    require(
        type(data["enabled"]) is bool,
        "INVALID_RELEASE_AUTHORIZATION",
    )

    require(
        data["target"] == route.target
        and data["device"] == route.device
        and data["architecture"] == route.architecture,
        "WRONG_FIRMWARE_TARGET",
    )

    require(
        valid_integer(
            data["release_sequence"],
            1,
            MAX_RELEASE_SEQUENCE,
        ),
        "INVALID_RELEASE_SEQUENCE",
    )

    try:
        destination = version.parse_version(
            data["version"]
        )

        version.parse_build(data["build"])

        version.parse_addon_version(
            data["minimum_addon_version"]
        )

    except version.FirmwareVersionError as exc:

        raise FirmwareManifestError(
            str(exc)
        ) from None

    require(
        destination[0] == data["kodi_generation"],
        "DESTINATION_VERSION_MISMATCH",
    )

    require(
        type(data["build_id"]) is str
        and BUILD_ID_PATTERN.fullmatch(
            data["build_id"]
        ) is not None,
        "INVALID_BUILD_ID",
    )

    sources = None

    if data["schema"] == policy.MANIFEST_SCHEMA:

        sources = data["source_versions"]

        require(
            type(sources) is list
            and 0 < len(sources) <= MAX_SOURCE_VERSIONS,
            "INVALID_SOURCE_VERSIONS",
        )

        try:
            normalized_sources = [
                version.parse_version(item)
                for item in sources
            ]

        except version.FirmwareVersionError:

            raise FirmwareManifestError(
                "INVALID_SOURCE_VERSION"
            ) from None

        require(
            len(set(normalized_sources))
            == len(normalized_sources),
            "DUPLICATE_SOURCE_VERSION",
        )

        require(
            all(item <= destination
                for item in normalized_sources),
            "SOURCE_NEWER_THAN_DESTINATION",
        )

    package = data["package"]

    require(
        type(package) is dict
        and set(package) == PACKAGE_FIELDS,
        "INVALID_PACKAGE_FIELDS",
    )

    filename_pattern = (
        re.escape(
            "CoreELEC-"
            + route.target
            + "-"
            + data["version"]
        )
        + r"-[A-Za-z][A-Za-z0-9]{0,31}_devel_"
        + re.escape(data["build"])
        + r"\.tar"
    )

    require(
        type(package["filename"]) is str
        and re.fullmatch(
            filename_pattern,
            package["filename"],
        ) is not None,
        "INVALID_PACKAGE_FILENAME",
    )

    require(
        type(package["sha256"]) is str
        and SHA256_PATTERN.fullmatch(
            package["sha256"]
        ) is not None,
        "INVALID_PACKAGE_SHA256",
    )

    require(
        valid_integer(
            package["size_bytes"],
            1024,
            MAX_PACKAGE_BYTES,
        ),
        "INVALID_PACKAGE_SIZE",
    )

    for field in (
        "kernel_bytes",
        "system_bytes",
        "extracted_bytes",
    ):
        require(
            valid_integer(
                package[field],
                1,
                MAX_EXTRACTED_BYTES,
            ),
            "INVALID_" + field.upper(),
        )

    require(
        package["kernel_bytes"]
        + package["system_bytes"]
        <= package["extracted_bytes"]
        < package["size_bytes"],
        "INCONSISTENT_PACKAGE_SIZES",
    )

    fields = dict(data)

    fields["source_versions"] = (
        None if sources is None else tuple(sources)
    )
    fields["package"] = FirmwarePackage(**package)

    return FirmwareManifest(**fields)


def authenticate_manifest(
    raw,
    raw_signature,
    trusted_public_key,
    target,
    *,
    openssl="/usr/bin/openssl",
):
    """Verifica autenticidad antes de interpretar el JSON."""

    signature.verify_signature(
        raw,
        raw_signature,
        trusted_public_key,
        openssl=openssl,
    )

    return parse_manifest(raw, target)


def evaluate_release(
    publication,
    local_identity,
    addon_version,
):
    """Evalua elegibilidad, no autoriza la instalacion.

    La secuencia persistente y el control antirretroceso
    se aplicaran en el coordinador de transacciones.
    """

    require(
        isinstance(publication, FirmwareManifest)
        and isinstance(
            local_identity,
            version.FirmwareIdentity,
        ),
        "INVALID_RELEASE_CONTEXT",
    )

    if not publication.enabled:
        return "RELEASE_DISABLED"

    if not version.addon_version_allowed(
        addon_version,
        publication.minimum_addon_version,
    ):
        return "DIRECTOR_UPDATE_REQUIRED"

    local_version = version.parse_version(
        local_identity.version
    )

    if local_version[0] != publication.kodi_generation:
        return "UNSUPPORTED_SOURCE_GENERATION"

    decision = version.decide_update(
        local_identity,
        publication.identity,
    )

    if decision != version.UPDATE_AVAILABLE:
        return decision

    if publication.schema == policy.MANIFEST_SCHEMA:

        allowed_sources = {
            version.parse_version(item)
            for item in publication.source_versions
        }

        if local_version not in allowed_sources:
            return "UNSUPPORTED_SOURCE_VERSION"

    return decision
