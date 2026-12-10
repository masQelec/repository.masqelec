# -*- coding: utf-8 -*-
"""Configuracion XMLTV mediante la interfaz nativa Kodi."""

from urllib.parse import urlsplit

ADDON_ID = "service.tvheadend43"

EPG_URL = (
    "https://raw.githubusercontent.com/"
    "masQelec/epg/main/guide.xml"
)

DESIRED_SETTINGS = (
    ("XMLTV_LOCATION_WEB", EPG_URL),
    ("XMLTV_TYPE", "WEB"),
)


class EpgSettingsError(RuntimeError):
    pass


def inspect_settings(addon_factory=None):

    if addon_factory is None:
        import xbmcaddon
        addon_factory = xbmcaddon.Addon

    addon = addon_factory(ADDON_ID)

    return {
        key: addon.getSetting(key)
        for key, _ in DESIRED_SETTINGS
    }


def native_source_configured(addon, before):
    source_type = before["XMLTV_TYPE"]
    if source_type == "WEB":
        try:
            url = urlsplit(before["XMLTV_LOCATION_WEB"])
            return url.scheme in ("http", "https") and bool(url.hostname)
        except (ValueError, TypeError):
            return False
    if source_type in ("FILE", "SCRIPT"):
        location = addon.getSetting("XMLTV_LOCATION_" + source_type)
        # A local source may reside on a temporarily unavailable mount.
        return isinstance(location, str) and location.startswith("/") and len(location) > 1
    return False


def ensure_settings(
    addon_factory=None,
    *,
    authorized=False,
    activity_allowed=lambda: False,
):
    """Aplica solamente diferencias y verifica cada escritura.

    La URL se establece antes de seleccionar el tipo WEB.
    No modifica directamente settings.xml.
    No solicita reinicios ni recargas de la guia.
    """

    if authorized is not True:
        return "NOT_AUTHORIZED"

    if addon_factory is None:
        import xbmcaddon
        addon_factory = xbmcaddon.Addon

    addon = addon_factory(ADDON_ID)

    before = {key: addon.getSetting(key) for key, _ in DESIRED_SETTINGS}
    if native_source_configured(addon, before):
        return "UNCHANGED"
    updates = [(key, desired) for key, desired in DESIRED_SETTINGS if before[key] != desired]
    if not updates:
        return "UNCHANGED"
    if activity_allowed() is not True:
        return "DEFERRED_ACTIVITY"

    attempted = []
    try:
        for key, desired in updates:
            if activity_allowed() is not True:
                raise EpgSettingsError("XMLTV_ACTIVITY_CHANGED")
            attempted.append((key, desired))
            addon.setSetting(key, desired)
            addon = addon_factory(ADDON_ID)
            if addon.getSetting(key) != desired:
                raise EpgSettingsError("XMLTV_SETTING_NOT_CONFIRMED:" + key)
        if inspect_settings(addon_factory) != dict(DESIRED_SETTINGS):
            raise EpgSettingsError("XMLTV_SETTINGS_MISMATCH")
    except Exception as error:
        restored = True
        for key, desired in reversed(attempted):
            try:
                addon = addon_factory(ADDON_ID)
                current = addon.getSetting(key)
                if current == desired:
                    addon.setSetting(key, before[key])
                restored &= addon_factory(ADDON_ID).getSetting(key) == before[key]
            except Exception:
                restored = False
        if not restored:
            raise EpgSettingsError("XMLTV_SETTINGS_ROLLBACK_NOT_CONFIRMED")
        if isinstance(error, EpgSettingsError) and str(error) == "XMLTV_ACTIVITY_CHANGED":
            return "DEFERRED_ACTIVITY"
        raise
    return "UPDATED"
