"""Virtual networks (libvirt) and host bridges.

Networks created or edited here are "managed": libvirt provides the bridge, DHCP and
DNS (forward mode 'open'), while NAT, routing, port forwards and firewall rules live in
MyVirt's own nftables table (helpers/netfw.py), loaded by the root agent. Networks
that were never edited here keep working exactly as libvirt set them up."""
import ipaddress
import logging
import os
import re
import socket
import subprocess
import threading
import time
import xml.etree.ElementTree as ET

import libvirt
import psutil
from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, Field

from . import agent, config, db, lv

log = logging.getLogger("myvirt.network")
router = APIRouter(prefix="/api/networks", tags=["network"])
netfw = agent.load_helper("netfw")

SYS_NET = "/sys/class/net"
HOSTNAME_RE = re.compile(r"^[A-Za-z0-9]([A-Za-z0-9-]{0,61}[A-Za-z0-9])?$")
DOMAIN_RE = re.compile(r"^(?=.{1,100}$)([a-z0-9]([a-z0-9-]*[a-z0-9])?)(\.[a-z0-9]([a-z0-9-]*[a-z0-9])?)*$")
_lock = threading.RLock()  # network settings are read, changed and written back


def host_bridges() -> list[str]:
    base = SYS_NET
    if not os.path.isdir(base):
        return []
    return sorted(n for n in os.listdir(base) if os.path.isdir(os.path.join(base, n, "bridge"))
                  and not n.startswith(("virbr", "mvn", "mvpn")))


SPEC_RE = re.compile(r"^(network|bridge):[A-Za-z0-9._-]+$")


def validate_spec(spec: str) -> None:
    """Check a NIC target ('network:<name>' / 'bridge:<if>') before it is written
    into a VM config – otherwise the VM only fails at its next start."""
    if not SPEC_RE.match(spec):
        raise HTTPException(400, "network must be 'network:<name>' or 'bridge:<if>'")
    kind, _, name = spec.partition(":")
    if kind == "network":
        _lookup(name, 400)
    elif os.path.isdir(SYS_NET) and not os.path.isdir(f"{SYS_NET}/{name}/bridge"):
        raise HTTPException(400, f"'{name}' is not a bridge on this host (see the Network page)")


def bridge_of(spec: str) -> str:
    """Bridge interface behind a NIC target (containers are plugged into it directly)."""
    validate_spec(spec)
    kind, _, name = spec.partition(":")
    if kind == "bridge":
        return name
    el = ET.fromstring(_lookup(name).XMLDesc(0)).find("./bridge")
    if el is None or not el.get("name"):
        raise HTTPException(400, f"The network '{name}' has no bridge")
    return el.get("name")


def ensure_default_network() -> None:
    try:
        net = lv.conn().networkLookupByName("default")
    except libvirt.libvirtError:
        return
    try:
        if not net.isActive():
            net.create()
        if not net.autostart():
            net.setAutostart(1)
    except libvirt.libvirtError:
        pass


def _lookup(name: str, status: int = 404):
    try:
        return lv.conn().networkLookupByName(name)
    except libvirt.libvirtError:
        raise HTTPException(status, f"The virtual network '{name}' does not exist") from None


def managed() -> dict[str, dict]:
    return db.scan("net:")


# ================================================================== who is connected

def attachments() -> list[dict]:
    """Every network card of every VM and container:
    {id, name, type: vm|ct, mac, network (libvirt name or ''), bridge, running}."""
    from . import containers
    out = []
    try:
        domains = lv.conn().listAllDomains(0)
    except (HTTPException, libvirt.libvirtError):
        domains = []
    for d in domains:
        try:
            uuid, name, active = d.UUIDString(), d.name(), bool(d.isActive())
            docs = [d.XMLDesc(libvirt.VIR_DOMAIN_XML_INACTIVE)] + ([d.XMLDesc(0)] if active else [])
        except libvirt.libvirtError:
            continue
        seen = set()
        for doc in docs:
            for i in ET.fromstring(doc).findall("./devices/interface"):
                mac, src = i.find("./mac"), i.find("./source")
                key = ((mac.get("address") or "").lower() if mac is not None else "",
                       src.get("network") or "" if src is not None else "")
                if not key[0] or key in seen or src is None:
                    continue
                seen.add(key)
                out.append({"id": uuid, "name": name, "type": "vm", "mac": key[0], "network": key[1],
                            "bridge": src.get("bridge") or "", "running": active})
    out += containers.attachments()
    return out


def users(name: str) -> list[str]:
    return sorted({a["name"] for a in attachments() if a["network"] == name})


# ================================================================== firewall state -> agent

def build_state() -> dict:
    """The complete wanted state of routing + firewall, as the agent expects it."""
    from . import nodes
    nets = {}
    for name, n in managed().items():
        nets[name] = {k: n.get(k) for k in ("mode", "bridge", "subnet", "internet", "lan", "host", "inbound",
                                            "shared", "peers", "routes", "forwards", "rules")}
    guests = {}
    fws = {k: v for k, v in db.scan("fw:").items() if v.get("enabled")}
    if fws:
        for a in attachments():
            if a["id"] in fws:
                guests[a["mac"]] = {k: fws[a["id"]].get(k) for k in ("in", "out", "rules")}
    return {"networks": nets, "guests": guests, "remote": nodes.remote_networks()}


def push() -> None:
    """Load the current state into the kernel (atomic); raises if that is not possible."""
    state = build_state()
    if not agent.available() and not (state["networks"] or state["guests"] or state["remote"]):
        return
    try:
        netfw.validate(state)
    except netfw.NetError as e:
        raise HTTPException(400, str(e)) from None
    agent.call("net.apply", state=state)


def sync_guests() -> None:
    """After a VM/container or network card was added or removed: update the MAC lists."""
    if not any(v.get("enabled") for v in db.scan("fw:").values()):
        return
    try:
        push()
    except HTTPException as e:
        log.warning("firewall update failed: %s", e.detail)
        db.log_event("firewall_failed", detail=str(e.detail))


def _take_back() -> None:
    """After a rollback to MyVirt 1 (or an uninstall) and back, libvirt runs our networks with its
    own NAT rules, which would block port forwards: switch them to MyVirt's rules again."""
    for name, n in managed().items():
        try:
            net = lv.conn().networkLookupByName(name)
        except libvirt.libvirtError:
            continue
        docs = [net.XMLDesc(f) for f in (0, libvirt.VIR_NETWORK_XML_INACTIVE)]
        if all(f is not None and f.get("mode") == "open" for f in (ET.fromstring(d).find("./forward") for d in docs)):
            continue
        log.info("taking the network %s over from libvirt again", name)
        lv.conn().networkDefineXML(_xml(name, n, net.UUIDString()))
        if net.isActive():
            agent.call("net.restart", network=name)


def _routes_lost() -> bool:
    """"netplan apply" removes the routes to the networks of linked servers."""
    from . import nodes
    want = nodes.remote_networks()
    if not want:
        return False
    have = subprocess.run(["ip", "-4", "route"], capture_output=True, text=True, timeout=10).stdout.split()
    return any(r["subnet"] not in have for r in want)


def start() -> None:
    """Load the rules at service start and put them back if something removes them."""
    def loop():
        first, n = True, 0
        while True:
            n += 1
            try:
                if first:
                    push()
                    _take_back()
                    first = False
                elif n % 5 == 0 and (managed() or db.scan("fw:")) or _routes_lost():
                    if agent.call("net.ensure").get("restored"):
                        db.log_event("firewall_restored", detail="another program had removed MyVirt's rules")
            except Exception as e:  # noqa: BLE001 – try again later
                log.warning("firewall check failed: %s", getattr(e, "detail", e))
            time.sleep(20 if first else 60)
    threading.Thread(target=loop, name="firewall", daemon=True).start()


# ================================================================== models

class Forward(BaseModel):
    proto: str = "tcp"
    port: int
    port_end: int | None = None
    to: str = ""
    to_port: int | None = None
    mac: str = ""
    source: str = ""
    enabled: bool = True
    comment: str = ""


class Rule(BaseModel):
    dir: str
    action: str
    proto: str = "any"
    ports: str = ""
    addr: str = ""
    enabled: bool = True
    comment: str = ""


class Route(BaseModel):
    to: str
    via: str


class Lease(BaseModel):
    mac: str
    ip: str
    name: str = ""


class NetworkBody(BaseModel):
    mode: str = "nat"
    subnet: str
    dhcp: bool = True
    dhcp_start: str = ""
    dhcp_end: str = ""
    dns: list[str] = Field(default_factory=list, max_length=4)
    domain: str = ""
    autostart: bool = True
    internet: bool = True
    lan: bool = True
    host: bool = True
    inbound: bool = False
    shared: bool = False
    peers: list[str] = Field(default_factory=list)
    routes: list[Route] = Field(default_factory=list, max_length=50)
    leases: list[Lease] = Field(default_factory=list, max_length=500)


class NetworkCreate(NetworkBody):
    name: str


class RulesBody(BaseModel):
    rules: list[Rule] = Field(default_factory=list, max_length=100)


class ForwardAdd(Forward):
    guest_mac: str = ""


class GuestFirewall(BaseModel):
    enabled: bool = False
    in_: str = Field("block", alias="in")
    out: str = "allow"
    rules: list[Rule] = Field(default_factory=list, max_length=100)


# ================================================================== settings <-> libvirt

def _host_networks(skip_bridge: str = "") -> list[tuple[str, ipaddress.IPv4Network]]:
    """IPv4 networks this server is already part of."""
    out = []
    for ifname, addrs in psutil.net_if_addrs().items():
        if ifname == "lo" or ifname == skip_bridge or ifname.startswith(("vnet", "veth", "mvlink")):
            continue
        for a in addrs:
            if a.family == socket.AF_INET and a.netmask:
                try:
                    out.append((f"the network of {ifname}", ipaddress.ip_interface(f"{a.address}/{a.netmask}").network))
                except ValueError:
                    pass
    return out


def _taken(skip: str = "", linked: bool = True) -> list[tuple[str, ipaddress.IPv4Network]]:
    from . import hostnet, nodes
    out, skip_bridge = [], ""
    for n in lv.conn().listAllNetworks(0):
        root = ET.fromstring(n.XMLDesc(libvirt.VIR_NETWORK_XML_INACTIVE if n.isPersistent() else 0))
        if n.name() == skip:
            br = root.find("./bridge")
            skip_bridge = br.get("name") if br is not None else ""
            continue
        for ip in root.findall("./ip"):
            if ":" not in (ip.get("address") or ":"):
                mask = ip.get("netmask") or ip.get("prefix") or "24"
                out.append((f"the virtual network {n.name()}",
                            ipaddress.ip_interface(f"{ip.get('address')}/{mask}").network))
    for m in (hostnet._state().get("wireguard") or {}).values():
        if m.get("subnet"):
            out.append(("a VPN network", ipaddress.ip_network(m["subnet"])))
    for r in nodes.known_networks() if linked else []:
        out.append(("a network of a linked server", ipaddress.ip_network(r)))
    return out + _host_networks(skip_bridge)


def suggest_subnet() -> str:
    taken = [t for _, t in _taken()]
    for second in range(20, 60):
        for third in range(1, 255):
            c = ipaddress.ip_network(f"10.{second}.{third}.0/24")
            if not any(c.overlaps(t) for t in taken):
                return str(c)
    raise HTTPException(409, "No free private network found")


def _free_bridge() -> str:
    used = {n.get("bridge") for n in managed().values()}
    for n in lv.conn().listAllNetworks(0):
        el = ET.fromstring(n.XMLDesc(0)).find("./bridge")
        if el is not None:
            used.add(el.get("name"))
    i = 0
    while f"mvn{i}" in used or os.path.exists(f"{SYS_NET}/mvn{i}"):
        i += 1
    return f"mvn{i}"


def _settings(name: str, body: NetworkBody, old: dict | None, bridge: str) -> dict:
    """Validated settings (raises HTTPException 400/409)."""
    try:
        cidr = netfw.subnet(body.subnet)
        base = {**body.model_dump(exclude={"leases", "name"}), "bridge": bridge,
                "forwards": (old or {}).get("forwards") or [], "rules": (old or {}).get("rules") or []}
        for f in base["forwards"]:
            if ipaddress.ip_address(f["to"]) not in cidr:  # subnet changed: keep the host part
                f["to"] = _move_ip(f["to"], cidr)
        clean = netfw.network(name, base)
    except netfw.NetError as e:
        raise HTTPException(400, str(e)) from None
    for what, net in _taken(skip=name):
        if cidr.overlaps(net):
            raise HTTPException(409, f"{cidr} overlaps {what} ({net}) – choose another subnet")
    hosts = list(cidr.hosts())
    out = {**clean, "dhcp": body.dhcp, "dns": [], "domain": body.domain.strip().lower(), "autostart": body.autostart}
    if out["domain"] and not DOMAIN_RE.match(out["domain"]):
        raise HTTPException(400, "The domain must look like lab.home")
    for d in body.dns:
        if d.strip():
            try:
                out["dns"].append(str(ipaddress.ip_address(d.strip())))
            except ValueError:
                raise HTTPException(400, f"DNS server '{d}' is not a valid address") from None
    try:
        # by default the first addresses stay free for fixed addresses
        lo = ipaddress.IPv4Address(body.dhcp_start or hosts[min(99, len(hosts) // 2)])
        hi = ipaddress.IPv4Address(body.dhcp_end or hosts[-1])
    except ValueError:
        raise HTTPException(400, "The DHCP range must consist of two IPv4 addresses") from None
    if lo not in cidr or hi not in cidr or lo <= hosts[0] or hi > hosts[-1] or hi < lo:
        raise HTTPException(400, f"The DHCP range must lie between {hosts[1]} and {hosts[-1]}")
    out["dhcp_start"], out["dhcp_end"] = str(lo), str(hi)
    leases, seen = [], set()
    for ls in body.leases:
        mac, hn = ls.mac.strip().lower(), ls.name.strip()
        if not netfw.MAC_RE.match(mac):
            raise HTTPException(400, f"'{ls.mac}' is not a MAC address")
        try:
            ip = ipaddress.IPv4Address(ls.ip.strip())
        except ValueError:
            raise HTTPException(400, f"'{ls.ip}' is not an IPv4 address") from None
        if ip not in cidr:
            ip = ipaddress.IPv4Address(_move_ip(str(ip), cidr))
        if ip <= hosts[0] or ip > hosts[-1]:
            raise HTTPException(400, f"The fixed address {ip} is not usable for a VM")
        if mac in seen or str(ip) in seen:
            raise HTTPException(400, f"{mac} / {ip} appears twice in the fixed addresses")
        seen |= {mac, str(ip)}
        leases.append({"mac": mac, "ip": str(ip), "name": hn if HOSTNAME_RE.match(hn) else ""})
    out["leases"] = leases
    return out


def _move_ip(ip: str, cidr: ipaddress.IPv4Network) -> str:
    """Same host number in another subnet (10.20.1.15 -> 10.30.0.15)."""
    host = int(ipaddress.IPv4Address(ip)) & int(cidr.hostmask)
    if not 1 < host < int(cidr.hostmask):
        raise HTTPException(400, f"The fixed address {ip} does not fit into {cidr} – remove it first")
    return str(cidr.network_address + host)


def _xml(name: str, n: dict, uuid: str | None) -> str:
    cidr = ipaddress.ip_network(n["subnet"])
    root = ET.Element("network")
    ET.SubElement(root, "name").text = name
    if uuid:
        ET.SubElement(root, "uuid").text = uuid
    ET.SubElement(root, "forward", mode="open")
    ET.SubElement(root, "bridge", name=n["bridge"], stp="on", delay="0")
    if n["domain"]:
        ET.SubElement(root, "domain", name=n["domain"], localOnly="yes")
    if n["dns"]:
        dns = ET.SubElement(root, "dns")
        for d in n["dns"]:
            ET.SubElement(dns, "forwarder", addr=d)
    ip = ET.SubElement(root, "ip", address=str(cidr[1]), netmask=str(cidr.netmask))
    if n["dhcp"]:
        dhcp = ET.SubElement(ip, "dhcp")
        ET.SubElement(dhcp, "range", start=n["dhcp_start"], end=n["dhcp_end"])
        for ls in n["leases"]:
            dhcp.append(_lease_xml(ls))
    for r in n["routes"]:
        to = ipaddress.ip_network(r["to"])
        ET.SubElement(root, "route", address=str(to.network_address), prefix=str(to.prefixlen), gateway=r["via"])
    return ET.tostring(root, encoding="unicode")


def _lease_xml(ls: dict) -> ET.Element:
    el = ET.Element("host", mac=ls["mac"], ip=ls["ip"])
    if ls["name"]:
        el.set("name", ls["name"])
    return el


def _needs_restart(old: dict | None, new: dict) -> bool:
    """Only firewall settings and fixed addresses can change while a network runs."""
    keys = ("bridge", "subnet", "dhcp", "dhcp_start", "dhcp_end", "dns", "domain", "routes")
    return old is None or any(old.get(k) != new.get(k) for k in keys)


def _update_leases(net, old: dict, new: dict) -> None:
    """Fixed addresses change live, without restarting the network."""
    if not new["dhcp"]:
        return
    section = libvirt.VIR_NETWORK_SECTION_IP_DHCP_HOST
    for cmd, items, other in ((libvirt.VIR_NETWORK_UPDATE_COMMAND_DELETE, old["leases"], new["leases"]),
                              (libvirt.VIR_NETWORK_UPDATE_COMMAND_ADD_LAST, new["leases"], old["leases"])):
        for ls in items:
            if ls not in other:
                net.update(cmd, section, -1, lv.tostring(_lease_xml(ls)), libvirt.VIR_NETWORK_UPDATE_AFFECT_LIVE)


def replug(name: str = "", mac: str = "") -> None:
    """Make the running VMs of a network (or one card) ask for a new address: cable out, cable in."""
    for a in attachments():
        if (a["mac"] != mac if mac else a["network"] != name) or not a["running"] or a["type"] != "vm":
            continue
        try:
            dom = lv.domain(a["id"])
            for i in lv.xml(dom).findall("./devices/interface"):
                m = i.find("./mac")
                if m is None or (m.get("address") or "").lower() != a["mac"]:
                    continue
                link = i.find("./link")
                if link is not None and link.get("state") == "down":
                    continue
                if link is None:
                    link = ET.SubElement(i, "link")
                for state in ("down", "up"):
                    link.set("state", state)
                    dom.updateDeviceFlags(lv.tostring(i), libvirt.VIR_DOMAIN_AFFECT_LIVE)
                    time.sleep(0.5)
        except (HTTPException, libvirt.libvirtError) as e:
            log.warning("re-plugging %s failed: %s", a["name"], e)


def _save(name: str, new: dict, old: dict | None) -> dict:
    """Write settings, firewall and libvirt network; on failure everything goes back."""
    net = None
    try:
        net = lv.conn().networkLookupByName(name)
    except libvirt.libvirtError:
        pass
    before_xml = net.XMLDesc(libvirt.VIR_NETWORK_XML_INACTIVE) if net else None
    active = bool(net and net.isActive())
    restart = _needs_restart(old, new)
    db.put(f"net:{name}", new)
    try:
        push()  # rules first: a network is never up without them
        net = lv.conn().networkDefineXML(_xml(name, new, net.UUIDString() if net else None))
        net.setAutostart(1 if new["autostart"] else 0)
        if not active and before_xml is None:
            net.create()
        elif active and restart:
            agent.call("net.restart", network=name)
        elif active and old:
            _update_leases(net, old, new)
    except (HTTPException, libvirt.libvirtError) as e:
        msg = getattr(e, "detail", None) or e.get_error_message()
        log.warning("saving network %s failed: %s", name, msg)
        try:
            if old:
                db.put(f"net:{name}", old)
            else:
                db.drop(f"net:{name}")
            if before_xml:
                lv.conn().networkDefineXML(before_xml)
                if active and restart:
                    agent.call("net.restart", network=name)
            elif net:
                if net.isActive():
                    net.destroy()
                net.undefine()
            push()
        except (HTTPException, libvirt.libvirtError):
            log.exception("restoring network %s failed", name)
        raise HTTPException(400, f"The network was not changed: {msg}") from None
    if active and restart and old and old["subnet"] != new["subnet"]:
        threading.Thread(target=replug, args=(name,), daemon=True).start()
    return {"ok": True, "restarted": active and restart}


def _adopt(name: str) -> dict:
    """Settings of a network MyVirt does not manage yet (e.g. libvirt's 'default')."""
    root = ET.fromstring(_lookup(name).XMLDesc(libvirt.VIR_NETWORK_XML_INACTIVE))
    ip = next((i for i in root.findall("./ip") if ":" not in (i.get("address") or ":")), None)
    br, fwd = root.find("./bridge"), root.find("./forward")
    mode = fwd.get("mode") if fwd is not None else "isolated"
    if ip is None or br is None or not netfw.BRIDGE_RE.match(br.get("name") or "") \
            or mode not in ("nat", "route", "open", "isolated"):
        raise HTTPException(400, f"'{name}' was set up outside MyVirt in a way it cannot manage")
    cidr = ipaddress.ip_interface(f"{ip.get('address')}/{ip.get('netmask') or ip.get('prefix')}").network
    rng = ip.find("./dhcp/range")
    dom = root.find("./domain")
    return {"mode": {"route": "routed", "open": "routed"}.get(mode, mode), "bridge": br.get("name"),
            "subnet": str(cidr), "dhcp": rng is not None,
            "dhcp_start": rng.get("start") if rng is not None else "",
            "dhcp_end": rng.get("end") if rng is not None else "",
            "dns": [f.get("addr") for f in root.findall("./dns/forwarder") if f.get("addr")],
            "domain": dom.get("name") if dom is not None else "", "internet": True, "lan": True, "host": True,
            "inbound": mode == "route", "shared": False, "peers": [], "routes": [], "forwards": [], "rules": [],
            "leases": [{"mac": h.get("mac").lower(), "ip": h.get("ip"), "name": h.get("name") or ""}
                       for h in ip.findall("./dhcp/host") if h.get("mac") and h.get("ip")]}


def _ensure_managed(name: str) -> dict:
    """Settings of `name`, taking the network over if needed (short restart of the network)."""
    cur = db.get(f"net:{name}")
    if cur:
        return cur
    if name.startswith("vpn-"):
        raise HTTPException(400, "VPN networks are set up under 'VPN for VMs'")
    adopted = _adopt(name)
    body = NetworkBody(**{k: v for k, v in adopted.items() if k in NetworkBody.model_fields},
                       autostart=bool(_lookup(name).autostart()))
    new = _settings(name, body, None, adopted["bridge"])
    _save(name, new, None)
    return new


# ================================================================== routes

def _info(n, ports: list[dict], vpns: set, mine: dict) -> dict:
    root = ET.fromstring(n.XMLDesc(0))
    fwd, ip, dhcp = root.find("./forward"), root.find("./ip"), root.find("./ip/dhcp/range")
    name = n.name()
    own = mine.get(name)
    vpn = name[4:] if name.startswith("vpn-") and name[4:] in vpns else None
    return {
        "name": name,
        "active": bool(n.isActive()),
        "autostart": bool(n.autostart()),
        "bridge": root.find("./bridge").get("name") if root.find("./bridge") is not None else "",
        "forward": own["mode"] if own else (fwd.get("mode") if fwd is not None else "isolated"),
        "address": f"{ip.get('address')}/{ip.get('netmask') or ip.get('prefix')}" if ip is not None else "",
        "dhcp": f"{dhcp.get('start')} - {dhcp.get('end')}" if dhcp is not None else "",
        # WireGuard connection whose VM network this is (VMs on it go through the VPN)
        "vpn": vpn,
        "managed": own is not None,
        "settings": own,
        "used_by": sorted({p["name"] for p in ports if p["network"] == name}),
    }


@router.get("")
def list_networks():
    from .hostnet import _state  # late import: hostnet imports this module's neighbours
    vpns = set((_state().get("wireguard") or {}))
    ports, mine = attachments(), managed()
    nets = [_info(n, ports, vpns, mine) for n in lv.conn().listAllNetworks(0)]
    nets.sort(key=lambda x: (x["vpn"] is not None, x["name"] != "default", x["name"].lower()))
    return {"networks": nets, "bridges": host_bridges(), "agent": agent.available()}


@router.get("/suggest")
def suggest():
    return {"subnet": suggest_subnet()}


@router.get("/{name}/edit")
def get_settings(name: str):
    """Settings for the edit dialog; for a network MyVirt does not manage yet, as adopted."""
    net = _lookup(name)
    cur = db.get(f"net:{name}")
    return {"managed": cur is not None, "settings": cur or {**_adopt(name), "autostart": bool(net.autostart())}}


@router.get("/{name}/devices")
def devices(name: str):
    """Who is connected: VM/container cards with their address, plus other DHCP clients."""
    net = _lookup(name)
    leases = {}
    if net.isActive():
        for ls in net.DHCPLeases():
            leases[(ls.get("mac") or "").lower()] = {"ip": ls.get("ipaddr"), "hostname": ls.get("hostname") or ""}
    fixed = {x["mac"]: x for x in (db.get(f"net:{name}") or {}).get("leases", [])}
    out = []
    for a in attachments():
        if a["network"] == name:
            ls = leases.pop(a["mac"], None)
            f = fixed.get(a["mac"])
            out.append({**a, "ip": (ls or {}).get("ip") or (f or {}).get("ip") or "",
                        "hostname": (ls or {}).get("hostname") or "", "fixed": f["ip"] if f else None})
    for mac, ls in leases.items():
        out.append({"id": None, "name": ls["hostname"] or "(unknown)", "type": "other", "mac": mac, "network": name,
                    "bridge": "", "running": True, **ls, "fixed": fixed[mac]["ip"] if mac in fixed else None})
    return out


@router.post("")
def create_network(body: NetworkCreate):
    with _lock:
        name = body.name.strip()
        if name.startswith("vpn-") or not netfw.NAME_RE.match(name):
            raise HTTPException(400, "Name: letters, digits, '.', '_' and '-', at most 32 characters "
                                     "(vpn-… is reserved for VPN networks)")
        try:
            lv.conn().networkLookupByName(name)
        except libvirt.libvirtError:
            pass
        else:
            raise HTTPException(409, f"A network named '{name}' already exists")
        if not agent.available():
            raise HTTPException(503, agent.NOT_INSTALLED)
        new = _settings(name, body, None, _free_bridge())
        res = _save(name, new, None)
        db.log_event("network_created", name=name, detail=f"{new['mode']}, {new['subnet']}")
        _changed()
        return res


@router.put("/{name}")
def update_network(name: str, body: NetworkBody):
    with _lock:
        _lookup(name)
        old = db.get(f"net:{name}")
        if not old and name.startswith("vpn-"):
            raise HTTPException(400, "VPN networks are changed under 'VPN for VMs'")
        bridge = old["bridge"] if old else _adopt(name)["bridge"]
        new = _settings(name, body, old, bridge)
        res = _save(name, new, old)
        db.log_event("network_changed", name=name, detail=f"{new['mode']}, {new['subnet']}")
        if res["restarted"]:
            res["note"] = ("The network was restarted and running VMs were reconnected. VMs with a manually set "
                           "address must be changed by hand." if old and old["subnet"] != new["subnet"]
                           else "The network was restarted and running VMs were reconnected.")
        _changed()
        return res


@router.delete("/{name}")
def delete_network(name: str):
    with _lock:
        net = _lookup(name)
        if name.startswith("vpn-"):
            raise HTTPException(400, "Remove the VPN connection instead – its network goes with it")
        used = users(name)
        if used:
            raise HTTPException(409, f"'{name}' is used by: {', '.join(used)}. Move them to another network first "
                                     "(Hardware → network card).")
        if net.isActive():
            net.destroy()
        net.undefine()
        db.drop(f"net:{name}")
        for other, n in managed().items():
            if name in n["peers"]:
                db.put(f"net:{other}", {**n, "peers": [p for p in n["peers"] if p != name]})
        push()
        db.log_event("network_deleted", name=name)
        _changed()
        return {"ok": True}


def _changed() -> None:
    from . import nodes
    nodes.networks_changed()


@router.put("/{name}/rules")
def set_rules(name: str, body: RulesBody):
    with _lock:
        n = _ensure_managed(name)
        try:
            n["rules"] = netfw.rules([r.model_dump() for r in body.rules])
        except netfw.NetError as e:
            raise HTTPException(400, str(e)) from None
        _put_and_push(name, n)
        db.log_event("firewall_changed", name=name, detail=f"{len(n['rules'])} rules")
        return {"ok": True}


def _put_and_push(name: str, n: dict) -> None:
    old = db.get(f"net:{name}")
    db.put(f"net:{name}", n)
    try:
        push()
    except HTTPException:
        db.put(f"net:{name}", old)
        raise


# ------------------------------------------------------------------ port forwards

def _listening(proto: str, lo: int, hi: int) -> list[int]:
    """Ports of this server's own programs in lo..hi."""
    kind = {"tcp": ("tcp", "tcp6"), "udp": ("udp", "udp6")}
    found = set()
    for f in [k for p in proto.split("+") for k in kind[p]]:
        try:
            with open(f"/proc/net/{f}") as fh:
                for line in fh.readlines()[1:]:
                    c = line.split()
                    addr, port = c[1].rsplit(":", 1)
                    if c[3] == ("0A" if f.startswith("tcp") else "07") and lo <= int(port, 16) <= hi \
                            and addr not in ("0100007F", "3500007F", "3600007F", "0" * 24 + "01000000"):
                        found.add(int(port, 16))
        except OSError:
            pass
    return sorted(found)


@router.post("/{name}/forwards")
def add_forward(name: str, body: ForwardAdd):
    """Forward a port of this server to a VM. With guest_mac the VM keeps a fixed address."""
    with _lock:
        n = _ensure_managed(name)
        old = {**n, "leases": list(n["leases"]), "forwards": list(n["forwards"])}
        note = None
        f = body.model_dump(exclude={"guest_mac"})
        mac = body.guest_mac.strip().lower()
        if mac:
            dev = next((d for d in devices(name) if d["mac"] == mac), None)
            if not dev:
                raise HTTPException(400, "That VM is not connected to this network")
            f["mac"], f["to"] = mac, dev["fixed"] or dev["ip"]
            if not dev["fixed"]:
                if not n["dhcp"] and not body.to:
                    raise HTTPException(400, "This network has no DHCP – enter the VM's address")
                f["to"] = f["to"] or _free_ip(n)
                hn = dev["name"] if HOSTNAME_RE.match(dev["name"]) else ""
                n = {**n, "leases": n["leases"] + [{"mac": mac, "ip": f["to"], "name": hn}]}
                note = f"{dev['name']} now always gets the address {f['to']}."
                if dev["running"] and dev["ip"] != f["to"]:
                    note += " Restart it so that it takes the address."
        try:
            clean = netfw.forward(f, ipaddress.ip_network(n["subnet"]))
        except netfw.NetError as e:
            raise HTTPException(400, str(e)) from None
        busy = _listening(clean["proto"], clean["port"], clean["port_end"])
        if busy:
            what = "MyVirt itself" if config.LISTEN_PORT in busy else "SSH" if 22 in busy else "a program on this server"
            raise HTTPException(409, f"Port {busy[0]} is used by {what} – choose another server port")
        n = {**n, "forwards": n["forwards"] + [clean]}
        _save(name, n, old)
        db.log_event("port_forward_added", name=name, detail=f"{clean['port']}/{clean['proto']} → {clean['to']}")
        return {"ok": True, "note": note}


def _free_ip(n: dict) -> str:
    """A fixed address outside the DHCP range if possible."""
    cidr = ipaddress.ip_network(n["subnet"])
    used = {x["ip"] for x in n["leases"]} | {f["to"] for f in n["forwards"]} | {r["via"] for r in n["routes"]}
    lo, hi = ipaddress.ip_address(n["dhcp_start"]), ipaddress.ip_address(n["dhcp_end"])
    hosts = list(cidr.hosts())[1:]
    for pick in ([h for h in hosts[8:] if not lo <= h <= hi], hosts):
        for h in pick:
            if str(h) not in used:
                return str(h)
    raise HTTPException(409, "No free address left in this network")


@router.put("/{name}/forwards/{index}")
def toggle_forward(name: str, index: int, enabled: bool):
    with _lock:
        n = _ensure_managed(name)
        if not 0 <= index < len(n["forwards"]):
            raise HTTPException(404, "Port forward not found")
        fwd = [dict(f) for f in n["forwards"]]
        fwd[index]["enabled"] = enabled
        _put_and_push(name, {**n, "forwards": fwd})
        return {"ok": True}


@router.delete("/{name}/forwards/{index}")
def remove_forward(name: str, index: int, port: int):
    """`port` guards against deleting another entry when the list changed meanwhile."""
    with _lock:
        n = _ensure_managed(name)
        if not 0 <= index < len(n["forwards"]) or n["forwards"][index]["port"] != port:
            raise HTTPException(409, "The list has changed – reload the page")
        fwd = [f for i, f in enumerate(n["forwards"]) if i != index]
        _put_and_push(name, {**n, "forwards": fwd})
        db.log_event("port_forward_removed", name=name, detail=str(port))
        return {"ok": True}


@router.post("/{name}/{action}")
def network_action(name: str, action: str):
    n = _lookup(name)
    if action == "start":
        if db.get(f"net:{name}"):
            push()  # never start a managed network without its rules
        n.create()
    elif action == "stop":
        n.destroy()
    elif action == "restart":
        agent.call("net.restart", network=name)
    elif action in ("autostart-on", "autostart-off"):
        n.setAutostart(1 if action == "autostart-on" else 0)
        cur = db.get(f"net:{name}")
        if cur:
            db.put(f"net:{name}", {**cur, "autostart": action == "autostart-on"})
    else:
        raise HTTPException(400, "Unknown action")
    return {"ok": True}


# ------------------------------------------------------------------ firewall per VM / container

guest_router = APIRouter(prefix="/api/firewall", tags=["network"])


@guest_router.get("/{guest_id}")
def get_guest_firewall(guest_id: str):
    cur = db.get(f"fw:{guest_id}") or {"enabled": False, "in": "block", "out": "allow", "rules": []}
    return {**cur, "cards": sum(1 for a in attachments() if a["id"] == guest_id), "agent": agent.available()}


@guest_router.put("/{guest_id}")
def set_guest_firewall(guest_id: str, body: GuestFirewall):
    with _lock:
        ports = [a for a in attachments() if a["id"] == guest_id]
        if not ports and body.enabled:
            raise HTTPException(400, "This VM has no network card")
        try:
            clean = netfw.guest({"in": body.in_, "out": body.out, "rules": [r.model_dump() for r in body.rules]})
        except netfw.NetError as e:
            raise HTTPException(400, str(e)) from None
        key = f"fw:{guest_id}"
        old = db.get(key)
        db.put(key, {"enabled": body.enabled, **clean})
        try:
            push()
        except HTTPException:
            db.put(key, old) if old else db.drop(key)
            raise
        db.log_event("firewall_changed", name=ports[0]["name"] if ports else guest_id, uuid=guest_id,
                     detail=f"{len(clean['rules'])} rules" if body.enabled else "off")
        return {"ok": True}


def forget_guest(guest_id: str) -> None:
    """A VM/container was deleted."""
    if db.get(f"fw:{guest_id}") is not None:
        db.drop(f"fw:{guest_id}")
        try:
            push()
        except HTTPException as e:
            log.warning("firewall update failed: %s", e.detail)
