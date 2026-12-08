# -*- coding: utf-8 -*-
"""Diario persistente de transacciones de firmware.

P332B: exclusivamente laboratorio.
No entrega paquetes ni ejecuta reinicios.
"""

import base64
import binascii
import hashlib
import os
import re
import uuid

from pathlib import Path

from lib import firmware_manifest as manifest
from lib import firmware_package as package
from lib import firmware_policy as policy
from lib import firmware_signature as signature
from lib import firmware_state as state
from lib import firmware_storage as storage
from lib import firmware_transport as transport


TRANSACTION_SCHEMA = 1

VERIFIED = "VERIFIED"
HANDOFF_INTENT = "HANDOFF_INTENT"
STAGED = "STAGED"
REBOOT_PENDING = "REBOOT_PENDING"
POST_BOOT_VERIFY = "POST_BOOT_VERIFY"

COMPLETED = "COMPLETED"
BLOCKED = "BLOCKED"
FAILED = "FAILED"
CANCELLED = "CANCELLED"

TERMINAL_STATES = frozenset({
    COMPLETED,
    BLOCKED,
    FAILED,
    CANCELLED,
})

TRANSITIONS = {
    VERIFIED: frozenset({
        HANDOFF_INTENT,
        BLOCKED,
        CANCELLED,
    }),
    HANDOFF_INTENT: frozenset({
        STAGED,
        POST_BOOT_VERIFY,
        BLOCKED,
        FAILED,
    }),
    STAGED: frozenset({
        REBOOT_PENDING,
        POST_BOOT_VERIFY,
        BLOCKED,
        FAILED,
    }),
    REBOOT_PENDING: frozenset({
        POST_BOOT_VERIFY,
        BLOCKED,
        FAILED,
    }),
    POST_BOOT_VERIFY: frozenset({
        COMPLETED,
        BLOCKED,
        FAILED,
    }),
}

ALL_STATES = (
    frozenset(TRANSITIONS)
    | TERMINAL_STATES
)

FIELDS = frozenset({
    "schema",
    "transaction_id",
    "generation",
    "target",
    "phase",
    "candidate",
    "manifest_b64",
    "signature_b64",
    "manifest_sha256",
    "kernel_sha256",
    "system_sha256",
    "origin_boot_id",
    "reason",
})

CANDIDATE_PATTERN = re.compile(
    r"candidate-[A-Za-z0-9_-]{1,128}"
)

REASON_PATTERN = re.compile(
    r"[A-Z][A-Z0-9_]{0,127}"
)


class FirmwareTransactionError(RuntimeError):
    """Transaccion invalida o no autorizada."""


def require(condition, code):

    if not condition:

        raise FirmwareTransactionError(code)


def validate_uuid(value):

    if type(value) is not str:

        return False

    try:

        return str(uuid.UUID(value)) == value

    except ValueError:

        return False


def read_boot_id(
    path="/proc/sys/kernel/random/boot_id"
):

    try:

        with open(
            path,
            "r",
            encoding="ascii",
        ) as stream:

            value = stream.read(128).strip()

    except (OSError, UnicodeError):

        raise FirmwareTransactionError(
            "BOOT_ID_UNAVAILABLE"
        ) from None

    require(
        validate_uuid(value),
        "INVALID_BOOT_ID",
    )

    return value


def b64encode(raw):

    return base64.b64encode(raw).decode("ascii")


def b64decode(value, limit):

    require(
        type(value) is str
        and len(value) <= 4 * (
            (limit + 2) // 3
        ),
        "INVALID_TRANSACTION_ENCODING",
    )

    try:

        raw = base64.b64decode(
            value,
            validate=True,
        )

    except (
        ValueError,
        binascii.Error,
    ):

        raise FirmwareTransactionError(
            "INVALID_TRANSACTION_ENCODING"
        ) from None

    require(
        0 < len(raw) <= limit,
        "INVALID_TRANSACTION_DATA_SIZE",
    )

    return raw


class FirmwareTransaction:

    def __init__(
        self,
        manager,
        target,
        trusted_public_key,
    ):

        require(
            isinstance(
                manager,
                storage.FirmwareWorkspace,
            )
            and policy.execution_mode_allowed(
                manager.laboratory
            ),
            "PRODUCTION_TRANSACTION_DISABLED",
        )

        self.manager = manager

        self.route = policy.route_for_target(
            target
        )

        self.key = trusted_public_key

        # Una unica transaccion por dispositivo.
        # Impide transacciones paralelas para
        # generaciones o plataformas diferentes.
        self.path = (
            manager.state
            / "transaction.json"
        )

        self.registry = (
            state.FirmwareReleaseState(
                manager,
                target,
            )
        )

    def require_context(self):

        self.manager.require_lock()

        storage.validate_directory(
            self.manager.state,
            private=True,
        )

    def publication(self, data):

        raw = b64decode(
            data["manifest_b64"],
            signature.MAX_MANIFEST_BYTES,
        )

        signed = b64decode(
            data["signature_b64"],
            signature.SIGNATURE_BYTES,
        )

        require(
            hashlib.sha256(raw).hexdigest()
            == data["manifest_sha256"],
            "TRANSACTION_MANIFEST_CHANGED",
        )

        publication = (
            manifest.authenticate_manifest(
                raw,
                signed,
                self.key,
                self.route.target,
            )
        )

        return transport.AuthenticatedRelease(
            publication,
            raw,
            signed,
        )

    def validate(self, data):

        require(
            type(data) is dict
            and set(data) == FIELDS,
            "INVALID_TRANSACTION_FIELDS",
        )

        require(
            type(data["schema"]) is int
            and data["schema"]
            == TRANSACTION_SCHEMA,
            "INVALID_TRANSACTION_SCHEMA",
        )

        require(
            validate_uuid(
                data["transaction_id"]
            )
            and validate_uuid(
                data["origin_boot_id"]
            ),
            "INVALID_TRANSACTION_ID",
        )

        require(
            data["generation"]
            == self.route.generation
            and data["target"]
            == self.route.target,
            "TRANSACTION_CONTEXT_MISMATCH",
        )

        require(
            type(data["phase"]) is str
            and data["phase"] in ALL_STATES,
            "INVALID_TRANSACTION_PHASE",
        )

        require(
            type(data["candidate"]) is str
            and CANDIDATE_PATTERN.fullmatch(
                data["candidate"]
            ) is not None,
            "INVALID_TRANSACTION_CANDIDATE",
        )

        for field in (
            "manifest_sha256",
            "kernel_sha256",
            "system_sha256",
        ):

            require(
                state.valid_sha256(data[field]),
                "INVALID_TRANSACTION_DIGEST",
            )

        require(
            type(data["reason"]) is str
            and REASON_PATTERN.fullmatch(
                data["reason"]
            ) is not None,
            "INVALID_TRANSACTION_REASON",
        )

        release = self.publication(data)

        require(
            release.publication.enabled is True,
            "TRANSACTION_RELEASE_DISABLED",
        )

        return data

    def read(self):

        self.require_context()

        require(
            os.path.lexists(self.path),
            "TRANSACTION_NOT_FOUND",
        )

        return self.validate(
            state.decode_state(
                state.read_private_file(
                    self.path
                )
            )
        )

    def require_current_release(
        self,
        release,
    ):

        current = self.registry.read()

        digest = hashlib.sha256(
            release.raw_manifest
        ).hexdigest()

        require(
            current["highest_sequence"]
            == release.publication.release_sequence
            and current["manifest_sha256"]
            == digest,
            "TRANSACTION_RELEASE_NOT_CURRENT",
        )

        require(
            not self.registry.package_blocked(
                release.publication.package.sha256
            ),
            "TRANSACTION_PACKAGE_BLOCKED",
        )

    def begin(
        self,
        path,
        release,
        boot_id,
        *,
        authorized=False,
    ):

        self.require_context()

        require(
            authorized is True,
            "TRANSACTION_NOT_AUTHORIZED",
        )

        require(
            not os.path.lexists(self.path),
            "TRANSACTION_ALREADY_EXISTS",
        )

        require(
            validate_uuid(boot_id),
            "INVALID_BOOT_ID",
        )

        require(
            isinstance(
                release,
                transport.AuthenticatedRelease,
            ),
            "AUTHENTICATED_RELEASE_REQUIRED",
        )

        publication, digest = (
            self.registry.authenticate(
                release,
                self.key,
            )
        )

        require(
            publication.enabled is True,
            "TRANSACTION_RELEASE_DISABLED",
        )

        self.require_current_release(release)

        path = self.manager.validate_candidate_path(
            path
        )

        validation = package.validate_package(
            path,
            publication,
        )

        data = {
            "schema": TRANSACTION_SCHEMA,
            "transaction_id": str(uuid.uuid4()),
            "generation": self.route.generation,
            "target": self.route.target,
            "phase": VERIFIED,
            "candidate": path.parent.name,
            "manifest_b64": b64encode(
                release.raw_manifest
            ),
            "signature_b64": b64encode(
                release.raw_signature
            ),
            "manifest_sha256": digest,
            "kernel_sha256":
                validation.kernel_sha256,
            "system_sha256":
                validation.system_sha256,
            "origin_boot_id": boot_id,
            "reason": "PACKAGE_VERIFIED",
        }

        self.validate(data)

        state.atomic_write_state(
            self.path,
            data,
            create=True,
        )

        return self.read()

    def advance(
        self,
        expected,
        destination,
        reason,
        *,
        authorized=False,
    ):

        self.require_context()

        require(
            authorized is True,
            "TRANSITION_NOT_AUTHORIZED",
        )

        current = self.read()

        require(
            current["phase"] == expected,
            "TRANSACTION_PHASE_CHANGED",
        )

        require(
            destination in TRANSITIONS.get(
                expected,
                frozenset(),
            ),
            "INVALID_TRANSACTION_TRANSITION",
        )

        # La publicacion puede haber sido revocada
        # mientras esperaba condiciones de instalacion.
        if destination == HANDOFF_INTENT:

            self.require_current_release(
                self.publication(current)
            )

            # El dispositivo puede haberse reiniciado
            # mientras el candidato estaba VERIFIED.
            # Registrar el arranque en el que realmente
            # se autoriza la entrega.
            current["origin_boot_id"] = read_boot_id()

        current["phase"] = destination
        current["reason"] = reason

        self.validate(current)

        state.atomic_write_state(
            self.path,
            current,
        )

        return self.read()

    def defer_rejected_user_reboot(self, expected, *, authorized=False):
        self.require_context()
        require(authorized is True, "TRANSITION_NOT_AUTHORIZED")
        current = self.read()
        require(
            current == expected
            and current["phase"] == REBOOT_PENDING
            and current["reason"] == "REBOOT_REQUEST_INTENT"
            and current["origin_boot_id"] == read_boot_id(),
            "INVALID_USER_REBOOT_REJECTION",
        )
        updated = dict(current, phase=STAGED, reason="USER_REBOOT_DEFERRED")
        self.validate(updated)
        state.atomic_write_state(self.path, updated)
        return self.read()

    def candidate_path(self, data):

        self.require_context()

        self.validate(data)

        release = self.publication(data)

        return (
            self.manager.workspace
            / data["candidate"]
            / release.publication.package.filename
        )

    def destination_path(self, data):

        self.require_context()

        self.validate(data)

        release = self.publication(data)

        return (
            self.manager.update_directory
            / release.publication.package.filename
        )
