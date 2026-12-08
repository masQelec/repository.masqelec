# -*- coding: utf-8 -*-
"""Carga estricta de la clave publica del director.

La confianza procede exclusivamente del addon.
No se aceptan claves proporcionadas por la nube.
"""

import hashlib
import hmac
import os
import re
import stat
import tempfile

from pathlib import Path

from lib import firmware_signature as signature


ADDON_ROOT = Path(__file__).resolve().parents[1]

TRUST_DIRECTORY = (
    ADDON_ROOT / "resources" / "firmware"
)

PUBLIC_KEY_FILENAME = "public.pem"

# Se incorpora durante la preparacion definitiva
# de la herramienta de publicacion.
#
# Nunca aceptar automaticamente una clave nueva.

TRUSTED_KEY_SHA256 = 'abf603525644caae17825c812368dcbad61ab7490c8f61f75997d20f4d3ffb95'


class FirmwareTrustError(RuntimeError):
    """No existe una raiz de confianza verificable."""


def require(condition, code):

    if not condition:

        raise FirmwareTrustError(code)


def validate_fingerprint(value):

    require(
        type(value) is str
        and re.fullmatch(
            r"[0-9a-f]{64}",
            value,
        ) is not None,
        "TRUST_FINGERPRINT_NOT_CONFIGURED",
    )

    return value


def read_public_key(path):

    path = Path(path)

    require(
        path.is_absolute()
        and path.resolve() == path,
        "UNSAFE_PUBLIC_KEY_PATH",
    )

    try:

        fd = os.open(
            path,
            os.O_RDONLY
            | os.O_NOFOLLOW
            | os.O_NONBLOCK,
        )

        with os.fdopen(fd, "rb") as stream:

            before = os.fstat(
                stream.fileno()
            )

            require(
                stat.S_ISREG(before.st_mode)
                and before.st_nlink == 1
                and 0 < before.st_size
                <= signature.MAX_PUBLIC_KEY_BYTES,
                "INVALID_PUBLIC_KEY_FILE",
            )

            require(
                before.st_mode & 0o022 == 0,
                "PUBLIC_KEY_WRITABLE_BY_OTHERS",
            )

            raw = stream.read(
                signature.MAX_PUBLIC_KEY_BYTES + 1
            )

            after = os.fstat(
                stream.fileno()
            )

            current = path.lstat()

            def identity(info):

                return (
                    info.st_dev,
                    info.st_ino,
                    info.st_size,
                    info.st_mtime_ns,
                    info.st_ctime_ns,
                )

            require(
                identity(before)
                == identity(after)
                == identity(current),
                "PUBLIC_KEY_CHANGED",
            )

            require(
                len(raw) == before.st_size,
                "PUBLIC_KEY_SIZE_CHANGED",
            )

    except OSError:

        raise FirmwareTrustError(
            "PUBLIC_KEY_UNAVAILABLE"
        ) from None

    require(
        raw.startswith(
            b"-----BEGIN PUBLIC KEY-----"
        ),
        "INVALID_PUBLIC_KEY_PEM",
    )

    return raw


def public_key_fingerprint(public_key):

    require(
        type(public_key) is bytes
        and 0 < len(public_key)
        <= signature.MAX_PUBLIC_KEY_BYTES,
        "INVALID_PUBLIC_KEY",
    )

    with tempfile.TemporaryDirectory(
        prefix="masqelec-fw-trust-"
    ) as directory:

        path = Path(directory) / "public.pem"

        path.write_bytes(public_key)

        result = signature.run_openssl(
            "/usr/bin/openssl",
            [
                "pkey",
                "-pubin",
                "-in", str(path),
                "-outform", "DER",
            ],
        )

        require(
            result.returncode == 0
            and len(result.stdout) == 44
            and result.stdout.startswith(
                signature.ED25519_DER_PREFIX
            ),
            "INVALID_ED25519_PUBLIC_KEY",
        )

        return hashlib.sha256(
            result.stdout
        ).hexdigest()


def load_key(path, expected_fingerprint):

    expected = validate_fingerprint(
        expected_fingerprint
    )

    raw = read_public_key(path)

    observed = public_key_fingerprint(raw)

    require(
        hmac.compare_digest(
            observed,
            expected,
        ),
        "PUBLIC_KEY_FINGERPRINT_MISMATCH",
    )

    return raw


def load_trusted_public_key():

    expected = validate_fingerprint(
        TRUSTED_KEY_SHA256
    )

    return load_key(
        TRUST_DIRECTORY / PUBLIC_KEY_FILENAME,
        expected,
    )
