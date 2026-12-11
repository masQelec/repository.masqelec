#!/usr/bin/env python3
"""Apply the Cloud IPTV limit before systemd starts Tvheadend."""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from lib import early_log, pvr_iptv_limit, status_messages, tvheadend_lifecycle


def main():
    level = "INFO"
    try:
        status = pvr_iptv_limit.prestart()
    except tvheadend_lifecycle.LifecycleError as error:
        if error.args == ("LIFECYCLE_BUSY",):
            status = "DEFERRED_IPTV_LIMIT_BUSY"
        else:
            status = "IPTV_LIMIT_PRESTART_FAILED"
            level = "ERROR"
    except Exception as error:
        status = status_messages.exception_code(error)
        level = "ERROR"
    if status not in {"IPTV_LIMIT_VERIFIED", "IPTV_LIMIT_NO_NETWORK"}:
        early_log.emit("Límite IPTV. " + status_messages.describe(status), level, module="PVR")


if __name__ == "__main__":
    main()
