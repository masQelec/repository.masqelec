"""Persistent user download consent, bound to the authenticated manifest."""
import hashlib
import os
import time

from lib import firmware_state as state

REMINDER_SECONDS = 86400


class DownloadConsent:
    def __init__(self, journal, ui, *, clock=time.time):
        self.journal = journal
        self.ui = ui
        self.clock = clock
        self.path = journal.manager.state / "download-consent.json"

    def __call__(self, release, identity):
        self.journal.manager.require_lock()
        self.journal.require_current_release(release)
        digest = hashlib.sha256(release.raw_manifest).hexdigest()
        exists = os.path.lexists(self.path)
        now = int(self.clock())
        if exists:
            record = state.decode_state(state.read_private_file(self.path))
            state.require(
                type(record) is dict
                and set(record) == {"schema", "digest", "accepted", "at"}
                and type(record["schema"]) is int and record["schema"] == 1
                and state.valid_sha256(record["digest"])
                and type(record["accepted"]) is bool
                and type(record["at"]) is int and record["at"] >= 0,
                "INVALID_DOWNLOAD_CONSENT",
            )
            if record["digest"] == digest:
                if record["accepted"]:
                    return True
                if 0 <= now - record["at"] < REMINDER_SECONDS:
                    return False
        accepted = self.ui.offer_download(identity.version, release.publication) is True
        state.atomic_write_state(
            self.path,
            {"schema": 1, "digest": digest, "accepted": accepted, "at": int(self.clock())},
            create=not exists,
        )
        return accepted
