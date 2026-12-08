# -*- coding: utf-8 -*-
"""Autenticacion Ed25519 de manifiestos de firmware.

La clave publica debe proceder del addon director.
Nunca del manifiesto ni del servidor de distribucion.

Sin Kodi, rclone ni acceso a red.
"""

import subprocess
import tempfile

from pathlib import Path


MAX_MANIFEST_BYTES = 16384
MAX_PUBLIC_KEY_BYTES = 4096

SIGNATURE_BYTES = 64
OPENSSL_TIMEOUT_SECONDS = 10

# SubjectPublicKeyInfo DER de una clave Ed25519:
# SEQUENCE + AlgorithmIdentifier OID 1.3.101.112
# + BIT STRING de 32 bytes.
ED25519_DER_PREFIX = bytes.fromhex(
    "302a300506032b6570032100"
)


class FirmwareSignatureError(ValueError):
    """No se puede autenticar el manifiesto."""


def require(condition, code):

    if not condition:
        raise FirmwareSignatureError(code)


def run_openssl(openssl, arguments):

    try:
        return subprocess.run(
            [openssl, *arguments],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            timeout=OPENSSL_TIMEOUT_SECONDS,
            check=False,
        )

    except (OSError, subprocess.SubprocessError):
        raise FirmwareSignatureError(
            "OPENSSL_UNAVAILABLE"
        ) from None


def verify_signature(
    manifest,
    signature,
    public_key,
    *,
    openssl="/usr/bin/openssl",
):
    """Verifica los bytes originales, sin reinterpretar JSON."""

    require(
        type(manifest) is bytes
        and 0 < len(manifest) <= MAX_MANIFEST_BYTES,
        "INVALID_MANIFEST_SIZE",
    )

    require(
        type(signature) is bytes
        and len(signature) == SIGNATURE_BYTES,
        "INVALID_SIGNATURE_SIZE",
    )

    require(
        type(public_key) is bytes
        and 0 < len(public_key) <= MAX_PUBLIC_KEY_BYTES,
        "INVALID_PUBLIC_KEY",
    )

    try:
        with tempfile.TemporaryDirectory(
            prefix="masqelec-fw-signature-"
        ) as directory:

            root = Path(directory)

            key_path = root / "public.pem"
            manifest_path = root / "manifest.json"
            signature_path = root / "manifest.sig"

            key_path.write_bytes(public_key)

            # Confirmar que la clave es realmente Ed25519.
            key = run_openssl(
                openssl,
                [
                    "pkey",
                    "-pubin",
                    "-in", str(key_path),
                    "-outform", "DER",
                ],
            )

            require(
                key.returncode == 0
                and len(key.stdout) == 44
                and key.stdout.startswith(
                    ED25519_DER_PREFIX
                ),
                "INVALID_ED25519_PUBLIC_KEY",
            )

            manifest_path.write_bytes(manifest)
            signature_path.write_bytes(signature)

            result = run_openssl(
                openssl,
                [
                    "pkeyutl",
                    "-verify",
                    "-pubin",
                    "-inkey", str(key_path),
                    "-rawin",
                    "-in", str(manifest_path),
                    "-sigfile", str(signature_path),
                ],
            )

            require(
                result.returncode == 0,
                "SIGNATURE_VERIFICATION_FAILED",
            )

    except OSError:
        raise FirmwareSignatureError(
            "SIGNATURE_WORKSPACE_FAILED"
        ) from None

    return True
