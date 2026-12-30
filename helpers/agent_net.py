"""Agent operations for virtual networks: firewall, routes, restart, link to other servers."""
import contextlib
import ipaddress
import json
import os
import re
import shutil
import time
import xml.etree.ElementTree as ET

import netfw
from agent_common import STATE_DIR, AgentError, load_json, log, lv, run, write_file

STATE = STATE_DIR + "/firewall.json"
RULES = STATE_DIR + "/firewall.nft"
NETWORKD_CONF = "/etc/systemd/networkd.conf.d/50-myvirt-vpn.conf"  # same file as myvirt-netcfg.py
NETWORKD_CONTENT = ("# Written by MyVirt: keep the routing rules/tables of MyVirt's VPN networks (and\n"
                    "# wg-quick's) when systemd-networkd restarts, e.g. during netplan apply.\n"
                    "[Network]\nManageForeignRoutingPolicyRules=no\nManageForeignRoutes=no\n")
ROUTE_PROTO = "77"           # marks the routes MyVirt added, so only those are ever removed
CHAINS = {"FORWARD": "MYVIRT_FWD", "INPUT": "MYVIRT_IN"}
SYS_NET = "/sys/class/net"

LINK_IF = netfw.LINK_IF
LINK_CONF = "/etc/wireguard/.mvlink.tmp"  # exists only while wg reads it; AppArmor allows wg no other folder
KEY_RE = re.compile(r"^[A-Za-z0-9+/]{43}=$")
ENDPOINT_RE = re.compile(r"^(\[[0-9a-fA-F:]+\]|[A-Za-z0-9.-]{1,253}):[0-9]{1,5}$")


# ---------------------------------------------------------------- firewall

def _iptables_compat(state: dict) -> None:
    """ufw and Docker set the iptables FORWARD policy to DROP, which would also stop the
    traffic of MyVirt's networks. Accept their bridges there: what is allowed is decided
    in MyVirt's own table, and a drop in that table is final whatever iptables says."""
    if not shutil.which("iptables"):
        return
    brs = netfw.bridges(state)
    want = {"FORWARD": [r for b in brs for r in (["-i", b], ["-o", b])],
            "INPUT": [["-i", b, "-p", p, "-m", p, "--dport", d]
                      for b in brs for p, d in (("udp", "67"), ("udp", "53"), ("tcp", "53"))]}
    link = _link_state()
    if link.get("peers"):
        want["INPUT"].append(["-p", "udp", "-m", "udp", "--dport", str(link["port"])])
    for hook, chain in CHAINS.items():
        ipt = ["iptables", "-w", "5", "-t", "filter"]
        exists = run(ipt + ["-S", chain], quiet=True).returncode == 0
        if not want[hook] and not exists:
            continue
        if not exists:
            run(ipt + ["-N", chain], quiet=True)
        # rebuilt in one transaction, so there is no moment without the rules
        lines = ["*filter", f":{chain} - [0:0]"] + \
                [f"-A {chain} {' '.join(r)} -j ACCEPT" for r in want[hook]] + ["COMMIT", ""]
        run(["iptables-restore", "-w", "5", "--noflush"], stdin="\n".join(lines), quiet=True)
        jumps = [ln for ln in run(ipt + ["-S", hook], quiet=True).stdout.splitlines() if f"-j {chain}" in ln]
        rules = [ln for ln in run(ipt + ["-S", hook], quiet=True).stdout.splitlines() if ln.startswith("-A")]
        if want[hook] and (len(jumps) != 1 or f"-j {chain}" not in rules[0]):
            for _ in jumps:
                run(ipt + ["-D", hook, "-j", chain], quiet=True)
            run(ipt + ["-I", hook, "1", "-j", chain], quiet=True)
        elif not want[hook]:
            for _ in jumps:
                run(ipt + ["-D", hook, "-j", chain], quiet=True)
            run(ipt + ["-F", chain], quiet=True)
            run(ipt + ["-X", chain], quiet=True)


def _routes(state: dict) -> None:
    """Routes to the shared networks of linked servers."""
    want = {r["subnet"]: r for r in state["remote"]}
    try:
        have = json.loads(run(["ip", "-j", "-4", "route", "show", "proto", ROUTE_PROTO], quiet=True).stdout or "[]")
    except ValueError:
        have = []
    for h in have:
        r = want.get(h.get("dst"))
        if not r or (r["via"] or None) != h.get("gateway") or (r["dev"] and r["dev"] != h.get("dev")):
            run(["ip", "route", "del", h["dst"], "proto", ROUTE_PROTO], quiet=True)
    for dest, r in want.items():
        cmd = ["ip", "route", "replace", dest]
        cmd += ["via", r["via"]] if r["via"] else []
        cmd += ["dev", r["dev"]] if r["dev"] else []
        res = run(cmd + ["proto", ROUTE_PROTO], quiet=True)
        if res.returncode != 0:
            log(f"route to {dest} not set: {res.stderr.strip()}")
    if want:
        keep_foreign_routes()


def keep_foreign_routes() -> None:
    d = os.path.dirname(NETWORKD_CONF)
    os.makedirs(d, exist_ok=True)
    os.chmod(d, 0o755)  # networkd runs as its own user and must be able to read it (the agent's umask is 077)
    try:
        with open(NETWORKD_CONF) as f:
            if f.read() == NETWORKD_CONTENT:
                return
    except OSError:
        pass
    write_file(NETWORKD_CONF, NETWORKD_CONTENT, 0o644)


def load(state: dict) -> None:
    write_file(RULES, netfw.render(state))
    r = run(["nft", "-f", RULES])
    if r.returncode != 0:
        raise AgentError("The firewall rules could not be loaded: " + (r.stderr or r.stdout).strip()[:500])
    if state["networks"]:
        try:
            with open("/proc/sys/net/ipv4/ip_forward", "w") as f:
                f.write("1")
        except OSError as e:
            log(f"ip_forward: {e}")
    _iptables_compat(state)
    _routes(state)


def op_apply(req: dict, _ch) -> dict:
    try:
        state = netfw.validate(req.get("state"))
    except netfw.NetError as e:
        raise AgentError(str(e)) from None
    old = load_json(STATE, None)
    try:
        load(state)
    except AgentError:
        if old:  # nft is atomic, but the saved rules file must match what is active
            write_file(RULES, netfw.render(netfw.validate(old)))
        raise
    write_file(STATE, json.dumps(state))
    return {"networks": len(state["networks"]), "guests": len(state["guests"])}


def op_ensure(_req: dict, _ch) -> dict:
    """Put the rules back if another program removed them (e.g. "nft flush ruleset", ufw)."""
    state = load_json(STATE, None)
    if not state or not (state["networks"] or state["guests"] or state["remote"]):
        return {"restored": False}
    tables = run(["nft", "list", "tables"], quiet=True).stdout
    missing = ((state["networks"] or state["remote"]) and "table inet myvirt" not in tables) or \
        (state["guests"] and "table bridge myvirt" not in tables)
    if missing:
        load(netfw.validate(state))
    else:
        _iptables_compat(state)
        _routes(state)
    return {"restored": bool(missing)}


def restore() -> int:
    """At boot, before libvirt starts networks and VMs."""
    link_up()
    state = load_json(STATE, None)
    if state:
        try:
            load(netfw.validate(state))
        except (AgentError, netfw.NetError) as e:
            log(f"firewall not restored: {e}")
            return 1
    return 0


# ---------------------------------------------------------------- restart a network without losing VMs

def _net_xml(name: str) -> ET.Element:
    import libvirt
    if not netfw.NAME_RE.match(str(name)):
        raise AgentError("invalid network name")
    try:
        return ET.fromstring(lv().networkLookupByName(name).XMLDesc(0))
    except libvirt.libvirtError:
        raise AgentError(f"The network {name} does not exist") from None


def op_restart(req: dict, _ch) -> dict:
    """Stop and start a libvirt network and plug the running VMs/containers back in
    (libvirt alone leaves them disconnected until they are restarted)."""
    import libvirt
    name = str(req.get("network"))
    old_br = _net_xml(name).find("./bridge").get("name")
    brif = f"{SYS_NET}/{old_br}/brif"
    ports = [p for p in (os.listdir(brif) if os.path.isdir(brif) else []) if not p.endswith("-nic")]
    net = lv().networkLookupByName(name)
    try:
        if net.isActive():
            net.destroy()
        net.create()
    except libvirt.libvirtError as e:
        raise AgentError(f"The network {name} could not be restarted: {e.get_error_message()}") from None
    new_br = _net_xml(name).find("./bridge").get("name")
    lost = []
    for p in ports:
        if os.path.exists(f"{SYS_NET}/{p}") and \
                run(["ip", "link", "set", "dev", p, "master", new_br], quiet=True).returncode != 0:
            lost.append(p)
    _routes(load_json(STATE, {"remote": []}) or {"remote": []})
    return {"ports": len(ports), "lost": lost}


def legacy() -> int:
    """Turn networks managed by MyVirt 2 back into plain libvirt networks (older MyVirt
    versions and libvirt without MyVirt do not know MyVirt's firewall table)."""
    import libvirt
    state = load_json(STATE, None) or {"networks": {}}
    for name, n in state["networks"].items():
        try:
            net = lv().networkLookupByName(name)
            root = ET.fromstring(net.XMLDesc(libvirt.VIR_NETWORK_XML_INACTIVE))
            fwd = root.find("./forward")
            if fwd is not None and fwd.get("mode") == "open":
                if n["mode"] == "isolated":
                    root.remove(fwd)
                else:
                    fwd.set("mode", "nat" if n["mode"] == "nat" else "route")
                lv().networkDefineXML(ET.tostring(root, encoding="unicode"))
                if net.isActive():
                    op_restart({"network": name}, None)
                log(f"{name}: back to libvirt mode {n['mode']}")
        except (libvirt.libvirtError, AgentError) as e:
            log(f"{name}: {e}")
    empty = {"networks": {}, "guests": {}, "remote": []}
    load(empty)
    for f in (STATE, RULES):
        if os.path.exists(f):
            os.unlink(f)
    if os.path.isdir(f"{SYS_NET}/{LINK_IF}"):
        run(["ip", "link", "del", LINK_IF])
    return 0


# ---------------------------------------------------------------- WireGuard link between MyVirt servers
# Only for traffic between linked MyVirt servers (one /32 address per server, plus the
# networks shared with it). It never changes the default route or DNS of this server.

def _link_state() -> dict:
    return load_json(STATE_DIR + "/link.json", {})


def op_link_key(_req: dict, _ch) -> dict:
    """Public key of this server's link; the private key is created once and stays here."""
    st = _link_state()
    if not st.get("private_key"):
        st["private_key"] = run(["wg", "genkey"], check=True, quiet=True).stdout.strip()
        write_file(STATE_DIR + "/link.json", json.dumps(st))
    pub = run(["wg", "pubkey"], stdin=st["private_key"] + "\n", check=True, quiet=True).stdout.strip()
    return {"public_key": pub}


def op_link_set(req: dict, _ch) -> dict:
    """{address, port, peers: [{public_key, address, endpoint, networks: [cidr]}]} – no peers = remove."""
    st = _link_state()
    peers = []
    for p in req.get("peers") or []:
        if not KEY_RE.match(str(p.get("public_key") or "")):
            raise AgentError("invalid WireGuard key")
        endpoint = str(p.get("endpoint") or "")
        if endpoint and not ENDPOINT_RE.match(endpoint):
            raise AgentError(f"'{endpoint}' must look like 203.0.113.5:51821 or home.example.com:51821")
        try:
            nets = [str(netfw.subnet(n)) for n in p.get("networks") or []]
            addr = str(ipaddress.IPv4Address(str(p.get("address"))))
        except ValueError as e:
            raise AgentError(str(e)) from None
        peers.append({"public_key": p["public_key"], "address": addr, "endpoint": endpoint, "networks": nets})
    if peers:
        if not st.get("private_key"):
            op_link_key({}, None)
            st = _link_state()
        try:
            st["address"] = str(ipaddress.IPv4Address(str(req.get("address"))))
        except ValueError:
            raise AgentError("invalid link address") from None
        port = req.get("port")
        if not isinstance(port, int) or not 1024 <= port <= 65535:
            raise AgentError("The WireGuard port must be between 1024 and 65535")
        st["port"] = port
    st["peers"] = peers
    write_file(STATE_DIR + "/link.json", json.dumps(st))
    err = link_up()
    if err:
        raise AgentError(err)
    _iptables_compat(load_json(STATE, None) or {"networks": {}})
    return {}


def _link_mtu(peers: list) -> int:
    """Room for the tunnel's own headers; less if the way to a server is itself a VPN."""
    best = 1420
    for p in peers:
        host = p["endpoint"].rsplit(":", 1)[0].strip("[]")
        try:
            r = json.loads(run(["ip", "-j", "route", "get", host], quiet=True).stdout or "[]")
            with open(f"{SYS_NET}/{r[0]['dev']}/mtu") as f:
                best = min(best, int(f.read()) - 80)
        except (ValueError, KeyError, IndexError, OSError):
            continue
    return max(best, 1280)


def link_up() -> str | None:
    """Create/update the interface from the saved settings. Returns an error text or None."""
    st = _link_state()
    if not st.get("peers"):
        if os.path.isdir(f"{SYS_NET}/{LINK_IF}"):
            run(["ip", "link", "del", LINK_IF])
        return None
    lines = ["[Interface]", f"PrivateKey = {st['private_key']}", f"ListenPort = {st['port']}"]
    for p in st["peers"]:
        lines += ["", "[Peer]", f"PublicKey = {p['public_key']}",
                  f"AllowedIPs = {', '.join([p['address'] + '/32'] + p['networks'])}", "PersistentKeepalive = 25"]
        if p["endpoint"]:
            lines.append(f"Endpoint = {p['endpoint']}")
    if not os.path.isdir(f"{SYS_NET}/{LINK_IF}"):
        r = run(["ip", "link", "add", LINK_IF, "type", "wireguard"])
        if r.returncode != 0:
            return "The WireGuard link could not be created: " + r.stderr.strip()
    os.makedirs(os.path.dirname(LINK_CONF), mode=0o700, exist_ok=True)
    try:
        write_file(LINK_CONF, "\n".join(lines) + "\n")
        r = run(["wg", "syncconf", LINK_IF, LINK_CONF])
    finally:
        with contextlib.suppress(OSError):
            os.unlink(LINK_CONF)
    if r.returncode != 0:
        return "The WireGuard link was refused: " + r.stderr.strip()
    run(["ip", "address", "replace", f"{st['address']}/32", "dev", LINK_IF])
    try:
        for d in json.loads(run(["ip", "-j", "-4", "addr", "show", "dev", LINK_IF], quiet=True).stdout or "[]"):
            for a in d.get("addr_info", []):
                if a.get("local") != st["address"]:
                    run(["ip", "address", "del", f"{a['local']}/{a['prefixlen']}", "dev", LINK_IF])
    except ValueError:
        pass
    run(["ip", "link", "set", LINK_IF, "mtu", str(_link_mtu(st["peers"])), "up"])
    want = {p["address"] for p in st["peers"]}
    for a in want:
        run(["ip", "route", "replace", a, "dev", LINK_IF, "src", st["address"]], quiet=True)
    for ln in run(["ip", "-4", "route", "show", "dev", LINK_IF], quiet=True).stdout.splitlines():
        dst = ln.split()[0]
        if "/" not in dst and dst not in want:
            run(["ip", "route", "del", dst, "dev", LINK_IF], quiet=True)
    keep_foreign_routes()
    return None


def op_link_status(_req: dict, _ch) -> dict:
    r = run(["wg", "show", LINK_IF, "dump"], quiet=True)
    peers = {}
    if r.returncode == 0:
        for ln in r.stdout.splitlines()[1:]:
            f = ln.split("\t")
            if len(f) >= 7:
                hs = int(f[4]) if f[4].isdigit() else 0
                peers[f[0]] = {"endpoint": None if f[2] == "(none)" else f[2], "handshake": hs,
                               "age": time.time() - hs if hs else None, "rx": int(f[5]), "tx": int(f[6])}
    return {"up": r.returncode == 0, "peers": peers}


OPS = {"net.apply": op_apply, "net.ensure": op_ensure, "net.restart": op_restart,
       "link.key": op_link_key, "link.set": op_link_set, "link.status": op_link_status}
