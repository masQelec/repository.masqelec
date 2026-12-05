"""Distribucion HTTPS de firmware KodiELEC.

Sin Kodi, OAuth, rclone ni URLs proporcionadas
por el manifiesto remoto.
"""

import base64
import binascii
import json
import re

from lib import firmware_policy as policy
from lib import firmware_manifest as manifest
from lib import firmware_signature as signature


REPOSITORY = "masQelec/cloud.masqelec"

RAW_BASE = "https://raw.githubusercontent.com/" + REPOSITORY

RELEASE_BASE = (
    "https://github.com/" + REPOSITORY
    + "/releases/download"
)

PUBLICATION_NAME = "publication.json"

PLATFORMS = {
    "Amlogic-ng.arm": "ng",
    "Amlogic-ne.aarch64": "ne",
}

MAX_PUBLICATION_BYTES = (
    4 * ((signature.MAX_MANIFEST_BYTES + 2) // 3)
    + 1024
)


class FirmwareGitHubError(ValueError):
    pass


def require(condition, reason):

    if not condition:

        raise FirmwareGitHubError(reason)


def publication_path(target):

    route = policy.route_for_target(target)

    return (
        "firmware/" + route.generation
        + "/" + route.target
        + "/" + PUBLICATION_NAME
    )


def publication_url(target):

    route = policy.route_for_target(target)

    return (
        RAW_BASE + "/" + route.generation
        + "/" + publication_path(target)
    )


def release_tag(publication):

    require(
        isinstance(
            publication,
            manifest.FirmwareManifest,
        ),
        "INVALID_GITHUB_PUBLICATION",
    )

    route = policy.route_for_target(
        publication.target
    )

    require(
        publication.kodi_generation
        == int(route.generation)
        and publication.device == route.device
        and publication.architecture
        == route.architecture
        and type(publication.release_sequence) is int
        and 1 <= publication.release_sequence
        <= manifest.MAX_RELEASE_SEQUENCE,
        "INVALID_GITHUB_RELEASE_CONTEXT",
    )

    return (
        "firmware-" + route.generation
        + "-" + PLATFORMS[route.target]
        + "-" + format(
            publication.release_sequence, "06d"
        )
    )


def package_url(publication):

    tag = release_tag(publication)

    require(
        publication.enabled is True,
        "GITHUB_RELEASE_DISABLED",
    )

    filename = publication.package.filename

    require(
        isinstance(filename, str)
        and filename.isascii()
        and len(filename) <= 255
        and re.fullmatch(
            r"[A-Za-z0-9._-]+", filename
        ) is not None
        and filename.startswith(
            "CoreELEC-" + publication.target
            + "-" + publication.version + "-"
        )
        and filename.endswith(
            "_devel_" + publication.build + ".tar"
        ),
        "INVALID_GITHUB_ASSET_FILENAME",
    )

    return RELEASE_BASE + "/" + tag + "/" + filename


def valid_source(source):

    if not isinstance(source, str):
        return False

    for target in policy.SUPPORTED_TARGETS:

        if source == publication_url(target):
            return True

    generation = re.escape(
        policy.FIRMWARE_GENERATION
    )

    for target, platform in PLATFORMS.items():

        pattern = (
            re.escape(RELEASE_BASE)
            + r"/firmware-" + generation
            + "-" + platform
            + r"-[0-9]{6,19}/"
            + re.escape("CoreELEC-" + target + "-")
            + r"[A-Za-z0-9._-]+\.tar"
        )

        if re.fullmatch(pattern, source):
            return True

    return False


def unique_object(pairs):

    result = {}

    for name, value in pairs:

        require(
            name not in result,
            "DUPLICATE_PUBLICATION_FIELD",
        )

        result[name] = value

    return result


def encode_publication(raw_manifest, raw_signature):

    require(
        type(raw_manifest) is bytes
        and 0 < len(raw_manifest)
        <= signature.MAX_MANIFEST_BYTES,
        "INVALID_PUBLICATION_MANIFEST",
    )

    require(
        type(raw_signature) is bytes
        and len(raw_signature)
        == signature.SIGNATURE_BYTES,
        "INVALID_PUBLICATION_SIGNATURE",
    )

    return (
        json.dumps(
            {
                "schema": 1,
                "manifest": base64.b64encode(
                    raw_manifest
                ).decode("ascii"),
                "signature": base64.b64encode(
                    raw_signature
                ).decode("ascii"),
            },
            sort_keys=True,
            separators=(",", ":"),
            ensure_ascii=True,
        ) + "\n"
    ).encode("ascii")


def decode_publication(raw):

    require(
        type(raw) is bytes
        and 0 < len(raw) <= MAX_PUBLICATION_BYTES,
        "INVALID_PUBLICATION_SIZE",
    )

    try:

        data = json.loads(
            raw.decode("ascii"),
            object_pairs_hook=unique_object,
        )

        require(
            type(data) is dict
            and set(data) == {
                "schema", "manifest", "signature"
            }
            and type(data["schema"]) is int
            and data["schema"] == 1
            and type(data["manifest"]) is str
            and type(data["signature"]) is str,
            "INVALID_PUBLICATION_FIELDS",
        )

        raw_manifest = base64.b64decode(
            data["manifest"],
            validate=True,
        )

        raw_signature = base64.b64decode(
            data["signature"],
            validate=True,
        )

    except FirmwareGitHubError:
        raise

    except (
        ValueError, TypeError, UnicodeError,
        binascii.Error, RecursionError,
    ):

        raise FirmwareGitHubError(
            "INVALID_PUBLICATION_ENCODING"
        ) from None

    # Validar los limites originales sin modificar
    # los bytes firmados.

    encode_publication(
        raw_manifest, raw_signature
    )

    return raw_manifest, raw_signature
