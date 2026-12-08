# -*- coding: utf-8 -*-
"""Adaptadores de entorno para firmware KodiELEC.

Consultas de solo lectura.
No entrega paquetes ni ejecuta reinicios.
"""

import json
import os
import re
import stat
import subprocess

from pathlib import Path

from lib import firmware_activity as activity
from lib import firmware_policy as policy
from lib import firmware_post_boot as post
from lib import firmware_reboot as reboot
from lib import firmware_storage as storage
from lib import firmware_transport as transport
from lib import firmware_version as version


OS_RELEASE = Path("/etc/os-release")
FLASH = Path("/flash")
KERNEL = FLASH / "kernel.img"
SYSTEM = FLASH / "SYSTEM"


SYSTEMCTL = Path("/usr/bin/systemctl")

MAX_OS_RELEASE_BYTES = 16384

ESSENTIAL_UNITS = (
    "kodi.service",
    "service.tvheadend43.service",
)


class FirmwareEnvironmentError(RuntimeError):
    """Entorno desconocido o no verificable."""


def require(condition, code):

    if not condition:

        raise FirmwareEnvironmentError(code)


IDENTITY_FIELDS = frozenset({
    "ID",
    "COREELEC_ARCH",
    "COREELEC_DEVICE",
    "LIBREELEC_ARCH",
    "VERSION_ID",
    "VERSION",
    "BUILD_ID",
})


def parse_identity_fields(text):

    require(
        type(text) is str
        and len(text.encode("utf-8"))
        <= MAX_OS_RELEASE_BYTES,
        "INVALID_OS_RELEASE",
    )

    require(
        "\\x00" not in text,
        "INVALID_OS_RELEASE_NUL",
    )

    values = {}

    for line in text.splitlines():

        line = line.strip()

        if not line or line.startswith("#"):

            continue

        key, separator, raw = line.partition("=")

        key = key.strip()

        # Los campos no utilizados no intervienen
        # en la identidad ni se interpretan.

        if key not in IDENTITY_FIELDS:

            continue

        require(
            separator == "=",
            "INVALID_OS_RELEASE_FIELD_" + key,
        )

        require(
            key not in values,
            "DUPLICATE_OS_RELEASE_FIELD_" + key,
        )

        raw = raw.strip()

        if raw.startswith(('"', "'")):

            require(
                len(raw) >= 2
                and raw[-1] == raw[0],
                "INVALID_OS_RELEASE_QUOTING_" + key,
            )

            raw = raw[1:-1]

        # Los campos de identidad necesarios
        # no requieren escapes, expansiones shell,
        # espacios ni comandos.

        require(
            re.fullmatch(
                r"[A-Za-z0-9._-]{1,256}",
                raw,
            ) is not None,
            "INVALID_OS_RELEASE_VALUE_" + key,
        )

        values[key] = raw

    return values


def parse_installed_identity(text):

    require(
        type(text) is str
        and len(text.encode("utf-8"))
        <= MAX_OS_RELEASE_BYTES,
        "INVALID_OS_RELEASE",
    )

    values = parse_identity_fields(text)

    require(
        isinstance(values, dict),
        "INVALID_OS_RELEASE_MAPPING",
    )

    fields = (
        "ID",
        "COREELEC_ARCH",
        "COREELEC_DEVICE",
        "LIBREELEC_ARCH",
        "VERSION_ID",
        "VERSION",
        "BUILD_ID",
    )

    for field in fields:

        value = values.get(field)

        require(
            type(value) is str
            and 0 < len(value) <= 256,
            "MISSING_OS_RELEASE_" + field,
        )

    identity = post.InstalledIdentity(
        distribution=values["ID"],
        target=values["COREELEC_ARCH"],
        device=values["COREELEC_DEVICE"],
        libreelec_arch=values["LIBREELEC_ARCH"],
        version_id=values["VERSION_ID"],
        version_text=values["VERSION"],
        build_id=values["BUILD_ID"],
    )

    require(
        identity.distribution == "coreelec",
        "UNSUPPORTED_DISTRIBUTION",
    )

    route = policy.route_for_target(
        identity.target
    )

    require(
        identity.device == route.device
        and identity.libreelec_arch == route.target,
        "INSTALLED_PLATFORM_CONFLICT",
    )

    require(
        post.BUILD_ID_PATTERN.fullmatch(
            identity.build_id
        ) is not None,
        "INVALID_INSTALLED_BUILD_ID",
    )

    version.identity_from_os_release(
        identity.version_id,
        identity.version_text,
    )

    return identity


def read_installed_identity(path=OS_RELEASE):

    with Path(path).open("rb") as stream:

        raw = stream.read(
            MAX_OS_RELEASE_BYTES + 1
        )

    require(
        0 < len(raw) <= MAX_OS_RELEASE_BYTES,
        "INVALID_OS_RELEASE_SIZE",
    )

    return parse_installed_identity(
        raw.decode("utf-8", errors="strict")
    )


def local_firmware_identity(installed):

    require(
        isinstance(
            installed,
            post.InstalledIdentity,
        ),
        "INVALID_INSTALLED_IDENTITY",
    )

    return version.identity_from_os_release(
        installed.version_id,
        installed.version_text,
    )


def component_size(path):

    path = Path(path)

    before = path.lstat()

    require(
        stat.S_ISREG(before.st_mode)
        and before.st_nlink == 1
        and before.st_size > 0,
        "UNSAFE_FLASH_COMPONENT",
    )

    after = path.lstat()

    require(
        (
            before.st_dev,
            before.st_ino,
            before.st_size,
            before.st_mtime_ns,
            before.st_ctime_ns,
        )
        ==
        (
            after.st_dev,
            after.st_ino,
            after.st_size,
            after.st_mtime_ns,
            after.st_ctime_ns,
        ),
        "FLASH_COMPONENT_CHANGED",
    )

    return before.st_size


def flash_space(
    publication,
    *,
    flash=FLASH,
):

    flash = Path(flash)

    require(
        flash.is_absolute()
        and flash.resolve() == flash
        and flash.is_dir(),
        "UNSAFE_FLASH_DIRECTORY",
    )

    kernel = flash / KERNEL.name
    system = flash / SYSTEM.name

    require(
        flash.stat().st_dev
        == kernel.lstat().st_dev
        == system.lstat().st_dev,
        "FLASH_FILESYSTEM_MISMATCH",
    )

    return storage.check_flash_space(
        storage.available_bytes(flash),
        component_size(kernel),
        component_size(system),
        publication.package.kernel_bytes,
        publication.package.system_bytes,
    )


def systemd_service_active(unit):

    require(
        unit in ESSENTIAL_UNITS,
        "UNEXPECTED_SYSTEMD_UNIT",
    )

    try:

        result = subprocess.run(
            [
                str(SYSTEMCTL),
                "is-active",
                unit,
            ],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            shell=False,
            timeout=5,
            check=False,
        )

    except (
        OSError,
        subprocess.TimeoutExpired,
    ):

        return False

    return (
        result.returncode == 0
        and result.stdout.strip() == "active"
    )


def kodi_responding(rpc_call):

    try:

        raw = rpc_call(
            json.dumps({
                "jsonrpc": "2.0",
                "method": "JSONRPC.Ping",
                "id": 1,
            })
        )

        response = json.loads(raw)

        return (
            type(response) is dict
            and response.get("jsonrpc") == "2.0"
            and response.get("id") == 1
            and response.get("result") == "pong"
            and "error" not in response
        )

    except Exception:

        return False


def tvheadend_responding(api_get):

    try:

        result = api_get("serverinfo")

        require(
            type(result) is tuple
            and len(result) == 4,
            "INVALID_TVHEADEND_RESPONSE",
        )

        ok, status, data, _ = result

        return (
            ok is True
            and type(status) is int
            and status == 200
            and type(data) is dict
            and bool(data)
        )

    except Exception:

        return False


def essential_services_healthy(
    rpc_call,
    api_get,
    *,
    service_active=systemd_service_active,
):

    try:

        if not all(
            service_active(unit) is True
            for unit in ESSENTIAL_UNITS
        ):

            return False

        return (
            kodi_responding(rpc_call)
            and tvheadend_responding(api_get)
        )

    except Exception:

        return False


class FirmwareEnvironment:

    def __init__(
        self,
        *,
        rpc_call,
        condition_visible,
        idle_seconds,
        addon_version,
        api_get,
        abort_requested,
        identity_reader=read_installed_identity,
        reboot_reader=None,
        laboratory=True,
    ):

        require(
            policy.execution_mode_allowed(
                laboratory
            ),
            "ENVIRONMENT_PRODUCTION_DISABLED",
        )

        self.laboratory = laboratory

        for callback in (
            rpc_call,
            condition_visible,
            idle_seconds,
            addon_version,
            api_get,
            abort_requested,
            identity_reader,
        ):

            require(
                callable(callback),
                "INVALID_ENVIRONMENT_PROVIDER",
            )

        self.rpc_call = rpc_call
        self.condition_visible = condition_visible
        self.idle_seconds = idle_seconds
        self.addon_version_reader = addon_version
        self.api_get = api_get
        self.abort_requested = abort_requested
        self.identity_reader = identity_reader

        self.reboot_reader = (
            reboot.ExternalDBusReader()
            if reboot_reader is None
            else reboot_reader
        )

    def installed_identity(self):

        installed = self.identity_reader()

        require(
            isinstance(
                installed,
                post.InstalledIdentity,
            ),
            "INVALID_ENVIRONMENT_IDENTITY",
        )

        route = policy.route_for_target(
            installed.target
        )

        require(
            installed.distribution == "coreelec"
            and installed.device == route.device
            and installed.libreelec_arch
            == route.target,
            "ENVIRONMENT_PLATFORM_CONFLICT",
        )

        return installed

    def target(self):

        return self.installed_identity().target

    def route(self):

        return policy.route_for_target(
            self.target()
        )

    def local_identity(self):

        return local_firmware_identity(
            self.installed_identity()
        )

    def addon_version(self):

        value = self.addon_version_reader()

        version.parse_addon_version(value)

        return value

    def check_activity(self):

        return activity.check_activity(
            self.rpc_call,
            self.condition_visible,
            self.idle_seconds,
            self.api_get,
            self.abort_requested,
        )

    def check_explicit_activity(self):
        return activity.check_activity(
            self.rpc_call, self.condition_visible,
            lambda: policy.USER_IDLE_SECONDS,
            self.api_get, self.abort_requested,
        )

    def check_reboot(self):

        try:

            decision = self.reboot_reader.decision()

            if type(decision) is reboot.RebootDecision:

                return decision

        except Exception:

            pass

        return reboot.RebootDecision(
            reboot.UNAVAILABLE
        )

    def check_flash(self, publication):

        require(
            publication.target == self.target(),
            "FLASH_PUBLICATION_TARGET_MISMATCH",
        )

        return flash_space(publication)

    def check_health(self, publication):

        try:

            if publication.target != self.target():

                return False

            return essential_services_healthy(
                self.rpc_call,
                self.api_get,
            )

        except Exception:

            return False

    def laboratory_transport(self):

        require(
            self.laboratory is True
            and policy.execution_mode_allowed(True),
            "ENVIRONMENT_PRODUCTION_DISABLED",
        )

        # La construccion del proveedor no ejecuta
        # rclone ni abre el fichero de credenciales.

        return transport.GitHubTransport(laboratory=True)


def from_kodi(monitor, *, laboratory=True):

    require(
        policy.execution_mode_allowed(laboratory),
        "ENVIRONMENT_PRODUCTION_DISABLED",
    )

    import xbmc
    import xbmcaddon

    from lib.pvr_http import _tvh_api_get_json

    return FirmwareEnvironment(
        rpc_call=xbmc.executeJSONRPC,
        condition_visible=xbmc.getCondVisibility,
        idle_seconds=xbmc.getGlobalIdleTime,
        addon_version=lambda: (
            xbmcaddon.Addon(
                "service.cloud.masqelec"
            ).getAddonInfo("version")
        ),
        api_get=_tvh_api_get_json,
        abort_requested=monitor.abortRequested,
        laboratory=laboratory,
    )
