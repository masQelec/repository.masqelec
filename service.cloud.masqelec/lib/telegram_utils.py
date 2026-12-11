# -*- coding: utf-8 -*-
"""Telegram transport and bounded delivery of Cloud error records."""

import os
import time
import uuid
import mimetypes
import collections
import threading
import tempfile
import fcntl
import hashlib
import json
from dataclasses import dataclass
import urllib.request
import urllib.parse

from lib import log_utils
from lib import device_utils
from lib import crypto_utils
from lib import log_records


# ------------------------------
# Constantes (preferente: constants.py)
# ------------------------------
from lib.constants import TG_TOKEN_B64, TG_CHATID


# ------------------------------
# Credenciales (token cifrado)
# ------------------------------
def _tg_get_plain_credentials():
    """
    Devuelve (bot_token:str, chat_id:str) o ("","") si no hay credenciales.
    """
    try:
        if not TG_TOKEN_B64 or not TG_CHATID:
            return "", ""

        key = device_utils.get_key_from_authorized_keys()
        if not key:
            return "", ""

        token_bytes = crypto_utils.decrypt(TG_TOKEN_B64, key)
        if not token_bytes:
            return "", ""

        if isinstance(token_bytes, str):
            token_bytes = token_bytes.encode("utf-8", "replace")

        token = token_bytes.decode("utf-8", errors="ignore").strip()
        chat_id = str(TG_CHATID).strip()
        if not token or not chat_id:
            return "", ""

        return token, chat_id

    except Exception:
        return "", ""


# ------------------------------
# Multipart helpers (document upload)
# ------------------------------
def _multipart_formdata(fields, files):
    """
    fields: dict[str,str]
    files: list of tuples: (fieldname, filename, content_bytes, content_type)
    """
    boundary = "----KodiELECFormBoundary" + uuid.uuid4().hex
    body = bytearray()

    def add_line(s):
        body.extend(s.encode("utf-8"))

    for k, v in (fields or {}).items():
        add_line("--{}\r\n".format(boundary))
        add_line('Content-Disposition: form-data; name="{}"\r\n\r\n'.format(k))
        add_line(str(v))
        add_line("\r\n")

    for (fieldname, filename, content, content_type) in (files or []):
        add_line("--{}\r\n".format(boundary))
        add_line(
            'Content-Disposition: form-data; name="{}"; filename="{}"\r\n'.format(
                fieldname, filename
            )
        )
        add_line("Content-Type: {}\r\n\r\n".format(content_type or "application/octet-stream"))
        body.extend(content or b"")
        add_line("\r\n")

    add_line("--{}--\r\n".format(boundary))
    return boundary, bytes(body)


# ------------------------------
# Telegram API: sendMessage + sendDocument
# ------------------------------
def _accepted(response, document=False):
    if not 200 <= response.status < 300:
        return False
    body = response.read(65537)
    if len(body) > 65536:
        return False
    payload = json.loads(body)
    if not isinstance(payload, dict) or payload.get("ok") is not True:
        return False
    result = payload.get("result")
    if not isinstance(result, dict):
        return False
    message_id = result.get("message_id")
    return (type(message_id) is int and message_id > 0
            and (not document or isinstance(result.get("document"), dict)))


def telegram_send_message_encrypted(text, timeout=10.0):
    """
    Envía un mensaje usando token cifrado (ZIP original style).
    """
    try:
        bot_token, chat_id = _tg_get_plain_credentials()
        if not bot_token or not chat_id:
            return False

        url = "https://api.telegram.org/bot{}/sendMessage".format(bot_token)
        data = urllib.parse.urlencode({
            "chat_id": str(chat_id),
            "text": text,
            "disable_web_page_preview": "true",
        }).encode("utf-8")

        req = urllib.request.Request(url, data=data, method="POST")
        with urllib.request.urlopen(req, timeout=float(timeout)) as r:
            return _accepted(r)

    except Exception:
        return False


def telegram_send_document_encrypted(file_path, filename, caption="", timeout=20.0):
    """
    Adjunta un fichero como documento (multipart/form-data) usando token cifrado.
    """
    try:
        bot_token, chat_id = _tg_get_plain_credentials()
        if not bot_token or not chat_id:
            return False

        if not os.path.exists(file_path):
            return False

        with open(file_path, "rb") as f:
            content = f.read() or b""

        ctype = mimetypes.guess_type(filename)[0] or "application/octet-stream"
        url = "https://api.telegram.org/bot{}/sendDocument".format(bot_token)

        fields = {
            "chat_id": str(chat_id),
        }
        if caption:
            fields["caption"] = caption

        boundary, body = _multipart_formdata(
            fields=fields,
            files=[("document", filename, content, ctype)],
        )

        headers = {
            "Content-Type": "multipart/form-data; boundary={}".format(boundary),
            "Content-Length": str(len(body)),
        }

        req = urllib.request.Request(url, data=body, headers=headers, method="POST")
        with urllib.request.urlopen(req, timeout=float(timeout)) as r:
            return _accepted(r, document=True)

    except Exception:
        return False


_REPEAT_SECONDS = 3600
_PENDING_SECONDS = 900
_RETRY_DELAYS = (5, 20)
_GROUP_SECONDS = 2
_MAX_PENDING = 32
_MAX_CAUSES = 128
_MAX_BATCH = 8
_MAX_STATE_BYTES = 96 * 1024
_CAPTION = "Registro de Cloud adjunto"


def _summary(records, context, identity):
    title = ("ERROR" if any(event.level == "ERROR" for event in records) else "RECUPERACIÓN")
    lines = [f"Cloud masQelec · {title}", *identity.header(),
             log_records.sanitize(context, 180)]
    for event in records:
        lines.append(f"{event.timestamp} · {event.module} · {event.level}: {event.message}")
    return "\n".join(line for line in lines if line)


def _send_records(records, snapshot, context):
    identity = log_utils.report_identity()
    name = identity.filename()
    return bool(name and telegram_send_message_encrypted(_summary(records, context, identity))
                and telegram_send_document_encrypted(snapshot, name, caption=_CAPTION))


def _alert_event(event):
    return ((event.level == "ERROR" and event.module != "TELEGRAM")
            or (event.level == "INFO" and event.module == "PVR"
                and event.message.startswith("Incidencia recuperada. ")))


def _digest(*parts):
    return hashlib.sha256(json.dumps(parts, ensure_ascii=False).encode("utf-8")).hexdigest()


@dataclass
class _Ticket:
    event: log_records.Record
    group: str
    key: str
    expires: float
    resolved: bool = False

    def state(self):
        return [self.event.line(), self.group, self.key, self.expires, self.resolved]

    @classmethod
    def restore(cls, entry, now):
        line, group, key, expires, resolved = entry
        event = log_records.parse(line)
        if (event is None or not _alert_event(event)
                or not _is_digest(group) or key != _digest(group, event.message)
                or type(resolved) is not bool):
            raise ValueError("invalid alert")
        if now < expires <= now + _PENDING_SECONDS:
            return cls(event, group, key, expires, resolved)
        return None


def _is_digest(value):
    return (isinstance(value, str) and len(value) == 64
            and all(c in "0123456789abcdef" for c in value))


@dataclass
class _Delivery:
    tickets: list
    due: float
    failures: int = 0
    message_sent: bool = False
    identity_key: str = ""


class ErrorAlerts:
    """One bounded sender. Only its worker touches the checkpoint or network."""

    def __init__(self, context):
        self.context = context
        self._path = os.path.join(log_utils.PROFILE_PATH, "telegram-alerts.json")
        self._waiting = collections.deque()
        self._active = None
        self._confirmed = collections.OrderedDict()
        self._resolved_during_restore = collections.OrderedDict()
        self._condition = threading.Condition()
        self._stop = False
        self._dirty = False
        self._group_at = 0
        self._state_error = False
        self._thread = threading.Thread(target=self._run, name="cloud-telegram", daemon=True)
        self.dropped = 0

    def start(self):
        self._thread.start()

    def close(self):
        with self._condition:
            self._stop = True
            self._condition.notify()
        if self._thread.ident is not None:
            self._thread.join(.25)

    def offer(self, event, incident=None):
        if event.level == "ERROR" and _alert_event(event):
            self._offer(event, incident)

    def offer_recovery(self, event, incident):
        if event.level == "INFO" and _alert_event(event):
            self._offer(event, incident)

    def _offer(self, event, incident):
        group = _digest(event.module, incident)
        key = _digest(group, event.message)
        with self._condition:
            if self._stop:
                return
            now = time.time()
            active = self._active.tickets if self._active else []
            if 0 < self._confirmed.get(key, ("", 0))[1] - now <= _REPEAT_SECONDS:
                return
            if any(ticket.key == key and not ticket.resolved and ticket.expires > now
                   for tickets in (self._waiting, active) for ticket in tickets):
                return
            if len(self._waiting) + len(active) >= _MAX_PENDING:
                self.dropped += 1
                return
            if not self._waiting:
                self._group_at = time.monotonic() + _GROUP_SECONDS
            self._waiting.append(_Ticket(event, group, key, now + _PENDING_SECONDS))
            self._changed()

    def resolve(self, module, incident):
        group = _digest(module, incident)
        with self._condition:
            if self._resolved_during_restore is not None:
                self._resolved_during_restore[group] = None
                self._resolved_during_restore.move_to_end(group)
                if len(self._resolved_during_restore) > _MAX_CAUSES:
                    self._resolved_during_restore.popitem(last=False)
            for tickets in (self._waiting, self._active.tickets if self._active else ()):
                for ticket in tickets:
                    if ticket.group == group and not ticket.resolved:
                        ticket.resolved = True
                        self._changed()
            for key, (confirmed_group, _) in list(self._confirmed.items()):
                if confirmed_group == group:
                    del self._confirmed[key]
                    self._changed()

    def _changed(self):
        self._dirty = True
        self._condition.notify()

    def _restore(self):
        now = time.time()
        try:
            fd = os.open(self._path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
            with os.fdopen(fd, "rb") as source:
                data = source.read(_MAX_STATE_BYTES + 1)
            if len(data) > _MAX_STATE_BYTES:
                raise ValueError("oversized checkpoint")
            state = json.loads(data)
            if state["version"] != 1:
                raise ValueError("unknown checkpoint")
            confirmed = collections.OrderedDict(
                (key, (group, until))
                for key, group, until in state["confirmed"][:_MAX_CAUSES]
                if _is_digest(key) and _is_digest(group) and now < until <= now + _REPEAT_SECONDS
            )
            waiting = [_Ticket.restore(row, now) for row in state["waiting"][:_MAX_PENDING]]
            active = None
            if state["active"] is not None:
                saved = state["active"]
                tickets = [_Ticket.restore(row, now) for row in saved["tickets"][:_MAX_BATCH]]
                tickets = [ticket for ticket in tickets if ticket is not None]
                failures, sent = saved["failures"], saved["message_sent"]
                if type(failures) is not int or not 0 <= failures <= len(_RETRY_DELAYS):
                    raise ValueError("invalid failure count")
                if type(sent) is not bool:
                    raise ValueError("invalid delivery stage")
                if tickets:
                    wait = max(0, min(_RETRY_DELAYS[-1], saved["due"] - now))
                    identity_key = saved.get("identity_key", "")
                    if not _is_digest(identity_key):
                        identity_key = ""
                    active = _Delivery(tickets, time.monotonic() + wait, failures, sent, identity_key)
        except FileNotFoundError:
            return
        except (OSError, ValueError, TypeError, KeyError, AttributeError, RecursionError):
            log_utils.write_log("No se pudo recuperar el estado de alertas.", "WARNING", module="TELEGRAM")
            return

        with self._condition:
            resolved = self._resolved_during_restore
            self._confirmed = collections.OrderedDict(
                (key, (group, until)) for key, (group, until) in confirmed.items() if group not in resolved
            )
            self._active = active
            active_tickets = active.tickets if active else []
            for ticket in waiting + active_tickets:
                if ticket is not None and ticket.group in resolved:
                    ticket.resolved = True
            pending_keys = {ticket.key for ticket in active_tickets if not ticket.resolved}
            arrivals = list(self._waiting)
            self._waiting.clear()
            for ticket in waiting + arrivals:
                if ticket is None or ticket.key in pending_keys or ticket.key in self._confirmed:
                    continue
                if len(self._waiting) + len(active_tickets) >= _MAX_PENDING:
                    self.dropped += 1
                    continue
                self._waiting.append(ticket)
                if not ticket.resolved:
                    pending_keys.add(ticket.key)
            self._changed()

    def _save(self):
        with self._condition:
            if not self._dirty:
                return
            self._dirty = False
            active = self._active
            state = {
                "version": 1,
                "waiting": [ticket.state() for ticket in self._waiting],
                "confirmed": [[key, group, until] for key, (group, until) in self._confirmed.items()],
                "active": None if active is None else {
                    "tickets": [ticket.state() for ticket in active.tickets],
                    "due": time.time() + max(0, active.due - time.monotonic()),
                    "message_sent": active.message_sent,
                    "identity_key": active.identity_key,
                    "failures": active.failures,
                },
            }

        try:
            data = json.dumps(state, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
            if len(data) > _MAX_STATE_BYTES:
                raise ValueError("oversized checkpoint")
            temporary = self._path + ".tmp"
            fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW, 0o600)
            with os.fdopen(fd, "wb") as target:
                target.write(data)
                target.flush()
                os.fsync(target.fileno())
            os.replace(temporary, self._path)
            self._state_error = False
        except (OSError, ValueError):
            if not self._state_error:
                self._state_error = True
                log_utils.write_log("No se pudo guardar el estado de alertas.", "WARNING", module="TELEGRAM")

    def _run(self):
        try:
            os.makedirs(os.path.dirname(self._path), exist_ok=True)
            fd = os.open(self._path + ".lock", os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
        except OSError:
            self._without_checkpoint()
            return
        # A previous service instance can still be completing a network request.
        with os.fdopen(fd, "rb"):
            while True:
                try:
                    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    break
                except BlockingIOError:
                    with self._condition:
                        if self._stop:
                            return
                        self._condition.wait(.25)
                except OSError:
                    self._without_checkpoint()
                    return
            self._restore()
            self._run_sender(persistent=True)

    def _without_checkpoint(self):
        log_utils.write_log("Estado de alertas no disponible. Envío activo en memoria.",
                            "WARNING", module="TELEGRAM")
        self._run_sender(persistent=False)

    def _run_sender(self, persistent):
        with self._condition:
            self._resolved_during_restore = None
        while True:
            if persistent:
                self._save()
            with self._condition:
                if self._dirty and persistent:
                    continue
                if self._stop:
                    return
                now = time.monotonic()
                if self._active is None and self._waiting and now >= self._group_at:
                    tickets = []
                    while self._waiting and len(tickets) < _MAX_BATCH:
                        ticket = self._waiting.popleft()
                        if ticket.expires > time.time():
                            tickets.append(ticket)
                    if tickets:
                        self._active = _Delivery(tickets, now)
                    self._changed()
                    continue
                due = self._active.due if self._active else self._group_at if self._waiting else None
                if due is None or due > now:
                    self._condition.wait(None if due is None else due - now)
                    continue
                delivery = self._active
            self._attempt(delivery, persistent)

    def _attempt(self, delivery, persistent):
        snapshot = None
        sent = False
        records = [ticket.event for ticket in delivery.tickets]
        try:
            identity = log_utils.report_identity()
            filename = identity.filename()
            if filename:
                snapshot = log_utils.create_log_snapshot(alert_records=records)
            if snapshot is not None:
                identity_key = _digest(filename, identity.name)
                if delivery.identity_key and delivery.identity_key != identity_key:
                    with self._condition:
                        delivery.message_sent = False
                        delivery.identity_key = ""
                        self._changed()
                if not delivery.message_sent and telegram_send_message_encrypted(
                        _summary(records, self.context, identity)):
                    with self._condition:
                        delivery.message_sent = True
                        delivery.identity_key = identity_key
                        self._changed()
                    if persistent:
                        self._save()
                    with self._condition:
                        if self._stop:
                            return
                if delivery.message_sent and log_utils.report_identity() == identity:
                    sent = telegram_send_document_encrypted(snapshot, filename, caption=_CAPTION)
        except Exception:
            log_utils.exception("No se pudo preparar la alerta.", level="DEBUG", module="TELEGRAM")
        finally:
            if snapshot is not None:
                try:
                    os.unlink(snapshot)
                except OSError:
                    pass

        with self._condition:
            now = time.time()
            exhausted = delivery.failures >= len(_RETRY_DELAYS)
            if sent:
                for key, (_, until) in list(self._confirmed.items()):
                    if until <= now:
                        del self._confirmed[key]
                for ticket in delivery.tickets:
                    if not ticket.resolved:
                        self._confirmed[ticket.key] = (ticket.group, now + _REPEAT_SECONDS)
                        self._confirmed.move_to_end(ticket.key)
                while len(self._confirmed) > _MAX_CAUSES:
                    self._confirmed.popitem(last=False)
            if sent or exhausted:
                self._active = None
            else:
                delivery.due = time.monotonic() + _RETRY_DELAYS[delivery.failures]
                delivery.failures += 1
            dropped, self.dropped = self.dropped, 0
            self._changed()
        if sent:
            log_utils.write_log("Alerta con registro enviado.", module="TELEGRAM")
        elif exhausted:
            log_utils.write_log("Envío de alerta agotado tras tres intentos.", "WARNING", module="TELEGRAM")
        if dropped:
            log_utils.write_log(f"Cola llena: {dropped} errores conservados solo en el registro.",
                                "WARNING", module="TELEGRAM")


def telegram_send_log_with_summary_if_problem(
    log_path, filename, network_info_text, max_problem_lines=30,
):
    """Compatibility entry point for callers with pre-2.3.28 logs."""
    if max_problem_lines < 1:
        return False
    snapshot = None
    try:
        # Limits and sanitization apply even to input from an older release.
        lines = log_utils._log_lines(log_path)
        records = [log_records.parse(line) for line in lines]
        errors = [event for event in records if event is not None and event.level == "ERROR"]
        if not errors:
            return False
        if os.path.abspath(log_path) == os.path.abspath(log_utils.LOG_FILE):
            snapshot = log_utils.create_log_snapshot(alert_records=errors[-_MAX_BATCH:])
        else:
            with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", suffix=".log", delete=False) as target:
                snapshot = target.name
                target.write("\n".join(lines) + "\n")
        return bool(snapshot) and _send_records(errors[-min(max_problem_lines, _MAX_BATCH):], snapshot, "")
    except (OSError, ValueError):
        return False
    finally:
        if snapshot is not None:
            try:
                os.unlink(snapshot)
            except OSError:
                pass
