"""Isolated logind adapter with a transaction-bound reboot operation."""
import sys
import os
import hashlib
import stat
import fcntl
import hmac
from pathlib import Path


def request(fd, digest, parent_pid):
    from lib import firmware_install as install
    from lib import firmware_policy as policy
    from lib import firmware_reboot as reboot
    from lib import firmware_transaction as tx
    from lib import firmware_storage as storage
    from lib import firmware_state as state
    from lib import firmware_trust as trust
    from lib import firmware_environment as env

    if not policy.production_enabled() or os.geteuid() != 0:
        return install.UNKNOWN
    if os.getppid() != parent_pid or parent_pid <= 1:
        return install.UNKNOWN
    manager = storage.FirmwareWorkspace(
        storage.PRODUCTION_ROOT, storage.PRODUCTION_UPDATE, laboratory=False,
    )
    storage.validate_directory(manager.root, private=True)
    info = os.fstat(fd)
    if not (stat.S_ISREG(info.st_mode) and info.st_uid == 0
            and info.st_nlink == 1 and stat.S_IMODE(info.st_mode) == 0o600):
        return install.UNKNOWN
    # The inherited descriptor shares the parent's open file description.
    # Check that a separate open cannot obtain the exclusive lock.
    other = os.open(manager.lock_path, os.O_RDONLY | os.O_NOFOLLOW)
    try:
        try:
            fcntl.flock(other, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            pass
        else:
            fcntl.flock(other, fcntl.LOCK_UN)
            return install.UNKNOWN
    finally:
        os.close(other)
    # A separate lock holder is insufficient: this descriptor must
    # itself share the locked open file description.
    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    manager._lock_fd = fd
    manager.require_lock()
    journal = tx.FirmwareTransaction(
        manager, env.read_installed_identity().target, trust.load_trusted_public_key(),
    )

    def authorized():
        if os.getppid() != parent_pid:
            return False
        manager.require_lock()
        raw = state.read_private_file(journal.path)
        if not hmac.compare_digest(hashlib.sha256(raw).hexdigest(), digest):
            return False
        data = journal.validate(state.decode_state(raw))
        if not (
            data["phase"] == tx.REBOOT_PENDING
            and data["reason"] == install.REBOOT_REQUEST_INTENT
            and data["origin_boot_id"] == tx.read_boot_id()
        ):
            return False
        journal.require_current_release(journal.publication(data))
        return True

    if not authorized():
        return install.UNKNOWN
    reader = reboot.DBusReadOnly()
    bus = reader.dbus.SystemBus(private=True)
    try:
        owner = reader.get_name_owner(bus, reboot.LOGIN_SERVICE, reboot.QUERY_TIMEOUT_SECONDS)
        decision = reboot.evaluate_snapshot(reader.read_snapshot(bus))
        if str(reader.get_name_owner(bus, reboot.LOGIN_SERVICE, reboot.QUERY_TIMEOUT_SECONDS)) != str(owner):
            return install.UNKNOWN
        if decision.status in (reboot.PENDING, reboot.UNAVAILABLE):
            return install.UNKNOWN
        if not decision.allowed:
            return install.REJECTED
        if not authorized():
            return install.UNKNOWN
        if os.getppid() != parent_pid:
            return install.UNKNOWN
        response = bus.call_blocking(
            str(owner), reboot.LOGIN_PATH, reboot.LOGIN_IFACE,
            "Reboot", "b", (reader.dbus.Boolean(False),), timeout=10,
        )
        return install.ACCEPTED if response is None else install.UNKNOWN
    finally:
        bus.close()


def main():
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
    from lib import firmware_reboot as reboot
    if len(sys.argv) == 1:
        print(reboot.DBusReadOnly().decision().status, flush=True)
        return 0
    if len(sys.argv) == 5 and sys.argv[1] == "request":
        from lib import firmware_install as install
        try:
            result = request(int(sys.argv[2]), sys.argv[3], int(sys.argv[4]))
        except Exception:
            result = install.UNKNOWN
        print(result, flush=True)
        return 0
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
