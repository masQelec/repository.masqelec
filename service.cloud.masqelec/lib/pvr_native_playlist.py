"""Coordinate an explicitly approved local playlist transition through Tvheadend."""

from collections import Counter
import hashlib
import json
import os
from pathlib import Path
import re
import stat
import tempfile
import time
from urllib.parse import urlsplit

from lib import status_messages
from lib import pvr_channel_metadata, pvr_playlist, pvr_playlist_convergence
from lib import tvheadend_boot as boot
from lib import tvheadend_transaction, tvheadend_version


TRANSITION_POLICY = pvr_channel_metadata.TRANSITION_POLICY
ROOT = boot.TRANSACTION_ROOT.parent
APPROVAL = ROOT / "playlist-transition-approval.json"
RECEIPT = ROOT / "playlist-transition-receipt.json"
UUID = re.compile(r"[0-9a-f]{32}")
DIGEST = re.compile(r"[0-9a-f]{64}")
CUID = re.compile(r"[A-Za-z0-9_.-]{1,128}")
ATTESTATIONS = {"add", "remove", "add_channels", "retire_channels"}


def digest(data):
    return hashlib.sha256(data).hexdigest()


def read_private(path):
    if not os.path.lexists(path):
        return None
    with os.fdopen(os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), "rb") as stream:
        info = os.fstat(stream.fileno())
        if not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid() or info.st_mode & 0o077:
            raise ValueError("UNSAFE_PLAYLIST_TRANSITION_FILE")
        data = stream.read(65537)
    if len(data) > 65536:
        raise ValueError("PLAYLIST_TRANSITION_FILE_TOO_LARGE")
    value = json.loads(data)
    if not isinstance(value, dict):
        raise ValueError("INVALID_PLAYLIST_TRANSITION_FILE")
    return value


def write_receipt(path, value):
    with tempfile.NamedTemporaryFile(dir=path.parent, prefix=".playlist-receipt-", delete=False) as stream:
        temporary = Path(stream.name)
        try:
            stream.write(json.dumps(value).encode("ascii"))
            stream.flush()
            os.fsync(stream.fileno())
            stream.close()
            os.replace(temporary, path)
            tvheadend_transaction.sync_directory(path.parent)
        finally:
            if temporary.exists():
                temporary.unlink()


def pending_networks(config):
    root = Path(config) / "input/iptv/networks"
    if not root.exists():
        return set()
    return {entry.name for entry in root.iterdir()
            if UUID.fullmatch(entry.name) and os.path.lexists(entry / ".playlist-transition")}


def busy(config=boot.ACTIVE_CONFIG, receipt=RECEIPT):
    return os.path.lexists(receipt) or bool(pending_networks(config))


def valid_rejections(pairs):
    return (
        isinstance(pairs, dict) and bool(pairs)
        and all(isinstance(new, str) and CUID.fullmatch(new)
                and isinstance(old, list) and bool(old)
                and all(isinstance(cuid, str) and CUID.fullmatch(cuid) for cuid in old)
                and len(set(old)) == len(old)
                for new, old in pairs.items())
        and sum(map(len, pairs.values())) <= 2048
    )


def valid_approval(plan):
    origin = urlsplit(plan["transport_origin"])
    expected = plan["kodi"]
    changes = plan["identity_changes"]
    return (
        plan["schema"] == 1
        and UUID.fullmatch(plan["network"])
        and ("binary_sha256" not in plan or DIGEST.fullmatch(plan["binary_sha256"]))
        and ("reject_matches" not in plan or valid_rejections(plan["reject_matches"]))
        and all(DIGEST.fullmatch(plan[k]) for k in ("old_sha256", "hls_template_sha256"))
        and type(plan["restart_until"]) is int
        and origin.scheme in ("http", "https") and bool(origin.hostname)
        and origin.username is None and not (origin.path or origin.query or origin.fragment)
        and set(changes) == ATTESTATIONS
        and all(isinstance(values, list) and len(values) <= 2048
                and all(isinstance(item, str) and 0 < len(item) <= 128 for item in values)
                and len(set(values)) == len(values) for values in changes.values())
        and set(expected) == {"present", "absent", "groups"}
        and bool(expected["present"])
        and all(isinstance(values, list) and len(values) <= 2048
                and all(isinstance(item, str) and item for item in values)
                and len(set(values)) == len(values) for values in expected.values())
        and not set(expected["present"]).intersection(expected["absent"])
    )


def native_call(post, endpoint, fields):
    ok, _, body = post("mpegts/network/" + endpoint, fields)
    if ok:
        try:
            result = json.loads(body)
            if isinstance(result, dict):
                return result
        except (ValueError, TypeError):
            pass
    return None


def kodi_converged(rpc, expected):
    ok, result, _ = rpc("PVR.GetChannels", params={"channelgroupid": "alltv"},
                        retries=0, log_on_error=False)
    if not ok or not isinstance(result, dict) or not isinstance(result.get("channels"), list):
        return False
    rows = result["channels"]
    names = Counter(entry["label"] for entry in rows if isinstance(entry, dict)
                    and isinstance(entry.get("label"), str))
    if any(names[name] != 1 for name in expected["present"]) or names.keys() & set(expected["absent"]):
        return False
    if not expected["groups"]:
        return True
    ok, result, _ = rpc("PVR.GetChannelGroups", params={"channeltype": "tv"},
                        retries=0, log_on_error=False)
    return (ok and isinstance(result, dict) and isinstance(result.get("channelgroups"), list)
            and set(expected["groups"]) <= {entry.get("label") for entry in result["channelgroups"]
                                           if isinstance(entry, dict)})


def profile_retirements(api_get, network, cuids):
    """Resolve the reviewed retirements against this device's live UUIDs."""
    grid = pvr_playlist_convergence._grid
    muxes = {}
    for row in grid(api_get, "mpegts/mux/grid"):
        cuid = str(row.get("iptv_cuid"))
        if row.get("network_uuid") == network and cuid in cuids:
            if cuid in muxes or not UUID.fullmatch(row.get("uuid") or ""):
                raise ValueError("UNVERIFIED_RETIREMENT_MUX")
            muxes[cuid] = row["uuid"]
    if set(muxes) != set(cuids) or len(set(muxes.values())) != len(cuids):
        raise ValueError("UNVERIFIED_RETIREMENT_MUX")

    services = {}
    retiring_muxes = set(muxes.values())
    for row in grid(api_get, "mpegts/service/grid"):
        mux = row.get("multiplex_uuid")
        if mux in retiring_muxes:
            if mux in services or not UUID.fullmatch(row.get("uuid") or ""):
                raise ValueError("UNVERIFIED_RETIREMENT_SERVICE")
            services[mux] = row["uuid"]
    retiring_services = set(services.values())
    if set(services) != retiring_muxes or len(retiring_services) != len(cuids):
        raise ValueError("UNVERIFIED_RETIREMENT_SERVICE")

    channels = {}
    for row in grid(api_get, "channel/grid"):
        links = row.get("services", [])
        if not retiring_services.intersection(links):
            continue
        if len(links) != 1 or links[0] in channels or not UUID.fullmatch(row.get("uuid") or ""):
            raise ValueError("UNVERIFIED_RETIREMENT_CHANNEL")
        channels[links[0]] = row["uuid"]
    if set(channels) != retiring_services or len(set(channels.values())) != len(cuids):
        raise ValueError("UNVERIFIED_RETIREMENT_CHANNEL")
    return ([muxes[cuid] for cuid in cuids],
            [channels[services[muxes[cuid]]] for cuid in cuids])


def automatic_plan(base, installed, api_get, playlist, credentials, fetch):
    policy = json.loads(TRANSITION_POLICY.read_text(
        encoding="utf-8"
    ))
    ts = fetch(base)
    hls = fetch(base, variant="hls")
    if (digest(ts.encode("utf-8")) != policy["ts_template_sha256"]
            or digest(hls.encode("utf-8")) != policy["hls_template_sha256"]):
        return None

    user = pvr_playlist.read_credentials(credentials)
    original, _ = pvr_playlist.render_playlist(ts, user)
    candidate, _ = pvr_playlist.render_playlist(hls, user)
    pvr_playlist.require_hls(candidate)
    if original != pvr_playlist.read_limited(playlist, pvr_playlist.MAX_PLAYLIST):
        return None
    origins = set()
    for data in (original, candidate):
        for url in pvr_playlist_convergence._urls(data):
            parsed = urlsplit(url)
            origins.add(f"{parsed.scheme}://{parsed.netloc}")
    if len(origins) != 1:
        return None

    try:
        networks = [row for row in pvr_playlist_convergence._grid(api_get, "mpegts/network/grid")
                    if row.get("url") == "file://" + str(playlist)]
        if len(networks) != 1 or not UUID.fullmatch(networks[0].get("uuid") or ""):
            return None
        network = networks[0]["uuid"]
        if pvr_playlist_convergence.check(api_get, playlist) != pvr_playlist_convergence.CONVERGED:
            return None
        muxes, channels = profile_retirements(api_get, network, policy["retire"])
    except (TypeError, ValueError):
        return None

    return {
        "schema": 1, "network": network, "old_sha256": digest(original),
        "hls_template_sha256": policy["hls_template_sha256"],
        "binary_sha256": installed["binary_sha256"], "transport_origin": origins.pop(),
        "restart_until": 0,
        **({"reject_matches": policy["reject_matches"]} if policy.get("reject_matches") else {}),
        "identity_changes": {"add": policy["add"], "add_channels": policy["add"],
                             "remove": muxes, "retire_channels": channels},
        "kodi": policy["kodi"],
    }


def coordinate(branch, verified, base, *, api_get, post, idle, restart, rpc, recheck,
               approval=APPROVAL, receipt=RECEIPT, config=boot.ACTIVE_CONFIG,
               playlist=pvr_playlist.PLAYLIST, credentials=pvr_playlist.CREDENTIALS,
               fetch=pvr_playlist.download_template, now=time.time, log=None):
    """Run under the existing Tvheadend lifecycle lock."""
    state = read_private(receipt)
    markers = pending_networks(config)
    version = tvheadend_version.parse_version(verified[1]["version"])
    if branch != "21" or version[0] != 21 or version < (21, 3, 20, 0):
        return {"status": "DEFERRED_NATIVE_PLAYLIST"} if state or markers else None
    plan = read_private(approval)
    persist_approval = not plan and not state and not markers
    if persist_approval:
        if not idle():
            return {"status": "DEFERRED_NATIVE_PLAYLIST_ACTIVITY"}
        plan = automatic_plan(base, verified[1], api_get, playlist, credentials, fetch)
    if not plan:
        return {"status": "DEFERRED_NATIVE_PLAYLIST"} if state or markers else None
    try:
        if not valid_approval(plan):
            raise ValueError("INVALID_PLAYLIST_TRANSITION_APPROVAL")
    except (KeyError, TypeError, ValueError):
        raise ValueError("INVALID_PLAYLIST_TRANSITION_APPROVAL") from None

    binary = plan.get("binary_sha256")
    if binary and binary != verified[1].get("binary_sha256"):
        if state or markers:
            return {"status": "DEFERRED_NATIVE_PLAYLIST_REVIEW"}
        if not idle():
            return {"status": "DEFERRED_NATIVE_PLAYLIST_ACTIVITY"}
        plan = automatic_plan(base, verified[1], api_get, playlist, credentials, fetch)
        if not plan or not valid_approval(plan):
            return {"status": "DEFERRED_NATIVE_PLAYLIST_REVIEW"}
        binary = plan["binary_sha256"]
        persist_approval = True

    def expired():
        return not binary and now() >= plan["restart_until"]

    approved = digest(json.dumps(plan, sort_keys=True).encode("utf-8"))
    net = plan["network"]
    current = digest(pvr_playlist.read_limited(playlist, pvr_playlist.MAX_PLAYLIST))
    if markers - {net} or (markers and not state):
        return {"status": "DEFERRED_NATIVE_PLAYLIST"}
    if state:
        if state.get("approval") != approved or state.get("network") != net:
            return {"status": "DEFERRED_NATIVE_PLAYLIST"}
        if not markers:
            if current != state["target"]:
                return {"status": "DEFERRED_NATIVE_PLAYLIST_REVIEW"}
            if pvr_playlist_convergence.check(api_get, playlist) != pvr_playlist_convergence.CONVERGED:
                return {"status": "DEFERRED_NATIVE_PLAYLIST_CONVERGENCE"}
            pending = state.get("metadata_pending", [])
            if (not isinstance(pending, list) or len(pending) > pvr_playlist_convergence.MAX_ENTRIES
                    or not all(isinstance(uuid, str) and UUID.fullmatch(uuid) for uuid in pending)):
                return {"status": "DEFERRED_CHANNEL_METADATA_REVIEW"}

            def remember(uuid):
                if uuid not in pending:
                    pending.append(uuid)
                    write_receipt(receipt, dict(state, metadata_pending=pending))

            def recheck_metadata():
                recheck()
                if pending_networks(config):
                    raise ValueError("NATIVE_PLAYLIST_TRANSITION_PENDING")

            status, counts = pvr_channel_metadata.repair(
                api_get, post, idle, recheck_metadata, playlist, net, state["target"],
                plan["hls_template_sha256"], remember=remember,
            )
            if status == "CHECK_KODI" and pending and not pvr_channel_metadata.persisted(config, pending):
                status = "DEFERRED_CHANNEL_METADATA_PERSISTENCE"
            if log is not None and status != "SKIPPED":
                log(f"Datos de canales. {status_messages.describe(status)} "
                    f"Revisados {counts.get('examined', 0)}, normalizados {counts.get('normalized', 0)}.")
            if status.startswith("DEFERRED_"):
                return {"status": status}
            if pending and status == "SKIPPED":
                return {"status": "DEFERRED_CHANNEL_METADATA_REVIEW"}
            if not kodi_converged(rpc, plan["kodi"]):
                return {"status": "DEFERRED_KODI_CONVERGENCE"}
            recheck()
            if digest(pvr_playlist.read_limited(playlist, pvr_playlist.MAX_PLAYLIST)) != state["target"]:
                return {"status": "DEFERRED_NATIVE_PLAYLIST_REVIEW"}
            if pending_networks(config):
                return {"status": "DEFERRED_NATIVE_PLAYLIST_RECOVERY"}
            receipt.unlink()
            tvheadend_transaction.sync_directory(receipt.parent)
            return {"status": "UPDATED"}
        if state.get("phase") == "restart_attempted":
            return {"status": "DEFERRED_NATIVE_PLAYLIST_RECOVERY"}
        if state.get("phase") != "staged":
            return {"status": "DEFERRED_NATIVE_PLAYLIST_REVIEW"}
        if current != plan["old_sha256"]:
            return {"status": "DEFERRED_NATIVE_PLAYLIST_REVIEW"}
    else:
        raw = fetch(base, variant="hls")
        if digest(raw.encode("utf-8")) != plan["hls_template_sha256"]:
            return {"status": "DEFERRED_NATIVE_PLAYLIST_REVIEW"}
        candidate, count = pvr_playlist.render_playlist(raw, pvr_playlist.read_credentials(credentials))
        target = digest(candidate)
        pvr_playlist.require_hls(candidate)
        if current == target:
            return {"status": "UNCHANGED", "channels": count}
        if current != plan["old_sha256"]:
            return {"status": "DEFERRED_NATIVE_PLAYLIST_REVIEW"}
        if expired() or not idle():
            return {"status": "DEFERRED_NATIVE_PLAYLIST_ACTIVITY"}
        try:
            entries = pvr_playlist_convergence._grid(api_get, "mpegts/network/grid")
        except ValueError:
            return {"status": "DEFERRED_NATIVE_PLAYLIST"}
        networks = [row for row in entries
                    if row.get("url") == "file://" + str(playlist)]
        if len(networks) != 1 or networks[0].get("uuid") != net:
            return {"status": "DEFERRED_NATIVE_PLAYLIST"}
        if len(candidate) > 1024 * 1024 or count > 2048:
            raise pvr_playlist.PlaylistError("HLS_PLAYLIST_METADATA_MISMATCH")
        form = {"uuid": net, "playlist": candidate.decode("utf-8"),
                "transport_origin": plan["transport_origin"]}
        if "reject_matches" in plan:
            form["reject_matches"] = json.dumps({
                "old_sha256": plan["old_sha256"], "new_sha256": target,
                "pairs": plan["reject_matches"],
            }, sort_keys=True, separators=(",", ":"))
        preview = native_call(post, "preview_playlist", form)
        expected = dict(ambiguous=0, unresolved_cuid=0, active_removals=0, pending_dvr_removals=0,
                        unmatched_new=len(plan["identity_changes"]["add"]),
                        unmatched_old=len(plan["identity_changes"]["remove"]),
                        matched=count - len(plan["identity_changes"]["add"]))
        if (not preview or "reason" in preview
                or any(type(preview.get(key)) is not int or preview[key] != value
                       for key, value in expected.items())
                or not isinstance(preview.get("revision"), str)
                or not DIGEST.fullmatch(preview["revision"])):
            raise pvr_playlist.PlaylistError("HLS_PLAYLIST_METADATA_MISMATCH")
        recheck()
        if expired() or not idle():
            return {"status": "DEFERRED_NATIVE_PLAYLIST_ACTIVITY"}
        state = {"approval": approved, "network": net, "target": target, "phase": "prepared"}
        if persist_approval:
            approval.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            write_receipt(approval, plan)
        write_receipt(receipt, state)
        result = native_call(post, "stage_playlist",
                             dict(form, revision=preview["revision"],
                                  identity_changes=json.dumps(plan["identity_changes"])))
        markers = pending_networks(config)
        if not result or (result.get("status") != "restart_required" and not result.get("reason")):
            return {"status": "DEFERRED_NATIVE_PLAYLIST_REVIEW"}
        if result.get("reason"):
            if markers:
                return {"status": "DEFERRED_NATIVE_PLAYLIST_REVIEW"}
            receipt.unlink()
            tvheadend_transaction.sync_directory(receipt.parent)
            return {"status": "DEFERRED_NATIVE_PLAYLIST"}
        if markers != {net}:
            return {"status": "DEFERRED_NATIVE_PLAYLIST_REVIEW"}
        state = dict(state, phase="staged")
        write_receipt(receipt, state)

    recheck()
    if expired() or not idle():
        return {"status": "DEFERRED_NATIVE_PLAYLIST_ACTIVITY"}
    write_receipt(receipt, dict(state, phase="restart_attempted"))
    restart()
    return {"status": "DEFERRED_NATIVE_PLAYLIST_RECOVERY"}
