"""Stage the paired HTSP client for the protected Kodi boot window."""

import hashlib
import os
import re
import shutil
import stat
import tempfile
import uuid
import xml.etree.ElementTree as ET
import zipfile
from pathlib import Path

from lib import rclone_two_mount_atomic_install as atomic
from lib import tvheadend_activity as activity
from lib import tvheadend_backup as backup
from lib import tvheadend_boot_install as boot_install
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
ACTIVE = Path("/storage/.kodi/addons") / ADDON_ID
PREVIOUS_ROOT = Path("/storage/.kodi/userdata/addon_data/service.cloud.masqelec/pvr-hts-update")
# Cloud anterior reconoce esta ruta y puede revertir un intercambio pendiente.
ROOT = PREVIOUS_ROOT
FACTORY = Path("/usr/share/kodi/addons") / ADDON_ID
FACTORY_LIB = Path("/usr/lib/kodi/addons") / ADDON_ID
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


def library_name(addon):
    extension = addon.findall("./extension[@point='kodi.pvrclient']")
    name = extension[0].get("library_linux", "") if len(extension) == 1 else ""
    require(re.fullmatch(r"pvr\.hts\.so(?:\.[0-9]+)*", name), "WRONG_PVR_HTS_LIBRARY")
    return name


def required_abis(addon):
    result = {}
    for item in addon.findall("./requires/import"):
        name = item.get("addon")
        require(name and name not in result, "INVALID_PVR_HTS_REQUIREMENTS")
        result[name] = (version(item.get("version")), version(item.get("minversion", item.get("version"))))
        require(result[name][1] <= result[name][0], "INVALID_PVR_HTS_REQUIREMENTS")
    require("kodi.binary.instance.pvr" in result, "MISSING_PVR_ABI")
    return result


def library_abi(header, device):
    transfer._validate_elf(header, device)
    offset = 36 if device.elf_bits == 32 else 48
    require(len(header) >= (52 if device.elf_bits == 32 else 64)
            and header[16:18] == b"\x03\x00", "INVALID_PVR_HTS_LIBRARY_ELF")
    return header[offset:offset + 4]


def verified_factory(device, package):
    factory = addon_metadata((FACTORY / "addon.xml").read_bytes())
    library = FACTORY / library_name(factory)
    digest = dict(package.factory_sha256).get((device.coreelec_version, device.coreelec_build))
    require(digest and library.resolve() == library
            and hashlib.sha256(library.read_bytes()).hexdigest() == digest,
            "PVR_HTS_FACTORY_HASH_MISMATCH")
    return factory


def validate_zip(path, device, package):
    require(package.size <= LIMIT and path.stat().st_size == package.size
            and hashlib.sha256(path.read_bytes()).hexdigest() == package.sha256,
            "PVR_HTS_PACKAGE_INTEGRITY")
    factory = verified_factory(device, package)
    available = required_abis(factory)
    with (FACTORY / library_name(factory)).open("rb") as stream:
        abi = library_abi(stream.read(64), device)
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
        require(addon.get("version") == package.version, "PVR_HTS_VERSION_MISMATCH")
        needs = required_abis(addon)
        require(needs.keys() == available.keys() and all(
            available[name][1] <= minimum <= maximum <= available[name][0]
            for name, (maximum, minimum) in needs.items()
        ), "PVR_HTS_KODI_ABI_MISMATCH")
        with archive.open(f"{ADDON_ID}/{library_name(addon)}") as stream:
            header = stream.read(64)
            require(library_abi(header, device) == abi, "PVR_HTS_ELF_ABI_MISMATCH")
            digest = hashlib.sha256(header)
            for block in iter(lambda: stream.read(256 * 1024), b""):
                digest.update(block)
        require(archive.testzip() is None, "PVR_HTS_ZIP_CRC")
        return digest.hexdigest()


def protected():
    return policy.inspect_policy(addon_id=ADDON_ID)


def previous_roots():
    return tuple(root for root in sorted(ROOT.parent.glob(PREVIOUS_ROOT.name + "-*"))
                 if re.fullmatch(r"\d+(?:\.\d+){2,4}", root.name[len(PREVIOUS_ROOT.name) + 1:]))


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


def boot_intent():
    marker = ROOT / "build"
    return marker.read_text() if marker.is_file() else ""


def boot_recover():
    recovered_previous = recover_previous()
    tx = manager()
    if not tx.journal.exists():
        return "PREVIOUS_ROLLED_BACK" if recovered_previous else "IDLE"
    with lifecycle.Lifecycle(ROOT).locked():
        require(boot_policy.boot_context(), "PVR_HTS_NOT_QUIESCENT")
        state = tx.inspect()
        current = state["state"]
        if current == "ROLLED_BACK":
            return current
        device = platform.detect()
        matching_build = boot_intent() == platform.boot_identity(device)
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


def mapped_library(pids, proc=Path("/proc"), *, allow_absent=False):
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
    if allow_absent and not found:
        return None
    require(len(found) == 1, "PVR_HTS_MAPPING_UNVERIFIED")
    return found.pop()


def missing_effective_installation(rpc):
    if os.path.lexists(ACTIVE):
        return False
    result = kodi.KodiController(rpc, None)._rpc("Addons.GetAddons", {"installed": True})
    if not isinstance(result, dict):
        return False
    addons = result.get("addons")
    limits = result.get("limits")
    if (not isinstance(addons, list) or not isinstance(limits, dict) or limits.get("start") != 0
            or limits.get("end") != len(addons) or limits.get("total") != len(addons)
            or any(not isinstance(addon, dict) or not isinstance(addon.get("addonid"), str)
                   or addon["addonid"] == ADDON_ID for addon in addons)):
        return False
    pids = boot_policy.kodi_processes()
    return bool(pids) and mapped_library(pids, allow_absent=True) is None


def effective_installation(rpc, device):
    try:
        details = runtime_addon(rpc)
    except kodi.KodiAddonError:
        if missing_effective_installation(rpc):
            return None, None, None
        raise
    require(details.get("enabled") is True, "PVR_HTS_DISABLED")
    pids = boot_policy.kodi_processes()
    mapping = mapped_library(pids)
    _, path, dev, ino = mapping
    library_root = Path(path).parent
    root = FACTORY if library_root == FACTORY_LIB else library_root
    require(root in (FACTORY, ACTIVE), "PVR_HTS_MAPPING_PATH_UNVERIFIED")
    addon = addon_metadata((root / "addon.xml").read_bytes())
    library = library_root / library_name(addon)
    require(path == str(library) and library.resolve() == library, "PVR_HTS_MAPPING_PATH_UNVERIFIED")
    current = addon.get("version")
    # For factory code, the loaded inode can differ from Kodi's inventory.
    # A user-loaded binary must agree with Kodi's registered copy.
    if root == ACTIVE:
        require(version(details.get("version")) == version(current), "PVR_HTS_VERSION_CONTRADICTORY")
    with library.open("rb") as stream:
        info = os.fstat(stream.fileno())
        require((info.st_dev, info.st_ino) == (dev, ino), "PVR_HTS_MAPPING_INODE_MISMATCH")
        library_abi(stream.read(64), device)
        stream.seek(0)
        digest = hashlib.sha256()
        for block in iter(lambda: stream.read(256 * 1024), b""):
            digest.update(block)
    identity = digest.hexdigest()
    require((library.stat().st_dev, library.stat().st_ino) == (dev, ino)
            and boot_policy.kodi_processes() == pids and mapped_library(pids) == mapping
            and runtime_addon(rpc) == details, "PVR_HTS_MAPPING_CHANGED")
    return root, current, identity



def archive_terminal(lock, state):
    backup.validate_private(ROOT)
    lock.history.mkdir(mode=0o700, exist_ok=True)
    backup.validate_private(lock.history)
    ROOT.rename(lock.history / (state.lower() + "-" + uuid.uuid4().hex))
    transaction.sync_directory(lock.history)
    transaction.sync_directory(ROOT.parent)


def confirm(tx, record, rpc, device):
    try:
        root, current, _ = effective_installation(rpc, device)
        controller = kodi.KodiController(rpc, None)
        pvr = controller._rpc("PVR.GetProperties", {"properties": ["available"]})
        channels = controller._rpc("PVR.GetChannels", {
            "channelgroupid": "alltv", "limits": {"start": 0, "end": 1},
        })
        if (root == ACTIVE and current == record["new"]["version"]
                and record["orientation"] == "NEW_ACTIVE"
                and tx.inspect(identities=True) == record and identify(ACTIVE) == record["new"]
                and pvr.get("available") is True and channels.get("channels")
                and protected()):
            atomic.install_exclusive(str(ROOT / "confirmed"), b"confirmed\n", 0o600)
            return "UPDATED"
    except (OSError, ValueError, RuntimeError, TypeError, AttributeError):
        pass
    return "AWAITING_PVR_HEALTH"


def run(branch, base, rpc, api_get):
    try:
        device = platform.detect()
    except (OSError, platform.PlatformError):
        return "UNSUPPORTED"
    if any(pending_previous(root) for root in previous_roots()):
        return "DEFERRED_PREVIOUS_PVR_HTS_TRANSACTION"

    tx = manager()
    with lifecycle.Lifecycle(ROOT).locked() as lock:
        failed = None
        if tx.journal.exists():
            if (ROOT / "confirmed").is_file():
                if not protected():
                    return "DEFERRED_BOOT_PROTECTION"
                # A confirmed update can outlive a change of the factory image.
                # Preserve the journal and re-evaluate the effective version.
                archive_terminal(lock, "CONFIRMED")
            else:
                record = tx.inspect(identities=True)
                if record["state"] == "ROLLED_BACK":
                    failed = record["new"]
                elif boot_intent() != platform.boot_identity(device):
                    return "DEFERRED_PREVIOUS_PVR_HTS_TRANSACTION"
                elif record["state"] == "SWAPPED":
                    return confirm(tx, record, rpc, device)
                else:
                    return "STAGED_FOR_BOOT"

        try:
            effective = effective_installation(rpc, device)
        except (OSError, ValueError, RuntimeError, TypeError, AttributeError):
            return "DEFERRED_INSTALLED_STATE_UNVERIFIED"
        origin, current, installed_digest = effective
        try:
            offers = transfer.fetch_manifest(branch, base, addon_id=ADDON_ID, protected=True)
        except transfer.ManifestNotPublished:
            return "NOT_PUBLISHED"
        item = manifest.select_audited_package(offers, device)
        if item is None:
            return "NO_COMPATIBLE_TARGET"
        if not FACTORY.is_dir():
            return "DEFERRED_FACTORY_ABI_UNVERIFIED"
        if origin == FACTORY and installed_digest != dict(item.factory_sha256).get(
            (device.coreelec_version, device.coreelec_build)
        ):
            return "DEFERRED_INSTALLED_STATE_UNVERIFIED"
        if item.size > LIMIT or not boot_install.dynamic_loader_ready() or not boot_policy.policy_ready():
            return "DEFERRED_BOOT_PROTECTION"
        if not activity.check_activity(rpc, api_get).allowed:
            return "DEFERRED_ACTIVITY"
        with tempfile.TemporaryDirectory(dir=ROOT.parent) as scratch:
            scratch = Path(scratch)
            package = scratch / "package.zip"
            with package.open("xb") as stream:
                transfer._transfer(f"{base}/{item.path}", stream.write, item.size, expected=item.size)
            digest = validate_zip(package, device, item)
            if item.version == current and digest == installed_digest:
                return "UP_TO_DATE"
            prepared = scratch / "prepared"
            candidate = prepared / "candidate"
            candidate.mkdir(parents=True, mode=0o700)
            prepared.chmod(0o700)
            staging.extract_validated_zip(package, candidate, addon_id=ADDON_ID)
            require(activity.check_activity(rpc, api_get).allowed
                    and effective_installation(rpc, device) == effective
                    and boot_install.dynamic_loader_ready(), "PVR_HTS_STATE_CHANGED")
            if failed is not None and identify(candidate) == failed:
                return "FAILED_PACKAGE_BLOCKED"
            if origin in (None, FACTORY) and not os.path.lexists(ACTIVE):
                seed = scratch / "factory-seed"
                expected = identify(FACTORY)
                shutil.copytree(FACTORY, seed, symlinks=True)
                require(identify(seed) == expected, "PVR_HTS_FACTORY_SEED_CHANGED")
                if identify(candidate) == expected:
                    return "DEFERRED_PVR_FACTORY_DISCOVERY"
                transaction.sync_tree(seed)
                seed.rename(ACTIVE)
                transaction.sync_directory(ACTIVE.parent)
            atomic.install_exclusive(str(prepared / "build"), platform.boot_identity(device).encode(), 0o600)
            manager(ACTIVE, prepared).prepare()
            if failed is not None:
                archive_terminal(lock, "ROLLED_BACK")
            prepared.rename(ROOT)
            transaction.sync_directory(ROOT.parent)
        return "STAGED_FOR_BOOT"
