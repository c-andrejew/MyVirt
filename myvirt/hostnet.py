"""Host bridges and WireGuard client connections: list them and ask the root
helper (helpers/myvirt-netcfg.py) to change them. This process never changes
the network itself; it only writes a request file that the helper validates
and carries out."""
import importlib.util
import ipaddress
import json
import os
import re
import secrets
import socket
import time
import xml.etree.ElementTree as ET
from pathlib import Path

import libvirt
import psutil
from fastapi import APIRouter, HTTPException
from pydantic import BaseModel

from . import devices, lv

router = APIRouter(prefix="/api/hostnet", tags=["host-network"])

SPOOL = Path(os.environ.get("MYVIRT_NETCFG_SPOOL", "/var/lib/myvirt/netcfg"))
STATE = Path(os.environ.get("MYVIRT_NETCFG_STATE", "/var/lib/myvirt-netcfg/state.json"))
SYS_NET = "/sys/class/net"
BRIDGE_RE = re.compile(r"^(br|vmbr)[a-z0-9]{1,8}$")
NIC_RE = re.compile(r"^[A-Za-z0-9_.-]{1,15}$")
NONCE_RE = re.compile(r"^[0-9a-f]{32}$")
BUSY_STATES = ("working", "waiting_confirm")
STALE_AFTER = 15 * 60  # a "busy" status older than this belongs to a dead helper run
WG_STATUS = STATE.parent / "wireguard.json"


def _load_wgconf():
    """helpers/wgconf.py – the same parser the root helper uses."""
    path = Path(__file__).resolve().parent.parent / "helpers" / "wgconf.py"
    spec = importlib.util.spec_from_file_location("myvirt_wgconf", path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


wgconf = _load_wgconf()


def _state() -> dict:
    try:
        return json.loads(STATE.read_text())
    except (OSError, ValueError):
        return {}


def _read(path: str) -> str:
    try:
        with open(path) as f:
            return f.read().strip()
    except OSError:
        return ""


def _ip_addrs(name: str, addrs: dict) -> list[str]:
    return [a.address.split("%")[0] for a in addrs.get(name, [])
            if a.family in (socket.AF_INET, socket.AF_INET6) and not a.address.startswith("fe80")]


def _master(name: str) -> str | None:
    link = os.path.join(SYS_NET, name, "master")
    return os.path.basename(os.readlink(link)) if os.path.islink(link) else None


def physical_nics() -> list[dict]:
    if not os.path.isdir(SYS_NET):
        return []
    addrs = psutil.net_if_addrs()
    default = devices._default_route_ifaces()
    out = []
    for n in sorted(os.listdir(SYS_NET)):
        if not os.path.exists(os.path.join(SYS_NET, n, "device")):
            continue
        wireless = os.path.exists(os.path.join(SYS_NET, n, "wireless")) or \
            os.path.exists(os.path.join(SYS_NET, n, "phy80211"))
        master = _master(n)
        speed = _read(os.path.join(SYS_NET, n, "speed"))
        out.append({
            "name": n,
            "mac": _read(os.path.join(SYS_NET, n, "address")),
            "addrs": _ip_addrs(n, addrs),
            "default_route": n in default,
            "link": _read(os.path.join(SYS_NET, n, "operstate")) == "up",
            "speed": int(speed) if speed.lstrip("-").isdigit() and int(speed) > 0 else None,
            "wireless": wireless,
            "master": master,
            "usable": not wireless and master is None,
        })
    return out


def bridge_users() -> dict[str, list[str]]:
    """bridge name -> VMs whose (saved or live) config uses it."""
    users: dict[str, list[str]] = {}
    try:
        domains = lv.conn().listAllDomains(0)
    except (HTTPException, libvirt.libvirtError):
        return users
    for d in domains:
        try:
            docs = [d.XMLDesc(libvirt.VIR_DOMAIN_XML_INACTIVE)] + ([d.XMLDesc(0)] if d.isActive() else [])
            name = d.name()
        except libvirt.libvirtError:
            continue
        found = set()
        for doc in docs:
            for src in ET.fromstring(doc).findall("./devices/interface[@type='bridge']/source"):
                if src.get("bridge"):
                    found.add(src.get("bridge"))
        for b in found:
            users.setdefault(b, []).append(name)
    return users


def host_bridges() -> list[dict]:
    if not os.path.isdir(SYS_NET):
        return []
    addrs = psutil.net_if_addrs()
    users = bridge_users()
    managed = (_state().get("last_change") or {}).get("bridge")
    out = []
    for n in sorted(os.listdir(SYS_NET)):
        if not os.path.isdir(os.path.join(SYS_NET, n, "bridge")) or n.startswith(("virbr", "mvn")):
            continue
        ports = sorted(os.listdir(os.path.join(SYS_NET, n, "brif"))) if \
            os.path.isdir(os.path.join(SYS_NET, n, "brif")) else []
        out.append({"name": n, "ports": ports, "addrs": _ip_addrs(n, addrs),
                    "used_by": users.get(n, []), "managed": n == managed})
    return out


def _status() -> dict:
    st = _state().get("status") or {"state": "idle"}
    if st.get("state") in BUSY_STATES and time.time() - st.get("ts", 0) > STALE_AFTER:
        st = dict(st, state="failed", message="The network helper stopped without finishing.")
    return st


def _availability() -> str | None:
    """None if bridges can be managed here, else the reason why not."""
    if not STATE.exists() or not SPOOL.is_dir():
        return ("The network helper is not installed. Run update.sh (or install.sh) "
                "from the current MyVirt version.")
    return None


def _submit(req: dict) -> dict:
    why = _availability()
    if why:
        raise HTTPException(503, why)
    if _status().get("state") in BUSY_STATES or (SPOOL / "request.json").exists():
        raise HTTPException(409, "Another network change is still in progress")
    req["nonce"] = secrets.token_hex(16)
    tmp = SPOOL / f".request-{req['nonce']}.tmp"
    # may contain a WireGuard private key: owner-only (the spool directory is too)
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "w") as f:
        f.write(json.dumps(req))
    os.replace(tmp, SPOOL / "request.json")  # the path unit starts the helper now
    return {"nonce": req["nonce"]}


# ------------------------------------------------------------------ routes

class BridgeCreate(BaseModel):
    nic: str
    name: str = "br0"


class Confirm(BaseModel):
    nonce: str


@router.get("")
def overview():
    st = _state()
    return {"available": _availability() is None, "reason": _availability(),
            "status": _status(), "last_change": st.get("last_change"),
            "nics": physical_nics(), "bridges": host_bridges()}


@router.get("/status")
def status():
    return {"status": _status()}


@router.post("/bridges")
def create_bridge(body: BridgeCreate):
    if not BRIDGE_RE.match(body.name):
        raise HTTPException(400, "Bridge name must look like br0, br1 or vmbr0")
    if not NIC_RE.match(body.nic):
        raise HTTPException(400, "Invalid network interface")
    nic = next((n for n in physical_nics() if n["name"] == body.nic), None)
    if nic is None:
        raise HTTPException(400, f"{body.nic} is not a physical network card of this server")
    if nic["wireless"]:
        raise HTTPException(400, "Wi-Fi cards cannot be bridged")
    if nic["master"]:
        raise HTTPException(409, f"{body.nic} already belongs to {nic['master']}")
    if os.path.exists(os.path.join(SYS_NET, body.name)):
        raise HTTPException(409, f"An interface named {body.name} already exists")
    return _submit({"action": "create", "nic": body.nic, "bridge": body.name})


@router.delete("/bridges/{name}")
def remove_bridge(name: str):
    if not BRIDGE_RE.match(name):
        raise HTTPException(400, "Invalid bridge name")
    if (_state().get("last_change") or {}).get("bridge") != name:
        raise HTTPException(400, f"{name} was not created by MyVirt (or not as the last change) – "
                                 "remove it by hand")
    users = bridge_users().get(name)
    if users:
        raise HTTPException(409, f"{name} is used by: {', '.join(sorted(users))}. Move these VMs "
                                 "to another network first.")
    return _submit({"action": "remove", "bridge": name})


@router.post("/confirm")
def confirm(body: Confirm):
    """Called by the browser once it reaches the server after the change."""
    if not NONCE_RE.match(body.nonce):
        raise HTTPException(400, "Invalid request id")
    st = _status()
    if st.get("nonce") != body.nonce:
        raise HTTPException(409, "No such network change")
    if st.get("state") == "waiting_confirm":
        (SPOOL / f"confirm-{body.nonce}").write_text("ok")
    return {"status": st}


# ------------------------------------------------------------------ WireGuard

WG_ACTIONS = {"up": "wg-up", "down": "wg-down"}
_wg_requested = 0.0


def _read_wg() -> dict | None:
    try:
        return json.loads(WG_STATUS.read_text())
    except (OSError, ValueError):
        return None


def _wg_status(refresh: bool = True) -> dict:
    """Live WireGuard state. Reading it needs root, so the helper writes it on
    request (wg-status.req); wait briefly for a fresh copy."""
    global _wg_requested
    cur = _read_wg()
    if refresh and _availability() is None and time.time() - _wg_requested > 2:
        _wg_requested = time.time()
        before = (cur or {}).get("ts", 0)
        try:
            (SPOOL / "wg-status.req").write_text("")
        except OSError:
            pass
        else:
            deadline = time.time() + 2.5
            while time.time() < deadline:
                time.sleep(0.15)
                new = _read_wg()
                if new and new.get("ts", 0) > before:
                    cur = new
                    break
    return cur or {"ts": 0, "available": None, "tunnels": []}


def _wg_managed() -> dict:
    return _state().get("wireguard") or {}


def network_users() -> dict[str, list[str]]:
    """libvirt network name -> VMs whose (saved or live) config uses it."""
    users: dict[str, list[str]] = {}
    try:
        domains = lv.conn().listAllDomains(0)
    except (HTTPException, libvirt.libvirtError):
        return users
    for d in domains:
        try:
            docs = [d.XMLDesc(libvirt.VIR_DOMAIN_XML_INACTIVE)] + ([d.XMLDesc(0)] if d.isActive() else [])
            name = d.name()
        except libvirt.libvirtError:
            continue
        found = set()
        for doc in docs:
            for src in ET.fromstring(doc).findall("./devices/interface[@type='network']/source"):
                if src.get("network"):
                    found.add(src.get("network"))
        for n in found:
            users.setdefault(n, []).append(name)
    return users


def _local_networks() -> list[tuple[str, ipaddress._BaseNetwork]]:
    out = []
    for name, addrs in psutil.net_if_addrs().items():
        if name == "lo" or name.startswith(("mvpn", "virbr", "vnet")) or name in _wg_managed():
            continue
        for a in addrs:
            if a.family != socket.AF_INET or not a.netmask:
                continue
            try:
                net = ipaddress.ip_interface(f"{a.address}/{a.netmask}").network
            except ValueError:
                continue
            if not net.is_link_local and not net.is_loopback:
                out.append((name, net))
    return out


def _wg_check(name: str, config: str, replace: bool) -> dict:
    if not wgconf.NAME_RE.match(name):
        raise HTTPException(400, "Name: lower-case letters, digits, '-' and '_', starting with a letter, "
                                 "at most 15 characters (e.g. wg0 or office)")
    managed = name in _wg_managed()
    if replace and not managed:
        raise HTTPException(400, f"{name} was not set up by MyVirt")
    if not replace:
        exists = managed or os.path.lexists(os.path.join(SYS_NET, name)) or \
            any(t["name"] == name for t in _wg_status(refresh=False).get("tunnels", []))
        if not exists:
            try:
                lv.conn().networkLookupByName(f"vpn-{name}")
                exists = True
            except (HTTPException, libvirt.libvirtError):
                pass
        if exists:
            raise HTTPException(409, f"A connection, network interface or network named {name} already exists")
    try:
        conf = wgconf.parse(config)
        wgconf.check_vm_use(conf)
    except wgconf.ConfError as e:
        raise HTTPException(400, str(e))
    net = f"vpn-{name}"
    info, warnings = [], []
    routes = wgconf.routes_v4(conf)
    if wgconf.full_tunnel(conf):
        info.append(f"VMs on the network {net} reach the internet only through this VPN. If the VPN is "
                    "down, they are offline – they never fall back to this server's own connection. "
                    "They cannot reach devices on your local network.")
    else:
        info.append(f"VMs on the network {net} reach {', '.join(routes)} through the VPN and everything "
                    "else directly through this server's connection.")
    dns = wgconf.dns_v4(conf)
    if dns:
        info.append(f"These VMs get the VPN's DNS server ({', '.join(dns)}) automatically.")
    elif wgconf.full_tunnel(conf):
        warnings.append("The configuration has no DNS line: the VMs ask this server's DNS resolver, so "
                        "their name lookups do not go through the VPN.")
    for a in routes:
        rnet = ipaddress.ip_network(a)
        if not rnet.prefixlen:
            continue
        for ifname, lnet in _local_networks():
            if rnet.overlaps(lnet):
                warnings.append(f"AllowedIPs {a} overlaps your local network {lnet} ({ifname}): from these "
                                "VMs, those addresses are reached through the VPN, not locally.")
    info.append("This server itself and MyVirt are not affected – only VMs whose network card uses "
                f"{net} go through the VPN.")
    return {"summary": wgconf.summary(conf), "network": net, "info": info,
            "warnings": list(dict.fromkeys(warnings))}


class WgCheck(BaseModel):
    name: str
    config: str
    replace: bool = False


class WgSet(WgCheck):
    connect: bool = True
    autostart: bool = True


def _require_managed(name: str) -> None:
    if not wgconf.NAME_RE.match(name):
        raise HTTPException(400, "Invalid connection name")
    if name not in _wg_managed():
        raise HTTPException(404, f"{name} was not set up by MyVirt – change it by hand")


@router.get("/wireguard")
def wireguard_overview():
    wg = _wg_status()
    users = network_users()
    for t in wg.get("tunnels", []):
        t["used_by"] = sorted(users.get(t.get("network") or "", []))
    return {"available": _availability() is None, "reason": _availability(), "status": _status(),
            "wg": wg, "now": time.time()}


@router.post("/wireguard/check")
def wireguard_check(body: WgCheck):
    return _wg_check(body.name, body.config, body.replace)


@router.post("/wireguard")
def wireguard_set(body: WgSet):
    _wg_check(body.name, body.config, body.replace)
    if _wg_status(refresh=False).get("available") is False:
        raise HTTPException(503, "WireGuard is not installed on this server – run update.sh from the "
                                 "current MyVirt version")
    return _submit({"action": "wg-set", "name": body.name, "config": body.config,
                    "connect": body.connect, "autostart": body.autostart})


@router.post("/wireguard/{name}/{action}")
def wireguard_action(name: str, action: str):
    _require_managed(name)
    if action in WG_ACTIONS:
        return _submit({"action": WG_ACTIONS[action], "name": name})
    if action in ("autostart-on", "autostart-off"):
        return _submit({"action": "wg-autostart", "name": name, "enabled": action == "autostart-on"})
    raise HTTPException(400, "Unknown action")


@router.delete("/wireguard/{name}")
def wireguard_remove(name: str):
    _require_managed(name)
    users = network_users().get(f"vpn-{name}")
    if users:
        raise HTTPException(409, f"The network vpn-{name} is used by: {', '.join(sorted(users))}. Move these "
                                 "VMs to another network first (Hardware → network card).")
    return _submit({"action": "wg-remove", "name": name})
