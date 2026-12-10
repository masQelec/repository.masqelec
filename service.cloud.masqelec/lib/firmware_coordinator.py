# -*- coding: utf-8 -*-
"""Ensamblaje del actualizador de firmware.

Exclusivamente laboratorio.
No habilita el runtime ni instala firmware real.
"""

import os

from pathlib import Path

from lib import firmware_cycle as cycle
from lib import firmware_bootstrap as bootstrap
from lib import firmware_environment as environment
from lib import firmware_trust as trust
from lib import firmware_reboot_provider as reboot_provider
from lib import firmware_finalize as finalize
from lib import firmware_install as install
from lib import firmware_policy as policy
from lib import firmware_post_boot as post
from lib import firmware_prepare as prepare
from lib import firmware_resume as resume
from lib import firmware_storage as storage
from lib import firmware_transaction as tx
from lib import firmware_transport as transport


class FirmwareCoordinatorError(RuntimeError):
    """Ensamblaje no autorizado."""


def require(condition, code):

    if not condition:

        raise FirmwareCoordinatorError(code)


def _build_cycle(
    *,
    manager,
    laboratory,
    target,
    trusted_public_key,
    transport_provider,
    library_lock,
    pvr_lock,
    kernel_path,
    system_path,
    identity_provider,
    installed_identity_provider,
    addon_version_provider,
    activity_check,
    reboot_check,
    flash_check,
    health_provider,
    abort_requested,
    simulated_reboot,
    initialize_registry=False,
    production_bootstrap=None,
    production_reboot=False,
    ui=None,
    explicit_activity_check=None,
):

    require(
        policy.execution_mode_allowed(laboratory),
        "PRODUCTION_COORDINATOR_DISABLED",
    )

    require(
        isinstance(
            manager,
            storage.FirmwareWorkspace,
        )
        and manager.laboratory is laboratory,
        "LABORATORY_WORKSPACE_REQUIRED",
    )

    require(
        (
            (
                laboratory is True
                and type(transport_provider) in (
                    transport.RcloneTransport,
                    transport.GitHubTransport,
                )
            )
            or (
                laboratory is False
                and type(transport_provider)
                is transport.GitHubTransport
            )
        )
        and transport_provider.laboratory is laboratory,
        "LABORATORY_TRANSPORT_REQUIRED",
    )

    require(
        type(initialize_registry) is bool,
        "INVALID_INITIALIZATION_AUTHORIZATION",
    )

    for callback in (
        identity_provider,
        installed_identity_provider,
        addon_version_provider,
        activity_check,
        reboot_check,
        flash_check,
        health_provider,
        abort_requested,
    ) + (
        () if production_reboot
        else (simulated_reboot,)
    ):

        require(
            callable(callback),
            "INVALID_COORDINATOR_PROVIDER",
        )

    policy.route_for_target(target)

    journal = tx.FirmwareTransaction(
        manager,
        target,
        trusted_public_key,
    )

    if production_reboot:

        require(
            laboratory is False,
            "REAL_REBOOT_FORBIDDEN_IN_LABORATORY",
        )

        requester = reboot_provider.LogindRebootRequest(
            journal,
            reader=simulated_reboot,
            abort_requested=abort_requested,
        )

        request_callback = requester.request

    else:

        request_callback = simulated_reboot


    def fetch():

        return transport.fetch_release(
            manager,
            transport_provider,
            target,
            trusted_public_key,
            abort_requested=abort_requested,
        )

    if not laboratory:
        require(ui is not None, "PRODUCTION_FIRMWARE_UI_REQUIRED")

    def download(
        release,
        local_identity,
        addon_version,
    ):

        require(
            release.publication.target == target,
            "DOWNLOAD_TARGET_MISMATCH",
        )

        if ui is not None:
            try:
                ui.begin_download(release.publication)
            except Exception:
                pass
            transport_provider.package_progress = ui.update_download

        try:
            return transport.download_package(
                manager,
                transport_provider,
                release,
                trusted_public_key,
                local_identity,
                addon_version,
                authorized=True,
                abort_requested=abort_requested,
            )
        except Exception:
            if ui is not None and not abort_requested():
                ui.notify("No se ha podido descargar o verificar la actualización.")
            raise
        finally:
            if ui is not None:
                transport_provider.package_progress = None
                ui.close_download()

    preparer = prepare.FirmwarePrepare(
        journal,
        download_provider=download,
        abort_requested=abort_requested,
    )

    installer = install.FirmwareInstaller(
        journal,
        library_lock=library_lock,
        pvr_lock=pvr_lock,
        activity_check=activity_check,
        flash_check=flash_check,
        refresh_release=fetch,
        request_reboot=request_callback,
        reboot_check=reboot_check,
        ui=ui,
        explicit_activity_check=explicit_activity_check,
    )

    verifier = post.FirmwarePostBoot(
        journal,
        kernel_path=kernel_path,
        system_path=system_path,
        identity_provider=installed_identity_provider,
        health_provider=health_provider,
    )

    finalizer = finalize.FirmwareFinalizer(
        journal,
        verifier,
    )

    recovery = resume.FirmwareResume(
        journal,
        installer,
        finalizer,
        superseding_release_provider=fetch,
    )

    coordinator = cycle.FirmwareCycle(
        journal,
        preparer=preparer,
        recovery=recovery,
        installer=installer,
        release_provider=fetch,
        identity_provider=identity_provider,
        addon_version_provider=addon_version_provider,
        abort_requested=abort_requested,
        ui=ui,
    )

    # La inicializacion no puede regenerar
    # silenciosamente un registro desaparecido.

    with manager.locked():

        if not laboratory:

            require(
                initialize_registry is False
                and production_bootstrap is not None
                and production_reboot is True,
                "INVALID_PRODUCTION_BOOTSTRAP_CONTEXT",
            )

            bootstrap.FirmwareBootstrap(
                journal
            ).initialize(
                production_bootstrap,
                authorized=True,
            )

            return coordinator

        if not os.path.lexists(
            journal.registry.path
        ):

            require(
                initialize_registry is True,
                "RELEASE_REGISTRY_INITIALIZATION_REQUIRED",
            )

            require(
                not os.path.lexists(journal.path),
                "TRANSACTION_WITHOUT_RELEASE_REGISTRY",
            )

            manager.require_empty_update_directory()

            journal.registry.initialize(
                authorized=True
            )

        else:

            journal.registry.read()

    return coordinator


def build_laboratory_cycle(**options):

    return _build_cycle(
        laboratory=True,
        **options,
    )


def build_production_cycle(
    monitor,
    *,
    library_lock,
    pvr_lock,
):
    """Construye exclusivamente el contexto real autorizado."""

    require(
        policy.production_enabled(),
        "PRODUCTION_COORDINATOR_DISABLED",
    )

    trusted_key = trust.load_trusted_public_key()

    env = environment.from_kodi(
        monitor,
        laboratory=False,
    )

    target = env.target()

    initial = bootstrap.load_bootstrap(
        target,
        trusted_key,
    )

    manager = storage.FirmwareWorkspace(
        storage.PRODUCTION_ROOT,
        storage.PRODUCTION_UPDATE,
        laboratory=False,
    )

    manager.initialize()

    import xbmc
    import xbmcaddon
    import xbmcgui
    import xbmcvfs
    from lib.firmware_ui import FirmwareUI

    provider = transport.GitHubTransport(
        laboratory=False,
    )

    return _build_cycle(
        manager=manager,
        laboratory=False,
        target=target,
        trusted_public_key=trusted_key,
        transport_provider=provider,
        library_lock=library_lock,
        pvr_lock=pvr_lock,
        kernel_path=environment.KERNEL,
        system_path=environment.SYSTEM,
        identity_provider=env.local_identity,
        installed_identity_provider=env.installed_identity,
        addon_version_provider=env.addon_version,
        activity_check=env.check_activity,
        reboot_check=env.check_reboot,
        flash_check=env.check_flash,
        health_provider=env.check_health,
        abort_requested=env.abort_requested,
        simulated_reboot=env.reboot_reader,
        initialize_registry=False,
        production_bootstrap=initial,
        production_reboot=True,
        ui=FirmwareUI(
            xbmcgui, localize=xbmcaddon.Addon().getLocalizedString, monitor=monitor, kodi=xbmc,
            prompt_directory=xbmcvfs.translatePath("special://temp"),
        ),
        explicit_activity_check=env.check_explicit_activity,
    )
