"""Bounded subprocess for filesystem operations on potentially absent media."""
import errno
import hashlib
import json
import os
from pathlib import Path
import re
import sys
import tempfile


EXTERNAL = ("/media", "/var/media", "/run/media", "/mnt", "/storage/media", "/storage/mnt")


def within(path, root):
    return path == root or path.startswith(root.rstrip("/") + "/")


def mount_id(path):
    return hashlib.sha256(os.fsencode(path)).hexdigest()


def mounts():
    result = {}
    for line in Path("/proc/self/mountinfo").read_text().splitlines():
        left, right = line.split(" - ", 1)
        fields = left.split()
        name = re.sub(r"\\([0-7]{3})", lambda match: chr(int(match[1], 8)), fields[4])
        result[name] = (fields[0], fields[5].split(","))
    return result


def inspect(path, previous_mount="", *, create=False, storage="/storage"):
    try:
        table = mounts()
        resolved = str(Path(path).resolve())
        mount = max((name for name in table if within(resolved, name)), key=len)
        external = any(within(candidate, prefix) for candidate in (path, resolved) for prefix in EXTERNAL)
        if ((within(path, storage) and storage not in table)
                or (external and mount in ("/", storage))
                or (previous_mount and mount_id(mount) != previous_mount
                    and previous_mount not in {mount_id(name) for name in table})):
            return {"state": "desconectado"}
        if create:
            if (path != storage + "/recordings" or resolved != path or "ro" in table[mount][1]
                    or not os.access(storage, os.W_OK | os.X_OK, effective_ids=True)):
                return {"state": "inaccesible"}
            parent = os.open(storage, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
            try:
                try:
                    os.mkdir("recordings", mode=0o755, dir_fd=parent)
                except FileExistsError:
                    pass
            finally:
                os.close(parent)
        fd = os.open(resolved, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            fdinfo = Path(f"/proc/self/fdinfo/{fd}").read_text()
            if "mnt_id:\t" + table[mount][0] not in fdinfo.splitlines():
                return {"state": "desconectado"}
            fs = os.fstatvfs(fd)
            if fs.f_blocks <= 0 or fs.f_frsize <= 0:
                return {"state": "inaccesible"}
            if fs.f_flag & os.ST_RDONLY or "ro" in table[mount][1]:
                state = "solo lectura"
            elif not os.access(resolved, os.W_OK | os.X_OK, effective_ids=True):
                state = "sin permiso de escritura"
            else:
                state = "disponible"
            available = fs.f_bavail * fs.f_frsize
            if create and state == "disponible" and available > 0:
                with tempfile.TemporaryFile(dir=f"/proc/self/fd/{fd}") as probe:
                    probe.write(b"\0")
                    probe.flush()
                    os.fsync(probe.fileno())
            if fs.f_files and not fs.f_favail:
                available = 0
            return {"state": state, "mount": mount_id(mount), "total": fs.f_blocks * fs.f_frsize,
                    "used": (fs.f_blocks - fs.f_bfree) * fs.f_frsize, "available": available}
        finally:
            os.close(fd)
    except FileNotFoundError:
        return {"state": "desconectado o ausente"}
    except OSError as error:
        return {"state": {errno.EROFS: "solo lectura", errno.ENOSPC: "lleno", errno.EACCES: "sin permiso de escritura"}.get(
            error.errno, "inaccesible")}
    except (ValueError, RuntimeError):
        return {"state": "inaccesible"}


if __name__ == "__main__":
    print(json.dumps(inspect(sys.argv[1], sys.argv[2], create=sys.argv[3] == "create")))
