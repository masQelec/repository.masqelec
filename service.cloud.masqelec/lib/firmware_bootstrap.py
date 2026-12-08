# -*- coding: utf-8 -*-
"""Inicializacion persistente de confianza.

La publicacion inicial debe proceder del addon
director y estar firmada con su clave de confianza.
"""

import hashlib
import os
import stat

from pathlib import Path

from lib import firmware_manifest as manifest
from lib import firmware_policy as policy
from lib import firmware_signature as signature
from lib import firmware_state as state
from lib import firmware_transaction as tx
from lib import firmware_transport as transport
from lib import firmware_trust as trust


BOOTSTRAP_SCHEMA = 1

BOOTSTRAP_DIRECTORY = (
    trust.TRUST_DIRECTORY / "bootstrap"
)

# Huellas de las publicaciones iniciales.
# Se incorporan durante la preparacion
# de las publicaciones definitivas.

BOOTSTRAP_SHA256 = {
    'Amlogic-ne.aarch64': '098dcc50ef3e484fcfc8cfa635080ea09dfafad006cf159beb17152d5fda0918',
    'Amlogic-ng.arm': '7df662ecf412220340b2421b23ba2c52627b7c0b9b51b3790c38e1dd813ebbf7',
}


class FirmwareBootstrapError(RuntimeError):
    """Inicializacion no autorizada o inconsistente."""


def require(condition, code):

    if not condition:

        raise FirmwareBootstrapError(code)


def read_resource(path, maximum):

    path = Path(path)

    require(
        path.is_absolute()
        and path.resolve() == path,
        "UNSAFE_BOOTSTRAP_RESOURCE",
    )

    fd = os.open(
        path,
        os.O_RDONLY
        | os.O_NOFOLLOW
        | os.O_NONBLOCK,
    )

    with os.fdopen(fd, "rb") as stream:

        info = os.fstat(stream.fileno())

        require(
            stat.S_ISREG(info.st_mode)
            and info.st_nlink == 1
            and info.st_mode & 0o022 == 0
            and 0 < info.st_size <= maximum,
            "INVALID_BOOTSTRAP_RESOURCE",
        )

        raw = stream.read(maximum + 1)

        after = os.fstat(stream.fileno())
        current = path.lstat()

        def identity(item):

            return (
                item.st_dev,
                item.st_ino,
                item.st_size,
                item.st_mtime_ns,
                item.st_ctime_ns,
            )

        require(
            identity(info)
            == identity(after)
            == identity(current),
            "BOOTSTRAP_RESOURCE_CHANGED",
        )

        require(
            len(raw) == info.st_size,
            "BOOTSTRAP_RESOURCE_SIZE_CHANGED",
        )

    return raw


def load_bootstrap(target, trusted_public_key):

    route = policy.route_for_target(target)

    expected = BOOTSTRAP_SHA256.get(
        route.target
    )

    require(
        state.valid_sha256(expected),
        "BOOTSTRAP_NOT_CONFIGURED",
    )

    directory = (
        BOOTSTRAP_DIRECTORY / route.target
    )

    raw = read_resource(
        directory / "manifest.json",
        signature.MAX_MANIFEST_BYTES,
    )

    signed = read_resource(
        directory / "manifest.sig",
        signature.SIGNATURE_BYTES,
    )

    require(
        hashlib.sha256(raw).hexdigest()
        == expected,
        "BOOTSTRAP_MANIFEST_DIGEST_MISMATCH",
    )

    publication = manifest.authenticate_manifest(
        raw,
        signed,
        trusted_public_key,
        route.target,
    )

    return transport.AuthenticatedRelease(
        publication,
        raw,
        signed,
    )


class FirmwareBootstrap:

    def __init__(self, journal):

        require(
            isinstance(
                journal,
                tx.FirmwareTransaction,
            )
            and policy.execution_mode_allowed(
                journal.manager.laboratory
            ),
            "INVALID_BOOTSTRAP_CONTEXT",
        )

        self.journal = journal
        self.manager = journal.manager
        self.registry = journal.registry

        self.marker = (
            self.manager.state
            / (
                "bootstrap-"
                + journal.route.generation
                + "-"
                + journal.route.target
                + ".json"
            )
        )

    def marker_data(self, publication, digest):

        return {
            "schema": BOOTSTRAP_SCHEMA,
            "generation": (
                self.journal.route.generation
            ),
            "target": self.journal.route.target,
            "minimum_sequence": (
                publication.release_sequence
            ),
            "manifest_sha256": digest,
        }

    def validate_marker(self, data):

        require(
            type(data) is dict
            and set(data) == {
                "schema",
                "generation",
                "target",
                "minimum_sequence",
                "manifest_sha256",
            },
            "INVALID_BOOTSTRAP_MARKER",
        )

        require(
            type(data["schema"]) is int
            and data["schema"] == BOOTSTRAP_SCHEMA
            and data["generation"]
            == self.journal.route.generation
            and data["target"]
            == self.journal.route.target,
            "BOOTSTRAP_MARKER_CONTEXT_MISMATCH",
        )

        require(
            type(data["minimum_sequence"]) is int
            and 0 < data["minimum_sequence"]
            <= manifest.MAX_RELEASE_SEQUENCE
            and state.valid_sha256(
                data["manifest_sha256"]
            ),
            "INVALID_BOOTSTRAP_MARKER_IDENTITY",
        )

        return data

    def initialize(self, release, *, authorized=False):

        self.manager.require_lock()

        require(
            authorized is True,
            "BOOTSTRAP_NOT_AUTHORIZED",
        )

        publication, digest = (
            self.registry.authenticate(
                release,
                self.journal.key,
            )
        )

        expected = self.marker_data(
            publication, digest
        )

        marker_exists = os.path.lexists(
            self.marker
        )

        registry_exists = os.path.lexists(
            self.registry.path
        )

        if marker_exists or registry_exists:

            require(
                marker_exists and registry_exists,
                "BOOTSTRAP_PARTIAL_STATE",
            )

            observed = self.validate_marker(
                state.decode_state(
                    state.read_private_file(
                        self.marker
                    )
                )
            )

            current = self.registry.read()

            sequence = current["highest_sequence"]

            require(
                sequence
                >= observed["minimum_sequence"],
                "BOOTSTRAP_REGISTRY_ROLLBACK",
            )

            if sequence == observed["minimum_sequence"]:

                require(
                    current["manifest_sha256"]
                    == observed["manifest_sha256"],
                    "BOOTSTRAP_REGISTRY_CONFLICT",
                )

            require(
                sequence
                >= expected["minimum_sequence"],
                "BOOTSTRAP_DIRECTOR_FLOOR_NOT_MET",
            )

            if sequence == expected["minimum_sequence"]:

                require(
                    current["manifest_sha256"]
                    == expected["manifest_sha256"],
                    "BOOTSTRAP_DIRECTOR_CONFLICT",
                )

            return current

        # No inicializar si existen evidencias
        # de una ejecucion anterior.

        require(
            not os.path.lexists(
                self.journal.path
            ),
            "BOOTSTRAP_EXISTING_TRANSACTION",
        )

        require(
            not any(
                self.manager.state.iterdir()
            ),
            "BOOTSTRAP_EXISTING_STATE",
        )

        require(
            not any(
                self.manager.workspace.iterdir()
            ),
            "BOOTSTRAP_EXISTING_WORKSPACE",
        )

        self.manager.require_empty_update_directory()

        data = {
            "schema": state.STATE_SCHEMA,
            "generation": (
                self.journal.route.generation
            ),
            "target": self.journal.route.target,
            "highest_sequence": (
                publication.release_sequence
            ),
            "manifest_sha256": digest,
            "failed_packages": [],
        }

        self.registry.validate(data)

        # Escribir primero el marcador.
        # Una interrupcion entre ambas escrituras
        # deja un estado bloqueado, no reinicializable.

        state.atomic_write_state(
            self.marker,
            expected,
            create=True,
        )

        state.atomic_write_state(
            self.registry.path,
            data,
            create=True,
        )

        return self.registry.read()
