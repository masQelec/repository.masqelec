# -*- coding: utf-8 -*-
"""device_utils.py — rol MASTER/CLIENT + info de red/ZeroTier"""

import os
import ipaddress
import json
import shutil
from pathlib import Path
import re
import socket
import subprocess
import hashlib
import traceback

import xbmcvfs

from lib import firmware_state, firmware_storage, log_records, log_utils
from lib import system_utils

#cache de rol (None = no calculado aún)
_DEVICE_ROLE = None

# Compat: valor por defecto (puedes sobreescribirlo desde settings si ya lo haces)
DEFAULT_MASTER_ETH0_MACS = "066230512670"
DEFAULT_MASTER_NODE_NAME_ZEROTIER = "CS905X330500169"

AUTH_KEYS_FILE = "/storage/.ssh/authorized_keys"

def _normalize_mac12(s):
    if not s:
        return ""
    s = s.strip().lower().replace(":", "").replace("-", "")
    return s if re.fullmatch(r"[0-9a-f]{12}", s) else ""

def get_device_eth0_mac():
    """Devuelve MAC de eth0 en formato 12 hex (sin ':')."""
    try:
        info = get_net_info()
        mac = (info.get("eth0") or "").strip().lower()
        return mac if mac and mac != "unknown_mac" else ""
    except Exception:
        return ""

def _parse_master_macs(macs_cfg):
    parts = re.split(r"[,\s]+", (macs_cfg or "").strip())
    out = set()
    for p in parts:
        m = _normalize_mac12(p)
        if m:
            out.add(m)
    return out

def is_master_device():
    """
    Regla estricta:
    - Si no hay master_node configurado -> CLIENTE
    - MASTER solo si se cumplen *ambas*:
        (MAC eth0 en lista) AND (ZeroTier node_name coincide)
    """
    master_node = (DEFAULT_MASTER_NODE_NAME_ZEROTIER or "").strip()
    if not master_node:
        return False

    # 1) MAC match
    eth0 = _normalize_mac12(get_device_eth0_mac())
    master_set = _parse_master_macs(DEFAULT_MASTER_ETH0_MACS)
    mac_match = bool(eth0 and master_set and eth0 in master_set)

    # 2) node_name match (debe existir y coincidir)
    try:
        zt = get_zerotier_ids() or {}
        node_name = (zt.get("n") or "").strip()
    except Exception:
        node_name = ""

    node_match = bool(node_name and node_name == master_node)

    if mac_match and node_match:
        return True

    return False


def get_device_role():
    """
    Devuelve 'MASTER' o 'CLIENT'.
    Cacheado tras la primera evaluación.
    """
    global _DEVICE_ROLE

    if _DEVICE_ROLE is not None:
        return _DEVICE_ROLE

    try:
        is_master = bool(is_master_device())
    except Exception:
        is_master = False

    _DEVICE_ROLE = "MASTER" if is_master else "CLIENT"

    try:
        log_utils.write_log(
            "Rol dispositivo detectado: {}".format(_DEVICE_ROLE),
            "INFO",
            module="SYSTEM",
        )
    except Exception as e:
        # FIX: antes referenciaba 'path' que no existe
        try:
            log_utils.write_log("[role] Log falló: {}".format(e), "DEBUG", module="SYSTEM")
        except Exception:
            pass

    return _DEVICE_ROLE

def is_client():
    return get_device_role() == "CLIENT"

def get_key_from_authorized_keys(filename=AUTH_KEYS_FILE):
    """
    Devuelve una clave binaria estable derivada del primer key válido
    encontrado en authorized_keys (sha256).
    """
    try:
        if not filename or not os.path.exists(filename):
            return None

        with open(filename, "rb") as f:
            for line in f:
                line = line.strip()
                if not line or line.startswith(b"#"):
                    continue
                # primera clave válida → hash estable
                return hashlib.sha256(line).digest()

    except Exception:
        log_utils.write_log(
            "[device] error leyendo authorized_keys:\n{}".format(traceback.format_exc()),
            "WARNING",
            module="SYSTEM",
        )

    return None

def get_net_info():
    def _read_mac(interface):
        mac_path = "/sys/class/net/{}/address".format(interface)
        if not os.path.exists(mac_path):
            return "unknown_mac"
        try:
            with open(mac_path, "r") as f:
                mac = f.read().strip().lower().replace(":", "").replace("-", "")
                if len(mac) == 12 and all(c in "0123456789abcdef" for c in mac):
                    return mac
                else:
                    log_utils.write_log("[net] MAC inválida en {}: {}".format(interface, mac), level="WARNING", module="SYSTEM")
                    return "unknown_mac"
        except Exception as e:
            log_utils.write_log("[net] Error leyendo MAC de {}: {}".format(interface, e), level="WARNING", module="SYSTEM")
            return "unknown_mac"

    return {"eth0": _read_mac("eth0"), "wlan0": _read_mac("wlan0")}

def get_zerotier_ids(ZT_DIRS=None, *, require_unique=False):
    """
    Lee datos de ZeroTier desde ficheros locales (*.conf).
    Devuelve: {"n": node_name, "nwid": network_id, "id": device_id}
    """
    import os, glob, traceback

    if ZT_DIRS is None:
        # Probables ubicaciones (NO invento “la correcta”, solo pruebo varias)
        ZT_DIRS = [
            "/opt/var/lib/zerotier-one/networks.d",   # Entware típico
            "/var/lib/zerotier-one/networks.d",       # Linux estándar
            "/storage/.cache/zerotier-one/networks.d" # algunos layouts embebidos
        ]

    try:
        base = None
        for d in ZT_DIRS:
            if os.path.isdir(d):
                base = d
                break

        if not base:
            log_utils.write_log("Configuración local de ZeroTier no disponible.", "DEBUG", module="NETWORK")
            return {}

        confs = sorted(glob.glob(os.path.join(base, "*.conf")))
        confs = [p for p in confs if not p.endswith(".local.conf")]

        if not confs:
            log_utils.write_log("No hay redes ZeroTier en la configuración local.", "DEBUG", module="NETWORK")
            return {}

        if require_unique and len(confs) != 1:
            return {}
        best = max(confs, key=os.path.getmtime)

        node_name = None
        nwid = None
        id_device = None

        with open(best, "rb") as f:
            for raw in f:
                raw = raw.strip()
                if not raw:
                    continue
                # tu código original cortaba cuando ve C=/COO=; lo mantengo
                if raw.startswith(b"C=") or raw.startswith(b"COO="):
                    break

                line = raw.decode("utf-8", errors="ignore").strip()
                if line.startswith("n="):
                    node_name = line.split("=", 1)[1].strip()
                elif line.startswith("nwid="):
                    nwid = line.split("=", 1)[1].strip()
                elif line.startswith("id="):
                    id_device = line.split("=", 1)[1].strip()

        if not nwid:
            nwid_from_name = os.path.basename(best).split(".")[0]
            if len(nwid_from_name) >= 16:
                nwid = nwid_from_name

        out = {"n": node_name, "nwid": nwid, "id": id_device}

        # LOG útil si algo falta (para que no vuelvas a “no_name” a ciegas)
        if not out.get("nwid"):
            log_utils.write_log("Falta el identificador de red en la configuración de ZeroTier.", "DEBUG", module="NETWORK")

        return out

    except Exception:
        log_utils.exception("No se pudo leer la identidad de ZeroTier.", level="WARNING", module="NETWORK")
        return {}



def _local_command(*command):
    try:
        return subprocess.check_output(command, stderr=subprocess.DEVNULL, timeout=1.5,
                                       text=True, errors="replace")
    except (OSError, subprocess.SubprocessError):
        return ""


def _network_fields(value, pattern):
    text = str(value or "")
    return text if re.fullmatch(pattern, text) else ""


def _addresses(values):
    result = []
    for value in values[:8]:
        if not isinstance(value, str):
            continue
        try:
            result.append(str(ipaddress.ip_interface(value).ip))
        except (ValueError, TypeError):
            continue
    return ", ".join(result)


def _mac_label(value):
    mac = _normalize_mac12(value) if isinstance(value, str) else ""
    return " · MAC " + ":".join(mac[i:i + 2] for i in range(0, 12, 2)) if mac else ""


def _device_name(value):
    if (isinstance(value, str) and 0 < len(value) <= 64
            and value.casefold() != "kodielec"
            and re.fullmatch(r"[\w .-]+", value)
            and any(char.isalnum() for char in value)
            and log_records.sanitize(value, 64) == value):
        return value
    return ""


def _report_name(directory, mac, node, configured, networks, observed):
    path = Path(directory) / "zerotier-report-identity" / "identity.json"
    previous = None
    if os.path.lexists(path):
        try:
            candidate = firmware_state.decode_state(firmware_state.read_private_file(path))
            if (isinstance(candidate, dict) and set(candidate) == {"mac", "node", "network", "name"}
                    and candidate["mac"] == mac and mac
                    and _network_fields(candidate["node"], r"[a-f0-9]{10}")
                    and _network_fields(candidate["network"], r"[a-f0-9]{16}")
                    and _device_name(candidate["name"])
                    and node in ("", None, candidate["node"])):
                previous = candidate
        except (OSError, ValueError, RuntimeError):
            log_utils.state("zt-identity-read", "Identidad ZeroTier guardada no disponible.",
                            "WARNING", module="NETWORK")

    network = (previous["network"] if previous else configured
               or (next(iter(networks)) if len(networks) == 1 else ""))
    name = observed.get(network)
    if name and (node or previous) and mac:
        identity = {"name": name, "mac": mac, "node": node or previous["node"], "network": network}
        if identity != previous:
            try:
                path.parent.parent.mkdir(parents=True, exist_ok=True)
                firmware_storage.create_private_directory(path.parent)
                firmware_state.atomic_write_state(path, identity, create=not os.path.lexists(path))
            except (OSError, ValueError, RuntimeError):
                log_utils.state("zt-identity-write", "No se pudo guardar la identidad ZeroTier.",
                                "WARNING", module="NETWORK")
        return name, "observado"
    if previous:
        return previous["name"], "recuperado"
    return "KodiELEC", "provisional"


def log_network_inventory(net_info, zerotier_ids, *, profile=None, emit=True):
    local_log = log_utils.write_local_network if emit else lambda _: None
    try:
        hostname = log_records.sanitize(socket.gethostname(), 64)
    except OSError:
        hostname = ""
    if hostname:
        local_log(f"Equipo {hostname}.")

    interface_pattern = r"[A-Za-z0-9_.-]{1,15}"
    route = _local_command("ip", "route", "show", "default")
    if not route:
        route = _local_command("ip", "-6", "route", "show", "default")
    active = re.search(r"^default .*?\bdev (" + interface_pattern + r")(?:\s|$)", route, re.M)
    ip_rows = {}
    interface = None
    for line in _local_command("ip", "addr", "show").splitlines():
        header = re.match(r"^\d+: (" + interface_pattern + r")(?:@[^:]+)?:", line)
        if header:
            interface = header[1]
            ip_rows[interface] = []
        address = re.match(r"^\s+inet6? (\S+)", line)
        if address and interface is not None:
            ip_rows[interface].append(address[1])

    if active:
        local_log(f"Interfaz de salida {active[1]}.")
    physical_macs = {}
    for interface in sorted(set(ip_rows) | {"eth0", "wlan0"}):
        sysnet = Path("/sys/class/net") / interface
        if interface.startswith(("eth", "en")):
            kind = "Ethernet"
        elif interface.startswith(("wlan", "wl")) or (sysnet / "wireless").is_dir():
            kind = "WiFi"
        else:
            continue
        if interface not in ip_rows and not sysnet.is_dir():
            continue
        mac = net_info.get(interface) if isinstance(net_info, dict) else None
        if not mac or mac == "unknown_mac":
            try:
                mac = (sysnet / "address").read_text().strip()
            except OSError:
                mac = None
        normalized = _normalize_mac12(mac) if isinstance(mac, str) else ""
        if normalized and int(normalized, 16) and (
            interface == "eth0" or (sysnet / "device").exists() or (sysnet / "wireless").is_dir()
        ):
            physical_macs[interface] = normalized
        ips = _addresses(ip_rows.get(interface, []))
        local_log(
            f"{kind} {interface}" + (f" · IP {ips}" if ips else "") + _mac_label(mac) + "."
        )

    cli = shutil.which("zerotier-cli") or next(
        (path for path in ("/opt/bin/zerotier-cli", "/opt/sbin/zerotier-cli")
         if os.access(path, os.X_OK)), None
    )

    def query(command, default):
        try:
            data = json.loads(_local_command(cli, "-j", command)) if cli else default
        except ValueError:
            return default
        return data if type(data) is type(default) else default

    info = query("info", {})
    fallback_id = zerotier_ids.get("id") if isinstance(zerotier_ids, dict) else None
    node = _network_fields(info.get("address"), r"[0-9a-fA-F]{10}") or _network_fields(fallback_id, r"[0-9a-fA-F]{10}")
    online = info.get("online")
    status = "conectado" if online is True else "desconectado" if online is False else "estado no disponible"
    log_utils.state("zt-online", f"ZeroTier {status}.", module="NETWORK")
    if node:
        local_log(f"Nodo ZeroTier {node}.")
    usable_networks = {}
    networks = {}
    for row in query("listnetworks", [])[:32]:
        if not isinstance(row, dict):
            continue
        network = _network_fields(row.get("nwid") or row.get("id"), r"[0-9a-fA-F]{16}")
        if not network:
            continue
        network = network.lower()
        name = _device_name(row.get("name"))
        state = _network_fields(row.get("status"), r"[A-Z_]{1,36}")
        interface = _network_fields(row.get("portDeviceName"), interface_pattern)
        addresses = row.get("assignedAddresses")
        ips = _addresses(addresses) if isinstance(addresses, list) else ""
        details = [value for value in (name, network, state, interface, f"IP {ips}" if ips else "") if value]
        local_log("Red ZeroTier " + " · ".join(details) + _mac_label(row.get("mac")) + ".")
        networks[network] = state
        if online is True and state == "OK" and name:
            usable_networks[network] = name

    configured_network = zerotier_ids.get("nwid") if isinstance(zerotier_ids, dict) else None
    configured_network = _network_fields(configured_network, r"[a-fA-F0-9]{16}")
    for state in sorted(set(filter(None, networks.values()))):
        log_utils.state("zt-membership-" + state, f"Estado de red ZeroTier: {state}.", module="NETWORK")
    for state in ("OK", "ACCESS_DENIED"):
        if state not in networks.values():
            log_utils.clear_state("zt-membership-" + state)
    interface = min((name for name in physical_macs if name.startswith(("eth", "en"))),
                    key=lambda name: (name != "eth0", name), default="")
    mac = physical_macs.get(interface, "")
    name, source = _report_name(
        profile if profile is not None else log_utils.PROFILE_PATH,
        mac, (node or "").lower(), (configured_network or "").lower(), networks, usable_networks,
    )
    if emit or log_utils.report_identity().name != name:
        log_utils.write_local_network(f"Identificación del dispositivo {name} · nombre {source}" + _mac_label(mac) + ".")
    return log_records.ReportIdentity(name, mac, interface)
