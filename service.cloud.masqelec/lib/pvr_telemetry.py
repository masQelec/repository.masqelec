"""Bounded read-only sampling of Tvheadend, local storage and PVR inventory."""
import collections
import dataclasses
import os
from pathlib import Path
import re
import socket
import subprocess

from lib import pvr_dvr, pvr_hts_update, pvr_iptv_limit
from lib import pvr_native_playlist, pvr_playlist_convergence
from lib import tvheadend_boot as boot, tvheadend_health
from lib import tvheadend_selection, tvheadend_version

PROC = Path("/proc")
KNOWN_BINARY = {root / "bin/tvheadend": label for root, label in
                ((boot.ACTIVE_ADDON, "user"), (tvheadend_selection.FACTORY, "factory"))}
UNIT_FIELDS = ("LoadState", "ActiveState", "SubState", "MainPID", "NRestarts",
               "Result", "ExecMainCode", "ExecMainStatus")
COUNTERS = {"muxes": "mpegts/mux/grid", "servicios": "mpegts/service/grid",
            "canales": "channel/grid", "grupos": "channeltag/grid", "EPG": "epg/events/grid"}


@dataclasses.dataclass
class Process:
    pid: int
    start: int
    uptime: int
    origin: str
    rss: int | None
    size: int | None
    peak: int | None
    threads: int | None
    uid: int | None
    executable: Path

    @property
    def identity(self):
        return self.pid, self.start


def integer(value):
    if isinstance(value, str) and re.fullmatch(r"[0-9]{1,14}", value):
        return int(value)
    return value if type(value) is int and value >= 0 else None


def fields(path):
    return dict(line.split(":", 1) for line in path.read_text().splitlines() if ":" in line)


def measurement(data, name, suffix=None, index=0):
    parts = data.get(name, "").split()
    if len(parts) <= index or (suffix is not None and parts[1:] != [suffix]):
        return None
    return integer(parts[index])


def process(pid, proc=PROC):
    if not pid:
        return None
    root = proc / str(pid)
    try:
        binary = Path(os.readlink(root / "exe"))
        origin = KNOWN_BINARY[binary]
        raw = (root / "stat").read_text()
        start = int(raw[raw.rfind(")") + 1:].split()[19])
        status = fields(root / "status")
        uptime = int(float((proc / "uptime").read_text().split()[0]) - start / os.sysconf("SC_CLK_TCK"))
        if (root / "stat").read_text().rsplit(")", 1)[1].split()[19] != str(start):
            return None
        return Process(pid, start, max(0, uptime), origin,
                       measurement(status, "VmRSS", "kB"), measurement(status, "VmSize", "kB"),
                       measurement(status, "VmPeak", "kB"), measurement(status, "Threads"),
                       measurement(status, "Uid", index=1), binary)
    except (OSError, ValueError, KeyError, IndexError):
        return None


def systemctl(*args):
    return subprocess.run(["systemctl", *args], stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                          text=True, timeout=1.5, check=True).stdout


def unit(ctl=systemctl):
    try:
        raw = ctl("show", "--all", "--no-pager", *("-p" + key for key in UNIT_FIELDS), boot.TVH_UNIT)
        rows = (line.split("=", 1) for line in raw.splitlines() if "=" in line)
        return {key: value for key, value in rows if key in UNIT_FIELDS}
    except (OSError, RuntimeError, subprocess.SubprocessError):
        return {}


def planned(now):
    for path, purpose in ((boot.TRANSACTION_ROOT, "actualización"),
                          (pvr_native_playlist.RECEIPT, "mantenimiento de la playlist")):
        try:
            if -5 <= now - path.stat().st_mtime <= 180:
                return purpose
        except OSError:
            pass
    return None


def journal_exit():
    try:
        result = subprocess.run(
            ["journalctl", "--boot", "--no-pager", "-n", "16", "-o", "cat",
             "UNIT=" + boot.TVH_UNIT, "_PID=1"],
            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True, timeout=1.0, check=True,
        )
        matches = re.findall(r"Main process exited, code=(exited|killed|dumped), status=([0-9]{1,3})",
                             result.stdout)
        if matches:
            category, status = matches[-1]
            return ("código " if category == "exited" else "señal ") + status + (
                " con volcado" if category == "dumped" else "")
    except (OSError, subprocess.SubprocessError):
        pass
    return None


def htsp():
    try:
        with socket.create_connection(("127.0.0.1", tvheadend_health.HTSP_PORT), timeout=0.5):
            return True
    except OSError:
        return False


def normalize_version(value):
    return value if isinstance(value, str) and re.fullmatch(r"[0-9]+(?:\.[0-9]+){1,3}", value) else None


def versions(proc, rpc, platform):
    tvh = pvr = None
    if proc:
        try:
            binary = proc.executable
            token = tvheadend_health.process_token(proc.pid, binary)
            observed = tvheadend_version.read_installed_version(binary.parent.parent / "addon.xml")
            if token[:2] == proc.identity and token == tvheadend_health.process_token(proc.pid, binary):
                tvh = normalize_version(observed)
        except (OSError, ValueError, RuntimeError):
            tvh = None
    if platform:
        try:
            _, pvr, _ = pvr_hts_update.effective_installation(rpc, platform)
            pvr = normalize_version(pvr)
        except (OSError, ValueError, RuntimeError):
            pass
    return tvh, pvr


def inventory(api, abort):
    result = {}
    for label, endpoint in COUNTERS.items():
        if abort():
            break
        result[label], _ = pvr_dvr.grid(api, endpoint, limit=1)
    if abort():
        return result, None
    total, rows = pvr_dvr.grid(api, "mpegts/network/grid")
    if total is None or total != len(rows):
        return result, None
    managed = [row for row in rows if row.get("url") == pvr_playlist_convergence.PLAYLIST_URL]
    if not managed:
        return result, "sin redes gestionadas"
    if all(pvr_iptv_limit.is_compliant(row.get("max_streams")) for row in managed):
        return result, "5 verificado en TVH"
    if any(type(row.get("max_streams")) is int for row in managed):
        return result, "valor distinto de 5"
    return result, None


def recent_recording_errors(api, now):
    total, rows = pvr_dvr.grid(api, "dvr/entry/grid_failed", limit=16, sort="stop", dir="DESC")
    if total is None:
        return None
    observed = 0
    for row in rows:
        stop = integer(row.get("stop_real", row.get("stop")))
        if stop is None:
            return None
        if (row.get("sched_status") in ("completedError", "completedRerecord")
                and row.get("errorcode") != 300 and 0 <= now - stop <= 900):
            observed += 1
    return observed


def storage_severity(volume):
    if volume.get("state") == "lleno":
        return "crítico"
    if volume.get("state") != "disponible":
        return None
    total, free = volume.get("total"), volume.get("available")
    if type(total) is not int or type(free) is not int or total <= 0 or free < 0:
        return None
    if 100 * free <= 5 * total or free <= 256 * 1024**2:
        return "crítico"
    if 100 * free <= 10 * total or free <= 1024**3:
        return "bajo"
    return "normal"


class MemoryTrend:
    """Track one process and require repeat growth under comparable activity."""
    def __init__(self):
        self.samples = collections.deque(maxlen=6)
        self.identity = None

    def observe(self, target, proc, available, total, activity):
        if not proc or self.identity != proc.identity:
            self.samples.clear()
            self.identity = proc.identity if proc else None
        if not proc or None in (available, total, proc.rss, proc.size, activity):
            return None
        self.samples.append((proc.rss, proc.size, activity))
        if len(self.samples) < 6:
            return None
        rss, size, loads = zip(*self.samples)
        pressure = available <= max(96 * 1024, total // 10)
        comparable = max(loads) - min(loads) <= 2
        rss_rising = (rss[-1] - rss[0] >= max(32 * 1024, rss[0] // 4)
                      and sum(after > before for before, after in zip(rss, rss[1:])) >= 4)
        ng_virtual = (target == "Amlogic-ng.arm" and size[-1] >= 3 * 1024**2
                      and size[-1] - size[0] >= 96 * 1024
                      and sum(after > before for before, after in zip(size, size[1:])) >= 4)
        return (ng_virtual and (comparable or size[-1] >= 3584 * 1024)
                or rss_rising and (pressure or comparable and rss[-1] >= total // 4))
