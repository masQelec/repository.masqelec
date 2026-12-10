#!/usr/bin/env python3
# -*- coding: utf-8 -*-

import os
import sys

from pathlib import Path

sys.path.insert(
    0,
    str(Path(__file__).resolve().parents[1]),
)

from lib import tvheadend_boot as boot
from lib import early_log, status_messages


def main():

    if sys.argv[1:] != ["--recover"]:

        print("TVH_EARLY_BOOT=INVALID_MODE")

        return 1

    if os.geteuid() != 0:

        print("TVH_EARLY_BOOT=BLOCKED_NOT_ROOT")

        return 1

    try:

        release = Path(
            "/etc/os-release"
        ).read_text()

        if not any(
            line.strip() in (
                "ID=coreelec",
                'ID="coreelec"',
            )
            for line in release.splitlines()
        ):

            print("TVH_EARLY_BOOT=BLOCKED_PLATFORM")

            return 1

        result = boot.recover_pending()
        early_log.emit(f"Recuperación de Tvheadend. {status_messages.describe(result)}")

        print(
            f"TVH_EARLY_BOOT={result}"
        )

        # La politica es secundaria respecto a la
        # recuperacion. Si falla, no bloquear TVH.
        try:

            from lib import tvheadend_boot_policy

            result = tvheadend_boot_policy.activate_at_boot()

            print(f"TVH_UPDATE_POLICY={result}")
            early_log.emit(f"Protección de Tvheadend. {status_messages.describe(result)}", module="PVR")

        except Exception as policy_error:

            print("TVH_UPDATE_POLICY=BLOCKED")
            early_log.emit("No se pudo aplicar la protección de Tvheadend.", "ERROR", module="PVR")
            print(
                "POLICY_ERROR_TYPE="
                + type(policy_error).__name__
            )

        try:
            from lib import pvr_hts_update
            result = pvr_hts_update.boot_recover()
            print(f"PVR_HTS_EARLY_BOOT={result}")
            failed = result.startswith(("BLOCKED", "FAILED", "MANUAL_RECOVERY"))
            early_log.emit(f"Actualización protegida del cliente PVR. {status_messages.describe(result)}",
                           "ERROR" if failed else "INFO", module="PVR")
        except Exception as error:
            print("PVR_HTS_EARLY_BOOT=BLOCKED_" + type(error).__name__)
            early_log.emit("No se pudo recuperar pvr.hts durante el arranque.", "ERROR", module="PVR")

        return 0

    except Exception as error:

        print(
            "TVH_EARLY_BOOT=RECOVERY_FAILED"
        )

        print(
            f"ERROR_TYPE={type(error).__name__}"
        )

        if isinstance(
            error, boot.BootRecoveryError
        ):
            print(f"ERROR_CODE={error}")
        early_log.emit("Falló la recuperación de Tvheadend durante el arranque.", "ERROR")

        return 1


if __name__ == "__main__":
    sys.exit(main())
