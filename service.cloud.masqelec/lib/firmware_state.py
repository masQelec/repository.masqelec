# -*- coding: utf-8 -*-
"""Registro persistente de publicaciones KodiELEC.

Proteccion antirretroceso por generacion y plataforma.
No instala firmware, no ejecuta reinicios y no
modifica el directorio nativo de actualizaciones.
"""

import hashlib
import json
import os
import re
import stat
import tempfile

from pathlib import Path

from lib import firmware_policy as policy
from lib import firmware_manifest as manifest
from lib import firmware_storage as storage
from lib import firmware_transport as transport
from lib import firmware_package as package


STATE_SCHEMA = 1

MAX_STATE_BYTES = 256 * 1024
MAX_FAILED_PACKAGES = 1024

SHA256_PATTERN = re.compile(r"[0-9a-f]{64}")

STATE_FIELDS = frozenset({
    "schema",
    "generation",
    "target",
    "highest_sequence",
    "manifest_sha256",
    "failed_packages",
})


class FirmwareStateError(RuntimeError):
    """Estado persistente invalido o no disponible."""


def require(condition, code):

    if not condition:
        raise FirmwareStateError(code)


def valid_sha256(value):

    return (
        type(value) is str
        and SHA256_PATTERN.fullmatch(value)
        is not None
    )


def sync_file_directory(path):

    storage.sync_directory(Path(path).parent)


def unique_object(pairs):

    result = {}

    for name, value in pairs:

        require(
            name not in result,
            "DUPLICATE_STATE_FIELD",
        )

        result[name] = value

    return result


def invalid_constant(_):

    raise FirmwareStateError(
        "INVALID_STATE_CONSTANT"
    )


def encode_state(data):

    raw = (
        json.dumps(
            data,
            sort_keys=True,
            separators=(",", ":"),
            ensure_ascii=True,
            allow_nan=False,
        ).encode("ascii")
        + b"\n"
    )

    require(
        len(raw) <= MAX_STATE_BYTES,
        "STATE_SIZE_LIMIT_EXCEEDED",
    )

    return raw


def decode_state(raw):

    require(
        type(raw) is bytes
        and 0 < len(raw) <= MAX_STATE_BYTES,
        "INVALID_STATE_SIZE",
    )

    try:

        return json.loads(
            raw.decode("utf-8", "strict"),
            object_pairs_hook=unique_object,
            parse_constant=invalid_constant,
        )

    except FirmwareStateError:

        raise

    except (
        ValueError,
        UnicodeError,
        RecursionError,
    ):

        raise FirmwareStateError(
            "INVALID_STATE_JSON"
        ) from None


def read_private_file(path):

    path = Path(path)

    try:

        initial = path.lstat()

        require(
            stat.S_ISREG(initial.st_mode)
            and initial.st_uid == os.geteuid()
            and initial.st_nlink == 1
            and stat.S_IMODE(initial.st_mode)
            == 0o600,
            "UNSAFE_STATE_FILE",
        )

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
                package.file_identity(before)
                == package.file_identity(initial),
                "STATE_FILE_CHANGED",
            )

            require(
                0 < before.st_size
                <= MAX_STATE_BYTES,
                "INVALID_STATE_SIZE",
            )

            raw = stream.read(
                MAX_STATE_BYTES + 1
            )

            require(
                len(raw) == before.st_size
                and package.file_identity(
                    os.fstat(stream.fileno())
                )
                == package.file_identity(before)
                and package.file_identity(
                    path.lstat()
                )
                == package.file_identity(before),
                "STATE_FILE_CHANGED",
            )

            return raw

    except FirmwareStateError:

        raise

    except OSError:

        raise FirmwareStateError(
            "STATE_READ_FAILED"
        ) from None


def atomic_write_state(path, data, *, create=False):

    path = Path(path)

    storage.validate_directory(
        path.parent,
        private=True,
    )

    raw = encode_state(data)

    temporary = None

    try:

        fd, filename = tempfile.mkstemp(
            prefix=".firmware-state-",
            suffix=".tmp",
            dir=path.parent,
        )

        temporary = Path(filename)

        with os.fdopen(fd, "wb") as stream:

            os.fchmod(
                stream.fileno(),
                0o600,
            )

            stream.write(raw)

            stream.flush()

            os.fsync(
                stream.fileno()
            )

        if create:

            # No sobrescribir un registro existente.
            os.link(
                temporary,
                path,
                follow_symlinks=False,
            )

            temporary.unlink()

            temporary = None

        else:

            # No sustituir silenciosamente un registro
            # inexistente, corrupto o inseguro.
            read_private_file(path)

            os.replace(
                temporary,
                path,
            )

            temporary = None

        # No es best-effort. Si falla, la operacion
        # no puede autorizar una instalacion.
        sync_file_directory(path)

    except FirmwareStateError:

        raise

    except OSError:

        raise FirmwareStateError(
            "STATE_WRITE_FAILED"
        ) from None

    finally:

        if temporary is not None:

            try:

                temporary.unlink()

            except FileNotFoundError:

                pass

    require(
        read_private_file(path) == raw,
        "STATE_WRITE_VERIFICATION_FAILED",
    )


class FirmwareReleaseState:

    def __init__(
        self,
        manager,
        target,
    ):

        require(
            isinstance(
                manager,
                storage.FirmwareWorkspace,
            ),
            "INVALID_STATE_WORKSPACE",
        )

        # P332A permanece limitado al laboratorio.
        require(
            policy.execution_mode_allowed(
                manager.laboratory
            ),
            "PRODUCTION_STATE_NOT_IMPLEMENTED",
        )

        self.manager = manager

        self.route = policy.route_for_target(
            target
        )

        self.path = (
            manager.state
            / (
                "release-"
                + self.route.generation
                + "-"
                + self.route.target
                + ".json"
            )
        )

    def require_context(self):

        self.manager.require_lock()

        storage.validate_directory(
            self.manager.state,
            private=True,
        )

    def validate(self, data):

        require(
            type(data) is dict
            and set(data) == STATE_FIELDS,
            "INVALID_STATE_FIELDS",
        )

        require(
            type(data["schema"]) is int
            and data["schema"] == STATE_SCHEMA,
            "UNSUPPORTED_STATE_SCHEMA",
        )

        require(
            data["generation"]
            == self.route.generation
            and data["target"]
            == self.route.target,
            "STATE_CONTEXT_MISMATCH",
        )

        sequence = data["highest_sequence"]

        require(
            type(sequence) is int
            and 0 <= sequence
            <= manifest.MAX_RELEASE_SEQUENCE,
            "INVALID_STATE_SEQUENCE",
        )

        digest = data["manifest_sha256"]

        require(
            (
                sequence == 0
                and digest is None
            )
            or (
                sequence > 0
                and valid_sha256(digest)
            ),
            "INVALID_STATE_MANIFEST_DIGEST",
        )

        failures = data["failed_packages"]

        require(
            type(failures) is list
            and len(failures)
            <= MAX_FAILED_PACKAGES
            and all(
                valid_sha256(item)
                for item in failures
            ),
            "INVALID_FAILED_PACKAGES",
        )

        require(
            failures == sorted(set(failures)),
            "INVALID_FAILED_PACKAGES_ORDER",
        )

        require(
            sequence != 0
            or not failures,
            "INVALID_INITIAL_STATE",
        )

        return data

    def initialize(self, *, authorized=False):

        """Inicializacion explicita de laboratorio.

        No utilizar como recuperacion automatica
        de registros desaparecidos o corruptos.
        """

        self.require_context()

        require(
            authorized is True,
            "STATE_INITIALIZATION_NOT_AUTHORIZED",
        )

        if os.path.lexists(self.path):

            return self.read()

        data = {
            "schema": STATE_SCHEMA,
            "generation": self.route.generation,
            "target": self.route.target,
            "highest_sequence": 0,
            "manifest_sha256": None,
            "failed_packages": [],
        }

        self.validate(data)

        atomic_write_state(
            self.path,
            data,
            create=True,
        )

        return self.read()

    def read(self):

        self.require_context()

        require(
            os.path.lexists(self.path),
            "STATE_NOT_INITIALIZED",
        )

        return self.validate(
            decode_state(
                read_private_file(self.path)
            )
        )

    def write(self, data):

        self.require_context()

        self.read()

        self.validate(data)

        atomic_write_state(
            self.path,
            data,
        )

        return self.read()

    def authenticate(
        self,
        release,
        trusted_public_key,
    ):

        require(
            isinstance(
                release,
                transport.AuthenticatedRelease,
            ),
            "AUTHENTICATED_RELEASE_REQUIRED",
        )

        publication = manifest.authenticate_manifest(
            release.raw_manifest,
            release.raw_signature,
            trusted_public_key,
            self.route.target,
        )

        require(
            publication == release.publication,
            "RELEASE_CONTEXT_CHANGED",
        )

        digest = hashlib.sha256(
            release.raw_manifest
        ).hexdigest()

        return publication, digest

    def observe(
        self,
        release,
        trusted_public_key,
    ):

        """Registra una publicacion autenticada.

        Debe ejecutarse antes de evaluar enabled,
        version minima o necesidad de actualizar.
        """

        current = self.read()

        publication, digest = self.authenticate(
            release,
            trusted_public_key,
        )

        sequence = publication.release_sequence

        highest = current["highest_sequence"]

        require(
            sequence >= highest,
            "RELEASE_SEQUENCE_ROLLBACK",
        )

        if sequence == highest:

            require(
                digest
                == current["manifest_sha256"],
                "RELEASE_SEQUENCE_CONFLICT",
            )

            # Confirmar persistencia antes de
            # reutilizar una secuencia conocida.
            sync_file_directory(self.path)

            return "KNOWN_RELEASE"

        current["highest_sequence"] = sequence
        current["manifest_sha256"] = digest

        self.write(current)

        return "NEW_RELEASE"

    def package_blocked(self, sha256):

        require(
            valid_sha256(sha256),
            "INVALID_PACKAGE_DIGEST",
        )

        current = self.read()

        return (
            sha256
            in current["failed_packages"]
        )

    def record_failure(
        self,
        release,
        trusted_public_key,
        *,
        authorized=False,
    ):

        """Bloquea un paquete con instalacion fallida.

        No utilizar para fallos transitorios de red.
        El coordinador debera justificar el fallo
        mediante el diario de transacciones.
        """

        require(
            authorized is True,
            "FAILURE_RECORD_NOT_AUTHORIZED",
        )

        current = self.read()

        publication, digest = self.authenticate(
            release,
            trusted_public_key,
        )

        require(
            publication.release_sequence
            == current["highest_sequence"]
            and digest
            == current["manifest_sha256"],
            "FAILURE_RELEASE_NOT_CURRENT",
        )

        sha256 = publication.package.sha256

        failures = current["failed_packages"]

        if sha256 in failures:

            sync_file_directory(self.path)

            return "FAILURE_ALREADY_RECORDED"

        require(
            len(failures) < MAX_FAILED_PACKAGES,
            "FAILURE_HISTORY_FULL",
        )

        current["failed_packages"] = sorted(
            failures + [sha256]
        )

        self.write(current)

        return "FAILURE_RECORDED"
