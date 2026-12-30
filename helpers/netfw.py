"""Routing and firewall of MyVirt's virtual networks: strict validation + nftables rules.

The web service describes the wanted state (networks, port forwards, firewall rules,
VM firewalls, routes to linked servers) as plain data. The root agent validates it
again with this module and loads the result as ONE atomic nftables transaction, so
there is never a moment without rules. Nothing from the web service is ever copied
into the ruleset as free text: only numbers, IP addresses, MACs and generated names.

Two tables are used and nothing else on the host is touched:
  inet myvirt    routed traffic of the networks MyVirt manages (NAT, port forwards,
                 who may talk to whom) – matches only their bridges
  bridge myvirt  optional firewall per VM/container, matched by its MAC address, so
                 it works on every kind of network including the home network (br0)

Only the standard library is used (the agent runs with the system python3).
"""
import ipaddress
import re

NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,31}$")
BRIDGE_RE = re.compile(r"^(mvn|virbr)[0-9]{1,4}$")
MAC_RE = re.compile(r"^([0-9a-f]{2}:){5}[0-9a-f]{2}$")
IFACE_RE = re.compile(r"^[A-Za-z0-9_.-]{1,15}$")
MODES = ("nat", "routed", "isolated")
LINK_IF = "mvlink"  # WireGuard tunnel to other MyVirt servers
MAX_NETWORKS, MAX_GUESTS, MAX_RULES, MAX_FORWARDS = 200, 2000, 100, 200

# "Home network" = every private address range (RFC 1918, link-local, carrier NAT)
PRIVATE = ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16", "169.254.0.0/16", "100.64.0.0/10")


class NetError(ValueError):
    """The settings are invalid."""


# ---------------------------------------------------------------- validation

def subnet(value, what: str = "Subnet") -> ipaddress.IPv4Network:
    try:
        net = ipaddress.IPv4Network(str(value), strict=True)
    except ValueError:
        raise NetError(f"{what} '{value}' must be a network like 10.20.1.0/24") from None
    if not net.is_private or net.is_loopback or net.is_link_local or not 8 <= net.prefixlen <= 29:
        raise NetError(f"{what} '{value}' must be a private network between /8 and /29, e.g. 10.20.1.0/24")
    return net


def _ip(value, what: str) -> str:
    try:
        return str(ipaddress.IPv4Address(str(value)))
    except ValueError:
        raise NetError(f"{what} '{value}' is not a valid IPv4 address") from None


def _addr(value, what: str) -> str:
    """Address or network used as a filter; '' = any."""
    if value in (None, ""):
        return ""
    try:
        return str(ipaddress.ip_network(str(value).strip(), strict=False))
    except ValueError:
        raise NetError(f"{what} '{value}' is not a valid address or network") from None


def _port(value, what: str = "Port") -> int:
    if isinstance(value, bool) or not str(value).isdigit() or not 1 <= int(value) <= 65535:
        raise NetError(f"{what} must be a number between 1 and 65535")
    return int(value)


def ports(value) -> str:
    """'80, 443, 8000-8100' -> '80,443,8000-8100' ('' = all ports)."""
    if value in (None, ""):
        return ""
    out = []
    for item in str(value).replace(" ", "").split(","):
        if not item:
            continue
        lo, dash, hi = item.partition("-")
        a = _port(lo)
        b = _port(hi) if dash else a
        if b < a:
            raise NetError(f"Port range '{item}' is the wrong way round")
        out.append((a, b))
    if len(out) > 50:
        raise NetError("Too many ports in one rule")
    out.sort()
    for (_, e1), (s2, _) in zip(out, out[1:]):
        if s2 <= e1:
            raise NetError("The ports in one rule overlap")
    return ",".join(f"{a}-{b}" if a != b else str(a) for a, b in out)


def _comment(value) -> str:
    return re.sub(r"[^\w .,:;()/@+-]", "", str(value or ""))[:80]


def rule(r) -> dict:
    """One firewall rule. addr = the other side (source for 'in', target for 'out')."""
    if not isinstance(r, dict):
        raise NetError("Invalid firewall rule")
    out = {"dir": r.get("dir"), "action": r.get("action"), "proto": r.get("proto") or "any",
           "ports": ports(r.get("ports")), "addr": _addr(r.get("addr"), "Address"),
           "enabled": bool(r.get("enabled", True)), "comment": _comment(r.get("comment"))}
    if out["dir"] not in ("in", "out"):
        raise NetError("A rule must be for incoming or outgoing traffic")
    if out["action"] not in ("allow", "block"):
        raise NetError("A rule must allow or block")
    if out["proto"] not in ("any", "tcp", "udp", "tcp+udp", "icmp"):
        raise NetError("Protocol must be any, tcp, udp, tcp+udp or icmp")
    if out["ports"] and out["proto"] in ("any", "icmp"):
        raise NetError("Ports need the protocol TCP or UDP")
    return out


def rules(items) -> list[dict]:
    if not isinstance(items or [], list) or len(items or []) > MAX_RULES:
        raise NetError(f"At most {MAX_RULES} rules")
    return [rule(r) for r in items or []]


def forward(f, net: ipaddress.IPv4Network) -> dict:
    if not isinstance(f, dict):
        raise NetError("Invalid port forward")
    port = _port(f.get("port"), "Server port")
    end = _port(f["port_end"], "Last port") if f.get("port_end") else port
    if end < port:
        raise NetError("The last port must not be smaller than the first one")
    to = _ip(f.get("to"), "VM address")
    if ipaddress.ip_address(to) not in net or to in (str(net[0]), str(net[1]), str(net[-1])):
        raise NetError(f"{to} is not a VM address in {net}")
    to_port = _port(f.get("to_port") or port, "VM port")
    if end != port and to_port != port:
        raise NetError("A port range keeps its port numbers inside the VM")
    proto = f.get("proto") or "tcp"
    if proto not in ("tcp", "udp", "tcp+udp"):
        raise NetError("Protocol must be tcp, udp or tcp+udp")
    mac = str(f.get("mac") or "").lower()
    if mac and not MAC_RE.match(mac):
        raise NetError("Invalid MAC address")
    return {"proto": proto, "port": port, "port_end": end, "to": to, "to_port": to_port, "mac": mac,
            "source": _addr(f.get("source"), "Allowed source"), "enabled": bool(f.get("enabled", True)),
            "comment": _comment(f.get("comment"))}


def _protos(p: str) -> tuple:
    return ("tcp", "udp") if p == "tcp+udp" else (p,)


def network(name: str, n) -> dict:
    if not NAME_RE.match(str(name)):
        raise NetError("Network name: letters, digits, '.', '_' and '-', at most 32 characters")
    if not isinstance(n, dict) or n.get("mode") not in MODES:
        raise NetError("Network mode must be nat, routed or isolated")
    if not BRIDGE_RE.match(str(n.get("bridge") or "")):
        raise NetError("Invalid bridge name")
    net = subnet(n.get("subnet"))
    fwd = n.get("forwards") or []
    if not isinstance(fwd, list) or len(fwd) > MAX_FORWARDS:
        raise NetError(f"At most {MAX_FORWARDS} port forwards")
    routes = []
    for r in n.get("routes") or []:
        dest = subnet((r or {}).get("to"), "Route target")
        via = _ip((r or {}).get("via"), "Route gateway")
        if ipaddress.ip_address(via) not in net or via == str(net[1]):
            raise NetError(f"The gateway {via} must be a VM address in {net}")
        if dest.overlaps(net):
            raise NetError(f"The route target {dest} overlaps the network itself")
        routes.append({"to": str(dest), "via": via})
    peers = sorted({str(p) for p in n.get("peers") or []} - {name})
    return {"mode": n["mode"], "bridge": n["bridge"], "subnet": str(net),
            "internet": bool(n.get("internet", True)), "lan": bool(n.get("lan", True)),
            "host": bool(n.get("host", True)), "inbound": bool(n.get("inbound", False)),
            "shared": bool(n.get("shared", False)), "peers": peers, "routes": routes[:50],
            "forwards": [forward(f, net) for f in fwd], "rules": rules(n.get("rules"))}


def guest(g) -> dict:
    if not isinstance(g, dict):
        raise NetError("Invalid VM firewall")
    out = {"in": g.get("in") or "block", "out": g.get("out") or "allow", "rules": rules(g.get("rules"))}
    if out["in"] not in ("allow", "block") or out["out"] not in ("allow", "block"):
        raise NetError("The default must be allow or block")
    return out


def validate(state) -> dict:
    """Check and normalise the whole state; raises NetError."""
    if not isinstance(state, dict):
        raise NetError("Invalid state")
    raw_nets, raw_guests = state.get("networks") or {}, state.get("guests") or {}
    if not isinstance(raw_nets, dict) or not isinstance(raw_guests, dict) \
            or len(raw_nets) > MAX_NETWORKS or len(raw_guests) > MAX_GUESTS:
        raise NetError("Invalid state")
    nets = {k: network(k, v) for k, v in raw_nets.items()}
    seen_br: dict[str, str] = {}
    taken: list[tuple[str, ipaddress.IPv4Network]] = []
    claimed: dict[tuple[str, int], str] = {}
    for name, n in nets.items():
        if n["bridge"] in seen_br:
            raise NetError(f"{name} and {seen_br[n['bridge']]} use the same bridge")
        seen_br[n["bridge"]] = name
        cidr = ipaddress.ip_network(n["subnet"])
        for other, o in taken:
            if cidr.overlaps(o):
                raise NetError(f"The subnet of {name} overlaps the one of {other}")
        taken.append((name, cidr))
        n["peers"] = [p for p in n["peers"] if p in nets]
        for f in n["forwards"]:
            if not f["enabled"]:
                continue
            for proto in _protos(f["proto"]):
                for port in range(f["port"], f["port_end"] + 1):
                    if (proto, port) in claimed:
                        raise NetError(f"Port {port}/{proto} is forwarded twice")
                    claimed[(proto, port)] = name
    guests = {}
    for mac, g in raw_guests.items():
        if not MAC_RE.match(str(mac)):
            raise NetError("Invalid MAC address")
        guests[mac] = guest(g)
    remote = []
    for r in state.get("remote") or []:
        dest = subnet((r or {}).get("subnet"), "Remote network")
        dev = str((r or {}).get("dev") or "")
        if dev and not IFACE_RE.match(dev):
            raise NetError("Invalid interface name")
        via = _ip(r["via"], "Gateway") if r.get("via") else ""
        if not dev and not via:
            raise NetError("A remote network needs a gateway or an interface")
        for other, o in taken:
            if dest.overlaps(o):
                raise NetError(f"The network {dest} of a linked server overlaps the network {other}")
        taken.append((f"{dest} (linked server)", dest))
        remote.append({"subnet": str(dest), "via": via, "dev": dev})
    return {"networks": nets, "guests": guests, "remote": remote}


# ---------------------------------------------------------------- nftables

def _set(values) -> str:
    return "{ " + ", ".join(values) + " }"


def _match(r: dict, bridge: bool = False) -> list[str]:
    """nft match expressions of a rule (several if it covers TCP and UDP / IPv4 and IPv6)."""
    addr = ""
    v6 = False
    if r["addr"]:
        net = ipaddress.ip_network(r["addr"])
        v6 = net.version == 6
        addr = f"{'ip6' if v6 else 'ip'} {'saddr' if r['dir'] == 'in' else 'daddr'} {net} "
    if r["proto"] == "any":
        return [addr]
    if r["proto"] == "icmp":
        out = []
        if not addr or not v6:
            out.append(addr + "ip protocol icmp ")
        if not addr or v6:
            out.append(addr + "ip6 nexthdr icmpv6 ")
        return out
    out = []
    for p in _protos(r["proto"]):
        dport = f"{p} dport {_set(r['ports'].split(','))} " if r["ports"] else f"meta l4proto {p} "
        out.append(addr + dport)
    return out


def _user_rules(items: list[dict], direction: str, allow: str) -> list[str]:
    out = []
    for r in items:
        if r["enabled"] and r["dir"] == direction:
            out += [f"{m}{allow if r['action'] == 'allow' else 'drop'}" for m in _match(r)]
    return out


def _chain(name: str, lines: list[str], head: str = "") -> str:
    body = ([head] if head else []) + lines
    return f"  chain {name} {{\n" + "".join(f"    {ln}\n" for ln in body) + "  }\n"


def render(state: dict) -> str:
    """The complete ruleset for a validated state, loaded with `nft -f`."""
    nets, guests, remote = state["networks"], state["guests"], state["remote"]
    out = ["table inet myvirt\ndelete table inet myvirt\n",
           "table bridge myvirt\ndelete table bridge myvirt\n"]
    if nets or remote:
        out.append(_render_networks(nets, remote))
    if guests:
        out.append(_render_guests(guests))
    return "".join(out)


def _render_networks(nets: dict, remote: list) -> str:
    bridges = {n["bridge"]: name for name, n in nets.items()}
    all_br = _set(sorted(f'"{b}"' for b in bridges) or ['"mvn-none"'])
    virtual = [n["subnet"] for n in nets.values()] + [r["to"] for n in nets.values() for r in n["routes"]]
    remote_nets = [r["subnet"] for r in remote]
    idx = {name: i for i, name in enumerate(sorted(nets))}

    tunnel_nets = [r["subnet"] for r in remote if r["dev"] == LINK_IF]

    chains = []
    fwd = []
    if remote:  # packets must fit into the tunnel; it leads to the VMs here and nowhere else
        fwd += [f'oifname "{LINK_IF}" tcp flags syn tcp option maxseg size set rt mtu']
    fwd += ["ct state established,related accept", "ct state invalid drop"]
    if remote:
        fwd += [f'iifname "{LINK_IF}" oifname != {all_br} drop']
    if tunnel_nets:  # nobody in the home network can pretend to be a VM of a linked server
        fwd += [f'iifname != "{LINK_IF}" ip saddr {_set(tunnel_nets)} drop']
    # with br_netfilter (e.g. Docker) even traffic inside one bridge passes here
    fwd += [f'iifname "{b}" oifname "{b}" accept' for b in sorted(bridges)]
    fwd += [f'iifname "{n["bridge"]}" jump from_{idx[name]}' for name, n in nets.items()]
    fwd += [f'oifname "{n["bridge"]}" jump to_{idx[name]}' for name, n in nets.items()]

    for name, n in nets.items():
        br, i = n["bridge"], idx[name]
        peers = [nets[p]["bridge"] for p in n["peers"]] + \
                [o["bridge"] for on, o in nets.items() if name in o["peers"]]
        peer_set = _set(sorted({f'"{b}"' for b in peers})) if peers else ""
        own = [n["subnet"]] + [r["to"] for r in n["routes"]]
        # ---- from the VMs: "return" = allowed by this network, the target network decides next
        src = [f"ip saddr != {_set(own)} drop", "meta nfproto ipv6 drop"]
        src += _user_rules(n["rules"], "out", "return")
        if peer_set:
            src.append(f"oifname {peer_set} return")
        # a published port of another network is as reachable as it is for the home network
        src.append(f"ct status dnat {'return' if n['lan'] and n['mode'] != 'isolated' else 'drop'}")
        src.append(f"oifname {all_br} drop")
        if remote_nets:
            src.append(f"ip daddr {_set(remote_nets)} {'return' if n['shared'] else 'drop'}")
        if n["mode"] == "isolated":
            src.append("drop")
        else:
            src.append(f"ip daddr {_set(PRIVATE)} {'return' if n['lan'] else 'drop'}")
            src.append("return" if n["internet"] else "drop")
        chains.append(_chain(f"from_{i}", src))
        # ---- new connections to the VMs
        dst = _user_rules(n["rules"], "in", "accept")
        dst.append("ct status dnat accept")
        if peer_set:
            dst.append(f"iifname {peer_set} accept")
        dst.append(f"iifname {all_br} drop")
        if remote_nets:
            dst.append(f"ip saddr {_set(remote_nets)} {'accept' if n['shared'] else 'drop'}")
        dst.append("accept" if n["mode"] == "routed" and n["inbound"] else "drop")
        chains.append(_chain(f"to_{i}", dst))

    # ---- from the VMs to this server itself (DHCP, DNS and ping always work)
    inp = []
    for name, n in nets.items():
        if not n["host"]:
            br = n["bridge"]
            inp += [f'iifname "{br}" ct state established,related accept',
                    f'iifname "{br}" udp dport {{ 53, 67 }} accept', f'iifname "{br}" tcp dport 53 accept',
                    f'iifname "{br}" ip protocol icmp accept', f'iifname "{br}" ct status dnat accept',
                    f'iifname "{br}" drop']

    if remote_nets:  # VMs of linked servers reach the VMs here, not this server itself
        inp += [f"ip saddr {_set(remote_nets)} ct state new ip protocol != icmp drop"]

    # ---- port forwards
    pre, outp = [], []
    for n in nets.values():
        for f in n["forwards"]:
            if not f["enabled"]:
                continue
            src = ""
            if f["source"]:
                src = f"{'ip6' if ':' in f['source'] else 'ip'} saddr {f['source']} "
            one = f["port"] == f["port_end"]
            dport = str(f["port"]) if one else f"{f['port']}-{f['port_end']}"
            to = f"{f['to']}:{f['to_port']}" if one else f["to"]
            for p in _protos(f["proto"]):
                pre.append(f"{src}{p} dport {dport} dnat ip to {to}")
                if not src:
                    outp.append(f"{p} dport {dport} dnat ip to {to}")

    # ---- NAT: only for what leaves towards the home network / internet
    post = []
    keep = _set(virtual + remote_nets + ["224.0.0.0/4", "255.255.255.255/32"])
    for n in nets.values():
        # a VM that uses its own forwarded port through the server's address
        post.append(f'oifname "{n["bridge"]}" ip saddr {n["subnet"]} ct status dnat masquerade')
    for n in nets.values():
        if n["mode"] == "nat":
            own = _set([n["subnet"]] + [r["to"] for r in n["routes"]])
            post.append(f"ip saddr {own} ip daddr != {keep} masquerade")

    t = ["table inet myvirt {\n"]
    t += chains
    t.append(_chain("forward", fwd, "type filter hook forward priority filter - 5; policy accept;"))
    if inp:
        t.append(_chain("input", inp, "type filter hook input priority filter - 5; policy accept;"))
    if pre:
        t.append(_chain("forwards_in", pre))
        t.append(_chain("prerouting", ["fib daddr type local jump forwards_in"],
                        "type nat hook prerouting priority dstnat; policy accept;"))
    if outp:
        t.append(_chain("forwards_out", outp))
        t.append(_chain("output", ["ip daddr != 127.0.0.0/8 fib daddr type local jump forwards_out"],
                        "type nat hook output priority -100; policy accept;"))
    t.append(_chain("postrouting", post, "type nat hook postrouting priority srcnat - 5; policy accept;"))
    t.append("}\n")
    return "".join(t)


def _render_guests(guests: dict) -> str:
    """Per VM: stateful filter by MAC. 'to' = towards the VM, wherever it comes from (another
    VM on the bridge, the home network, the server itself or routed traffic)."""
    basics = ["ct state established,related accept", "ether type arp accept",
              "icmpv6 type { nd-neighbor-solicit, nd-neighbor-advert, nd-router-solicit, nd-router-advert } accept"]
    chains, to, frm = [], [], []
    for i, (mac, g) in enumerate(sorted(guests.items())):
        chains.append(_chain(f"to_{i}", basics + ["udp sport 67 udp dport 68 accept",
                                                  "udp sport 547 udp dport 546 accept"]
                             + _user_rules(g["rules"], "in", "accept")
                             + ["drop" if g["in"] == "block" else "accept"]))
        chains.append(_chain(f"from_{i}", basics + ["udp sport 68 udp dport 67 accept",
                                                    "udp sport 546 udp dport 547 accept"]
                             # "return": the receiving VM's own firewall still decides
                             + [ln.replace("accept", "return") if ln.endswith("accept") else ln
                                for ln in _user_rules(g["rules"], "out", "accept")]
                             + ["drop" if g["out"] == "block" else "return"]))
        to.append(f"ether daddr {mac} jump to_{i}")
        frm.append(f"ether saddr {mac} jump from_{i}")
    t = ["table bridge myvirt {\n"] + chains
    t.append(_chain("forward", frm + to, "type filter hook forward priority 0; policy accept;"))
    t.append(_chain("input", frm, "type filter hook input priority 0; policy accept;"))
    t.append(_chain("output", to, "type filter hook output priority 0; policy accept;"))
    t.append("}\n")
    return "".join(t)


def bridges(state: dict) -> list[str]:
    return sorted(n["bridge"] for n in state["networks"].values())
