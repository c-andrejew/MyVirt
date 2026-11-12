"""WireGuard client configuration for VM networks: strict parser, renderer, summary.

A WireGuard connection in MyVirt carries only the traffic of VMs attached to its
libvirt network "vpn-<name>" – never the host's own traffic. Used by the root
network helper (myvirt-netcfg.py), which writes /etc/wireguard/<name>.conf and
starts wg-quick@<name>, and by the web service to check a config beforehand.

wg-quick runs PreUp/PostUp/PreDown/PostDown lines as root shell commands, so a
config from the web interface is never copied as-is: only the keys below are
accepted, every value is validated, and the file is written from scratch.
Only the standard library is used (the helper runs with the system python3).
"""
import base64
import ipaddress
import re

MAX_SIZE = 16384
MAX_PEERS = 64
DEFAULT_KEEPALIVE = 25   # seconds; used when a peer has none (or "0"/"off")
NAME_RE = re.compile(r"^[a-z][a-z0-9_-]{0,14}$")   # interface name (max 15 chars)
_HOST_RE = re.compile(r"^(?=.{1,253}$)([A-Za-z0-9_]([A-Za-z0-9_-]{0,61}[A-Za-z0-9_])?\.)*"
                      r"[A-Za-z0-9]([A-Za-z0-9-]{0,61}[A-Za-z0-9])?$")
HOOK_KEYS = {"preup", "postup", "predown", "postdown"}

# canonical spelling of the accepted keys (wg-quick treats keys case-insensitively)
INTERFACE_KEYS = {k.lower(): k for k in ("PrivateKey", "Address", "DNS", "MTU", "ListenPort", "Table")}  # Table: accepted, ignored
PEER_KEYS = {k.lower(): k for k in ("PublicKey", "PresharedKey", "AllowedIPs", "Endpoint",
                                    "PersistentKeepalive")}
LIST_KEYS = {"Address", "DNS", "AllowedIPs"}   # may repeat; values are comma separated


class ConfError(ValueError):
    """The configuration is invalid or uses something MyVirt does not allow."""


def _key32(value: str, what: str) -> str:
    try:
        raw = base64.b64decode(value, validate=True)
    except ValueError:
        raw = b""
    if len(raw) != 32 or len(value) != 44:
        raise ConfError(f"{what} is not a valid WireGuard key")
    return value


def _int(value: str, what: str, lo: int, hi: int) -> int:
    if not value.isdigit() or not lo <= int(value) <= hi:
        raise ConfError(f"{what} must be a number between {lo} and {hi}")
    return int(value)


def _host(host: str) -> bool:
    return bool(_HOST_RE.match(host))


def _endpoint(value: str) -> str:
    m = re.match(r"^\[([0-9A-Fa-f:.]+)\]:(\d{1,5})$", value) or re.match(r"^([^:\[\]]+):(\d{1,5})$", value)
    if not m:
        raise ConfError(f"Endpoint '{value}' must look like vpn.example.com:51820")
    host, port = m.group(1), m.group(2)
    _int(port, "Endpoint port", 1, 65535)
    if value.startswith("["):
        try:
            ipaddress.IPv6Address(host)
        except ValueError:
            raise ConfError(f"Endpoint '{value}' has an invalid IPv6 address") from None
    elif not _host(host):
        raise ConfError(f"Endpoint '{value}' has an invalid host name")
    return value


def _split(value: str) -> list[str]:
    return [v.strip() for v in value.split(",") if v.strip()]


def _validate(section: str, key: str, value: str, conf_part: dict) -> None:
    if key in LIST_KEYS:
        items = _split(value)
        if not items:
            raise ConfError(f"{key} is empty")
        out = conf_part.setdefault(key, [])
        for it in items:
            try:
                if key == "Address":
                    out.append(str(ipaddress.ip_interface(it)))
                elif key == "AllowedIPs":
                    out.append(str(ipaddress.ip_network(it, strict=False)))
                else:  # DNS: server addresses and search domains
                    try:
                        out.append(str(ipaddress.ip_address(it)))
                    except ValueError:
                        if not _host(it):
                            raise
                        out.append(it.lower())
            except ValueError:
                raise ConfError(f"{key}: '{it}' is not valid") from None
        return
    if key in conf_part:
        raise ConfError(f"{key} appears twice in a [{section}] section")
    if key in ("PrivateKey", "PublicKey", "PresharedKey"):
        conf_part[key] = _key32(value, key)
    elif key == "MTU":
        conf_part[key] = _int(value, key, 576, 9000)
    elif key == "ListenPort":
        conf_part[key] = _int(value, key, 1, 65535)
    elif key == "PersistentKeepalive":
        conf_part[key] = 0 if value.lower() == "off" else _int(value, key, 0, 65535)
    elif key == "Table":
        if value.lower() in ("auto", "off"):
            conf_part[key] = value.lower()
        else:
            conf_part[key] = _int(value, key, 1, 2 ** 31 - 1)
    elif key == "Endpoint":
        conf_part[key] = _endpoint(value)


def parse(text: str) -> dict:
    """Parse a wg-quick config. Returns {"interface": {...}, "peers": [{...}]}."""
    if not isinstance(text, str) or not text.strip():
        raise ConfError("The configuration is empty")
    if len(text) > MAX_SIZE:
        raise ConfError("The configuration is too large")
    iface: dict | None = None
    peers: list[dict] = []
    current: dict | None = None
    section = ""
    for no, line in enumerate(text.lstrip("﻿").splitlines(), 1):
        line = line.split("#", 1)[0].strip()
        if not line:
            continue
        if line.startswith("[") and line.endswith("]"):
            section = line[1:-1].strip().lower()
            if section == "interface":
                if iface is not None:
                    raise ConfError("Only one [Interface] section is allowed")
                current = iface = {}
            elif section == "peer":
                if len(peers) >= MAX_PEERS:
                    raise ConfError(f"More than {MAX_PEERS} peers")
                current = {}
                peers.append(current)
            else:
                raise ConfError(f"Line {no}: unknown section [{line[1:-1].strip()}]")
            continue
        if current is None:
            raise ConfError(f"Line {no}: settings must follow an [Interface] or [Peer] line")
        if "=" not in line:
            raise ConfError(f"Line {no}: expected 'Key = Value'")
        key, _, value = line.partition("=")
        key, value = key.strip(), value.strip()
        if any(ord(c) < 32 for c in value):
            raise ConfError(f"Line {no}: invalid characters")
        lkey = key.lower()
        if lkey in HOOK_KEYS:
            raise ConfError(f"{key} (a command run as root) is not allowed for security reasons – "
                            "remove that line")
        if lkey == "saveconfig":
            raise ConfError("SaveConfig is not supported – remove that line")
        allowed = INTERFACE_KEYS if current is iface else PEER_KEYS
        if lkey not in allowed:
            where = "Interface" if current is iface else "Peer"
            raise ConfError(f"Line {no}: '{key}' is not supported in [{where}] "
                            f"(allowed: {', '.join(allowed.values())})")
        if not value:
            raise ConfError(f"Line {no}: {key} has no value")
        _validate("Interface" if current is iface else "Peer", allowed[lkey], value, current)
    if iface is None:
        raise ConfError("The [Interface] section is missing – is this a WireGuard .conf file?")
    if "PrivateKey" not in iface:
        raise ConfError("PrivateKey is missing in [Interface]")
    if "Address" not in iface:
        raise ConfError("Address is missing in [Interface]")
    if not peers:
        raise ConfError("No [Peer] section – the configuration needs the VPN server as a peer")
    seen = set()
    for i, p in enumerate(peers, 1):
        if "PublicKey" not in p:
            raise ConfError(f"PublicKey is missing in [Peer] #{i}")
        if p["PublicKey"] in seen:
            raise ConfError("The same peer PublicKey appears twice")
        seen.add(p["PublicKey"])
        if not p.get("AllowedIPs"):
            raise ConfError(f"AllowedIPs is missing in [Peer] #{i}")
    dns = iface.get("DNS") or []
    if dns and not any(_is_ip(d) for d in dns):
        raise ConfError("DNS lists only search domains – add at least one DNS server address")
    return {"interface": iface, "peers": peers}


def _is_ip(v: str) -> bool:
    try:
        ipaddress.ip_address(v)
        return True
    except ValueError:
        return False


def routes_v4(conf: dict) -> list[str]:
    """IPv4 destinations the VMs reach through the tunnel (VM networks are IPv4-only)."""
    out = []
    for p in conf["peers"]:
        for a in p["AllowedIPs"]:
            if ipaddress.ip_network(a).version == 4 and a not in out:
                out.append(a)
    return out


def dns_v4(conf: dict) -> list[str]:
    return [d for d in conf["interface"].get("DNS") or [] if _is_ip(d) and ipaddress.ip_address(d).version == 4]


def search_domains(conf: dict) -> list[str]:
    return [d for d in conf["interface"].get("DNS") or [] if not _is_ip(d)]


def check_vm_use(conf: dict) -> None:
    if not routes_v4(conf):
        raise ConfError("AllowedIPs has no IPv4 range – VM networks are IPv4 only "
                        "(use e.g. AllowedIPs = 0.0.0.0/0 for all traffic)")
    if not any(ipaddress.ip_interface(a).version == 4 for a in conf["interface"]["Address"]):
        raise ConfError("Address has no IPv4 address – VM networks are IPv4 only")


def render(conf: dict, *, name: str, table: int, subnet: str) -> str:
    """The file written to /etc/wireguard/<name>.conf.

    The tunnel is only for the VM network `subnet`: the host gets no routes and no
    DNS change (Table = off, addresses as /32). PostUp puts the AllowedIPs routes
    into the VM network's own routing table; the rule "from <subnet> iif <bridge> lookup <table>"
    and blackhole fallbacks in that table are managed by the helper (they must also
    exist while the tunnel is down – that is the kill switch).
    All values below are validated (keys, IPs, numbers) – safe in the shell lines."""
    check_vm_use(conf)
    i = conf["interface"]
    addrs = [str(ipaddress.ip_interface(a).ip) + ("/32" if ipaddress.ip_interface(a).version == 4 else "/128")
             for a in i["Address"]]
    lines = [f"# Managed by MyVirt: WireGuard connection {name} for the VM network vpn-{name}",
             f"# ({subnet}). Change it on MyVirt's Network page.",
             "[Interface]", f"PrivateKey = {i['PrivateKey']}", f"Address = {', '.join(addrs)}"]
    for k in ("MTU", "ListenPort"):
        if k in i:
            lines.append(f"{k} = {i[k]}")
    lines.append("Table = off")
    post = ["sysctl -qw net.ipv4.conf.%i.rp_filter=2"]
    post += [f"ip route replace {r} dev %i table {int(table)}" for r in routes_v4(conf)]
    lines.append("PostUp = " + "; ".join(post))
    for p in conf["peers"]:
        lines += ["", "[Peer]", f"PublicKey = {p['PublicKey']}"]
        if "PresharedKey" in p:
            lines.append(f"PresharedKey = {p['PresharedKey']}")
        lines.append(f"AllowedIPs = {', '.join(p['AllowedIPs'])}")
        if "Endpoint" in p:
            lines.append(f"Endpoint = {p['Endpoint']}")
        # WireGuard only talks to the server when there is traffic: without a keepalive
        # the tunnel stays silent (no handshake) until a VM sends something, and the
        # server's NAT mapping expires during pauses. Always keep it alive.
        lines.append(f"PersistentKeepalive = {p.get('PersistentKeepalive') or DEFAULT_KEEPALIVE}")
    return "\n".join(lines) + "\n"


def full_tunnel(conf: dict) -> bool:
    return "0.0.0.0/0" in routes_v4(conf)


def summary(conf: dict) -> dict:
    """Everything the web interface may show – no private or preshared keys."""
    i = conf["interface"]
    return {
        "address": i["Address"],
        "dns": i.get("DNS") or [],
        "mtu": i.get("MTU"),
        "listen_port": i.get("ListenPort"),
        "full_tunnel": full_tunnel(conf),
        "routes": routes_v4(conf),
        "peers": [{"public_key": p["PublicKey"], "endpoint": p.get("Endpoint"),
                   "allowed_ips": p["AllowedIPs"], "keepalive": p.get("PersistentKeepalive") or None,
                   "preshared_key": "PresharedKey" in p} for p in conf["peers"]],
    }
