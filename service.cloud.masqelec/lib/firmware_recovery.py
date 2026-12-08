# -*- coding: utf-8 -*-
"""Decisiones puras de recuperacion de firmware.

No modifica archivos, no cambia el diario,
no instala y no ejecuta reinicios.
"""

from dataclasses import dataclass

from lib import firmware_transaction as tx


ABSENT = "ABSENT"
MATCH = "MATCH"
INVALID = "INVALID"
UNKNOWN = "UNKNOWN"

FILE_STATES = frozenset({
    ABSENT,
    MATCH,
    INVALID,
    UNKNOWN,
})


@dataclass(frozen=True)
class RecoveryObservation:

    phase: str
    origin_boot_id: str
    current_boot_id: str

    candidate: str
    destination: str

    same_inode: bool = False
    unknown_update_entries: bool = False


def recover_decision(observation):

    """Interpreta evidencia ya comprobada.

    MATCH debe significar identidad e integridad
    verificadas, no simplemente nombre coincidente.

    Los resultados no autorizan escrituras por si solos.
    """

    if not isinstance(
        observation,
        RecoveryObservation,
    ):

        return "BLOCK_INVALID_OBSERVATION"

    value = observation

    if (
        type(value.phase) is not str
        or value.phase not in tx.ALL_STATES
        or not tx.validate_uuid(
            value.origin_boot_id
        )
        or not tx.validate_uuid(
            value.current_boot_id
        )
        or type(value.candidate) is not str
        or value.candidate not in FILE_STATES
        or type(value.destination) is not str
        or value.destination not in FILE_STATES
        or type(value.same_inode) is not bool
        or type(value.unknown_update_entries)
        is not bool
    ):

        return "BLOCK_INVALID_OBSERVATION"

    if value.unknown_update_entries:

        return "BLOCK_UNKNOWN_UPDATE_CONTENT"

    if (
        value.candidate in (
            INVALID,
            UNKNOWN,
        )
        or value.destination in (
            INVALID,
            UNKNOWN,
        )
    ):

        return "BLOCK_UNVERIFIED_FILES"

    candidate = value.candidate == MATCH
    destination = value.destination == MATCH

    rebooted = (
        value.origin_boot_id
        != value.current_boot_id
    )

    if value.same_inode and not (
        candidate and destination
    ):

        return "BLOCK_INVALID_OBSERVATION"

    if (
        candidate
        and destination
        and not value.same_inode
    ):

        return "BLOCK_DISTINCT_DUPLICATE_FILES"

    if value.phase in tx.TERMINAL_STATES:

        if destination:

            return "BLOCK_TERMINAL_WITH_STAGED_FILE"

        return "TERMINAL_STATE"

    if value.phase == tx.VERIFIED:

        if destination:

            return "BLOCK_UNAUTHORIZED_HANDOFF"

        if not candidate:

            return "CANDIDATE_MISSING"

        return "REVALIDATE_CANDIDATE"

    # Desde HANDOFF_INTENT puede haberse entregado
    # el TAR sin que el diario llegara a STAGED.

    if rebooted:

        if destination:

            return "BLOCK_PACKAGE_REMAINS_AFTER_BOOT"

        if (
            value.phase == tx.HANDOFF_INTENT
            and candidate
        ):

            # No conocemos si el instalador consumio
            # uno de dos enlaces antes del reinicio.
            return "POST_BOOT_VERIFICATION_REQUIRED"

        return "POST_BOOT_VERIFICATION_REQUIRED"

    if value.phase == tx.POST_BOOT_VERIFY:

        return "BLOCK_POST_BOOT_WITHOUT_REBOOT"

    if candidate and destination:

        return "RECOVER_INTERRUPTED_HANDOFF"

    if destination:

        return "RECOVER_STAGED_PACKAGE"

    if candidate:

        if value.phase == tx.HANDOFF_INTENT:

            return "RECHECK_INSTALL_AUTHORIZATION"

        return "BLOCK_STAGED_PACKAGE_MISSING"

    return "BLOCK_TRANSACTION_FILES_MISSING"
