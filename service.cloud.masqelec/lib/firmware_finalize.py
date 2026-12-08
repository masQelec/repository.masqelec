# -*- coding: utf-8 -*-
"""Resolucion persistente posterior al arranque.

P334C1: exclusivamente laboratorio.
No descarga, no entrega firmware y no reinicia.
"""

from lib import firmware_policy as policy
from lib import firmware_post_boot as post
from lib import firmware_recovery as recovery
from lib import firmware_retirement as retirement
from lib import firmware_state as state
from lib import firmware_transaction as tx


class FirmwareFinalizeError(RuntimeError):
    """Resultado de instalacion no consolidable."""


def require(condition, code):

    if not condition:

        raise FirmwareFinalizeError(code)


class FirmwareFinalizer:

    def __init__(
        self,
        journal,
        verifier,
    ):

        require(
            isinstance(
                journal,
                tx.FirmwareTransaction,
            )
            and policy.execution_mode_allowed(
                journal.manager.laboratory
            ),
            "PRODUCTION_FINALIZATION_DISABLED",
        )

        require(
            isinstance(
                verifier,
                post.FirmwarePostBoot,
            )
            and verifier.journal is journal,
            "INVALID_FINALIZATION_VERIFIER",
        )

        self.journal = journal
        self.manager = journal.manager
        self.verifier = verifier

        self.retirement = (
            retirement.FirmwareRetirement(
                journal
            )
        )

    def verify_context(self, data):

        self.manager.require_lock()

        require(
            self.journal.read() == data,
            "FINALIZATION_TRANSACTION_CHANGED",
        )

        observed = self.verifier.io.observe()

        require(
            observed.origin_boot_id
            != observed.current_boot_id,
            "FINALIZATION_REBOOT_NOT_CONFIRMED",
        )

        require(
            recovery.recover_decision(
                observed
            ) == "POST_BOOT_VERIFICATION_REQUIRED",
            "INVALID_FINALIZATION_CONTEXT",
        )

        self.manager.require_empty_update_directory()

        state.sync_file_directory(
            self.journal.path
        )

        return observed

    def resolve(
        self,
        *,
        authorized=False,
    ):

        require(
            authorized is True,
            "FINALIZATION_NOT_AUTHORIZED",
        )

        self.manager.require_lock()

        data = self.journal.read()

        if data["phase"] in (
            tx.COMPLETED,
            tx.FAILED,
        ):

            # Un fallo durante el archivo no debe
            # obligar a repetir la instalacion.
            return post.PostBootResult(
                data["phase"],
                data["reason"],
            )

        require(
            data["phase"] in post.POST_BOOT_PHASES,
            "INVALID_FINALIZATION_PHASE",
        )

        result = self.verifier.verify(
            authorized=True
        )

        require(
            isinstance(
                result,
                post.PostBootResult,
            ),
            "INVALID_POST_BOOT_RESULT",
        )

        if result.status in (
            post.WAITING_REBOOT,
            post.WAITING_VERIFICATION,
            post.WAITING_SERVICE_HEALTH,
            post.BLOCKED,
        ):

            # No convertir indisponibilidad de
            # servicios en un fallo permanente.
            return result

        require(
            result.status in (
                post.COMPLETED,
                post.FAILED,
            ),
            "UNKNOWN_POST_BOOT_STATUS",
        )

        observed = self.verify_context(data)

        require(
            tx.REASON_PATTERN.fullmatch(
                result.reason
            ) is not None,
            "INVALID_FINALIZATION_REASON",
        )

        # HANDOFF_INTENT no demuestra por si solo
        # que el TAR llegara al instalador.
        #
        # Si la instalacion no coincide y no existe
        # una entrega acreditada, no penalizar el
        # paquete automaticamente.

        if (
            result.status == post.FAILED
            and data["phase"] == tx.HANDOFF_INTENT
        ):

            return post.PostBootResult(
                post.BLOCKED,
                "INSTALLATION_ATTEMPT_UNPROVEN",
            )

        # POST_BOOT_VERIFY ya acredita que existio
        # un contexto previo susceptible de resolucion.

        release = self.journal.publication(data)

        if result.status == post.FAILED:

            # Registrar el SHA256 antes de cerrar
            # el diario como FAILED.
            #
            # Si no se puede persistir el bloqueo,
            # conservar la transaccion activa.

            self.journal.registry.record_failure(
                release,
                self.journal.key,
                authorized=True,
            )

            require(
                self.journal.registry.package_blocked(
                    release.publication.package.sha256
                ),
                "FAILED_PACKAGE_NOT_REGISTERED",
            )

            state.sync_file_directory(
                self.journal.registry.path
            )

        self.verify_context(data)

        if data["phase"] != tx.POST_BOOT_VERIFY:

            data = self.journal.advance(
                data["phase"],
                tx.POST_BOOT_VERIFY,
                "POST_BOOT_RESULT_CONFIRMED",
                authorized=True,
            )

        self.verify_context(data)

        destination = (
            tx.COMPLETED
            if result.status == post.COMPLETED
            else tx.FAILED
        )

        completed = self.journal.advance(
            tx.POST_BOOT_VERIFY,
            destination,
            result.reason,
            authorized=True,
        )

        require(
            completed["phase"] == destination,
            "FINALIZATION_NOT_PERSISTED",
        )

        return result

    def archive(
        self,
        *,
        authorized=False,
    ):

        require(
            authorized is True,
            "FINALIZATION_ARCHIVE_NOT_AUTHORIZED",
        )

        self.manager.require_lock()

        data = self.journal.read()

        require(
            data["phase"] in (
                tx.COMPLETED,
                tx.FAILED,
            ),
            "FINALIZATION_NOT_TERMINAL",
        )

        return self.retirement.archive(
            authorized=True
        )
