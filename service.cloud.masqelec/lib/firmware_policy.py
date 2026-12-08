# -*- coding: utf-8 -*-
"""Politica de firmware controlada por Cloud masQelec.

La generacion de destino pertenece al addon director.
Nunca se deduce de la version de Kodi instalada.

Sin Kodi, red, rclone ni efectos secundarios.
"""

from dataclasses import dataclass

from lib.cloud_version_routes import valid_version_branch
from lib.tvheadend_platform import SUPPORTED_ARCHITECTURES


FIRMWARE_GENERATION = "21"

REMOTE_NAME = "masqelec"
REMOTE_ROOT = "masqelec/firmware"

MANIFEST_SCHEMA = 1
MANIFEST_SCHEMA_GENERATION = 2

SUPPORTED_MANIFEST_SCHEMAS = frozenset({
    MANIFEST_SCHEMA,
    MANIFEST_SCHEMA_GENERATION,
})
MANIFEST_NAME = "manifest.json"
SIGNATURE_NAME = "manifest.sig"

SUPPORTED_TARGETS = frozenset({
    "Amlogic-ng.arm",
    "Amlogic-ne.aarch64",
})

CHECK_INTERVAL_SECONDS = 6 * 3600
INSTALL_CHECK_SECONDS = 60
USER_IDLE_SECONDS = 300

# Durante el desarrollo no se autoriza ninguna
# operacion real de descarga o instalacion.
RUNTIME_ENABLED = True


class FirmwarePolicyError(ValueError):
    """Politica o ruta de firmware no autorizada."""


@dataclass(frozen=True)
class FirmwareRoute:
    generation: str
    target: str
    device: str
    architecture: str
    remote: str
    directory: str

    @property
    def manifest(self):
        return f"{self.directory}/{MANIFEST_NAME}"

    @property
    def signature(self):
        return f"{self.directory}/{SIGNATURE_NAME}"

    @property
    def releases(self):
        return f"{self.directory}/releases"


def build_route(generation, target):
    """Construccion pura de una ruta de distribucion.

    Construir una ruta no autoriza su uso en produccion.
    """

    if not valid_version_branch(generation):
        raise FirmwarePolicyError(
            "INVALID_FIRMWARE_GENERATION"
        )

    if (
        type(target) is not str
        or target not in SUPPORTED_TARGETS
        or target not in SUPPORTED_ARCHITECTURES
    ):
        raise FirmwarePolicyError(
            "UNSUPPORTED_FIRMWARE_TARGET"
        )

    device, architecture, _, _ = (
        SUPPORTED_ARCHITECTURES[target]
    )

    return FirmwareRoute(
        generation=generation,
        target=target,
        device=device,
        architecture=architecture,
        remote=REMOTE_NAME,
        directory=f"{REMOTE_ROOT}/{generation}/{target}",
    )


def route_for_target(target):
    """Ruta efectiva seleccionada por el addon director."""

    return build_route(FIRMWARE_GENERATION, target)


# Limite total de candidatos privados,
# incluyendo metadatos y elementos desconocidos.
MAX_REGISTERED_CANDIDATES = 8


def execution_mode_allowed(laboratory):
    """Politica comun para componentes con efectos secundarios."""

    if type(laboratory) is not bool:

        return False

    if type(RUNTIME_ENABLED) is not bool:

        return False

    if laboratory:

        return RUNTIME_ENABLED is False

    return RUNTIME_ENABLED is True


def production_enabled():

    return execution_mode_allowed(False)
