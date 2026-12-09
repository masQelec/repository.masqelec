# -*- coding: utf-8 -*-
"""Mantenimiento PVR comun MASTER/CLIENTE.

TVH administra canales, grupos, EPG y HTSP.
No se modifica TVxx.db ni se reconstruyen canales.
"""

import os

from lib import constants
from lib import log_utils
from lib import pvr_config
from lib import pvr_credentials
from lib import pvr_epg_settings
from lib import pvr_playlist
from lib import pvr_native_playlist as native_playlist
from lib import pvr_playlist_convergence as convergence
from lib import tvheadend_lifecycle as lifecycle
from lib import tvheadend_version as version

from lib import tvheadend_boot as boot
from lib import tvheadend_health as health
from lib import tvheadend_runtime as runtime
from lib import tvheadend_transaction as transaction

# Compatibilidad con el actualizador y los laboratorios.

from lib.pvr_http import (
    _tvh_api_get,
    _tvh_api_get_json,
    _tvh_api_post_form,
)


UPDATE_SUCCESS = {
    "UPDATED",
    "UP_TO_DATE",
    "NO_RELEASE",
    "LOCAL_NEWER",
    "ROLLED_BACK",
    "FAILED_PACKAGE_BLOCKED",
}

RECOVERY_TERMINAL = {
    "NO_PENDING",
    "COMMITTED",
    "ROLLED_BACK",
    "CANCELLED",
}


def pending_transaction():

    return os.path.lexists(
        boot.TRANSACTION_ROOT
    )


def check_stack():

    identity = transaction.identity(
        boot.ACTIVE_ADDON
    )

    observed = health.verify_running(
        identity["binary_sha256"],
        _tvh_api_get_json,
    )

    if observed.get("health") != "PASS":
        raise RuntimeError(
            "TVHEADEND_HEALTH_NOT_CONFIRMED"
        )

    # Consulta de estado PVR, nunca toggle ni reinicio.

    import xbmcaddon

    addon = xbmcaddon.Addon("pvr.hts")

    if addon.getAddonInfo("id") != "pvr.hts":
        raise RuntimeError("PVR_ADDON_UNAVAILABLE")

    from lib import jsonrpc_utils

    ok, result, _ = jsonrpc_utils.jsonrpc_try(
        "Addons.GetAddonDetails",
        params={
            "addonid": "pvr.hts",
            "properties": ["enabled"],
        },
        retries=0,
        log_on_error=False,
    )

    if (
        not ok
        or not isinstance(result, dict)
        or result.get(
            "addon", {}
        ).get("enabled") is not True
    ):
        raise RuntimeError("PVR_ADDON_NOT_ENABLED")

    ok, result, _ = jsonrpc_utils.jsonrpc_try(
        "PVR.GetProperties",
        params={"properties": ["available"]},
        retries=0,
        log_on_error=False,
    )

    if (
        not ok
        or not isinstance(result, dict)
        or result.get("available") is not True
    ):
        raise RuntimeError("PVR_NOT_AVAILABLE")

    return "PASS"


def verify_playlist_identity(branch):
    installed = transaction.identity(boot.ACTIVE_ADDON)
    observed = health.verify_running(installed["binary_sha256"], _tvh_api_get_json)
    if observed.get("health") != "PASS":
        raise version.VersionError("TVH_SERVICE_UNVERIFIED")
    variant = version.playlist_variant(
        branch, installed["version"], observed.get("sw_version")
    )
    return variant, installed, observed["pid"]


def sync_compatible_playlist(branch, base):
    # The updater and early-boot recovery use this same lifecycle lock.
    with lifecycle.Lifecycle(boot.TRANSACTION_ROOT).locked():
        if pending_transaction():
            return {"status": "DEFERRED_PENDING_TVH_TRANSACTION"}
        def check_no_native_transition():
            if native_playlist.busy():
                raise version.VersionError("NATIVE_PLAYLIST_TRANSITION_PENDING")

        try:
            verified = verify_playlist_identity(branch)
        except (OSError, ValueError, RuntimeError) as error:
            reason = error.args[0] if isinstance(error, (version.VersionError,
                         health.HealthError)) and error.args else type(error).__name__
            log_utils.write_log("[PVR] Versión efectiva de Tvheadend: " + reason, "WARNING")
            if native_playlist.busy() or os.path.lexists(pvr_playlist.PLAYLIST):
                return {"status": "DEFERRED_TVH_VERSION_UNVERIFIED"}
            # Both confirmed HLS-capable and older builds accept traditional.
            return pvr_playlist.update(base, before_install=check_no_native_transition)

        def recheck():
            if pending_transaction() or verify_playlist_identity(branch) != verified:
                raise version.VersionError("TVH_CHANGED_DURING_PLAYLIST_UPDATE")

        def coordinate_transition():
            import xbmc

            from lib import jsonrpc_utils, tvheadend_activity, tvheadend_boot_install

            return native_playlist.coordinate(
                branch, verified, base, api_get=_tvh_api_get_json,
                post=_tvh_api_post_form,
                idle=lambda: tvheadend_activity.check_activity(
                    xbmc.executeJSONRPC, _tvh_api_get_json
                ).allowed,
                restart=lambda: tvheadend_boot_install.systemctl(
                    "--no-block", "restart", boot.TVH_UNIT
                ),
                rpc=jsonrpc_utils.jsonrpc_try, recheck=recheck, log=log_utils.write_log,
            )

        if native_playlist.busy():
            return coordinate_transition() or {"status": "DEFERRED_NATIVE_PLAYLIST"}

        def recheck_ordinary():
            recheck()
            check_no_native_transition()

        try:
            return pvr_playlist.update(base, variant=verified[0], before_install=recheck_ordinary)
        except pvr_playlist.PlaylistError as error:
            if (error.args != ("HLS_PLAYLIST_METADATA_MISMATCH",)
                    or verified[0] != "hls"):
                raise
            result = coordinate_transition()
            if result is not None:
                return result
            raise


def update_installed_tvheadend(branch, base):
    if branch != "21":
        return "DEFERRED_UNSUPPORTED_TVH_UPDATE_BRANCH"
    try:
        version.read_installed_version(boot.ACTIVE_ADDON / "addon.xml")
    except (OSError, ValueError):
        return "DEFERRED_TVH_VERSION_UNVERIFIED"
    return runtime.run(
        branch=branch, base=base, authorized=True, install_protection=True
    )


def update_playlist():
    """Interfaz compatible, sin mantenimiento destructivo."""

    try:

        result = sync_compatible_playlist(
            constants.CLOUD_BRANCH, constants.CLOUD_RAW_BASE
        )

        log_utils.write_log(
            "[pvr][playlist] {} channels={}".format(
                result["status"],
                result.get("channels", 0),
            )
        )

        return True, result["status"] == "UPDATED"

    except Exception as error:

        log_utils.write_log(
            "[pvr][playlist] FAIL " + type(error).__name__,
            "WARNING",
        )

        return False, False


def update_pvr():

    steps = {}

    failures = []
    deferred = []

    branch = constants.CLOUD_BRANCH
    base = constants.CLOUD_RAW_BASE

    def finish():

        status = (
            "FAILED" if failures
            else "DEFERRED" if deferred
            else "OK"
        )

        log_utils.write_log(
            "[PVR] Mantenimiento: " + status,
            "INFO" if status == "OK" else "WARNING",
        )

        labels = {
            "credentials": "Credenciales",
            "playlist": "Playlist",
            "xmltv_settings": "XMLTV",
            "tvheadend_update": "Tvheadend",
            "tvheadend_config": "Configuración",
            "health": "Salud",
            "convergence": "Convergencia IPTV",
            "recovery": "Recuperación",
            "pending_transaction": "Transacción pendiente",
            "recovered_transaction": "Transacción recuperada",
        }

        common = ("credentials", "playlist", "xmltv_settings")

        grouped = all(
            steps.get(name) == "UNCHANGED"
            and name not in failures
            and name not in deferred
            for name in common
        )

        if grouped:
            log_utils.write_log(
                "[PVR] Credenciales, playlist y XMLTV: UNCHANGED",
                "INFO",
            )

        for name, result in steps.items():
            if grouped and name in common:
                continue

            level = (
                "ERROR" if name in failures
                else "WARNING" if name in deferred
                else "INFO"
            )

            log_utils.write_log(
                "[PVR] {}: {}".format(
                    labels.get(name, name), result
                ),
                level,
            )

        for name in failures:
            if name not in steps:
                log_utils.write_log(
                    "[PVR] Fallo: " + labels.get(name, name),
                    "ERROR",
                )

        for name in deferred:
            if name not in steps:
                log_utils.write_log(
                    "[PVR] Aplazado: " + labels.get(name, name),
                    "WARNING",
                )

        return {
            "status": status,
            "steps": steps,
            "failures": failures,
            "deferred": deferred,
        }

    def run_step(name, fn):

        try:

            result = fn()

            steps[name] = (
                result.get("status")
                if isinstance(result, dict)
                else result
            )

            return True, result

        except Exception as error:

            code = error.args[0] if error.args else None
            steps[name] = (
                code if isinstance(error, pvr_playlist.PlaylistError)
                and isinstance(code, str) and code.isascii()
                and code.replace("_", "").isupper() else type(error).__name__
            )
            failures.append(name)

            return False, None

    # Recover first, but still select for the recovered version in this cycle.
    recovered = pending_transaction()
    if recovered:

        ok, outcome = run_step(
            "recovery",
            lambda: runtime.run(
                branch=branch,
                base=base,
                authorized=True,
                recover_only=True,
            ),
        )

        if (
            not ok
            or outcome not in RECOVERY_TERMINAL
            or pending_transaction()
        ):

            if "recovery" not in failures:
                failures.append("recovery")

            return finish()

        # No intentar instalar otro paquete
        # en el mismo ciclo de recuperacion.

        deferred.append("recovered_transaction")

    # 2. Credenciales antes de actualizar la playlist.

    credentials_ok, _ = run_step(
        "credentials",
        pvr_credentials.ensure_credentials,
    )

    if credentials_ok and steps["credentials"] not in (
        "PROVISIONED", "UNCHANGED",
    ):

        credentials_ok = False
        failures.append("credentials")

    # 4. Ajustes necesarios para el grabber nativo.

    settings_ok, settings = run_step(
        "xmltv_settings",
        lambda: pvr_epg_settings.ensure_settings(
            authorized=True
        ),
    )

    if settings_ok and settings not in (
        "UPDATED", "UNCHANGED"
    ):

        settings_ok = False
        failures.append("xmltv_settings")

    # The updater retains its gate for convergence of the current local list.
    if not recovered and credentials_ok and settings_ok and not native_playlist.busy():

        ok, outcome = run_step(
            "tvheadend_update",
            lambda: update_installed_tvheadend(branch, base),
        )

        if ok:

            if outcome in UPDATE_SUCCESS:
                pass

            elif str(outcome).startswith("DEFERRED_"):
                deferred.append("tvheadend_update")

            else:
                failures.append("tvheadend_update")

    # No interferir con una transaccion pendiente.

    if pending_transaction():

        failures.append("pending_transaction")

        return finish()

    if credentials_ok:
        playlist_ok, result = run_step(
            "playlist", lambda: sync_compatible_playlist(branch, base)
        )
        if playlist_ok:
            status = steps["playlist"]
            if result.get("fallback"):
                log_utils.write_log("[PVR] HLS no disponible; instalada playlist tradicional", "WARNING")
            if str(status).startswith("DEFERRED_"):
                deferred.append("playlist")
            elif status not in ("UPDATED", "UNCHANGED"):
                failures.append("playlist")
            elif branch == "21":
                ok, observed = run_step("convergence", lambda: convergence.check(_tvh_api_get_json))
                if ok and observed != convergence.CONVERGED:
                    deferred.append("convergence")
        if "playlist" in failures or "playlist" in deferred:
            return finish()

    # 5. Configuracion mediante la API nativa.

    run_step(
        "tvheadend_config",
        lambda: pvr_config.ensure_config(
            authorized=True
        ),
    )

    # 6. Diagnostico final, sin resets.

    run_step(
        "health",
        check_stack,
    )

    if branch == "21":
        from lib import pvr_hts_update

        if pvr_hts_update.ACTIVE.is_dir():
            def update_pvr_hts():
                import xbmc

                return pvr_hts_update.run(
                    branch, base, xbmc.executeJSONRPC, _tvh_api_get_json
                )

            run_step("pvr_hts_update", update_pvr_hts)

    return finish()
