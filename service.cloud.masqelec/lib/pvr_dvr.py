"""Read and repair the default Tvheadend DVR profile through the native API."""
import json
import os
from pathlib import Path
import subprocess
import time

from lib import pvr_config, pvr_iptv_limit, tvheadend_activity, tvheadend_boot


DESTINATION = "/storage/recordings"
DVR_CLASS = "dvrconfig"
GRID_LIMIT = 128
GUARD = 15 * 60


def short_api(api, path, **kwargs):
    kwargs["timeout_s"] = min(1.5, kwargs.get("timeout_s", 1.5))
    return api(path, **kwargs)


def grid(api, endpoint, *, limit=GRID_LIMIT, **query):
    ok, status, data, _ = short_api(api, endpoint, query={"start": 0, "limit": limit, **query})
    if ok is not True or status != 200 or not isinstance(data, dict):
        return None, None
    total = data.get("total", data.get("totalCount"))
    entries = data.get("entries")
    if type(total) is not int or total < 0 or not isinstance(entries, list):
        return None, None
    if len(entries) != min(total, limit) or any(not isinstance(item, dict) for item in entries):
        return None, None
    return total, entries


def load_profile(api_get):
    total, rows = grid(api_get, "dvr/config/grid")
    if total is None or total != len(rows):
        raise pvr_config.ConfigError("DVR_PROFILE_UNKNOWN")
    candidates = [row.get("uuid") for row in rows
                  if row.get("enabled") is True and row.get("name") == ""]
    if (len(candidates) != 1 or not isinstance(candidates[0], str)
            or not pvr_config.UUID_PATTERN.fullmatch(candidates[0])):
        raise pvr_config.ConfigError("DVR_PROFILE_UNKNOWN")
    uuid = candidates[0]
    node = pvr_config.single_node(lambda path, **kw: short_api(api_get, path, **kw),
                                 "idnode/load", {"uuid": uuid})
    props = pvr_config.properties(node)
    if (node.get("uuid") != uuid or node.get("class") != DVR_CLASS
            or props.get("name", {}).get("value") != ""
            or props.get("enabled", {}).get("value") is not True):
        raise pvr_config.ConfigError("DVR_PROFILE_UNKNOWN")
    storage = props.get("storage", {}).get("value", "")
    if not isinstance(storage, str):
        raise pvr_config.ConfigError("DVR_PROFILE_UNKNOWN")
    return uuid, storage if storage.strip() else ""


def recording_status(api_get, now, guard=GUARD):
    total, rows = grid(api_get, "dvr/entry/grid_upcoming")
    if total is None or total != len(rows):
        return None, None, None
    active = errors = 0
    imminent = False
    for row in rows:
        status = row.get("sched_status")
        if status in ("recording", "recordingError"):
            active += 1
            errors += status == "recordingError"
        elif status == "scheduled" and type(row.get("enabled")) is bool:
            if not row["enabled"]:
                continue
            start = row.get("start_real")
            if type(start) is not int or start <= 0:
                return None, None, None
            imminent |= start <= now + guard
        else:
            return None, None, None
    return active, imminent, errors


def probe(path, previous_mount="", *, create=False):
    if (not path.startswith("/") or path.startswith("//") or "\0" in path
            or len(path) > 1024 or any(ord(char) < 32 for char in path)):
        return {"state": "ruta inválida"}
    try:
        result = subprocess.run(
            ["/usr/bin/python3", str(Path(__file__).with_name("dvr_storage_probe.py")),
             path, previous_mount, "create" if create else "inspect"],
            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, check=True, timeout=1.5,
        )
        return json.loads(result.stdout)
    except (OSError, ValueError, subprocess.SubprocessError):
        return {"state": "sin respuesta"}


def disk_storage(config, uuid):
    path = Path(config) / "dvr/config" / uuid
    if not os.path.lexists(path):
        return None
    try:
        _, data, _ = pvr_iptv_limit.read_config(path)
    except (OSError, ValueError, RuntimeError):
        return None
    return data.get("storage", "")


def repair(api_get, api_post, rpc, *, profile, config=tvheadend_boot.ACTIVE_CONFIG,
           uid, unsafe, probe_path=probe, now=time.time):
    """Call under the Tvheadend lifecycle lock. Never write configuration files."""
    uuid, storage = profile
    original = disk_storage(config, uuid)
    fallback = original == "" and storage in ("/storage/Videos", "/var/lib/tvheadend/recordings")
    if storage == DESTINATION:
        return "DVR_CORRECTO" if original == DESTINATION else "DVR_PERSISTENCIA_PENDIENTE"
    if storage not in ("", "/") and not fallback:
        return "DVR_CORRECTO"
    if uid != os.geteuid() or unsafe():
        return "DVR_PERMISOS_PENDIENTES"
    active, imminent, _ = recording_status(api_get, now())
    if active != 0 or imminent is not False or not tvheadend_activity.check_kodi_activity(rpc).allowed:
        return "DVR_ACTIVIDAD_PENDIENTE"
    target = probe_path(DESTINATION, create=True)
    if target.get("state") != "disponible" or target.get("available", 0) <= 0:
        return "DVR_DESTINO_PENDIENTE"
    if (unsafe() or load_profile(api_get) != profile or disk_storage(config, uuid) != original
            or recording_status(api_get, now())[:2] != (0, False)
            or not tvheadend_activity.check_kodi_activity(rpc).allowed):
        return "DVR_ACTIVIDAD_PENDIENTE"
    pvr_config.save(lambda path, form, **kw: short_api(api_post, path, form=form, **kw),
                    "idnode/save", {"uuid": uuid, "storage": DESTINATION})
    return ("DVR_GUARDADO" if load_profile(api_get) == (uuid, DESTINATION)
            else "DVR_LECTURA_PENDIENTE")
