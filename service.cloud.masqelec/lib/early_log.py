"""Small boot-local handoff from systemd recovery to the Cloud process."""
import fcntl
import os
import stat
import sys
from pathlib import Path

from lib import log_records

PATH = Path("/run/masqelec-cloud-early.log")
LIMIT = 16 * 1024


def _open(flags):
    fd = os.open(PATH, flags | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600)
    info = os.fstat(fd)
    if not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid() or info.st_mode & 0o077:
        os.close(fd)
        raise OSError("Registro de arranque no privado")
    return fd


def emit(message, level="INFO", *, module="RECOVERY", journal=True):
    if not Path("/run/systemd/timesync/synchronized").exists():
        message = f"{message} Hora del sistema sin sincronización confirmada."
    event = log_records.record(message, level, module)
    if journal:
        try:
            print(event.line(), file=sys.stderr)
        except OSError:
            pass
    data = (event.line() + "\n").encode("utf-8")
    try:
        with os.fdopen(_open(os.O_WRONLY | os.O_APPEND | os.O_CREAT), "ab") as output:
            fcntl.flock(output, fcntl.LOCK_EX)
            if os.fstat(output.fileno()).st_size + len(data) <= LIMIT:
                output.write(data)
    except OSError:
        pass


def consume():
    try:
        with os.fdopen(_open(os.O_RDWR), "rb+") as source:
            fcntl.flock(source, fcntl.LOCK_EX)
            data = source.read(LIMIT)
            source.seek(0)
            source.truncate()
    except OSError:
        return ()
    return tuple(event for line in data.decode("utf-8", "replace").splitlines()
                 if (event := log_records.parse(line)) is not None)
