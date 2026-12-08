# -*- coding: utf-8 -*-
"""Verificacion posterior al arranque de firmware.

P334B: exclusivamente laboratorio.
No cambia el diario, no instala y no reinicia.
"""

import hashlib
import hmac
import os
import re
import stat

from dataclasses import dataclass
from pathlib import Path

from lib import firmware_package as package
from lib import firmware_policy as policy
from lib import firmware_recovery as recovery
from lib import firmware_recovery_io as recovery_io
from lib import firmware_storage as storage
from lib import firmware_transaction as tx
from lib import firmware_version as version


WAITING_REBOOT = "WAITING_REBOOT"
WAITING_VERIFICATION = "WAITING_VERIFICATION"
WAITING_SERVICE_HEALTH = "WAITING_SERVICE_HEALTH"

COMPLETED = "COMPLETED"
FAILED = "FAILED"
BLOCKED = "BLOCKED"

MATCH = "MATCH"
MISMATCH = "MISMATCH"
UNKNOWN = "UNKNOWN"

CHUNK_BYTES = 1024 * 1024

BUILD_ID_PATTERN = re.compile(
    r"[0-9a-f]{40}"
)

POST_BOOT_PHASES = frozenset({
    tx.HANDOFF_INTENT,
    tx.STAGED,
    tx.REBOOT_PENDING,
    tx.POST_BOOT_VERIFY,
})


class FirmwarePostBootError(RuntimeError):
    """Contexto de verificacion incorrecto."""


@dataclass(frozen=True)
class PostBootResult:

    status: str
    reason: str


@dataclass(frozen=True)
class InstalledIdentity:

    distribution: str
    target: str
    device: str
    libreelec_arch: str

    version_id: str
    version_text: str
    build_id: str


@dataclass(frozen=True)
class ComponentEvidence:

    status: str
    reason: str
    sha256: str | None = None


def require(condition, code):

    if not condition:

        raise FirmwarePostBootError(code)


def component_evidence(
    path,
    expected_size,
    expected_sha256,
):

    """Lee un componente sin modificarlo.

    Solo una discrepancia estable y acreditada
    puede clasificarse como MISMATCH.

    Errores de lectura o cambios concurrentes
    se clasifican como UNKNOWN.
    """

    require(
        type(expected_size) is int
        and expected_size > 0
        and type(expected_sha256) is str
        and re.fullmatch(
            r"[0-9a-f]{64}",
            expected_sha256,
        ) is not None,
        "INVALID_COMPONENT_REFERENCE",
    )

    path = Path(path)

    try:

        before = path.lstat()

        if not (
            stat.S_ISREG(before.st_mode)
            and before.st_nlink == 1
        ):

            return ComponentEvidence(
                UNKNOWN,
                "UNSAFE_COMPONENT_FILE",
            )

        identity = package.file_identity(
            before
        )

        fd = os.open(
            path,
            os.O_RDONLY
            | os.O_NOFOLLOW
            | os.O_NONBLOCK,
        )

        with os.fdopen(fd, "rb") as stream:

            opened = os.fstat(
                stream.fileno()
            )

            if package.file_identity(
                opened
            ) != identity:

                return ComponentEvidence(
                    UNKNOWN,
                    "COMPONENT_CHANGED",
                )

            if opened.st_size != expected_size:

                if (
                    package.file_identity(
                        os.fstat(stream.fileno())
                    ) != identity
                    or package.file_identity(
                        path.lstat()
                    ) != identity
                ):

                    return ComponentEvidence(
                        UNKNOWN,
                        "COMPONENT_CHANGED",
                    )

                return ComponentEvidence(
                    MISMATCH,
                    "COMPONENT_SIZE_MISMATCH",
                )

            digest = hashlib.sha256()

            remaining = expected_size

            while remaining:

                chunk = stream.read(
                    min(
                        CHUNK_BYTES,
                        remaining,
                    )
                )

                if not chunk:

                    return ComponentEvidence(
                        UNKNOWN,
                        "COMPONENT_SHORT_READ",
                    )

                digest.update(chunk)

                remaining -= len(chunk)

            if stream.read(1):

                return ComponentEvidence(
                    UNKNOWN,
                    "COMPONENT_SIZE_CHANGED",
                )

            after = os.fstat(
                stream.fileno()
            )

            current = path.lstat()

            if not (
                package.file_identity(after)
                == identity
                and package.file_identity(current)
                == identity
            ):

                return ComponentEvidence(
                    UNKNOWN,
                    "COMPONENT_CHANGED",
                )

        actual = digest.hexdigest()

        if not hmac.compare_digest(
            actual,
            expected_sha256,
        ):

            return ComponentEvidence(
                MISMATCH,
                "COMPONENT_SHA256_MISMATCH",
                actual,
            )

        return ComponentEvidence(
            MATCH,
            "COMPONENT_VERIFIED",
            actual,
        )

    except OSError:

        return ComponentEvidence(
            UNKNOWN,
            "COMPONENT_READ_FAILED",
        )


def evaluate_identity(
    installed,
    publication,
):

    if not isinstance(
        installed,
        InstalledIdentity,
    ):

        return PostBootResult(
            WAITING_VERIFICATION,
            "INSTALLED_IDENTITY_UNAVAILABLE",
        )

    for value in (
        installed.distribution,
        installed.target,
        installed.device,
        installed.libreelec_arch,
        installed.version_id,
        installed.version_text,
        installed.build_id,
    ):

        if (
            type(value) is not str
            or not value
            or len(value) > 256
        ):

            return PostBootResult(
                WAITING_VERIFICATION,
                "INVALID_INSTALLED_IDENTITY",
            )

    if not BUILD_ID_PATTERN.fullmatch(
        installed.build_id
    ):

        return PostBootResult(
            WAITING_VERIFICATION,
            "INVALID_INSTALLED_BUILD_ID",
        )

    try:

        observed = (
            version.identity_from_os_release(
                installed.version_id,
                installed.version_text,
            )
        )

    except ValueError:

        return PostBootResult(
            WAITING_VERIFICATION,
            "INVALID_INSTALLED_VERSION",
        )

    if installed.distribution != "coreelec":

        return PostBootResult(
            BLOCKED,
            "UNEXPECTED_DISTRIBUTION",
        )

    if not (
        installed.target
        == installed.libreelec_arch
    ):

        return PostBootResult(
            BLOCKED,
            "INSTALLED_ARCHITECTURE_CONFLICT",
        )

    if (
        installed.target != publication.target
        or installed.device != publication.device
    ):

        return PostBootResult(
            FAILED,
            "INSTALLED_PLATFORM_MISMATCH",
        )

    if (
        version.parse_version(observed.version)
        != version.parse_version(publication.version)
    ):

        return PostBootResult(
            FAILED,
            "INSTALLED_VERSION_MISMATCH",
        )

    if observed.build is None:

        return PostBootResult(
            WAITING_VERIFICATION,
            "INSTALLED_BUILD_UNKNOWN",
        )

    if observed.build != publication.build:

        return PostBootResult(
            FAILED,
            "INSTALLED_BUILD_MISMATCH",
        )

    if installed.build_id != publication.build_id:

        return PostBootResult(
            FAILED,
            "INSTALLED_BUILD_ID_MISMATCH",
        )

    return PostBootResult(
        COMPLETED,
        "INSTALLED_IDENTITY_VERIFIED",
    )


class FirmwarePostBoot:

    def __init__(
        self,
        journal,
        *,
        kernel_path,
        system_path,
        identity_provider,
        health_provider,
    ):

        require(
            isinstance(
                journal,
                tx.FirmwareTransaction,
            )
            and policy.execution_mode_allowed(
                journal.manager.laboratory
            ),
            "PRODUCTION_POST_BOOT_DISABLED",
        )

        self.journal = journal
        self.manager = journal.manager

        self.kernel_path = Path(kernel_path)
        self.system_path = Path(system_path)

        if self.manager.laboratory:

            base = self.manager.root.parent

            for path in (
                self.kernel_path,
                self.system_path,
            ):

                require(
                    path.is_absolute()
                    and path.resolve() == path
                    and path.is_relative_to(base)
                    and not path.is_relative_to(
                        self.manager.root
                    )
                    and not path.is_relative_to(
                        self.manager.update_directory
                    ),
                    "INVALID_LAB_COMPONENT_PATH",
                )

            require(
                self.kernel_path
                != self.system_path,
                "DUPLICATED_COMPONENT_PATH",
            )

        else:

            require(
                self.kernel_path
                == Path("/flash/kernel.img")
                and self.system_path
                == Path("/flash/SYSTEM"),
                "INVALID_PRODUCTION_COMPONENT_PATHS",
            )

        self.identity_provider = identity_provider
        self.health_provider = health_provider

        self.io = recovery_io.RecoveryIO(
            journal
        )

    def verify(
        self,
        *,
        authorized=False,
    ):

        require(
            authorized is True,
            "POST_BOOT_NOT_AUTHORIZED",
        )

        self.manager.require_lock()

        data = self.journal.read()

        require(
            data["phase"] in POST_BOOT_PHASES,
            "INVALID_POST_BOOT_PHASE",
        )

        try:

            observed = self.io.observe()

        except (OSError, RuntimeError):

            return PostBootResult(
                WAITING_VERIFICATION,
                "RECOVERY_OBSERVATION_UNAVAILABLE",
            )

        decision = recovery.recover_decision(
            observed
        )

        if decision.startswith("BLOCK_"):

            return PostBootResult(
                BLOCKED,
                decision,
            )

        if (
            observed.origin_boot_id
            == observed.current_boot_id
        ):

            return PostBootResult(
                WAITING_REBOOT,
                "SYSTEM_BOOT_UNCHANGED",
            )

        if (
            decision
            != "POST_BOOT_VERIFICATION_REQUIRED"
        ):

            return PostBootResult(
                BLOCKED,
                "INVALID_POST_BOOT_CONTEXT",
            )

        release = self.journal.publication(
            data
        )

        publication = release.publication

        try:

            installed = self.identity_provider()

        except Exception:

            return PostBootResult(
                WAITING_VERIFICATION,
                "INSTALLED_IDENTITY_UNAVAILABLE",
            )

        identity = evaluate_identity(
            installed,
            publication,
        )

        if identity.status != COMPLETED:

            return identity

        components = (
            (
                "KERNEL",
                self.kernel_path,
                publication.package.kernel_bytes,
                data["kernel_sha256"],
            ),
            (
                "SYSTEM",
                self.system_path,
                publication.package.system_bytes,
                data["system_sha256"],
            ),
        )

        for name, path, size, digest in components:

            evidence = component_evidence(
                path,
                size,
                digest,
            )

            if evidence.status == UNKNOWN:

                return PostBootResult(
                    WAITING_VERIFICATION,
                    name + "_" + evidence.reason,
                )

            if evidence.status == MISMATCH:

                return PostBootResult(
                    FAILED,
                    name + "_" + evidence.reason,
                )

        try:

            healthy = self.health_provider(
                publication
            )

        except Exception:

            healthy = None

        if healthy is not True:

            return PostBootResult(
                WAITING_SERVICE_HEALTH,
                "ESSENTIAL_SERVICES_NOT_READY",
            )

        # Revalidar contexto antes de comunicar
        # una instalacion satisfactoria.

        self.manager.require_lock()

        require(
            self.journal.read() == data,
            "POST_BOOT_TRANSACTION_CHANGED",
        )

        try:

            if (
                tx.read_boot_id()
                != observed.current_boot_id
            ):

                return PostBootResult(
                    BLOCKED,
                    "POST_BOOT_CONTEXT_CHANGED",
                )

            self.manager.require_empty_update_directory()

            if self.identity_provider() != installed:

                return PostBootResult(
                    WAITING_VERIFICATION,
                    "INSTALLED_IDENTITY_CHANGED",
                )

        except (OSError, RuntimeError, ValueError):

            return PostBootResult(
                WAITING_VERIFICATION,
                "POST_BOOT_FINAL_CHECK_FAILED",
            )

        return PostBootResult(
            COMPLETED,
            "FIRMWARE_AND_SERVICES_VERIFIED",
        )
