# -*- coding: utf-8 -*-
"""
cloud_storage.py — Descarga/descifrado atómico de rclone.conf + verificación de servicios
"""

import os
import urllib.request
import urllib.error
import urllib.parse
import subprocess
import time
import stat
import shutil
import socket
import re
import hashlib
import tempfile
import gzip

from lib import log_utils
from lib import utils
from lib import constants
from lib import rclone_conf_merge
from lib import rclone_two_mount_rollout
from lib import rclone_two_mount_boot_guard
from lib import coreelec_systemd_dir

# ==============================
# Config red
# ==============================
NET_TIMEOUT = 30
NET_RETRIES = 2
UA = "masQelec/1.0 (+Kodi)"

tmp_dir = "/tmp"

# ==============================
# Hash helpers
# ==============================

# ==============================
# Normalización rclone.conf
# ==============================
_RE_DROP_VOLATILE = re.compile(r"^\s*token\s*=", re.IGNORECASE)

def _normalize_rclone_conf_bytes(data: bytes) -> bytes:
    """
    Normaliza rclone.conf para comparación estable:
      - Normaliza EOLs (\n, \r\n, \r)
      - Elimina BOM UTF-8
      - Elimina líneas volátiles (token=...)
      - Quita espacios finales
      - Ignora diferencia SOLO por newline final
    """
    if data is None:
        return b""

    if data.startswith(b"\xef\xbb\xbf"):
        data = data[3:]

    lines = data.splitlines()
    out = []

    for raw in lines:
        line = raw.decode("utf-8", "replace")
        if _RE_DROP_VOLATILE.match(line):
            continue
        out.append(line.rstrip())

    norm = "\n".join(out).rstrip("\n")
    return norm.encode("utf-8")

# ==============================
# Red
# ==============================

# ==============================
# FS helpers
# ==============================
def _cleanup_path(p: str):
    try:
        if not p:
            return
        if os.path.isdir(p):
            shutil.rmtree(p, ignore_errors=True)
        elif os.path.exists(p):
            os.remove(p)
    except Exception as e:
        log_utils.write_log(f"Excepción ignorada en cloud_storage: {e}", "DEBUG", module="RCLONE")

def _atomic_write_bytes(dst_path: str, data: bytes, mode: int = None):
    tmp_out = dst_path + ".tmp"
    os.makedirs(os.path.dirname(dst_path), exist_ok=True)

    with open(tmp_out, "wb") as f:
        if mode is not None:
            os.fchmod(f.fileno(), mode)
        f.write(data)
        f.flush()
        os.fsync(f.fileno())

    try:
        os.replace(tmp_out, dst_path)
    finally:
        try:
            if os.path.exists(tmp_out):
                os.remove(tmp_out)
        except Exception:
            pass

    if mode is not None:
        try:
            os.chmod(dst_path, mode)
        except Exception:
            pass

# ==============================
# Descarga
# ==============================
def download_to_file(url: str, dst_path: str) -> bool:
    try:
        log_utils.write_log(f"Descargando: {url} -> {dst_path}", module="RCLONE")
        with utils._net_open(url) as resp, open(dst_path, "wb") as f:
            shutil.copyfileobj(resp, f, length=256 * 1024)
            f.flush()
            os.fsync(f.fileno())
        return os.path.exists(dst_path) and os.path.getsize(dst_path) > 0

    except urllib.error.URLError as e:
        msg = str(e)
        reason = getattr(e, "reason", None)

        if "DNS not ready" in msg or isinstance(reason, socket.gaierror):
            log_utils.write_log(f"Descarga omitida por DNS: {url}", "WARNING", module="RCLONE")
            return False

        log_utils.write_log(f"URLError descargando '{url}': {e}", "ERROR", module="RCLONE")
        return False

    except Exception as e:
        log_utils.exception("No se pudo leer el recurso de almacenamiento.", level="WARNING", module="RCLONE")
        return False

def decrypt_file_to_file(src_path: str, key: bytes, dst_path: str) -> bool:
    try:
        with open(src_path, "rb") as f:
            blob = f.read() or b""

        # Si el fichero viene gzip (1F 8B), lo descomprimimos
        if len(blob) >= 2 and blob[0] == 0x1F and blob[1] == 0x8B:
            blob = gzip.decompress(blob)

        # El formato MQC2 incluye prefijo ASCII y contenido base64 autenticado
        encrypted_text = blob.decode("ascii", "strict")

        decrypted = utils.decrypt(encrypted_text, key)
        if decrypted is None:
            return False

        with open(dst_path, "wb") as out:
            out.write(decrypted)
            out.flush()
            os.fsync(out.fileno())
        return True

    except Exception as e:
        log_utils.exception("No se pudo descifrar la configuración.", level="DEBUG", module="RCLONE")
        return False

# ==============================
# SYSTEMD helpers
# ==============================
def _has_systemctl() -> bool:
    from shutil import which
    return which("systemctl") is not None

def _unit_name(unit: str) -> str:
    return unit if unit.endswith(".service") else (unit + ".service")

def _systemctl_is_active(unit: str) -> bool:
    if not _has_systemctl():
        return False
    try:
        subprocess.run(
            ["systemctl", "is-active", _unit_name(unit)],
            check=True,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        return True
    except subprocess.CalledProcessError:
        return False

def _systemctl_enable_now(unit: str):
    if not _has_systemctl():
        return
    rc, out, err = utils.run_cmd(["systemctl", "enable", "--now", _unit_name(unit)], timeout=10)
    if rc != 0:
        log_utils.write_log(f"systemctl enable --now falló para {unit}: {err or out}", "WARNING", module="RCLONE")

def _systemctl_try_restart(unit: str):
    if not _has_systemctl():
        return
    rc, out, err = utils.run_cmd(["systemctl", "try-restart", _unit_name(unit)], timeout=10)
    if rc != 0:
        log_utils.write_log(f"systemctl try-restart falló para {unit}: {err or out}", "WARNING", module="RCLONE")

def handle_service_file(service_name: str, base_url: str, systemd_dir: str) -> bool:
    """
    Descarga y compara un archivo de servicio.
    Devuelve True si el fichero CAMBIÓ (requiere daemon-reload y aplicar con try-restart).
    """
    service_unit = _unit_name(service_name)
    dest = os.path.join(systemd_dir, service_unit)
    url = f"{base_url}{service_unit}"

    tmp_path = os.path.join(tmp_dir, f".{service_unit}.tmp")
    changed = False

    try:
        ok = download_to_file(url, tmp_path)
        if not ok:
            log_utils.write_log(f"No se pudo descargar '{service_unit}'. Saltando.", "WARNING", module="RCLONE")
            return False

        with open(tmp_path, "rb") as tf:
            remote_content = tf.read().replace(b"\r\n", b"\n")

        if os.path.exists(dest):
            with open(dest, "rb") as lf:
                local_content = lf.read().replace(b"\r\n", b"\n")

            if local_content != remote_content:
                log_utils.write_log(f"El archivo '{service_unit}' local difiere. Reemplazando (atómico).", module="RCLONE")
                _atomic_write_bytes(dest, remote_content, mode=0o644)
                changed = True
            else:
                log_utils.write_log(f"'{service_unit}' coincide con la versión remota.", module="RCLONE")
        else:
            log_utils.write_log(f"Archivo '{service_unit}' no encontrado. Creándolo (atómico).", module="RCLONE")
            coreelec_systemd_dir.ensure_directory(systemd_dir)
            _atomic_write_bytes(dest, remote_content, mode=0o644)
            changed = True

    finally:
        _cleanup_path(tmp_path)

    return changed

def _ensure_services_active(services):
    """Verifica y activa servicios si no están activos; no los detiene."""
    if not _has_systemctl():
        log_utils.write_log("systemctl no disponible; no puedo verificar/activar servicios.", "WARNING", module="RCLONE")
        return

    for unit in services:
        unit = _unit_name(unit)
        if _systemctl_is_active(unit):
            log_utils.write_log(f"Servicio '{unit}' activo.", module="RCLONE")
        else:
            log_utils.write_log(f"Servicio '{unit}' inactivo. Habilitando e iniciando…", module="RCLONE")
            _systemctl_enable_now(unit)

# ==============================
# CLOUD STORAGE
# ==============================
def start_cloud_storage():
    # Un corte iniciado pero interrumpido NO puede volver a activar legacy
    # aunque el marcador de modo esté ausente o dañado tras el reinicio.
    if rclone_two_mount_boot_guard.recovery_required(
            feature_allowed=getattr(
                constants, "RCLONE_TWO_MOUNT_FEATURE_ALLOWED", False)):
        log_utils.write_log(
            "rclone: transición interrumpida/inconsistente; "
            "bloqueado actualizador legacy hasta recuperación operativa",
            "ERROR", module="RCLONE")
        return
    # El actualizador legacy puede reiniciar rclone al cambiar unidades.
    # Nunca aplicarlo sobre un CLIENTE marcado como two-fuse activo; la
    # migración necesita su propio protocolo de versión y rollback.
    mount_mode = rclone_two_mount_rollout.mode(
        getattr(constants, "RCLONE_TWO_MOUNT_FEATURE_ALLOWED", False)
    )
    if mount_mode == "unsafe":
        log_utils.write_log(
            "rclone: marcador de arquitectura no autorizado/inválido; "
            "bloqueada actualización de mounts legacy", "ERROR",
                                                         module="RCLONE",
        )
        return
    if mount_mode == "active":
        log_utils.write_log(
            "rclone: dos montajes activos; sincronizador legacy en pausa. "
            "Ninguna unidad se sobrescribe ni reinicia.", "INFO",
                                                          module="RCLONE",
        )
        return
    # Modos legacy y prepared continúan con el código anterior SIN
    # modificar rutas ni sustituir cuatro unidades prematuramente.
    if not utils.cb_should_run("cloud_storage"):
        if utils.cb_should_log_cooldown("cloud_storage"):
            log_utils.write_log("cloud_storage en cooldown; se omite.", "INFO", module="RCLONE")
        return

    enc_tmp = os.path.join(tmp_dir, ".rclone.conf.crypt.tmp")
    dec_tmp = None

    try:
        # Temporal privado (0600) desde su creación, sin nombre fijo en /tmp.
        dec_fd, dec_tmp = tempfile.mkstemp(prefix=".masqelec-rclone.", suffix=".tmp", dir=tmp_dir)
        os.close(dec_fd)
        key = utils.get_key_from_authorized_keys()

        rclone_conf_path = "/storage/.config/rclone/rclone.conf"
        rclone_dir = os.path.dirname(rclone_conf_path)
        enc_url = f"{constants.CLOUD_RAW_BASE}/rclone/rclone.conf.crypt"

        if not download_to_file(enc_url, enc_tmp):
            log_utils.write_log("No se pudo descargar rclone.conf.crypt.", "WARNING", module="RCLONE")
            return

        if not decrypt_file_to_file(enc_tmp, key, dec_tmp):
            log_utils.write_log("Falló el desencriptado de rclone.conf.", "ERROR", module="RCLONE")
            return

        with open(dec_tmp, "rb") as f:
            remote_raw = f.read()

        os.makedirs(rclone_dir, exist_ok=True)

        local_raw = None
        if os.path.exists(rclone_conf_path):
            try:
                with open(rclone_conf_path, "rb") as lf:
                    local_raw = lf.read()
            except Exception as exc:
                # No reemplazar una configuración potencialmente válida si
                # ni siquiera se ha podido leer para preservar su token.
                raise RuntimeError("No se pudo leer rclone.conf local") from exc

        identity_blocked = False
        if local_raw is not None:
            # Una biblioteca OneDrive no puede cambiar de unidad/destino
            # automáticamente por descargar un nuevo conf del repositorio.
            identity_blocked = rclone_conf_merge.onedrive_identity_changed(
                remote_raw, local_raw
            )
            if identity_blocked:
                merged_raw = local_raw
            else:
                # Las renovaciones normales de OAuth deben conservarse.
                merged_raw = rclone_conf_merge.preserve_local_oauth_tokens(
                    remote_raw, local_raw
                )
            remote_norm = _normalize_rclone_conf_bytes(merged_raw)
            local_norm = _normalize_rclone_conf_bytes(local_raw)
        else:
            merged_raw = remote_raw
            remote_norm = _normalize_rclone_conf_bytes(merged_raw)
            local_norm = None

        if identity_blocked:
            log_utils.write_log(
                "OneDrive: identidad de unidad diferente; "
                "se conserva rclone.conf local hasta revisión manual.",
                "WARNING",
                module="RCLONE",
            )
        elif local_norm is not None and (
            local_norm == remote_norm or
            rclone_conf_merge.same_non_token_settings(local_raw, merged_raw)
        ):
            log_utils.write_log(
                "rclone.conf sin cambios relevantes; se conserva el token local.",
                module="RCLONE",
            )
        else:
            if local_norm is not None:
                changed_keys = rclone_conf_merge.compare_non_token_settings(
                    local_raw, merged_raw
                )
                # Solo nombres de opciones; nunca nombres de remotos o valores.
                log_utils.write_log(
                    "rclone.conf: opciones diferentes={} (o solo formato).".format(
                        ",".join(changed_keys[:16]) if changed_keys else "ninguna"
                    ),
                    "DEBUG",
                    module="RCLONE",
                )
            stable = b"\n".join(merged_raw.splitlines()).rstrip(b"\n") + b"\n"
            _atomic_write_bytes(
                rclone_conf_path, stable, mode=(stat.S_IRUSR | stat.S_IWUSR)
            )
            log_utils.write_log(
                "rclone.conf actualizado preservando tokens OAuth locales compatibles.",
                module="RCLONE",
            )

        if identity_blocked:
            # Evitar cambios de units que puedan reiniciar o redirigir
            # una biblioteca OneDrive incompatible con el conf local.
            log_utils.write_log(
                "OneDrive: se omiten actualizaciones de unidades systemd "
                "hasta resolver la diferencia de identidad.", "WARNING",
                                                              module="RCLONE",
            )
            return

        # ==========================
        # Units systemd desde remoto
        # ==========================
        services = [
            "rclone_tvshows_1.service",
            "rclone_tvshows_2.service",
            "rclone_videos_1.service",
            "rclone_videos_2.service",
            "zerotier.service",
        ]

        systemd_dir = "/storage/.config/system.d/"
        coreelec_systemd_dir.ensure_directory(systemd_dir)

        base_units_url = f"{constants.CLOUD_RAW_BASE}/system.d/"

        changed_units = []
        for svc in services:
            if handle_service_file(svc, base_units_url, systemd_dir):
                changed_units.append(_unit_name(svc))

        if changed_units and _has_systemctl():
            log_utils.write_log("Cambios en unidades detectados. Recargando daemon de systemd…", module="RCLONE")
            rc, out, err = utils.run_cmd(["systemctl", "daemon-reload"], timeout=10)
            if rc != 0:
                log_utils.write_log(f"systemctl daemon-reload falló: {err or out}", "WARNING", module="RCLONE")

            # Aplica cambios sólo a las unidades que cambiaron (si están activas)
            for unit in changed_units:
                if _systemctl_is_active(unit):
                    log_utils.write_log(f"Unidad '{unit}' cambió y está activa: aplicando try-restart…", module="RCLONE")
                    _systemctl_try_restart(unit)
                else:
                    log_utils.write_log(f"Unidad '{unit}' cambió pero no está activa.", module="RCLONE")

        # Asegurar servicios activos
        _ensure_services_active(services)

        utils.cb_note_success("cloud_storage")

    except Exception as e:
        utils.cb_note_failure("cloud_storage", threshold=3, cooldown_sec=3600)
        log_utils.exception("Falló la preparación del almacenamiento.", module="RCLONE")
    finally:
        _cleanup_path(enc_tmp)
        _cleanup_path(dec_tmp)

