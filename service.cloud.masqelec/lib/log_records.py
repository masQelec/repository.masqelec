"""Cloud record format and privacy rules, also usable before Kodi starts."""
import datetime
import re
import unicodedata
from typing import NamedTuple

MODULES = frozenset((
    "CLOUD", "SYSTEM", "NETWORK", "FIRMWARE", "ADDONS", "PVR", "RCLONE",
    "CATALOG", "LIBRARY", "BACKUP", "RECOVERY", "REPORT", "TELEGRAM",
))
MODULE_WIDTH = max(8, max(map(len, MODULES)))
LOCAL_NETWORK_PREFIX = "Identidad de red local · "
NETWORK_SUMMARY = "Identidad de red disponible en el registro local."
STATUS_TEXT = {
    "LOCAL_NEWER": "versión local superior",
    "UP_TO_DATE": "sin cambios",
    "CONVERGED": "convergencia correcta",
    "ACTIVE_NO_RECOVERY": "sin recuperación necesaria",
    "DEFERRED_XMLTV_DISCOVERY": "pendiente de descubrimiento XMLTV",
}
LEVELS = frozenset(("DEBUG", "INFO", "WARNING", "ERROR"))
_RECORD = re.compile(
    r"^\[(\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2})\] "
    r"\[(DEBUG|INFO|WARNING|ERROR) *\] (?:\[([A-Z]+) *\] )?(.*)$"
)
_URL = re.compile(r"(?i)\b[a-z][a-z0-9+.-]*://[^\s<>'\"]+")
_SECRET = re.compile(
    r"""(?ix)(?<![\w-])(["']?(?:authorization|proxy.authorization|cookie|set.cookie|
    password|passwd|passphrase|contrase(?:ñ|n)a|username|usuario|token|key|secret|
    (?:access|refresh|oauth|telegram|id|bot|auth|api|stream)[_-]?token|
    (?:client|api|private|access|ssh)[_-]?(?:secret|key)|api[_-]?key|
    chat[_-]?id|nwid|network[_-]?id|device[_-]?id)["']?\s*(?::|=)\s*)
    (?:"[^"\r\n]*"|'[^'\r\n]*'|(?:bearer|basic)\s+[^\s,;}]+|[^\s,;}\]]+)"""
)
_HTTP_HEADERS = re.compile(r"(?im)(\b(?:cookie|set-cookie|authorization|proxy-authorization)\s*:\s*)[^\r\n]+")
_RAW = re.compile(r"(?is)\b(?:RAW|response_body|respuesta_cruda)\s*=.*")
_HEADER = re.compile(r"(?i)\b(?:Bearer|Basic)\s+[^\s,'\";}]+")
_TELEGRAM = re.compile(r"(?i)\b(?:bot)?\d{5,16}:[A-Za-z0-9_-]{18,}\b")
_MAC = re.compile(r"(?i)\b(?:[0-9a-f]{2}[:-]){5}[0-9a-f]{2}\b")
_IP = re.compile(r"\b(?:\d{1,3}\.){3}\d{1,3}\b|(?i:(?<![\w:])(?:[0-9a-f]{0,4}:){2,}[0-9a-f]{0,4}(?![\w:]))")
_CLOCK = re.compile(r"(?:[01][0-9]|2[0-3]):[0-5][0-9]:[0-5][0-9]")
_VERSION_LABEL = re.compile(r"(?:versi[oó]n\s*[:=]?|(?:pvr\.hts|service\.tvheadend43|service\.cloud\.masqelec)\s*[:=])\s*$", re.I)


def redact_address(match):
    value = match.group()
    if _CLOCK.fullmatch(value):
        return value
    if "." in value and _VERSION_LABEL.search(match.string[:match.start()]):
        return value
    return "[omitido]"


_ID = re.compile(r"(?i)\b[0-9a-f]{16,}\b")
_KEY = re.compile(r"-----BEGIN [^-]+KEY-----.*?(?:-----END [^-]+KEY-----|$)", re.S)
_SSH = re.compile(r"\b(?:ssh-(?:rsa|ed25519)|ecdsa-sha2-[\w-]+)\s+\S+(?:[^\r\n]*)")
_JWT = re.compile(r"\beyJ[\w-]+\.[\w-]+\.[\w-]+\b")
_PATH = re.compile(r"(?i)(?:/storage/|/tmp/|/var/run/|/run/user/)[^\s<>'\",;]+")
_SAFE_STORAGE = re.compile(
    r"(?<=Almacenamiento )/storage(?= · )|(?<=DVR )/storage(?:/[\w().-]+){0,8}(?= · )"
)
_REMOTE = re.compile(r"(?i)\b[a-z][\w.-]*:[\w.-]+/[^\s<>'\",;]+")
_LEGACY_TAG = re.compile(
    r"^\[(CLOUD|SYSTEM|NETWORK|FIRMWARE|ADDONS|PVR|RCLONE|CATALOG|LIBRARY|"
    r"BACKUP|RECOVERY|REPORT|TELEGRAM|Log|Servicio|Firmware|fix_settings|guisettings|"
    r"rclone(?: [\w ]+|_utils)?|rmtree|terminate|net|role|zerotier|JSON-RPC|catalog_uploader|catalog|videos-db|textures-db|thumbs|sync-url|sync|copy)\]\s*", re.I
)


class Record(NamedTuple):
    timestamp: str
    level: str
    module: str
    message: str

    def line(self):
        return f"[{self.timestamp}] [{self.level:7}] [{self.module:{MODULE_WIDTH}}] {self.message}"


def sanitize(value, limit=280, *, pvr_storage=False):
    text = str(value)
    text = _KEY.sub("[clave omitida]", text)
    text = _SSH.sub("[clave omitida]", text)
    text = _RAW.sub("respuesta omitida", text)
    text = _HTTP_HEADERS.sub(r"\1[omitido]", text)
    text = _URL.sub("[URL omitida]", text)
    text = _SECRET.sub(r"\1[omitido]", text)
    for pattern in (_HEADER, _TELEGRAM, _MAC):
        text = pattern.sub("[omitido]", text)
    text = _IP.sub(redact_address, text)
    for pattern in (_ID, _JWT):
        text = pattern.sub("[omitido]", text)
    allowed = {match.span() for match in _SAFE_STORAGE.finditer(text)} if pvr_storage else set()
    text = _PATH.sub(lambda match: match.group() if match.span() in allowed else "[ruta local]", text)
    text = _REMOTE.sub("[ruta remota]", text)
    # Prevent multiline log injection, including terminal escape sequences.
    text = " ".join("".join(c if c.isprintable() else " " for c in text).split())
    return text if len(text) <= limit else text[:limit - 1] + "…"


def record(message, level="INFO", module="CLOUD"):
    level = str(level).upper()
    module = str(module).upper()
    level = level if level in LEVELS else "INFO"
    module = module if module in MODULES else "CLOUD"
    text = str(message).strip()
    while _LEGACY_TAG.match(text):
        text = _LEGACY_TAG.sub("", text, count=1)
    return Record(datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
                  level, module, sanitize(text, 1600 if level == "DEBUG" else 280, pvr_storage=module == "PVR"))


def parse(line):
    """Read the fixed severity slot in current and pre-2.3.28 logs."""
    match = _RECORD.fullmatch(line.rstrip("\r\n"))
    if not match:
        return None
    timestamp, level, module, text = match.groups()
    if module == "NETWORK" and text.startswith(LOCAL_NETWORK_PREFIX):
        text = NETWORK_SUMMARY
    parsed = record(text, level, module or "CLOUD")
    return parsed._replace(timestamp=timestamp)


class ReportIdentity(NamedTuple):
    name: str = "Equipo"
    mac: str = ""
    interface: str = ""

    def filename(self):
        name = unicodedata.normalize("NFKD", sanitize(self.name, 64))
        name = re.sub(r"[^A-Za-z0-9._-]+", "_", name.encode("ascii", "ignore").decode())
        mac = self.mac.lower().replace(":", "").replace("-", "")
        if (self.interface and not self.interface.startswith(("eth", "en"))
                or not re.fullmatch(r"[a-f0-9]{12}", mac) or int(mac, 16) == 0):
            return None
        return f"{name.strip('._-') or 'Equipo'}_{mac}_service.log"

    def header(self):
        mac = self.mac.lower().replace(":", "").replace("-", "")
        mac = ":".join(mac[i:i + 2] for i in range(0, 12, 2)) if self.filename() else "no disponible"
        label = "MAC Ethernet"
        if self.interface and not self.interface.startswith(("eth", "en")):
            label = "MAC " + sanitize(self.interface, 15)
        return f"Dispositivo: {sanitize(self.name, 64)}", f"{label}: {mac}"
