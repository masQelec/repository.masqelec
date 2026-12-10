"""Stage the paired HTSP client for the protected Kodi boot window."""

import hashlib
import io
import json
import os
import re
import shutil
import stat
import tempfile
import xml.etree.ElementTree as ET
import zipfile
from pathlib import Path

from lib import rclone_two_mount_atomic_install as atomic
from lib import tvheadend_activity as activity
from lib import tvheadend_backup as backup
from lib import tvheadend_boot_policy as boot_policy
from lib import tvheadend_kodi as kodi
from lib import tvheadend_lifecycle as lifecycle
from lib import tvheadend_manifest as manifest
from lib import tvheadend_package as transfer
from lib import tvheadend_platform as platform
from lib import tvheadend_staging as staging
from lib import tvheadend_transaction as transaction
from lib import tvheadend_update_policy as policy

ADDON_ID = "pvr.hts"
TARGET_VERSION = "21.3.1"
UPGRADE_FROM = {"21.2.6.1", "21.2.6.2.1", "21.3.0"}
ACTIVE = Path("/storage/.kodi/addons") / ADDON_ID
PREVIOUS_ROOT = Path("/storage/.kodi/userdata/addon_data/service.cloud.masqelec/pvr-hts-update")
ROOT = PREVIOUS_ROOT.with_name("pvr-hts-update-" + TARGET_VERSION)
LIBRARY = "pvr.hts.so.21.2.6.2"
LIMIT = 16 * 1024 * 1024


def require(condition, code):
    if not condition:
        raise ValueError(code)


def version(value):
    require(isinstance(value, str) and re.fullmatch(r"[0-9]{1,4}(?:\.[0-9]{1,4}){2,4}", value),
            "INVALID_PVR_HTS_VERSION")
    parts = tuple(map(int, value.split(".")))
    return parts + (0,) * (5 - len(parts))


def compare(left, right):
    left, right = version(left), version(right)
    return (left > right) - (left < right)


def addon_metadata(raw):
    require(0 < len(raw) <= 256 * 1024 and b"<!" not in raw, "INVALID_PVR_HTS_XML")
    addon = ET.fromstring(raw.decode("utf-8-sig", "strict"))
    require(addon.tag == "addon" and addon.get("id") == ADDON_ID, "WRONG_PVR_HTS_ADDON")
    version(addon.get("version"))
    return addon


def identify(folder):
    _, inventory = backup.inventory(folder)
    addon = addon_metadata((folder / "addon.xml").read_bytes())
    digest = inventory["tree_sha256"]
    return {"version": addon.get("version"), "binary_sha256": digest}


def validate_identity(record):
    require(isinstance(record, dict) and set(record) == {"version", "binary_sha256"}
            and isinstance(record["binary_sha256"], str)
            and re.fullmatch(r"[0-9a-f]{64}", record["binary_sha256"]), "INVALID_PVR_HTS_IDENTITY")
    version(record["version"])


def manager(active=None, root=None):
    active = ACTIVE if active is None else active
    root = ROOT if root is None else root
    return transaction.DirectoryTransaction(active, root, addon_id=ADDON_ID,
                                            identify=identify, compare=compare,
                                            validate=validate_identity)


def validate_zip(path, device):
    with zipfile.ZipFile(path) as archive:
        members = archive.infolist()
        require(0 < len(members) <= 256 and sum(m.file_size for m in members) <= LIMIT,
                "PVR_HTS_ZIP_LIMIT")
        names = set()
        for item in members:
            pieces = item.filename.rstrip("/").split("/")
            kind = stat.S_IFMT(item.external_attr >> 16)
            require(pieces[0] == ADDON_ID and (len(pieces) > 1 or item.is_dir())
                    and all(piece not in ("", ".", "..") for piece in pieces)
                    and not any(char in item.filename for char in "\\:\x00")
                    and tuple(pieces) not in names and not (item.flag_bits & 1)
                    and kind in (0, stat.S_IFDIR if item.is_dir() else stat.S_IFREG),
                    "UNSAFE_PVR_HTS_ZIP_MEMBER")
            names.add(tuple(pieces))
        addon = addon_metadata(archive.read(f"{ADDON_ID}/addon.xml"))
        require(addon.get("version") == TARGET_VERSION, "PVR_HTS_VERSION_MISMATCH")
        extension = addon.find("./extension[@point='kodi.pvrclient']")
        require(extension is not None and extension.get("library_linux") == LIBRARY,
                "WRONG_PVR_HTS_LIBRARY")
        with archive.open(f"{ADDON_ID}/{LIBRARY}") as stream:
            transfer._validate_elf(stream.read(64), device)


def compatible(device):
    return device.coreelec_build.startswith(("21.3.3-Omega_", "21.3.4-Omega_"))


def load_release(raw, device):
    data = json.loads(raw, object_pairs_hook=manifest._unique_object)
    require(isinstance(data, dict) and set(data) == {"schema", "targets"}
            and type(data["schema"]) is int and data["schema"] == 1
            and isinstance(data["targets"], dict), "INVALID_PVR_HTS_MANIFEST")
    item = data["targets"].get(device.target)
    if item is None:
        return None
    require(isinstance(item, dict) and set(item) == {"build", "version", "sha256", "size"}
            and item["version"] == TARGET_VERSION
            and isinstance(item["sha256"], str) and re.fullmatch(r"[0-9a-f]{64}", item["sha256"])
            and type(item["size"]) is int and 0 < item["size"] <= LIMIT,
            "INVALID_PVR_HTS_PACKAGE")
    return item if item["build"] == device.coreelec_build else None


def protected():
    return policy.inspect_policy(addon_id=ADDON_ID)


def previous_roots():
    return (PREVIOUS_ROOT.with_name(PREVIOUS_ROOT.name + "-21.3.0"), PREVIOUS_ROOT)


def pending_previous(root):
    tx = manager(ACTIVE, root)
    return (tx.journal.exists() and not (root / "confirmed").is_file()
            and tx.journal_state() != "ROLLED_BACK")


def recover_previous():
    recovered = False
    for root in previous_roots():
        if not (root / "journal.json").exists() or (root / "confirmed").is_file():
            continue
        with lifecycle.Lifecycle(root).locked():
            if pending_previous(root):
                require(boot_policy.boot_context(), "PVR_HTS_NOT_QUIESCENT")
                manager(ACTIVE, root).rollback(boot_policy.boot_context)
                recovered = True
    return recovered


def boot_recover():
    if recover_previous():
        return "PREVIOUS_ROLLED_BACK"
    tx = manager()
    if not tx.journal.exists():
        return "IDLE"
    with lifecycle.Lifecycle(ROOT).locked():
        require(boot_policy.boot_context(), "PVR_HTS_NOT_QUIESCENT")
        state = tx.inspect()
        current = state["state"]
        if current == "ROLLED_BACK":
            return current
        device = platform.detect()
        matching_build = compatible(device) and (ROOT / "build").read_text() == device.coreelec_build
        confirmed = (ROOT / "confirmed").is_file()
        if confirmed and (not matching_build or state["orientation"] != "NEW_ACTIVE"):
            return "MANAGED_BUILD_CHANGED"
        if matching_build and (current == "PREPARED" or confirmed):
            policy.ensure_offline_policy(
                policy.DATABASE, ROOT, boot_policy.boot_context,
                authorized=True, addon_id=ADDON_ID,
            )
            return current if confirmed else tx.swap(boot_policy.boot_context)
        return tx.rollback(boot_policy.boot_context)


def runtime_addon(rpc):
    return kodi.KodiController(rpc, None)._rpc(
        "Addons.GetAddonDetails",
        {"addonid": ADDON_ID, "properties": ["version", "enabled"]},
    )["addon"]


FACTORY = Path("/usr/share/kodi/addons") / ADDON_ID
FACTORY_SHA256 = {
    "Amlogic-ng.arm": "58700ab74663b7987a0fae71e73d882c6cc94cc0b57df3ca215bb35e0219d32b",
    "Amlogic-ne.aarch64": "e9a5adc3e4af2132168b374e081fca51ad4b9f561726ae343d38c655d641affb",
}
AUDITED_BUILDS = {
    "21.3.4-Omega_devel_20261209195402",
    "21.3.4-Omega_devel_20261209213100",
}


def mapped_library(pids, proc=Path("/proc")):
    found = set()
    for pid in pids:
        for line in (proc / str(pid) / "maps").read_text().splitlines():
            fields = line.split(maxsplit=5)
            if len(fields) != 6:
                continue
            path = fields[-1]
            name = Path(path.removesuffix(" (deleted)")).name
            if not re.fullmatch(r"pvr\.hts\.so(?:\.[0-9]+)*", name):
                continue
            major, minor = (int(value, 16) for value in fields[3].split(":"))
            found.add((pid, path, os.makedev(major, minor), int(fields[4])))
    require(len(found) == 1, "PVR_HTS_MAPPING_UNVERIFIED")
    return found.pop()


def effective_installation(rpc, device):
    details = runtime_addon(rpc)
    require(details.get("enabled") is True, "PVR_HTS_DISABLED")
    pids = boot_policy.kodi_processes()
    mapping = mapped_library(pids)
    _, path, dev, ino = mapping
    root = Path(path).parent
    library = root / LIBRARY
    require(root in (FACTORY, ACTIVE) and path == str(library)
            and library.resolve() == library, "PVR_HTS_MAPPING_PATH_UNVERIFIED")

    addon = addon_metadata((root / "addon.xml").read_bytes())
    extension = addon.find("./extension[@point='kodi.pvrclient']")
    require(extension is not None and extension.get("library_linux") == LIBRARY,
            "WRONG_PVR_HTS_LIBRARY")
    current = addon.get("version")
    require(version(details.get("version")) == version(current), "PVR_HTS_VERSION_CONTRADICTORY")
    with library.open("rb") as stream:
        info = os.fstat(stream.fileno())
        require((info.st_dev, info.st_ino) == (dev, ino), "PVR_HTS_MAPPING_INODE_MISMATCH")
        transfer._validate_elf(stream.read(64), device)
        stream.seek(0)
        digest = hashlib.sha256()
        for block in iter(lambda: stream.read(256 * 1024), b""):
            digest.update(block)
    identity = digest.hexdigest()
    if root == FACTORY and device.coreelec_build in AUDITED_BUILDS:
        require(current == TARGET_VERSION and identity == FACTORY_SHA256.get(device.target),
                "PVR_HTS_FACTORY_HASH_MISMATCH")
    require((library.stat().st_dev, library.stat().st_ino) == (dev, ino)
            and boot_policy.kodi_processes() == pids and mapped_library(pids) == mapping
            and runtime_addon(rpc) == details, "PVR_HTS_MAPPING_CHANGED")
    return root, current, identity


def run(branch, base, rpc, api_get):
    if branch != "21" or not (ACTIVE.is_dir() or FACTORY.is_dir()):
        return "UNSUPPORTED"
    try:
        device = platform.detect()
    except (OSError, platform.PlatformError):
        return "UNSUPPORTED"
    if not compatible(device):
        return "UNSUPPORTED"
    if any(pending_previous(root) for root in previous_roots()):
        return "DEFERRED_PREVIOUS_PVR_HTS_TRANSACTION"
    tx = manager()
    with lifecycle.Lifecycle(ROOT).locked():
        if tx.journal.exists():
            if (ROOT / "confirmed").is_file():
                try:
                    _, current, _ = effective_installation(rpc, device)
                except (OSError, ValueError, RuntimeError, TypeError, AttributeError):
                    return "DEFERRED_INSTALLED_STATE_UNVERIFIED"
                if compare(current, TARGET_VERSION) < 0:
                    return "DEFERRED_INSTALLED_STATE_UNVERIFIED"
                return "UP_TO_DATE" if protected() else "DEFERRED_BOOT_PROTECTION"
            current = tx.inspect()["state"]
            if current == "SWAPPED":
                try:
                    mapped_root, mapped_version, _ = effective_installation(rpc, device)
                    controller = kodi.KodiController(rpc, None)
                    pvr = controller._rpc("PVR.GetProperties", {"properties": ["available"]})
                    channels = controller._rpc("PVR.GetChannels", {
                        "channelgroupid": "alltv", "limits": {"start": 0, "end": 1},
                    })
                except (OSError, ValueError, RuntimeError, TypeError, AttributeError):
                    return "AWAITING_PVR_HEALTH"
                if (mapped_root == ACTIVE and mapped_version == TARGET_VERSION
                        and pvr.get("available") is True and channels.get("channels") and protected()):
                    atomic.install_exclusive(str(ROOT / "confirmed"), b"confirmed\n", 0o600)
                    return "UPDATED"
            return current
        try:
            effective = effective_installation(rpc, device)
        except (OSError, ValueError, RuntimeError, TypeError, AttributeError):
            return "DEFERRED_INSTALLED_STATE_UNVERIFIED"
        root, current, _ = effective
        if compare(current, TARGET_VERSION) >= 0:
            return "UP_TO_DATE"
        if root != ACTIVE or current not in UPGRADE_FROM or not boot_policy.policy_ready():
            return "DEFERRED_BOOT_PROTECTION"
        if not activity.check_activity(rpc, api_get).allowed:
            return "DEFERRED_ACTIVITY"
        transfer._check_route(branch, base)
        url = base.rstrip("/") + "/pvr/pvr.hts"
        raw = io.BytesIO()
        try:
            transfer._transfer(url + "/manifest.json", raw.write, 16384, manifest_request=True)
        except transfer.ManifestNotPublished:
            return "NOT_PUBLISHED"
        item = load_release(raw.getvalue(), device)
        if item is None:
            return "INCOMPATIBLE"
        with tempfile.TemporaryDirectory(dir=ROOT.parent) as scratch:
            scratch = Path(scratch)
            package = scratch / "package.zip"
            with package.open("wb") as stream:
                transfer._transfer(f"{url}/{device.target}/pvr.hts-{TARGET_VERSION}.zip",
                                   stream.write, item["size"], expected=item["size"])
            require(hashlib.sha256(package.read_bytes()).hexdigest() == item["sha256"],
                    "PVR_HTS_SHA256_MISMATCH")
            validate_zip(package, device)
            prepared = scratch / "prepared"
            candidate = prepared / "candidate"
            candidate.mkdir(parents=True, mode=0o700)
            prepared.chmod(0o700)
            staging.extract_validated_zip(package, candidate, addon_id=ADDON_ID)
            require(activity.check_activity(rpc, api_get).allowed
                    and effective_installation(rpc, device) == effective,
                    "PVR_HTS_STATE_CHANGED")
            atomic.install_exclusive(str(prepared / "build"), device.coreelec_build.encode(), 0o600)
            manager(ACTIVE, prepared).prepare()
            prepared.rename(ROOT)
            transaction.sync_directory(ROOT.parent)
        return "STAGED_FOR_BOOT"
