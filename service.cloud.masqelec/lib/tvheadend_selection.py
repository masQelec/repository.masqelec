"""Use the firmware selector for the updater and for runtime identity checks."""
import os
import hashlib
import runpy
import shutil
import stat
import subprocess
from pathlib import Path

from lib import tvheadend_transaction as tx

FACTORY = Path("/usr/share/kodi/addons/service.tvheadend43")
SELECTOR = Path("/usr/lib/coreelec/tvheadend-select.py")


def selected(user, factory=FACTORY, selector=SELECTOR):
    # Keep the pre-R31 behavior on firmware without the selector.
    if not selector.is_file():
        return factory if not os.path.lexists(user) and factory.is_dir() else user
    try:
        result = subprocess.run(
            ["/usr/bin/python3", str(selector), "--path"], stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL, text=True, timeout=30, check=False,
        )
    except (OSError, subprocess.SubprocessError) as error:
        raise tx.TransactionError("TVH_SELECTION_UNVERIFIED") from error
    for root in (factory, user):
        if result.returncode == 0 and result.stdout == str(root) + "\n":
            return root
    raise tx.TransactionError("TVH_SELECTION_UNVERIFIED")


def running_root(user):
    """Prove the process matches the packaged binary and the firmware selection."""
    from lib import tvheadend_health as health

    before = health.read_service()
    if not before.running:
        raise tx.TransactionError("TVH_PROCESS_UNVERIFIED")
    proc = Path("/proc") / str(before.pid)
    executable = Path(os.readlink(proc / "exe"))
    root = executable.parent.parent
    if root not in (FACTORY, user) or executable != root / "bin/tvheadend":
        raise tx.TransactionError("TVH_PROCESS_UNVERIFIED")
    if SELECTOR.is_file() and selected(user) != root:
        raise tx.TransactionError("TVH_SELECTION_CONTRADICTORY")
    with (proc / "environ").open("rb") as stream:
        raw = stream.read(1024 * 1024 + 1)
    if len(raw) > 1024 * 1024:
        raise tx.TransactionError("TVH_PROCESS_ENVIRONMENT_UNVERIFIED")
    prefix = b"MASQELEC_TVH_ADDON_ROOT="
    hints = [value[len(prefix):] for value in raw.split(b"\0") if value.startswith(prefix)]
    if hints and hints != [os.fsencode(root)]:
        raise tx.TransactionError("TVH_SELECTION_CONTRADICTORY")
    token, digest = health.prove_process(before.pid, executable)
    if (digest != tx.identity(root)["binary_sha256"] or health.read_service() != before
            or health.process_token(before.pid, executable) != token):
        raise tx.TransactionError("TVH_PROCESS_UNVERIFIED")
    return root


def seed_factory(factory, active, transaction_root, expected):
    """Provide an exchangeable rollback copy without replacing the running factory tree."""
    if active.parent.resolve() != active.parent:
        raise tx.TransactionError("UNSAFE_ACTIVE_ADDON_PARENT")
    seed = transaction_root / "factory-seed"
    needed = sum(path.stat().st_size for path in factory.rglob("*") if path.is_file())
    if shutil.disk_usage(transaction_root).free < needed + 32 * 1024 * 1024:
        raise tx.TransactionError("INSUFFICIENT_FACTORY_SEED_SPACE")
    shutil.copytree(factory, seed, symlinks=True)
    tx.sync_tree(seed)
    if tx.identity(seed) != expected:
        raise tx.TransactionError("FACTORY_SEED_IDENTITY_MISMATCH")
    if os.path.lexists(active):
        if active.resolve() != active or not stat.S_ISDIR(active.lstat().st_mode):
            raise tx.TransactionError("UNSAFE_ACTIVE_ADDON_PATH")
        # The superseded addon remains in the private transaction archive.
        tx.atomic_exchange(seed, active)
    else:
        os.rename(seed, active)
        tx.sync_directory(active.parent)
        tx.sync_directory(transaction_root)


SELECTOR_SHA256 = "64f8987b528c2a5b86d2a0214c656774dc63596810dfc3088bc4b179391cec12"


def audited_selector():
    try:
        return hashlib.sha256(SELECTOR.read_bytes()).hexdigest() == SELECTOR_SHA256
    except OSError:
        return False


def verify_candidate(candidate):
    if not audited_selector():
        raise tx.TransactionError("TVH_SELECTOR_NOT_AUDITED")
    runpy.run_path(str(SELECTOR))["inspect"](candidate, FACTORY)
