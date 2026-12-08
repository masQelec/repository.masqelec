# -*- coding: utf-8 -*-
"""Proteccion estricta de actividad para firmware.

Consultas de solo lectura y bloqueos inyectados.
No instala paquetes, no detiene servicios y no reinicia.
"""

from contextlib import contextmanager

from lib import firmware_policy as policy
from lib import tvheadend_activity as tvh


FIRMWARE_DVR_GUARD_SECONDS = 1800

IDLE = "IDLE"

DEFERRED_USER_ACTIVITY = "DEFERRED_USER_ACTIVITY"
DEFERRED_LIBRARY_ACTIVITY = "DEFERRED_LIBRARY_ACTIVITY"
DEFERRED_KODI_DIALOG = "DEFERRED_KODI_DIALOG"
DEFERRED_MAINTENANCE = "DEFERRED_MAINTENANCE"
DEFERRED_ABORT = "DEFERRED_ABORT"
DEFERRED_ACTIVITY_UNKNOWN = "DEFERRED_ACTIVITY_UNKNOWN"


PLAYBACK_CONDITIONS = (
    "Player.Playing",
    "Player.Paused",
    "Player.HasGame",
)

LIBRARY_CONDITIONS = (
    "Library.IsCleaningVideo",
    "Library.IsScanningVideo",
    "Library.IsCleaningMusic",
    "Library.IsScanningMusic",
)

RECORDING_CONDITIONS = (
    "Pvr.IsRecording",
    "Pvr.IsRecordingTV",
    "Pvr.IsRecordingRadio",
)

DIALOG_CONDITIONS = (
    "System.HasModalDialog",
)


class FirmwareActivityError(RuntimeError):
    """No se puede garantizar exclusion de mantenimiento."""


def decision(status):

    return tvh.ActivityDecision(status)


def strict_boolean(callback, *args):

    result = callback(*args)

    if type(result) is not bool:

        raise ValueError(
            "INVALID_BOOLEAN_ACTIVITY_SIGNAL"
        )

    return result


def any_condition(condition_visible, names):

    for name in names:

        if strict_boolean(
            condition_visible, name
        ):

            return True

    return False


def check_kodi(
    rpc_call,
    condition_visible,
    idle_seconds,
    abort_requested,
):

    """Comprobacion estricta de Kodi.

    Cualquier respuesta invalida o excepcion
    impide la instalacion.
    """

    try:

        if strict_boolean(abort_requested):

            return decision(DEFERRED_ABORT)

        playback = tvh.check_kodi_activity(
            rpc_call
        )

        if not playback.allowed:

            return playback

        if any_condition(
            condition_visible,
            PLAYBACK_CONDITIONS,
        ):

            return decision(
                tvh.DEFERRED_KODI_PLAYBACK
            )

        if any_condition(
            condition_visible,
            RECORDING_CONDITIONS,
        ):

            return decision(
                tvh.DEFERRED_RECORDING
            )

        if any_condition(
            condition_visible,
            LIBRARY_CONDITIONS,
        ):

            return decision(
                DEFERRED_LIBRARY_ACTIVITY
            )

        if any_condition(
            condition_visible,
            DIALOG_CONDITIONS,
        ):

            return decision(
                DEFERRED_KODI_DIALOG
            )

        observed_idle = idle_seconds()

        if (
            type(observed_idle) is not int
            or observed_idle < 0
        ):

            return decision(
                DEFERRED_ACTIVITY_UNKNOWN
            )

        if observed_idle < policy.USER_IDLE_SECONDS:

            return decision(
                DEFERRED_USER_ACTIVITY
            )

        if strict_boolean(abort_requested):

            return decision(DEFERRED_ABORT)

        return decision(IDLE)

    except Exception:

        return decision(
            DEFERRED_ACTIVITY_UNKNOWN
        )


def check_activity(
    rpc_call,
    condition_visible,
    idle_seconds,
    api_get,
    abort_requested,
):

    """Comprobacion conjunta Kodi y Tvheadend.

    Reutiliza las protecciones existentes con un
    margen de grabaciones exclusivo para firmware.
    """

    first = check_kodi(
        rpc_call,
        condition_visible,
        idle_seconds,
        abort_requested,
    )

    if not first.allowed:

        return first

    try:

        observed = tvh.check_activity(
            rpc_call,
            api_get,
            dvr_guard_seconds=(
                FIRMWARE_DVR_GUARD_SECONDS
            ),
        )

    except Exception:

        return decision(
            DEFERRED_ACTIVITY_UNKNOWN
        )

    if not observed.allowed:

        return observed

    # El usuario puede haber comenzado a utilizar
    # Kodi durante las consultas de Tvheadend.

    return check_kodi(
        rpc_call,
        condition_visible,
        idle_seconds,
        abort_requested,
    )


@contextmanager
def maintenance_exclusion(
    library_lock,
    pvr_lock,
):

    """Adquiere ambos bloqueos sin esperar.

    No modifica los bloqueos existentes ni
    mantiene uno adquirido si el otro esta ocupado.

    El coordinador debe conservar este contexto
    durante toda la operacion critica.
    """

    if library_lock is pvr_lock:

        raise FirmwareActivityError(
            "INVALID_MAINTENANCE_LOCKS"
        )

    acquired = []

    try:

        for lock in (
            library_lock,
            pvr_lock,
        ):

            result = lock.acquire(
                blocking=False
            )

            if result is not True:

                yield decision(
                    DEFERRED_MAINTENANCE
                )

                return

            acquired.append(lock)

        yield decision(IDLE)

    finally:

        for lock in reversed(acquired):

            lock.release()
