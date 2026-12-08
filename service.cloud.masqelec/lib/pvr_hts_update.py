"""Stage the paired HTSP client for the protected Kodi boot window."""

import hashlib
import io
import json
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
TARGET_VERSION = "21.3.0"
UPGRADE_FROM = {"21.2.6.1", "21.2.6.2.1"}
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
    return device.coreelec_build.startswith("21.3.3-Omega_")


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


def recover_previous():
    previous = manager(ACTIVE, PREVIOUS_ROOT)
    if not (PREVIOUS_ROOT / "journal.json").exists() or (PREVIOUS_ROOT / "confirmed").is_file():
        return False
    with lifecycle.Lifecycle(PREVIOUS_ROOT).locked():
        require(boot_policy.boot_context(), "PVR_HTS_NOT_QUIESCENT")
        if previous.inspect()["state"] == "ROLLED_BACK":
            return False
        previous.rollback(boot_policy.boot_context)
        return True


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


def run(branch, base, rpc, api_get):
    if branch != "21" or not ACTIVE.is_dir():
        return "UNSUPPORTED"
    try:
        device = platform.detect()
    except (OSError, platform.PlatformError):
        return "UNSUPPORTED"
    if not compatible(device):
        return "UNSUPPORTED"
    previous = manager(ACTIVE, PREVIOUS_ROOT)
    if previous.journal.exists() and not (PREVIOUS_ROOT / "confirmed").is_file():
        state = previous.inspect()
        if state != {"state": "ROLLED_BACK", "orientation": "OLD_ACTIVE"}:
            return "DEFERRED_PREVIOUS_PVR_HTS_TRANSACTION"
    tx = manager()
    with lifecycle.Lifecycle(ROOT).locked():
        if tx.journal.exists():
            if (ROOT / "confirmed").is_file():
                return "UP_TO_DATE" if protected() else "DEFERRED_BOOT_PROTECTION"
            current = tx.inspect()["state"]
            if current == "SWAPPED":
                try:
                    details = runtime_addon(rpc)
                    controller = kodi.KodiController(rpc, None)
                    pvr = controller._rpc("PVR.GetProperties", {"properties": ["available"]})
                    channels = controller._rpc("PVR.GetChannels", {
                        "channelgroupid": "alltv", "limits": {"start": 0, "end": 1},
                    })
                    mapped = any(str(ACTIVE / LIBRARY) in Path(f"/proc/{pid}/maps").read_text()
                                 for pid in boot_policy.kodi_processes())
                except (kodi.KodiAddonError, FileNotFoundError):
                    return "AWAITING_PVR_HEALTH"
                if (details["enabled"] and details["version"] == TARGET_VERSION and mapped
                        and pvr["available"] is True and channels.get("channels") and protected()):
                    atomic.install_exclusive(str(ROOT / "confirmed"), b"confirmed\n", 0o600)
                    return "UPDATED"
            return current
        current = addon_metadata((ACTIVE / "addon.xml").read_bytes()).get("version")
        if compare(current, TARGET_VERSION) >= 0:
            return "UP_TO_DATE"
        if current not in UPGRADE_FROM or not boot_policy.policy_ready():
            return "DEFERRED_BOOT_PROTECTION"
        installed = runtime_addon(rpc)
        if installed["enabled"] is not True or installed["version"] != current:
            return "DEFERRED_INSTALLED_STATE_UNVERIFIED"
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
                    and addon_metadata((ACTIVE / "addon.xml").read_bytes()).get("version") == current,
                    "PVR_HTS_STATE_CHANGED")
            atomic.install_exclusive(str(prepared / "build"), device.coreelec_build.encode(), 0o600)
            manager(ACTIVE, prepared).prepare()
            prepared.rename(ROOT)
            transaction.sync_directory(ROOT.parent)
        return "STAGED_FOR_BOOT"
