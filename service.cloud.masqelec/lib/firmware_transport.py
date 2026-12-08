# -*- coding: utf-8 -*-
"""Transporte controlado de firmware KodiELEC.

No instala firmware ni modifica /storage/.update.
No sincroniza directorios ni elimina archivos remotos.

La clave publica debe proceder del addon director.
La autorizacion antirretroceso pertenece al
coordinador persistente, no al transporte.
"""

import os
import stat
import subprocess
import time

from dataclasses import dataclass
from pathlib import Path

from lib import firmware_policy as policy
from lib import firmware_github as github
from lib import firmware_candidates as candidates
from lib import firmware_manifest as manifest
from lib import firmware_signature as signature
from lib import firmware_package as package
from lib import firmware_storage as storage


RCLONE_BINARY = Path(
    "/storage/.config/rclone/rclone"
)

METADATA_TIMEOUT_SECONDS = 120
PACKAGE_TIMEOUT_SECONDS = 3600

CONNECT_TIMEOUT_SECONDS = 15
IO_TIMEOUT_SECONDS = 60

POLL_SECONDS = 0.25
TERMINATE_TIMEOUT_SECONDS = 5


class FirmwareTransportError(RuntimeError):
    """Transferencia no segura o no completada."""


@dataclass(frozen=True)
class AuthenticatedRelease:

    publication: manifest.FirmwareManifest
    raw_manifest: bytes
    raw_signature: bytes


@dataclass(frozen=True)
class DownloadedFirmware:

    path: Path
    publication: manifest.FirmwareManifest
    validation: package.PackageValidation


def require(condition, code):

    if not condition:
        raise FirmwareTransportError(code)


def cancelled(abort_requested):

    require(
        callable(abort_requested),
        "INVALID_ABORT_PROVIDER",
    )

    try:

        value = abort_requested()

    except Exception:

        raise FirmwareTransportError(
            "ABORT_PROVIDER_FAILED"
        ) from None

    require(
        type(value) is bool,
        "INVALID_ABORT_RESULT",
    )

    return value


def check_abort(abort_requested):

    require(
        not cancelled(abort_requested),
        "TRANSFER_CANCELLED",
    )


def remote_source(target, kind, publication=None):

    route = policy.route_for_target(target)

    if kind == "manifest":

        relative = route.manifest

    elif kind == "signature":

        relative = route.signature

    elif kind == "package":

        require(
            isinstance(
                publication,
                manifest.FirmwareManifest,
            )
            and publication.target == route.target
            and publication.device == route.device
            and publication.architecture
            == route.architecture
            and publication.kodi_generation
            == int(route.generation)
            and publication.enabled is True,
            "INVALID_PACKAGE_ROUTE_CONTEXT",
        )

        # La publicacion puede proceder de un objeto
        # construido manualmente. Revalidar su nombre.
        filename = publication.package.filename

        require(
            type(filename) is str
            and filename.isascii()
            and len(filename) <= 255
            and Path(filename).name == filename
            and "\\" not in filename
            and ":" not in filename
            and filename.startswith(
                "CoreELEC-"
                + route.target
                + "-"
                + publication.version
                + "-"
            )
            and filename.endswith(
                "_devel_"
                + publication.build
                + ".tar"
            )
            and all(
                char.isalnum()
                or char in "._-"
                for char in filename
            ),
            "INVALID_PACKAGE_ROUTE_FILENAME",
        )

        relative = (
            route.releases + "/" + filename
        )

    else:

        raise FirmwareTransportError(
            "UNKNOWN_REMOTE_RESOURCE"
        )

    return f"{route.remote}:{relative}"


def terminate_process(process):

    if process.poll() is not None:

        process.wait()

        return

    try:

        process.terminate()

    except ProcessLookupError:

        pass

    try:

        process.wait(
            timeout=TERMINATE_TIMEOUT_SECONDS
        )

    except subprocess.TimeoutExpired:

        try:

            process.kill()

        except ProcessLookupError:

            pass

        process.wait(
            timeout=TERMINATE_TIMEOUT_SECONDS
        )


def observed_file_size(path):

    if not os.path.lexists(path):

        return 0

    info = path.lstat()

    require(
        stat.S_ISREG(info.st_mode)
        and info.st_uid == os.geteuid()
        and info.st_nlink == 1,
        "UNSAFE_TRANSFER_FILE",
    )

    return info.st_size


def check_transfer_directory(directory, max_bytes):

    total = 0

    # Se utiliza un directorio dedicado por
    # transferencia. Contabiliza tambien archivos
    # parciales creados por versiones nuevas de rclone.
    for entry in directory.iterdir():

        total += observed_file_size(entry)

        require(
            total <= max_bytes,
            "TRANSFER_SIZE_LIMIT_EXCEEDED",
        )


def report_package_progress(callback, received, expected):
    """Best-effort UI observation; never authorizes or cancels a transfer."""
    if callback is None or expected is None:
        return
    try:
        if 0 <= received <= expected:
            callback(received, expected)
    except Exception:
        # A broken UI must not interrupt a verified transfer.
        pass


class ProcessTransport:
    """Supervisor comun de transferencias."""

    FAILURE_CODE = "PROCESS_TRANSFER_FAILED"

    def transfer_command(
        self, source, destination, max_bytes
    ):

        return self.command(
            source, destination
        )

    def transfer(
        self,
        source,
        destination,
        *,
        max_bytes,
        timeout_seconds,
        abort_requested,
        exact_bytes=None,
    ):

        destination = Path(destination)

        require(
            type(max_bytes) is int
            and max_bytes > 0
            and type(timeout_seconds) is int
            and timeout_seconds > 0,
            "INVALID_TRANSFER_LIMITS",
        )

        if exact_bytes is not None:

            require(
                type(exact_bytes) is int
                and 0 < exact_bytes <= max_bytes,
                "INVALID_EXACT_TRANSFER_SIZE",
            )

        directory = storage.validate_directory(
            destination.parent,
            private=True,
        )

        require(
            not any(directory.iterdir()),
            "TRANSFER_DIRECTORY_NOT_EMPTY",
        )

        if not self.laboratory:

            require(
                destination.is_relative_to(
                    storage.PRODUCTION_ROOT
                    / "workspace"
                ),
                "INVALID_TRANSFER_DESTINATION",
            )

        started = time.monotonic()

        process = None
        failure = None

        try:

            # Include cancellation before Popen in
            # the transfer termination evidence.
            check_abort(abort_requested)

            require(
                policy.execution_mode_allowed(
                    self.laboratory
                ),
                "FIRMWARE_RUNTIME_DISABLED",
            )

            process = subprocess.Popen(
                self.transfer_command(
                    source, destination, max_bytes
                ),
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                shell=False,
                close_fds=True,
                umask=0o077,
            )

            while True:

                check_abort(abort_requested)

                require(
                    time.monotonic() - started
                    < timeout_seconds,
                    "TRANSFER_TIMEOUT",
                )

                check_transfer_directory(
                    directory, max_bytes
                )

                if exact_bytes is not None:
                    report_package_progress(
                        getattr(self, "package_progress", None),
                        observed_file_size(destination),
                        exact_bytes,
                    )

                status = process.poll()

                if status is not None:

                    require(
                        status == 0,
                        self.FAILURE_CODE,
                    )

                    break

                time.sleep(POLL_SECONDS)

            check_abort(abort_requested)

            check_transfer_directory(
                directory, max_bytes
            )

            require(
                set(directory.iterdir())
                == {destination},
                "UNEXPECTED_TRANSFER_OUTPUT",
            )

            size = observed_file_size(destination)

            require(
                0 < size <= max_bytes,
                "INVALID_TRANSFER_SIZE",
            )

            if exact_bytes is not None:

                require(
                    size == exact_bytes,
                    "TRANSFER_SIZE_MISMATCH",
                )

            fd = os.open(
                destination,
                os.O_RDONLY
                | os.O_NOFOLLOW
                | os.O_NONBLOCK,
            )

            try:

                info = os.fstat(fd)

                require(
                    stat.S_ISREG(info.st_mode)
                    and info.st_uid == os.geteuid()
                    and info.st_nlink == 1
                    and info.st_size == size
                    and package.file_identity(info)
                    == package.file_identity(
                        destination.lstat()
                    ),
                    "TRANSFER_FILE_CHANGED",
                )

                os.fchmod(fd, 0o600)
                os.fsync(fd)

            finally:

                os.close(fd)

            storage.sync_directory(directory)

            return destination

        except OSError:

            failure = FirmwareTransportError(
                "TRANSFER_IO_ERROR"
            )

            raise failure from None

        except FirmwareTransportError as error:

            failure = error

            raise

        finally:

            if process is not None:

                terminate_process(process)

            if failure is not None:

                # Si terminate_process lanza una excepcion,
                # nunca se alcanza esta confirmacion.
                failure.transfer_stopped = (
                    process is None
                    or process.poll() is not None
                )

                failure.transfer_destination = destination


class RcloneTransport(ProcessTransport):
    """Adaptador exclusivo de laboratorio."""

    FAILURE_CODE = "RCLONE_TRANSFER_FAILED"

    def __init__(
        self,
        *,
        binary=RCLONE_BINARY,
        config=None,
        laboratory=False,
    ):

        self.binary = Path(binary)

        self.config = (
            None if config is None
            else Path(config)
        )

        self.laboratory = laboratory

        require(
            type(laboratory) is bool,
            "INVALID_EXECUTION_MODE",
        )

        if not laboratory:

            require(
                policy.RUNTIME_ENABLED is True,
                "FIRMWARE_RUNTIME_DISABLED",
            )

            require(
                False,
                "LEGACY_RCLONE_PRODUCTION_DISABLED",
            )

        require(
            self.binary.is_absolute(),
            "RCLONE_BINARY_NOT_ABSOLUTE",
        )

        if self.config is not None:

            require(
                self.config.is_absolute(),
                "RCLONE_CONFIG_NOT_ABSOLUTE",
            )

    def command(self, source, destination):

        arguments = [
            str(self.binary),
            "copyto",
            source,
            str(destination),
            "--retries", "1",
            "--low-level-retries", "1",
            "--contimeout",
            f"{CONNECT_TIMEOUT_SECONDS}s",
            "--timeout",
            f"{IO_TIMEOUT_SECONDS}s",
            "--transfers", "1",
            "--checkers", "1",
        ]

        if self.config is not None:

            arguments.extend([
                "--config", str(self.config)
            ])

        return arguments






PYTHON_BINARY = Path("/usr/bin/python3")

HTTPS_DOWNLOADER = (
    Path(__file__).resolve().parent
    / "firmware_https_download.py"
)


class GitHubTransport(ProcessTransport):
    """Supervisor existente con descargador HTTPS acotado."""

    FAILURE_CODE = "HTTPS_TRANSFER_FAILED"

    def __init__(
        self,
        *,
        binary=PYTHON_BINARY,
        laboratory=False,
    ):

        self.binary = Path(binary)
        self.laboratory = laboratory

        require(
            policy.execution_mode_allowed(
                laboratory
            ),
            "FIRMWARE_RUNTIME_DISABLED",
        )

        require(
            self.binary.is_absolute(),
            "PYTHON_BINARY_NOT_ABSOLUTE",
        )

        if not laboratory:

            require(
                self.binary == PYTHON_BINARY,
                "INVALID_PRODUCTION_PYTHON_BINARY",
            )

    def command(self, source, destination):

        raise FirmwareTransportError(
            "EXPLICIT_DOWNLOAD_LIMIT_REQUIRED"
        )

    def transfer_command(
        self, source, destination, max_bytes
    ):

        require(
            github.valid_source(source),
            "UNAUTHORIZED_GITHUB_SOURCE",
        )

        require(
            type(max_bytes) is int
            and 0 < max_bytes < 2 * 1024**3,
            "INVALID_GITHUB_DOWNLOAD_LIMIT",
        )

        return [
            str(self.binary),

            # Python aislado: no PYTHONPATH ni paquetes
            # de usuario para este proceso.
            "-I",

            str(HTTPS_DOWNLOADER),

            source,
            str(destination),
            str(max_bytes),
        ]



def new_transfer_directory(
    manager, transport
):

    require(
        manager.laboratory
        == transport.laboratory,
        "TRANSPORT_WORKSPACE_MODE_MISMATCH",
    )

    manager.require_lock()

    return manager.new_candidate()


def read_metadata(path, limit):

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
            and info.st_uid == os.geteuid()
            and info.st_nlink == 1
            and 0 < info.st_size <= limit,
            "INVALID_METADATA_FILE",
        )

        raw = stream.read(limit + 1)

        require(
            len(raw) == info.st_size
            and len(raw) <= limit,
            "METADATA_SIZE_MISMATCH",
        )

        require(
            package.file_identity(info)
            == package.file_identity(
                os.fstat(stream.fileno())
            ),
            "METADATA_CHANGED",
        )

        return raw



def discard_known_failed_transfer(
    registry,
    directory,
    destination,
    error,
):

    if not (
        isinstance(error, FirmwareTransportError)
        and getattr(
            error,
            "transfer_stopped",
            False,
        ) is True
        and getattr(
            error,
            "transfer_destination",
            None,
        ) == destination
    ):

        return False

    try:

        return (
            registry.discard_stopped_transfer(
                directory.name,
                destination,
                authorized=True,
            ) == "CANDIDATE_REMOVED"
        )

    except (OSError, RuntimeError, ValueError):

        # No convertir un fallo de limpieza
        # en autorizacion para eliminar mas archivos.
        return False


def registered_transfer(
    registry,
    transport,
    kind,
    filename,
    source,
    **limits,
):

    check_abort(limits["abort_requested"])

    directory = registry.create(
        kind, filename
    )

    destination = directory / filename

    try:

        path = transport.transfer(
            source,
            destination,
            **limits,
        )

    except FirmwareTransportError as error:

        # No aceptar evidencia de un proveedor
        # arbitrario o una subclase no verificada.
        if type(transport) in (
            RcloneTransport,
            GitHubTransport,
        ):

            discard_known_failed_transfer(
                registry,
                directory,
                destination,
                error,
            )

        raise

    registry.mark_ready(directory.name)

    return path


def discard_ready_candidate(registry, path):

    try:

        registry.mark_disposable(
            path.parent.name,
            authorized=True,
        )

        return (
            registry.cleanup(
                path.parent.name,
                authorized=True,
            ) == "CANDIDATE_REMOVED"
        )

    except (OSError, RuntimeError, ValueError):

        return False


def fetch_metadata(
    registry,
    transport,
    kind,
    filename,
    source,
    *,
    maximum,
    exact_bytes=None,
    abort_requested,
):

    check_abort(abort_requested)

    path = registered_transfer(
        registry,
        transport,
        kind,
        filename,
        source,
        max_bytes=maximum,
        exact_bytes=exact_bytes,
        timeout_seconds=METADATA_TIMEOUT_SECONDS,
        abort_requested=abort_requested,
    )

    try:

        return read_metadata(
            path, maximum
        )

    finally:

        discard_ready_candidate(
            registry, path
        )



def fetch_release(
    manager,
    transport,
    target,
    trusted_public_key,
    *,
    abort_requested,
):

    manager.require_lock()

    check_abort(abort_requested)

    manifest_source = remote_source(
        target, "manifest"
    )

    signature_source = remote_source(
        target, "signature"
    )

    require(
        manager.laboratory == transport.laboratory,
        "TRANSPORT_WORKSPACE_MODE_MISMATCH",
    )

    registry = candidates.CandidateRegistry(manager)

    registry.cleanup_inactive()

    if type(transport) is GitHubTransport:

        raw_publication = fetch_metadata(
            registry,
            transport,
            "manifest",
            policy.MANIFEST_NAME,
            github.publication_url(target),
            maximum=github.MAX_PUBLICATION_BYTES,
            abort_requested=abort_requested,
        )

        try:

            raw_manifest, raw_signature = (
                github.decode_publication(
                    raw_publication
                )
            )

        except github.FirmwareGitHubError:

            raise FirmwareTransportError(
                "INVALID_GITHUB_PUBLICATION"
            ) from None

        check_abort(abort_requested)

        publication = manifest.authenticate_manifest(
            raw_manifest,
            raw_signature,
            trusted_public_key,
            target,
        )

        return AuthenticatedRelease(
            publication=publication,
            raw_manifest=raw_manifest,
            raw_signature=raw_signature,
        )

    # Transporte heredado, exclusivamente laboratorio.
    # Descargar secuencialmente. Los metadatos
    # se conservan en memoria, no en dos candidatos.

    raw_manifest = fetch_metadata(
        registry,
        transport,
        "manifest",
        policy.MANIFEST_NAME,
        manifest_source,
        maximum=signature.MAX_MANIFEST_BYTES,
        abort_requested=abort_requested,
    )

    raw_signature = fetch_metadata(
        registry,
        transport,
        "signature",
        policy.SIGNATURE_NAME,
        signature_source,
        maximum=signature.SIGNATURE_BYTES,
        exact_bytes=signature.SIGNATURE_BYTES,
        abort_requested=abort_requested,
    )

    check_abort(abort_requested)

    publication = manifest.authenticate_manifest(
        raw_manifest,
        raw_signature,
        trusted_public_key,
        target,
    )

    return AuthenticatedRelease(
        publication=publication,
        raw_manifest=raw_manifest,
        raw_signature=raw_signature,
    )



def download_package(
    manager,
    transport,
    release,
    trusted_public_key,
    local_identity,
    addon_version,
    *,
    authorized=False,
    abort_requested,
):

    manager.require_lock()

    require(
        authorized is True,
        "FIRMWARE_DOWNLOAD_NOT_AUTHORIZED",
    )

    require(
        isinstance(release, AuthenticatedRelease),
        "AUTHENTICATED_RELEASE_REQUIRED",
    )

    check_abort(abort_requested)

    # No confiar exclusivamente en el tipo del
    # objeto. Repetir autenticacion antes de descargar.
    publication = manifest.authenticate_manifest(
        release.raw_manifest,
        release.raw_signature,
        trusted_public_key,
        release.publication.target,
    )

    require(
        publication == release.publication,
        "RELEASE_CONTEXT_CHANGED",
    )

    decision = manifest.evaluate_release(
        publication,
        local_identity,
        addon_version,
    )

    require(
        decision == "UPDATE_AVAILABLE",
        decision,
    )

    space = storage.check_storage_space(
        storage.available_bytes(
            manager.workspace
        ),
        publication.package.size_bytes,
        publication.package.extracted_bytes,
    )

    require(
        space.allowed,
        "INSUFFICIENT_STORAGE_SPACE",
    )

    if type(transport) is GitHubTransport:

        source = github.package_url(
            publication
        )

    else:

        source = remote_source(
            publication.target,
            "package",
            publication,
        )

    require(
        manager.laboratory == transport.laboratory,
        "TRANSPORT_WORKSPACE_MODE_MISMATCH",
    )

    registry = candidates.CandidateRegistry(manager)

    path = registered_transfer(
        registry,
        transport,
        "package",
        publication.package.filename,
        source,
        max_bytes=publication.package.size_bytes,
        exact_bytes=publication.package.size_bytes,
        timeout_seconds=PACKAGE_TIMEOUT_SECONDS,
        abort_requested=abort_requested,
    )

    manager.validate_candidate_path(path)

    check_abort(abort_requested)

    try:

        validation = package.validate_package(
            path, publication
        )

    except package.FirmwarePackageError:

        # Solo descargas propias recien completadas.
        # Nunca candidatos desconocidos o reutilizados.
        discard_ready_candidate(
            registry, path
        )

        raise

    check_abort(abort_requested)

    return DownloadedFirmware(
        path=path,
        publication=publication,
        validation=validation,
    )
