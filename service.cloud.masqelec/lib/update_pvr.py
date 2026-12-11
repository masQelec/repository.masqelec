# -*- coding: utf-8 -*-
"""Mantenimiento PVR comun MASTER/CLIENTE.

TVH administra canales, grupos, EPG y HTSP.
No se modifica TVxx.db ni se reconstruyen canales.
"""

import os
import re

from lib import constants
from lib import status_messages, log_utils
from lib import pvr_config, pvr_iptv_limit
from lib import pvr_credentials
from lib import pvr_epg_settings
from lib import pvr_playlist
from lib import pvr_native_playlist as native_playlist
from lib import pvr_playlist_convergence as convergence
from lib import tvheadend_selection as tvh_selection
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
    "NO_COMPATIBLE_TARGET",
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


def running_tvheadend():
    active = tvh_selection.selected(boot.ACTIVE_ADDON)
    installed = transaction.identity(active)
    if active == boot.ACTIVE_ADDON:
        observed = health.verify_running(installed["binary_sha256"], _tvh_api_get_json)
    else:
        observed = health.verify_running(installed["binary_sha256"], _tvh_api_get_json,
                                         binary=active / "bin/tvheadend")
    return installed, observed


def check_stack():
    _, observed = running_tvheadend()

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
    installed, observed = running_tvheadend()
    if observed.get("health") != "PASS":
        raise version.VersionError("TVH_SERVICE_UNVERIFIED")
    variant = version.playlist_variant(
        branch, installed["version"], observed.get("sw_version")
    )
    return variant, installed, observed["pid"]


def enforce_iptv_limit():
    try:
        with lifecycle.Lifecycle(boot.TRANSACTION_ROOT).locked():
            if pending_transaction():
                return "DEFERRED_PENDING_TVH_TRANSACTION"
            return pvr_iptv_limit.online(_tvh_api_get_json, _tvh_api_post_form)
    except lifecycle.LifecycleError as error:
        if error.args == ("LIFECYCLE_BUSY",):
            return "DEFERRED_IPTV_LIMIT_BUSY"
        raise


def sync_compatible_playlist(branch, base):
    # The updater and early-boot recovery use this same lifecycle lock.
    with lifecycle.Lifecycle(boot.TRANSACTION_ROOT).locked():
        if pending_transaction():
            return {"status": "DEFERRED_PENDING_TVH_TRANSACTION"}
        limit = pvr_iptv_limit.online(_tvh_api_get_json, _tvh_api_post_form)
        if limit not in pvr_iptv_limit.READY:
            return {"status": limit}

        def check_no_native_transition():
            if native_playlist.busy():
                raise version.VersionError("NATIVE_PLAYLIST_TRANSITION_PENDING")
            check_limit()

        def check_limit():
            state = pvr_iptv_limit.online(_tvh_api_get_json, _tvh_api_post_form)
            if state not in pvr_iptv_limit.READY:
                raise pvr_iptv_limit.LimitError(state)

        try:
            verified = verify_playlist_identity(branch)
        except (OSError, ValueError, RuntimeError) as error:
            reason = error.args[0] if isinstance(error, (version.VersionError,
                         health.HealthError)) and error.args else type(error).__name__
            log_utils.write_log("Versión efectiva de Tvheadend: " + reason, "WARNING", module="PVR")
            if native_playlist.busy() or os.path.lexists(pvr_playlist.PLAYLIST):
                return {"status": "DEFERRED_TVH_VERSION_UNVERIFIED"}
            # Both confirmed HLS-capable and older builds accept traditional.
            return pvr_playlist.update(base, before_install=check_no_native_transition)

        def recheck():
            if pending_transaction() or verify_playlist_identity(branch) != verified:
                raise version.VersionError("TVH_CHANGED_DURING_PLAYLIST_UPDATE")

        def recheck_native():
            recheck()
            check_limit()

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
                rpc=jsonrpc_utils.jsonrpc_try, recheck=recheck_native, log=log_utils.logger("PVR"),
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
    try:
        version.read_installed_version(tvh_selection.selected(boot.ACTIVE_ADDON) / "addon.xml")
    except (OSError, ValueError, RuntimeError):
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
            ),
            module="PVR",
        )

        return True, result["status"] == "UPDATED"

    except Exception as error:

        log_utils.write_log(
            "[pvr][playlist] FAIL " + type(error).__name__,
            "WARNING",
            module="PVR",
        )

        return False, False


def xmltv_activity_allowed():
    import xbmc

    from lib import tvheadend_activity

    return tvheadend_activity.check_activity(xbmc.executeJSONRPC, _tvh_api_get_json).allowed


def reconcile_xmltv_config():
    with lifecycle.Lifecycle(boot.TRANSACTION_ROOT).locked():
        if pending_transaction():
            return {"status": "DEFERRED_PENDING_TVH_TRANSACTION"}
        return pvr_config.ensure_config(authorized=True, activity_allowed=xmltv_activity_allowed)


def update_pvr(*, limit_only=False):

    # A Tvheadend auto-restart can occur while Kodi and Cloud stay running.
    log_utils.import_early_boot()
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

        labels = {
            "iptv_limit": "Límite IPTV",
            "iptv_prestart": "Protección IPTV de arranque",
            "credentials": "Credenciales",
            "playlist": "Playlist",
            "xmltv_settings": "XMLTV",
            "tvheadend_update": "Tvheadend",
            "tvheadend_config": "Configuración XMLTV",
            "health": "Comprobación de PVR",
            "pvr_hts_update": "Actualización protegida del cliente PVR",
            "convergence": "Convergencia IPTV",
            "recovery": "Recuperación",
            "pending_transaction": "Transacción pendiente",
            "recovered_transaction": "Transacción recuperada",
        }

        if failures:
            affected = ", ".join(labels[name] for name in failures)
            log_utils.state("pvr-mantenimiento", f"Mantenimiento PVR incompleto en {affected}.", module="PVR")
        elif deferred:
            affected = ", ".join(labels[name] for name in deferred)
            log_utils.state("pvr-mantenimiento", f"Mantenimiento PVR pendiente en {affected}.", module="PVR")
        else:
            log_utils.state("pvr-mantenimiento", "Comprobaciones del mantenimiento PVR completadas.", module="PVR")

        common = ("credentials", "playlist", "xmltv_settings")

        grouped = all(
            steps.get(name) == "UNCHANGED"
            and name not in failures
            and name not in deferred
            for name in common
        )

        if grouped:
            log_utils.state("pvr-sin-cambios", "Credenciales, playlist y XMLTV sin cambios.", module="PVR")

        for name, result in steps.items():
            if grouped and name in common:
                continue

            level = (
                "ERROR" if name in failures
                else "INFO"
            )

            if level == "ERROR":
                description = status_messages.describe(result)
                log_utils.write_log(f"{labels.get(name, 'Operación PVR')}. {description}",
                                    level, module="PVR", incident=name)
            else:
                display = status_messages.describe(result)
                if name == "tvheadend_config" and result == "UPDATED":
                    display = "Configuración XMLTV actualizada."
                elif name == "pvr_hts_update" and result == "UP_TO_DATE":
                    display = "No hay actualizaciones pendientes del cliente PVR."
                log_utils.state("pvr-" + name, f"{labels.get(name, 'Operación PVR')}. {display}", level, module="PVR")
                if name not in deferred:
                    log_utils.resolved("PVR", name)

        for name in failures:
            if name not in steps:
                log_utils.write_log("Falló " + labels.get(name, name) + ".", "ERROR",
                                    module="PVR", incident=name)

        for name in deferred:
            if name not in steps:
                log_utils.state("pvr-" + name, labels.get(name, name) + ": aplazado.", module="PVR")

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

        except pvr_iptv_limit.LimitError as error:
            code = error.args[0]
            steps[name] = code
            if code.startswith("DEFERRED_") and name == "playlist":
                return True, {"status": code}
            failures.append(name)
            return False, None

        except Exception as error:

            code = error.args[0] if error.args else None
            if isinstance(error, (pvr_config.ConfigError, pvr_epg_settings.EpgSettingsError)) and isinstance(code, str):
                code = code.partition(":")[0]
            steps[name] = (
                code if isinstance(code, str) and re.fullmatch(r"[A-Z][A-Z_0-9]{0,79}", code)
                else status_messages.exception_code(error)
            )
            failures.append(name)

            return False, None

    # Load the pre-start protection even when an existing transaction or a
    # restarting backend prevents API access. Reloading systemd does not stop TVH.
    prestart_ok, _ = run_step("iptv_prestart", pvr_iptv_limit.ensure_prestart)
    if prestart_ok:
        steps.pop("iptv_prestart")

    if limit_only:
        ok, limit = run_step("iptv_limit", enforce_iptv_limit)
        if ok and limit not in pvr_iptv_limit.READY:
            deferred.append("iptv_limit")
        return finish()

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

        if ok and outcome in ("STAGED_FOR_BOOT", "AWAITING_TVH_HEALTH"):
            deferred.append("recovery")
            return finish()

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

    # Establish the limit even when credential or playlist maintenance is unavailable.
    limit_ok, limit = run_step("iptv_limit", enforce_iptv_limit)
    if not limit_ok:
        return finish()
    if limit not in pvr_iptv_limit.READY:
        deferred.append("iptv_limit")
        return finish()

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
            authorized=True, activity_allowed=xmltv_activity_allowed,
        ),
    )

    if settings_ok and settings not in (
        "UPDATED", "UNCHANGED"
    ):

        settings_ok = False
        (deferred if str(settings).startswith("DEFERRED_") else failures).append("xmltv_settings")

    # The updater retains its gate for convergence of the current local list.
    if not recovered and credentials_ok and settings_ok and not native_playlist.busy():

        ok, outcome = run_step(
            "tvheadend_update",
            lambda: update_installed_tvheadend(branch, base),
        )

        if ok:

            if outcome in UPDATE_SUCCESS:
                pass

            elif str(outcome).startswith("DEFERRED_") or outcome == "STAGED_FOR_BOOT":
                deferred.append("tvheadend_update")
                if outcome == "STAGED_FOR_BOOT":
                    return finish()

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
                log_utils.write_log("HLS no disponible; instalada playlist tradicional", "WARNING", module="PVR")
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

    if settings_ok:
        ok, configured = run_step("tvheadend_config", reconcile_xmltv_config)
        if ok and str(configured.get("status", "")).startswith("DEFERRED_"):
            deferred.append("tvheadend_config")

    # 6. Diagnostico final, sin resets.

    run_step(
        "health",
        check_stack,
    )

    from lib import pvr_hts_update

    if branch == "21" and (pvr_hts_update.ACTIVE.is_dir() or pvr_hts_update.FACTORY.is_dir()):
        def update_pvr_hts():
            import xbmc

            return pvr_hts_update.run(
                branch, base, xbmc.executeJSONRPC, _tvh_api_get_json
            )

        ok, outcome = run_step("pvr_hts_update", update_pvr_hts)
        if ok and (str(outcome).startswith("DEFERRED_") or outcome in (
            "STAGED_FOR_BOOT", "AWAITING_PVR_HEALTH", "NO_COMPATIBLE_TARGET",
        )):
            deferred.append("pvr_hts_update")

    return finish()
