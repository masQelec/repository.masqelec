# -*- coding: utf-8 -*-
"""Manifiesto de distribucion Tvheadend.

Sin red, Kodi, rclone ni operaciones de instalacion.
La compatibilidad debe estar autorizada explicitamente.
"""

import json
import re

from dataclasses import dataclass
from lib import tvheadend_platform as platform


ADDON_ID = "service.tvheadend43"
SCHEMA = 1
PACKAGE_FOLDERS = {ADDON_ID: "tvheadend", "pvr.hts": "pvr.hts"}

MAX_MANIFEST_BYTES = 65536
MAX_PACKAGE_BYTES = 100 * 1024 * 1024

SHA256_PATTERN = re.compile(r"[0-9a-f]{64}")

ADDON_VERSION_PATTERN = re.compile(
    r"(?:0|[1-9][0-9]{0,3})"
    r"\.(?:0|[1-9][0-9]{0,3})"
    r"\.(?:0|[1-9][0-9]{0,3})"
)


class ManifestError(ValueError):
    """Manifiesto invalido o paquete no autorizado."""


@dataclass(frozen=True)
class Package:
    target: str
    version: str
    path: str
    size: int
    sha256: str
    validated_builds: tuple
    factory_sha256: tuple = ()


@dataclass(frozen=True)
class Manifest:
    kodi_major: int
    packages: tuple


def _require(condition, code):
    if not condition:
        raise ManifestError(code)


def _unique_object(pairs):
    result = {}

    for key, value in pairs:

        if key in result:
            raise ManifestError("DUPLICATE_JSON_KEY")

        result[key] = value

    return result


def _matches(pattern, value):
    return (
        type(value) is str
        and pattern.fullmatch(value) is not None
    )


def _parse_package(raw, addon_id):

    _require(
        isinstance(raw, dict),
        "INVALID_PACKAGE",
    )

    _require(
        set(raw) == {
            "target", "version", "path",
            "size", "sha256", "validated_builds",
        },
        "INVALID_PACKAGE_FIELDS",
    )

    target = raw["target"]

    _require(
        type(target) is str
        and target in platform.SUPPORTED_ARCHITECTURES,
        "UNSUPPORTED_TARGET",
    )

    version = raw["version"]

    _require(
        _matches(ADDON_VERSION_PATTERN, version),
        "INVALID_ADDON_VERSION",
    )

    expected_path = (
        f"pvr/{PACKAGE_FOLDERS[addon_id]}/{target}/{addon_id}-{version}.zip"
    )

    _require(
        raw["path"] == expected_path,
        "INVALID_PACKAGE_PATH",
    )

    size = raw["size"]

    _require(
        type(size) is int
        and 0 < size <= MAX_PACKAGE_BYTES,
        "INVALID_PACKAGE_SIZE",
    )

    _require(
        _matches(SHA256_PATTERN, raw["sha256"]),
        "INVALID_PACKAGE_SHA256",
    )

    builds = raw["validated_builds"]

    _require(
        isinstance(builds, list)
        and len(builds) <= 128,
        "INVALID_COMPATIBILITY_LIST",
    )

    validated = []
    factory_hashes = []

    for item in builds:

        _require(
            isinstance(item, dict)
            and (set(item) == {"version_id", "build"}
                 or (addon_id == "pvr.hts"
                     and set(item) == {"version_id", "build", "factory_sha256"})),
            "INVALID_COMPATIBILITY_ENTRY",
        )

        _require(
            _matches(
                platform.VERSION_PATTERN,
                item["version_id"]
            ),
            "INVALID_COMPATIBILITY_VERSION",
        )

        _require(
            _matches(
                platform.VALUE_PATTERN,
                item["build"]
            )
            and len(item["build"]) <= 128,
            "INVALID_COMPATIBILITY_BUILD",
        )

        identity = (
            item["version_id"],
            item["build"],
        )

        _require(
            identity not in validated,
            "DUPLICATE_COMPATIBILITY_ENTRY",
        )

        validated.append(identity)
        if addon_id == "pvr.hts":
            digest = item.get("factory_sha256")
            _require(_matches(SHA256_PATTERN, digest), "MISSING_FACTORY_SHA256")
            factory_hashes.append((identity, digest))

    return Package(
        target=target,
        version=version,
        path=expected_path,
        size=size,
        sha256=raw["sha256"],
        validated_builds=tuple(validated),
        factory_sha256=tuple(factory_hashes),
    )


def parse_manifest(raw, kodi_major, *, addon_id=ADDON_ID):

    _require(
        type(raw) is bytes,
        "INVALID_MANIFEST_INPUT",
    )

    _require(
        0 < len(raw) <= MAX_MANIFEST_BYTES,
        "INVALID_MANIFEST_SIZE",
    )

    _require(
        type(kodi_major) is int
        and 1 <= kodi_major <= 99,
        "INVALID_KODI_MAJOR",
    )

    try:
        data = json.loads(
            raw.decode("utf-8", "strict"),
            object_pairs_hook=_unique_object,
        )

    except ManifestError:
        raise

    except (
        ValueError,
        UnicodeError,
        RecursionError,
    ):
        raise ManifestError(
            "INVALID_MANIFEST_JSON"
        ) from None

    _require(
        isinstance(data, dict)
        and set(data) == {
            "schema", "addon_id",
            "kodi_major", "packages",
        },
        "INVALID_MANIFEST_FIELDS",
    )

    _require(
        type(data["schema"]) is int
        and data["schema"] == SCHEMA,
        "UNSUPPORTED_MANIFEST_SCHEMA",
    )

    _require(
        addon_id in PACKAGE_FOLDERS and data["addon_id"] == addon_id,
        "WRONG_ADDON_ID",
    )

    _require(
        type(data["kodi_major"]) is int
        and data["kodi_major"] == kodi_major,
        "KODI_MAJOR_MISMATCH",
    )

    entries = data["packages"]

    _require(
        isinstance(entries, list)
        and 0 < len(entries) <= len(
            platform.SUPPORTED_ARCHITECTURES
        ),
        "INVALID_PACKAGE_LIST",
    )

    packages = tuple(
        _parse_package(item, addon_id)
        for item in entries
    )

    targets = [item.target for item in packages]

    _require(
        len(set(targets)) == len(targets),
        "DUPLICATE_PACKAGE_TARGET",
    )

    return Manifest(
        kodi_major=kodi_major,
        packages=packages,
    )


def select_package(manifest, device):

    _require(
        isinstance(manifest, Manifest)
        and isinstance(device, platform.Platform),
        "INVALID_SELECTION_INPUT",
    )

    for package in manifest.packages:

        if package.target != device.target:
            continue

        # La fecha y version menor de CoreELEC no
        # condicionan la seleccion. El target debe
        # coincidir exactamente con el dispositivo.
        return package

    raise ManifestError("NO_COMPATIBLE_TARGET")


def select_audited_package(distribution, device):
    """Match the firmware ABI declared for the target in the release metadata."""
    for package in distribution.packages:
        if (package.target == device.target
                and (device.coreelec_version, device.coreelec_build) in package.validated_builds):
            return package
    return None
