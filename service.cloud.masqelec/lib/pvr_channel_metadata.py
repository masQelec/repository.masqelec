"""Restore playlist names for channels in the managed IPTV bouquet."""

from collections import Counter
import hashlib
import json
import os
from pathlib import Path
import re
import stat

from lib import pvr_config, pvr_playlist_convergence as convergence, pvr_playlist_metadata
from lib import tvheadend_transaction

UUID = re.compile(r"[0-9a-f]{32}")
TRANSITION_POLICY = Path(__file__).with_name("pvr_hls_transition_policy.json")


def index_grid(api_get, endpoint):
    rows = convergence._grid(api_get, endpoint)
    indexed = {}
    for row in rows:
        uuid = row.get("uuid")
        if not isinstance(uuid, str) or not UUID.fullmatch(uuid) or uuid in indexed:
            raise ValueError("INVALID_METADATA_GRID")
        indexed[uuid] = row
    return indexed


def inventory(api_get, playlist, network, raw):
    metadata = pvr_playlist_metadata.parse_metadata(raw)
    urls = convergence._urls(raw)
    if any(count != 1 for count in urls.values()) or len(urls) != len(metadata):
        raise ValueError("AMBIGUOUS_METADATA_PLAYLIST")
    expected = {entry.cuid: (entry, url) for entry, url in zip(metadata, urls)}

    networks = index_grid(api_get, "mpegts/network/grid")
    local = [uuid for uuid, row in networks.items() if row.get("url") == "file://" + str(playlist)]
    if local != [network] or networks[network].get("num_mux") != len(expected):
        raise ValueError("UNVERIFIED_METADATA_NETWORK")
    bouquets = index_grid(api_get, "bouquet/grid")
    owned = [uuid for uuid, row in bouquets.items()
             if row.get("source") == "iptv-network://" + network]
    if len(owned) != 1:
        raise ValueError("UNVERIFIED_METADATA_BOUQUET")
    bouquet = owned[0]

    muxes = index_grid(api_get, "mpegts/mux/grid")
    services = index_grid(api_get, "mpegts/service/grid")
    channels = index_grid(api_get, "channel/grid")
    if any(not isinstance(row.get("multiplex_uuid"), str) for row in services.values()):
        raise ValueError("INCOMPLETE_METADATA_LINKS")
    by_mux = Counter(row["multiplex_uuid"] for row in services.values())
    links = Counter()
    for row in channels.values():
        members = row.get("services")
        if not isinstance(members, list) or not all(isinstance(item, str) for item in members):
            raise ValueError("INCOMPLETE_METADATA_LINKS")
        links.update(members)

    managed = {uuid: row for uuid, row in muxes.items() if row.get("network_uuid") == network}
    seen = set()
    for mux in managed.values():
        cuid = mux.get("iptv_cuid")
        if not isinstance(cuid, str) or cuid in seen or cuid not in expected:
            raise ValueError("AMBIGUOUS_METADATA_CUID")
        seen.add(cuid)
        entry, url = expected[cuid]
        if (mux.get("iptv_url") != url or mux.get("iptv_sname") != entry.name
                or str(mux.get("channel_number")) != str(entry.number)):
            raise ValueError("UNVERIFIED_METADATA_MUX")
    if seen != expected.keys():
        raise ValueError("INCOMPLETE_METADATA_MUXES")

    counts = dict(examined=0, normalized=0, unchanged=0, excluded=0, ambiguous=0)
    candidates, identities = {}, {}
    for uuid, channel in channels.items():
        if channel.get("bouquet") != bouquet:
            continue
        counts["examined"] += 1
        members = channel["services"]
        if len(members) != 1 or links[members[0]] != 1:
            counts["ambiguous"] += 1
            continue
        service = services.get(members[0], {})
        mux_id = service.get("multiplex_uuid")
        if not isinstance(mux_id, str) or mux_id not in managed or by_mux[mux_id] != 1:
            counts["excluded"] += 1
            continue
        mux = managed[mux_id]
        entry, _ = expected[mux["iptv_cuid"]]
        name = channel.get("name")
        auto = channel.get("autoname")
        if (not isinstance(name, str) or type(auto) is not bool
                or str(channel.get("number")) != str(entry.number)):
            counts["excluded"] += 1
        elif name == entry.name:
            counts["unchanged"] += 1
        elif auto:
            counts["excluded"] += 1
        else:
            candidates[uuid] = (channel, mux_id, entry.name)
        identities[uuid] = (members[0], mux_id, entry.cuid)
    return counts, candidates, channels, identities


def persisted(config, channels):
    """Wait for Tvheadend's deferred idnode save before closing the receipt."""
    directory = Path(config) / "channel/config"
    try:
        for uuid in channels:
            if not isinstance(uuid, str) or not UUID.fullmatch(uuid):
                return False
            with os.fdopen(os.open(directory / uuid,
                                   os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW), "rb") as stream:
                if not stat.S_ISREG(os.fstat(stream.fileno()).st_mode):
                    return False
                data = stream.read(65537)
                if len(data) > 65536:
                    return False
                saved = json.loads(data)
                # The native property is PO_NOSAVE. An empty fixed name
                # reconstructs automatic naming when the channel loads.
                if (not isinstance(saved, dict) or saved.get("name") not in (None, "")
                        or saved.get("autoname", True) is not True):
                    return False
                os.fsync(stream.fileno())
        tvheadend_transaction.sync_directory(directory)
    except (OSError, ValueError):
        return False
    return True


def repair(api_get, post, idle, recheck, playlist, network, target, template, *, remember):
    """Under the lifecycle lock, resume from live state after any interruption."""
    counts = dict(examined=0, normalized=0, unchanged=0, excluded=0, ambiguous=0)
    status = "DEFERRED_CHANNEL_METADATA_REVIEW"

    def snapshot():
        raw = convergence._read_playlist(playlist)
        if hashlib.sha256(raw).hexdigest() != target:
            raise ValueError("METADATA_PLAYLIST_CHANGED")
        result = inventory(api_get, playlist, network, raw)
        if convergence._read_playlist(playlist) != raw:
            raise ValueError("METADATA_PLAYLIST_CHANGED")
        return result

    try:
        policy = json.loads(TRANSITION_POLICY.read_text(encoding="utf-8"))
        if template != policy["hls_template_sha256"]:
            return "SKIPPED", counts
        counts, candidates, _, identities = snapshot()
        for uuid, (before, mux, name) in candidates.items():
            status = "DEFERRED_CHANNEL_METADATA_REVIEW"
            _, current, _, current_identities = snapshot()
            if current.get(uuid) != (before, mux, name):
                return status, counts
            if current_identities.get(uuid) != identities[uuid]:
                return status, counts
            recheck()
            status = "DEFERRED_CHANNEL_METADATA_ACTIVITY"
            if not idle():
                return status, counts
            status = "DEFERRED_CHANNEL_METADATA_REVIEW"
            if hashlib.sha256(convergence._read_playlist(playlist)).hexdigest() != target:
                return status, counts
            remember(uuid)
            status = "DEFERRED_CHANNEL_METADATA_RECOVERY"
            pvr_config.save(post, "idnode/save", {"uuid": uuid, "autoname": True})
            _, _, channels, after_identities = snapshot()
            after = channels.get(uuid, {})
            # Automatic naming can change the effective public icon.
            preserved = ("uuid", "bouquet", "services", "number", "enabled", "tags",
                         "epgauto", "dvr_pre_time", "dvr_pst_time", "icon")
            if before.get("epgauto") is not True:
                preserved += ("epggrab",)
            if (after.get("name") != name or after.get("autoname") is not True
                    or after_identities.get(uuid) != identities[uuid]
                    or any(after.get(key) != before.get(key) for key in preserved)):
                return status, counts
            counts["normalized"] += 1
        return "CHECK_KODI", counts
    except (OSError, ValueError, RuntimeError, TypeError, KeyError):
        return status, counts
