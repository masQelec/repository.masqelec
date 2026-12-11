"""Limit concurrent streams on IPTV networks using Cloud's managed playlist."""

import hashlib
import json
import os
import re
import stat
import tempfile
import time
from pathlib import Path

from lib import pvr_config
from lib import pvr_playlist_convergence as playlist
from lib import rclone_two_mount_atomic_install as atomic
from lib import tvheadend_backup as backup
from lib import tvheadend_boot as boot
from lib import tvheadend_boot_install as install
from lib import tvheadend_health as health
from lib import tvheadend_lifecycle as lifecycle
from lib import tvheadend_transaction as transaction


MAX_STREAMS = 3
UUID = re.compile(r"[0-9a-f]{32}")
CLASS = "iptv_auto_network"
DROPIN = "70-masqelec-iptv-limit.conf"
RUNNER = boot.ADDON_ROOT / "tools/tvheadend_iptv_prestart.py"
UNIT = f"[Service]\nExecStartPre=-/usr/bin/python3 {RUNNER}\n".encode("ascii")
READY = frozenset({"IPTV_LIMIT_APPLIED", "IPTV_LIMIT_VERIFIED", "IPTV_LIMIT_NO_NETWORK"})


class LimitError(RuntimeError):
    pass


def desired(value):
    if value is not None and type(value) is not int:
        raise LimitError("IPTV_LIMIT_INVALID_VALUE")
    return value if value is not None and 1 <= value <= MAX_STREAMS else MAX_STREAMS


def unique_object(pairs):
    value = {}
    for key, item in pairs:
        if key in value:
            raise LimitError("IPTV_LIMIT_DUPLICATE_FIELD")
        value[key] = item
    return value


def fingerprint(meta):
    return meta.st_dev, meta.st_ino, meta.st_size, meta.st_mtime_ns, meta.st_ctime_ns


def read_config(path):
    backup.validate_directory(path.parent)
    before = path.lstat()
    if (before.st_uid != os.geteuid() or before.st_mode & 0o022
            or not stat.S_ISREG(before.st_mode) or before.st_nlink != 1
            or not 0 < before.st_size <= 256 * 1024):
        raise LimitError("IPTV_LIMIT_UNSAFE_CONFIG")
    with os.fdopen(os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), "rb") as stream:
        if fingerprint(os.fstat(stream.fileno())) != fingerprint(before):
            raise LimitError("IPTV_LIMIT_CONFIG_CHANGED")
        raw = stream.read(before.st_size + 1)
        if fingerprint(os.fstat(stream.fileno())) != fingerprint(before) or fingerprint(path.lstat()) != fingerprint(before):
            raise LimitError("IPTV_LIMIT_CONFIG_CHANGED")
    data = json.loads(raw, object_pairs_hook=unique_object)
    if not isinstance(data, dict):
        raise LimitError("IPTV_LIMIT_UNSAFE_CONFIG")
    return raw, data, before


def config_root(config):
    return Path(config) / "input/iptv/networks"


def is_managed(data):
    # Tvheadend's native save omits "class" for IPTV. On reload it selects
    # the automatic IPTV class from the URL inside input/iptv/networks.
    return data.get("url") == playlist.PLAYLIST_URL and data.get("class") in (None, CLASS)


def managed(config):
    root = config_root(config)
    if not os.path.lexists(root):
        return {}
    backup.validate_directory(root)
    result = {}
    for entry in sorted(root.iterdir()):
        if not UUID.fullmatch(entry.name):
            continue
        path = entry / "config"
        if not os.path.lexists(path):
            continue
        raw, data, meta = read_config(path)
        if is_managed(data):
            result[entry.name] = (path, raw, data, meta)
    return result


def online(api_get, api_post, *, config=boot.ACTIVE_CONFIG, wait=time.sleep):
    """Called under the lifecycle lock, with only native idnode writes."""
    try:
        rows = playlist._grid(api_get, "mpegts/network/grid")
    except ValueError:
        return "DEFERRED_IPTV_LIMIT_API"
    live = [row.get("uuid") for row in rows if row.get("url") == playlist.PLAYLIST_URL]
    if any(not isinstance(uuid, str) or not UUID.fullmatch(uuid) for uuid in live) or len(set(live)) != len(live):
        raise LimitError("IPTV_LIMIT_INVALID_NETWORK")
    disk = managed(config)
    if set(live) != disk.keys():
        return "DEFERRED_IPTV_LIMIT_PERSISTENCE"
    if not live:
        return "IPTV_LIMIT_NO_NETWORK"

    def effective(uuid):
        node = pvr_config.single_node(api_get, "idnode/load", {"uuid": uuid})
        props = pvr_config.properties(node)
        if (node.get("uuid") != uuid or node.get("class") != CLASS
                or pvr_config.property_value(props, "url", str) != playlist.PLAYLIST_URL):
            raise LimitError("IPTV_LIMIT_NETWORK_CHANGED")
        return props.get("max_streams", {}).get("value")

    changed = False
    for uuid in live:
        value = effective(uuid)
        target = desired(value)
        if value != target:
            target = min(target, desired(disk[uuid][2].get("max_streams")))
            pvr_config.save(api_post, "idnode/save", {"uuid": uuid, "max_streams": target})
            changed = True
        if effective(uuid) != target:
            return "DEFERRED_IPTV_LIMIT_READBACK"
        path = disk[uuid][0]
        # Tvheadend debounces idnode saves for three seconds.
        for attempt in range(21):
            try:
                _, data, _ = read_config(path)
            except FileNotFoundError:
                return "DEFERRED_IPTV_LIMIT_PERSISTENCE"
            if not is_managed(data):
                raise LimitError("IPTV_LIMIT_NETWORK_CHANGED")
            stored = data.get("max_streams")
            if type(stored) is int and stored == target:
                break
            if attempt < 20 and wait(0.25):
                return "DEFERRED_IPTV_LIMIT_PERSISTENCE"
        else:
            return "DEFERRED_IPTV_LIMIT_PERSISTENCE"
    return "IPTV_LIMIT_APPLIED" if changed else "IPTV_LIMIT_VERIFIED"


def replace_config(path, original, data, meta, quiescent):
    with tempfile.NamedTemporaryFile(dir=path.parent, prefix=".cloud-iptv-", delete=False) as stream:
        temporary = Path(stream.name)
        try:
            os.fchown(stream.fileno(), meta.st_uid, meta.st_gid)
            os.fchmod(stream.fileno(), stat.S_IMODE(meta.st_mode))
            stream.write((json.dumps(data, ensure_ascii=False, allow_nan=False, indent=2) + "\n").encode())
            stream.flush()
            os.fsync(stream.fileno())
            backup.require_stopped(quiescent)
            raw, _, observed = read_config(path)
            if raw != original or fingerprint(meta) != fingerprint(observed):
                raise LimitError("IPTV_LIMIT_CONFIG_CHANGED")
            os.replace(temporary, path)
            transaction.sync_directory(path.parent)
            _, verified, _ = read_config(path)
            if verified != data:
                raise LimitError("IPTV_LIMIT_OFFLINE_READBACK")
        finally:
            temporary.unlink(missing_ok=True)


def offline(config, archive, quiescent):
    """Change only the active network config in a proven pre-start window."""
    backup.require_stopped(quiescent)
    networks = managed(config)
    changes = []
    for uuid, (path, raw, data, meta) in networks.items():
        value = data.get("max_streams")
        target = desired(value)
        if value != target:
            changes.append((uuid, path, raw, dict(data, max_streams=target), meta))
    if not changes:
        return "IPTV_LIMIT_VERIFIED" if networks else "IPTV_LIMIT_NO_NETWORK"
    archive.mkdir(mode=0o700, exist_ok=True)
    backup.validate_private(archive)
    for uuid, path, raw, data, meta in changes:
        backup.require_stopped(quiescent)
        saved = archive / (uuid + ".json")
        create = not os.path.lexists(saved)
        if create:
            atomic.install_exclusive(str(saved), raw, 0o600)
        # Reuse the same verified backup reader and keep the first original.
        saved_info = saved.lstat()
        if (saved_info.st_uid != os.geteuid() or stat.S_IMODE(saved_info.st_mode) != 0o600
                or not 0 < saved_info.st_size <= 256 * 1024):
            raise LimitError("IPTV_LIMIT_UNSAFE_BACKUP")
        digest = backup.read_file(saved, saved_info.st_size)
        if create and digest != hashlib.sha256(raw).hexdigest():
            raise LimitError("IPTV_LIMIT_UNSAFE_BACKUP")
        replace_config(path, raw, data, meta, quiescent)
    return "IPTV_LIMIT_OFFLINE_APPLIED"


def prestart_context(ctl=install.systemctl, processes=health.find_tvheadend_processes):
    def owned_start():
        state = install.properties(ctl, boot.TVH_UNIT, "ActiveState", "SubState", "MainPID", "ControlPID")
        return state == {
            "ActiveState": "activating", "SubState": "start-pre",
            "MainPID": "0", "ControlPID": str(os.getpid()),
        }
    return owned_start() and not processes() and owned_start()


def prestart():
    if not install.is_coreelec_root() or not prestart_context():
        return "DEFERRED_IPTV_LIMIT_PRESTART"
    root = boot.TRANSACTION_ROOT
    with lifecycle.Lifecycle(root).locked():
        # ExecStartPre runs after the boot recovery unit. The same lock
        # excludes recovery and the cap applies only to the active tree.
        return offline(boot.ACTIVE_CONFIG, root.parent / "iptv-limit-originals", prestart_context)


def ensure_prestart(*, ctl=install.systemctl, folder=install.SYSTEMD_DIR):
    if not install.is_coreelec_root():
        return
    backup.validate_directory(folder)
    atomic._trusted_folder(str(folder))
    unit = folder / (boot.TVH_UNIT + ".d")
    unit.mkdir(mode=0o755, exist_ok=True)
    backup.validate_directory(unit)
    atomic._trusted_folder(str(unit))
    dropin = unit / DROPIN
    if not os.path.lexists(dropin):
        try:
            atomic.install_exclusive(str(dropin), UNIT, 0o644)
        except FileExistsError:
            pass
    install.verify_existing(dropin, UNIT)
    state = install.properties(ctl, boot.TVH_UNIT, "DropInPaths", "NeedDaemonReload")
    if str(dropin) not in state["DropInPaths"].split() or state["NeedDaemonReload"] == "yes":
        ctl("daemon-reload")
        state = install.properties(ctl, boot.TVH_UNIT, "DropInPaths", "LoadState")
        if state["LoadState"] != "not-found" and str(dropin) not in state["DropInPaths"].split():
            raise LimitError("IPTV_LIMIT_PRESTART_NOT_LOADED")
