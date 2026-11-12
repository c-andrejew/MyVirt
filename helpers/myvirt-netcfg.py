#!/usr/bin/env python3
"""MyVirt network helper – host bridges (netplan) and WireGuard client connections.

Runs as root (myvirt-netcfg.service). The unprivileged web service never
touches the network itself: it drops a small JSON request into
/var/lib/myvirt/netcfg/request.json, and a systemd path unit starts this
helper. The request comes from a less trusted process, so it is validated
strictly. Bridge operations: "create" a bridge on a physical NIC and "remove"
(undo) the bridge MyVirt created last. WireGuard operations ("wg-*"): a
client config becomes a VPN for VMs – /etc/wireguard/<name>.conf (re-rendered
from a strict whitelist, see wgconf.py – hook commands are never accepted),
the libvirt network vpn-<name> and policy routing for its subnet only; the
host's own traffic never uses the tunnel.

Safety: every change is applied like `netplan try`. After `netplan apply` the
helper waits for the web UI to confirm that the browser can still reach the
server. Without that confirmation within CONFIRM_TIMEOUT seconds – or if the
machine restarts in between – the previous configuration is restored.

Status (no secrets) is written to /var/lib/myvirt-netcfg/state.json, which the
web service reads. WireGuard status (no keys except public ones) goes to
wireguard.json, refreshed whenever the web service drops wg-status.req.
"""
import copy
import fnmatch
import hashlib
import ipaddress
import json
import os
import re
import shutil
import stat
import struct
import subprocess
import sys
import time
import xml.etree.ElementTree as ET

import yaml  # python3-yaml (PyYAML, MIT) – also used by netplan itself

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import wgconf  # noqa: E402 – next to this file, root-owned like it

ROOT = os.environ.get("MYVIRT_NETCFG_ROOT", "")  # path prefix, only for tests
SPOOL = "/var/lib/myvirt/netcfg"           # owned by the web service user
STATE_DIR = "/var/lib/myvirt-netcfg"       # root only; state.json is world-readable
NETPLAN_DIRS = ("/etc/netplan", "/run/netplan", "/lib/netplan")
OUR_FILE = "/etc/netplan/50-myvirt.yaml"
CLOUD_DIR = "/etc/cloud/cloud.cfg.d"
CLOUD_FILE = CLOUD_DIR + "/99-myvirt-disable-network-config.cfg"
CLOUD_CONTENT = ("# Written by MyVirt: the network is configured in /etc/netplan/50-myvirt.yaml,\n"
                 "# cloud-init must not regenerate its own netplan file.\n"
                 "network: {config: disabled}\n")
# systemd-networkd drop-in for the bridge's generated .network file
NETWORKD_DIR = "/etc/systemd/network"
LEASE_DIR = "/run/systemd/netif/leases"
IDENTITY_CONF = "50-myvirt-dhcp-identity.conf"
CONFIRM_TIMEOUT = int(os.environ.get("MYVIRT_NETCFG_TIMEOUT", "120"))
MAX_REQUEST = 65536
WG_DIR = "/etc/wireguard"
WG_STATUS = STATE_DIR + "/wireguard.json"
WG_STATUS_REQ = SPOOL + "/wg-status.req"
BRIDGE_ACTIONS = ("create", "remove")
WG_ACTIONS = ("wg-set", "wg-up", "wg-down", "wg-remove", "wg-autostart")

NONCE_RE = re.compile(r"^[0-9a-f]{32}$")
BRIDGE_RE = re.compile(r"^(br|vmbr)[a-z0-9]{1,8}$")
NIC_RE = re.compile(r"^[A-Za-z0-9_.-]{1,15}$")

# IP-level settings that move from the NIC to the new bridge
MOVE_KEYS = ("dhcp4", "dhcp6", "dhcp4-overrides", "dhcp6-overrides", "dhcp-identifier", "accept-ra",
             "addresses", "gateway4", "gateway6", "nameservers", "routes", "routing-policy",
             "ipv6-address-generation", "ipv6-address-token", "ipv6-privacy", "ipv6-mtu",
             "link-local", "critical")
IP_KEYS = ("dhcp4", "dhcp6", "addresses")
DEVICE_SECTIONS = ("ethernets", "bridges", "bonds", "vlans", "wifis", "tunnels", "vrfs",
                   "dummy-devices", "virtual-ethernets", "modems", "nm-devices")


class Refused(Exception):
    """The request cannot be carried out safely; nothing was changed."""


def P(path: str) -> str:
    return ROOT + path


def log(msg: str) -> None:
    print(msg, flush=True)


def run(cmd: list[str], quiet: bool = False, stdin: str | None = None) -> subprocess.CompletedProcess:
    if not quiet:
        log("+ " + " ".join(cmd))
    return subprocess.run(cmd, capture_output=True, text=True, timeout=120, input=stdin)


def read_file(path: str) -> str:
    try:
        with open(P(path)) as f:
            return f.read().strip()
    except OSError:
        return ""


def write_file(path: str, content: str, mode: int) -> None:
    tmp = P(path) + ".myvirt-tmp"
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, mode)
    with os.fdopen(fd, "w") as f:
        f.write(content)
    os.chmod(tmp, mode)
    os.replace(tmp, P(path))


# ---------------------------------------------------------------- state

def load_json(path: str, default):
    try:
        with open(P(path)) as f:
            return json.load(f)
    except (OSError, ValueError):
        return default


def save_state(st: dict) -> None:
    write_file(STATE_DIR + "/state.json", json.dumps(st, indent=1), 0o644)


def set_status(**kw) -> None:
    st = load_json(STATE_DIR + "/state.json", {})
    kw["ts"] = time.time()
    if not kw.get("target"):
        kw["target"] = kw.get("bridge")
    st["status"] = kw
    save_state(st)
    log(f"status: {kw.get('state')} {kw.get('message', '')}")


# ---------------------------------------------------------------- request

def read_request() -> dict | None:
    path = P(SPOOL + "/request.json")
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    try:
        fd = os.open(path, flags)
    except FileNotFoundError:
        return None
    except OSError:  # e.g. a symlink planted instead of a file
        os.unlink(path)
        raise Refused("invalid request file")
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode) or st.st_size > MAX_REQUEST:
            raise Refused("invalid request file")
        data = os.read(fd, MAX_REQUEST + 1)
    finally:
        os.close(fd)
        os.unlink(path)  # always consume it, otherwise the path unit fires again
    try:
        req = json.loads(data)
    except ValueError:
        raise Refused("invalid request file")
    if not isinstance(req, dict):
        raise Refused("invalid request")
    action = req.get("action")
    if action not in BRIDGE_ACTIONS + WG_ACTIONS:
        raise Refused("unknown action")
    if not isinstance(req.get("nonce"), str) or not NONCE_RE.match(req["nonce"]):
        raise Refused("invalid request id")
    if action in WG_ACTIONS:
        if not isinstance(req.get("name"), str) or not wgconf.NAME_RE.match(req["name"]):
            raise Refused("invalid WireGuard connection name")
        if action == "wg-set" and (not isinstance(req.get("config"), str)
                                   or not isinstance(req.get("connect"), bool)
                                   or not isinstance(req.get("autostart"), bool)):
            raise Refused("invalid WireGuard request")
        if action == "wg-autostart" and not isinstance(req.get("enabled"), bool):
            raise Refused("invalid WireGuard request")
        return req
    if not isinstance(req.get("bridge"), str) or not BRIDGE_RE.match(req["bridge"]):
        raise Refused("bridge name must look like br0 or vmbr0")
    if req["action"] == "create" and (not isinstance(req.get("nic"), str) or not NIC_RE.match(req["nic"])):
        raise Refused("invalid network interface name")
    return req


# ---------------------------------------------------------------- inspection

def sysnet(nic: str, item: str = "") -> str:
    return P(f"/sys/class/net/{nic}" + (f"/{item}" if item else ""))


def nic_addresses(nic: str) -> list[str]:
    r = run(["ip", "-j", "addr", "show", "dev", nic])
    if r.returncode != 0:
        return []
    try:
        data = json.loads(r.stdout or "[]")
    except ValueError:
        return []
    return [a.get("local") for d in data for a in d.get("addr_info", [])
            if a.get("scope") == "global" and a.get("local")]


# ---------------------------------------------------------------- DHCP identity
# A DHCP server recognises a client by its client ID, not by its MAC. With
# systemd-networkd that ID is DUID (same for the whole machine) + IAID, and the
# IAID is derived from the interface NAME. A new bridge therefore looks like a
# new machine and gets a new address – possibly one another device still uses.
# The bridge is given the network card's IAID (and asks for its address), so
# the router keeps handing out the same address.

_SIP_MASK = (1 << 64) - 1
_IAID_KEY = bytes.fromhex("80118cc2fe4a03ee3ed60c6f36391409")  # HASH_KEY, systemd dhcp-identifier.c


def _siphash24(data: bytes, key: bytes) -> int:
    def rotl(x, b):
        return ((x << b) | (x >> (64 - b))) & _SIP_MASK
    k0, k1 = struct.unpack("<QQ", key)
    v = [k0 ^ 0x736F6D6570736575, k1 ^ 0x646F72616E646F6D, k0 ^ 0x6C7967656E657261, k1 ^ 0x7465646279746573]

    def rnd():
        v[0] = (v[0] + v[1]) & _SIP_MASK; v[1] = rotl(v[1], 13); v[1] ^= v[0]; v[0] = rotl(v[0], 32)  # noqa: E702
        v[2] = (v[2] + v[3]) & _SIP_MASK; v[3] = rotl(v[3], 16); v[3] ^= v[2]  # noqa: E702
        v[0] = (v[0] + v[3]) & _SIP_MASK; v[3] = rotl(v[3], 21); v[3] ^= v[0]  # noqa: E702
        v[2] = (v[2] + v[1]) & _SIP_MASK; v[1] = rotl(v[1], 17); v[1] ^= v[2]; v[2] = rotl(v[2], 32)  # noqa: E702
    n = len(data)
    end = n - n % 8
    for i in range(0, end, 8):
        m = struct.unpack("<Q", data[i:i + 8])[0]
        v[3] ^= m
        rnd()
        rnd()
        v[0] ^= m
    b = ((n & 0xFF) << 56) | struct.unpack("<Q", data[end:] + b"\0" * (8 - n % 8))[0]
    v[3] ^= b
    rnd()
    rnd()
    v[0] ^= b
    v[2] ^= 0xFF
    for _ in range(4):
        rnd()
    return v[0] ^ v[1] ^ v[2] ^ v[3]


def default_iaid(nic: str) -> int | None:
    """networkd's default IAID: siphash of the first persistent udev name
    (ONBOARD, SLOT, PATH, MAC) – the same rule systemd uses."""
    r = run(["udevadm", "info", "-q", "property", "-p", f"/sys/class/net/{nic}"])
    props = dict(line.split("=", 1) for line in (r.stdout or "").splitlines() if "=" in line)
    for key in ("ID_NET_NAME_ONBOARD", "ID_NET_NAME_SLOT", "ID_NET_NAME_PATH", "ID_NET_NAME_MAC"):
        if props.get(key):
            h = _siphash24(props[key].encode(), _IAID_KEY)
            return (h & 0xFFFFFFFF) ^ (h >> 32)
    return None


def dhcp_identity(nic: str) -> dict:
    """{'iaid': int|None, 'mac_client_id': bool, 'address': str|None} of the NIC's DHCPv4 client."""
    ident = {"iaid": None, "mac_client_id": False, "address": None}
    ifindex = read_file(f"/sys/class/net/{nic}/ifindex")
    lease = {}
    if ifindex:
        for line in read_file(f"{LEASE_DIR}/{ifindex}").splitlines():
            if "=" in line:
                k, _, v = line.partition("=")
                lease[k.strip()] = v.strip()
    cid = lease.get("CLIENTID", "").lower()
    ident["address"] = lease.get("ADDRESS") or None
    if cid.startswith("ff") and len(cid) >= 10:
        ident["iaid"] = int(cid[2:10], 16)
    elif cid.startswith("01"):
        ident["mac_client_id"] = True
    else:
        ident["iaid"] = default_iaid(nic)
    return ident


def identity_dropin_path(bridge: str) -> str:
    return f"{NETWORKD_DIR}/10-netplan-{bridge}.network.d/{IDENTITY_CONF}"


def identity_dropin(nic: str, ident: dict) -> str | None:
    lines = []
    if ident.get("iaid") is not None and not ident.get("mac_client_id"):
        lines.append(f"IAID={ident['iaid']}")
    if ident.get("address") and re.match(r"^\d{1,3}(\.\d{1,3}){3}$", ident["address"]):
        lines.append(f"RequestAddress={ident['address']}")
    if not lines:
        return None
    return (f"# Written by MyVirt: use the DHCP identity of {nic}, so the router keeps giving\n"
            "# this server the same address after the bridge was created.\n"
            "[DHCPv4]\n" + "\n".join(lines) + "\n")


def netplan_config() -> dict:
    for d in NETPLAN_DIRS[1:]:
        if os.path.isdir(P(d)) and any(f.endswith(".yaml") for f in os.listdir(P(d))):
            raise Refused(f"netplan files in {d} are not supported – configure the bridge by hand")
    r = run(["netplan", "get"])
    if r.returncode != 0:
        raise Refused("could not read the netplan configuration: " + (r.stderr or r.stdout).strip())
    doc = yaml.safe_load(r.stdout or "") or {}
    net = doc.get("network", doc) if isinstance(doc, dict) else {}
    return copy.deepcopy(net or {})


def netplan_files() -> list[str]:
    d = P("/etc/netplan")
    if not os.path.isdir(d):
        return []
    return sorted("/etc/netplan/" + f for f in os.listdir(d) if f.endswith(".yaml"))


def _match_ok(match: dict, nic: str, mac: str) -> tuple[bool, bool]:
    """(matches, unique) for a netplan `match:` block."""
    unique = True
    name = match.get("name")
    if name is not None:
        if any(c in str(name) for c in "*?["):
            unique = False
        if not fnmatch.fnmatchcase(nic, str(name)):
            return False, unique
    macm = match.get("macaddress")
    if macm is not None and str(macm).lower() != mac:
        return False, unique
    drv = match.get("driver")
    if drv is not None:
        unique = False
        driver = os.path.basename(os.path.realpath(sysnet(nic, "device/driver")))
        if not any(fnmatch.fnmatchcase(driver, str(x)) for x in (drv if isinstance(drv, list) else [drv])):
            return False, unique
    return True, unique and (name is not None or macm is not None)


def find_ethernet_id(net: dict, nic: str, mac: str) -> str | None:
    hits = []
    for eid, cfg in (net.get("ethernets") or {}).items():
        cfg = cfg or {}
        if cfg.get("set-name") == nic:
            hits.append(eid)
            continue
        match = cfg.get("match")
        if match:
            ok, unique = _match_ok(match, nic, mac)
            if ok and not unique:
                raise Refused(f"{nic} is configured through a pattern in netplan ('{eid}'), which "
                              "may cover several interfaces – set up the bridge by hand")
            if ok:
                hits.append(eid)
        elif eid == nic:
            hits.append(eid)
    if len(hits) > 1:
        raise Refused(f"{nic} is configured in several netplan entries ({', '.join(hits)})")
    return hits[0] if hits else None


def plan_create(net: dict, nic: str, bridge: str) -> tuple[dict, dict]:
    """Return (new netplan document, info) for putting `nic` into `bridge`."""
    if not os.path.isdir(sysnet(nic)):
        raise Refused(f"network interface {nic} does not exist")
    if not os.path.exists(sysnet(nic, "device")):
        raise Refused(f"{nic} is not a physical network card")
    if os.path.exists(sysnet(nic, "wireless")) or os.path.exists(sysnet(nic, "phy80211")):
        raise Refused(f"{nic} is a Wi-Fi card – Wi-Fi cannot be bridged")
    if os.path.lexists(sysnet(nic, "master")):
        raise Refused(f"{nic} is already part of a bridge or bond")
    if os.path.exists(sysnet(bridge)):
        raise Refused(f"an interface named {bridge} already exists")
    renderer = net.get("renderer", "networkd")
    if renderer != "networkd":
        raise Refused(f"the network is managed by {renderer}, not systemd-networkd – "
                      "set up the bridge by hand")
    for sec in DEVICE_SECTIONS:
        if bridge in (net.get(sec) or {}):
            raise Refused(f"{bridge} is already used in the netplan configuration")
    mac = read_file(f"/sys/class/net/{nic}/address").lower()
    eid = find_ethernet_id(net, nic, mac)
    new = copy.deepcopy(net)
    new["version"] = 2
    eths = new.setdefault("ethernets", {}) or {}
    new["ethernets"] = eths
    if eid is None:
        if nic_addresses(nic):
            raise Refused(f"{nic} has an IP address but is not configured by netplan – "
                          "set up the bridge by hand")
        eid = nic
        eths[eid] = {}
    eth = eths[eid] = dict(eths[eid] or {})
    if eth.get("renderer", "networkd") != "networkd":
        raise Refused(f"{nic} is managed by {eth['renderer']} – set up the bridge by hand")
    for sec in ("bridges", "bonds"):
        for name, cfg in (net.get(sec) or {}).items():
            if eid in ((cfg or {}).get("interfaces") or []):
                raise Refused(f"{nic} already belongs to {name}")
    for name, cfg in (net.get("vlans") or {}).items():
        if (cfg or {}).get("link") == eid:
            raise Refused(f"VLAN {name} runs on {nic} – set up the bridge by hand")

    moved = {k: eth.pop(k) for k in MOVE_KEYS if k in eth}
    eth["dhcp4"] = False
    eth["dhcp6"] = False
    br: dict = {"interfaces": [eid],
                # same MAC as the NIC, so a DHCP server sees the same machine
                "macaddress": str(eth.get("macaddress") or mac),
                "parameters": {"stp": False, "forward-delay": 0}}
    if "mtu" in eth:
        br["mtu"] = eth["mtu"]
    carries_ip = any(moved.get(k) for k in IP_KEYS)
    dropin = None
    if carries_ip:
        br.update(moved)
        if moved.get("dhcp4"):
            ident = dhcp_identity(nic)
            if ident["mac_client_id"] and "dhcp-identifier" not in br:
                br["dhcp-identifier"] = "mac"  # same MAC as the NIC -> same client ID
            dropin = identity_dropin(nic, ident)
    else:  # bridge only for VMs: the host gets no address on it
        br.update({"dhcp4": False, "dhcp6": False, "accept-ra": False, "link-local": []})
    new.setdefault("bridges", {})
    new["bridges"] = dict(new["bridges"] or {})
    new["bridges"][bridge] = br
    return {"network": new}, {"nic": nic, "netplan_id": eid, "carries_ip": carries_ip, "dropin": dropin}


# ---------------------------------------------------------------- transactions

def snapshot(paths) -> dict:
    snap = {}
    for p in paths:
        try:
            with open(P(p)) as f:
                snap[p] = f.read()
        except FileNotFoundError:
            snap[p] = None
    return snap


def write_snapshot(snap: dict) -> None:
    for p, content in snap.items():
        if content is None:
            if os.path.lexists(P(p)):
                os.unlink(P(p))
                if p.startswith(NETWORKD_DIR + "/"):
                    try:
                        os.rmdir(os.path.dirname(P(p)))  # our drop-in dir, if now empty
                    except OSError:
                        pass
        else:
            if p.startswith(CLOUD_DIR) and not os.path.isdir(P(CLOUD_DIR)):
                continue
            if p.startswith(NETWORKD_DIR + "/"):
                os.makedirs(os.path.dirname(P(p)), mode=0o755, exist_ok=True)
            write_file(p, content, 0o600 if p.startswith("/etc/netplan/") else 0o644)


def confirm_path(nonce: str) -> str:
    return P(f"{SPOOL}/confirm-{nonce}")


def clear_confirms() -> None:
    try:
        for f in os.listdir(P(SPOOL)):
            if f.startswith("confirm-"):
                os.unlink(P(SPOOL) + "/" + f)
    except OSError:
        pass


def delete_links(links) -> None:
    for link in links:
        if os.path.lexists(sysnet(link)):
            run(["ip", "link", "delete", link])


def apply_netplan() -> str | None:
    """Returns an error text, or None on success."""
    r = run(["netplan", "apply"])
    ensure_all_vpn_routing()  # in case networkd dropped the VPN networks' rules
    if r.returncode != 0:
        return (r.stderr or r.stdout).strip() or "netplan apply failed"
    return None


def rollback(pending: dict, why: str) -> None:
    if pending.get("kind") == "wg":
        wg_rollback(pending, why)
        return
    backup = load_json(f"{STATE_DIR}/backups/{pending['backup_id']}.json", None)
    if backup is None:
        set_status(state="failed", action=pending.get("action"), bridge=pending.get("bridge"),
                   nonce=pending.get("nonce"),
                   message=f"{why} – and the backup {pending['backup_id']} is missing; check /etc/netplan by hand")
        return
    write_snapshot(backup)
    delete_links(pending.get("delete_on_rollback", []))
    err = apply_netplan()
    os.unlink(P(STATE_DIR + "/pending.json"))
    msg = f"{why} The previous network settings were restored."
    if err:
        msg += f" (netplan apply reported: {err})"
    set_status(state="rolled_back", action=pending.get("action"), bridge=pending.get("bridge"),
               nonce=pending.get("nonce"), message=msg)


def recover() -> None:
    """A change that was never confirmed (helper killed, host rebooted) is undone."""
    pending = load_json(STATE_DIR + "/pending.json", None)
    if pending:
        log("unconfirmed network change found – rolling back")
        rollback(pending, "The change was not confirmed before the helper stopped or the server restarted.")


def wait_confirm(**fields) -> bool:
    """Wait until the browser confirms it still reaches the server."""
    deadline = time.time() + CONFIRM_TIMEOUT
    set_status(state="waiting_confirm", deadline=deadline,
               message="Applied – waiting for the browser to reach the server again", **fields)
    while time.time() < deadline:
        if os.path.lexists(confirm_path(fields["nonce"])):
            return True
        serve_status_request()  # the path unit cannot start a second run meanwhile
        time.sleep(1)
    return False


def transact(*, action: str, bridge: str, nonce: str, desired: dict, delete_first: list[str],
             delete_on_rollback: list[str], on_commit) -> None:
    paths = sorted(set(desired) | set(netplan_files()) | {CLOUD_FILE})
    before = snapshot(paths)
    backup_id = time.strftime("%Y%m%d-%H%M%S") + "-" + nonce[:6]
    os.makedirs(P(STATE_DIR + "/backups"), mode=0o700, exist_ok=True)
    write_file(f"{STATE_DIR}/backups/{backup_id}.json", json.dumps(before), 0o600)
    pending = {"action": action, "bridge": bridge, "nonce": nonce, "backup_id": backup_id,
               "delete_on_rollback": delete_on_rollback}
    write_file(STATE_DIR + "/pending.json", json.dumps(pending), 0o600)
    clear_confirms()

    write_snapshot(desired)
    r = run(["netplan", "generate"])
    if r.returncode != 0:
        write_snapshot(before)
        run(["netplan", "generate"])
        os.unlink(P(STATE_DIR + "/pending.json"))
        raise Refused("netplan rejected the new configuration: " + (r.stderr or r.stdout).strip())

    delete_links(delete_first)
    err = apply_netplan()
    if err:
        rollback(pending, f"Applying failed ({err}).")
        return

    if not wait_confirm(action=action, bridge=bridge, nonce=nonce):
        rollback(pending, f"The server was not reachable from the browser within {CONFIRM_TIMEOUT} seconds.")
        return
    clear_confirms()
    os.unlink(P(STATE_DIR + "/pending.json"))
    on_commit(backup_id)


def do_create(req: dict) -> None:
    nic, bridge, nonce = req["nic"], req["bridge"], req["nonce"]
    net = netplan_config()
    doc, info = plan_create(net, nic, bridge)
    content = ("# Written by MyVirt (bridge " + bridge + " on " + nic + ").\n"
               "# The previous files are saved in " + STATE_DIR + "/backups and can be restored\n"
               "# with \"Remove\" on MyVirt's Network page.\n"
               + yaml.safe_dump(doc, default_flow_style=False, sort_keys=False))
    desired = {p: None for p in netplan_files()}
    desired[OUR_FILE] = content
    if os.path.isdir(P(CLOUD_DIR)):
        desired[CLOUD_FILE] = CLOUD_CONTENT
    if info["dropin"]:
        desired[identity_dropin_path(bridge)] = info["dropin"]

    def commit(backup_id):
        st = load_json(STATE_DIR + "/state.json", {})
        st["last_change"] = {"bridge": bridge, "nic": nic, "ts": time.time(), "backup_id": backup_id,
                             "sha256": hashlib.sha256(content.encode()).hexdigest(),
                             "carries_ip": info["carries_ip"], "dhcp_identity": bool(info["dropin"])}
        save_state(st)
        set_status(state="done", action="create", bridge=bridge, nonce=nonce,
                   message=f"Bridge {bridge} is active on {nic}.")

    transact(action="create", bridge=bridge, nonce=nonce, desired=desired,
             delete_first=[], delete_on_rollback=[bridge], on_commit=commit)


def do_remove(req: dict) -> None:
    bridge, nonce = req["bridge"], req["nonce"]
    st = load_json(STATE_DIR + "/state.json", {})
    last = st.get("last_change")
    if not last or last.get("bridge") != bridge:
        raise Refused(f"{bridge} was not created by MyVirt (or not as the last change) – remove it by hand")
    current = snapshot(netplan_files())
    ours = current.get(OUR_FILE)
    if set(current) != {OUR_FILE} or ours is None or \
            hashlib.sha256(ours.encode()).hexdigest() != last.get("sha256"):
        raise Refused("the netplan configuration was changed after the bridge was created – "
                      f"restore it by hand (backup: {STATE_DIR}/backups/{last.get('backup_id')}.json)")
    original = load_json(f"{STATE_DIR}/backups/{last['backup_id']}.json", None)
    if original is None:
        raise Refused("the backup of the original configuration is missing")

    def commit(backup_id):
        st2 = load_json(STATE_DIR + "/state.json", {})
        st2.pop("last_change", None)
        save_state(st2)
        set_status(state="done", action="remove", bridge=bridge, nonce=nonce,
                   message=f"Bridge {bridge} was removed and the original settings restored.")

    transact(action="remove", bridge=bridge, nonce=nonce, desired=original,
             delete_first=[bridge], delete_on_rollback=[], on_commit=commit)


# ---------------------------------------------------------------- WireGuard (VM networks)
# Each connection <name> gets a libvirt NAT network "vpn-<name>" (bridge mvpn<idx>,
# subnet 10.250.<n>.0/24). Only traffic the VMs send (from that subnet, arriving on
# the bridge) uses the tunnel – the host's own replies from the gateway address
# (dnsmasq DNS, ping) stay local:
#   ip rule  from <subnet> iif mvpn<idx> lookup <52000+idx>  (pref 5200+idx) – helper, always
#   table:   <AllowedIPs> blackhole, metric max                       – helper, always (kill switch)
#            <AllowedIPs> dev <name>                                  – wg-quick PostUp, while up
# The host itself is not affected (Table = off, /32 addresses, no DNS change).

VPN_TABLE_BASE = 52000
VPN_PREF_BASE = 5200
VPN_MAX = 200
BLACKHOLE_METRIC = 4294967295
NETWORKD_CONF = "/etc/systemd/networkd.conf.d/50-myvirt-vpn.conf"
NETWORKD_CONTENT = ("# Written by MyVirt: keep the routing rules/tables of MyVirt's VPN networks (and\n"
                    "# wg-quick's) when systemd-networkd restarts, e.g. during netplan apply.\n"
                    "[Network]\nManageForeignRoutingPolicyRules=no\nManageForeignRoutes=no\n")
VIRSH = ["virsh", "-c", "qemu:///system"]


def wg_unit(name: str) -> str:
    return f"wg-quick@{name}.service"


def wg_conf_path(name: str) -> str:
    return f"{WG_DIR}/{name}.conf"


def vpn_net_name(name: str) -> str:
    return f"vpn-{name}"


def vpn_bridge(info: dict) -> str:
    return f"mvpn{info['idx']}"


def wg_managed() -> dict:
    return load_json(STATE_DIR + "/state.json", {}).get("wireguard") or {}


def wg_set_managed(name: str, info: dict | None) -> None:
    st = load_json(STATE_DIR + "/state.json", {})
    wg = st.setdefault("wireguard", {})
    if info is None:
        wg.pop(name, None)
    else:
        wg[name] = info
    save_state(st)


def wg_available() -> bool:
    return bool(shutil.which("wg-quick") and shutil.which("wg"))


def unit_active(name: str) -> bool:
    return run(["systemctl", "is-active", "--quiet", wg_unit(name)], quiet=True).returncode == 0


def unit_enabled(name: str) -> bool:
    return run(["systemctl", "is-enabled", "--quiet", wg_unit(name)], quiet=True).returncode == 0


def wg_pubkey(private_key: str) -> str | None:
    r = run(["wg", "pubkey"], quiet=True, stdin=private_key + "\n")
    return r.stdout.strip() if r.returncode == 0 else None


def wg_journal(name: str) -> str:
    r = run(["journalctl", "-u", wg_unit(name), "-n", "8", "--no-pager", "-o", "cat"], quiet=True)
    lines = [ln for ln in (r.stdout or "").splitlines() if ln.strip() and not ln.startswith("[#]")]
    return " / ".join(lines[-4:])


def wg_start(name: str) -> str | None:
    """(Re)connect; returns an error text or None."""
    run(["systemctl", "reset-failed", wg_unit(name)], quiet=True)
    r = run(["systemctl", "restart", wg_unit(name)])
    if r.returncode != 0:
        return wg_journal(name) or (r.stderr or "wg-quick failed").strip()
    return None


def wg_stop(name: str) -> str | None:
    r = run(["systemctl", "stop", wg_unit(name)])
    run(["systemctl", "reset-failed", wg_unit(name)], quiet=True)
    if os.path.lexists(sysnet(name)):
        run(["ip", "link", "delete", name])
    return None if r.returncode == 0 else (r.stderr or "stopping failed").strip()


# ---- VM network + policy routing

def libvirt_networks() -> list[tuple[str, str]]:
    """(name, ip/prefix) of every libvirt network that has an IPv4 address."""
    out = []
    r = run(VIRSH + ["net-list", "--all", "--name"], quiet=True)
    for n in (r.stdout or "").split():
        x = run(VIRSH + ["net-dumpxml", "--inactive", n], quiet=True)
        try:
            root = ET.fromstring(x.stdout or "")
        except ET.ParseError:
            continue
        for ip in root.findall("./ip"):
            addr, mask, prefix = ip.get("address"), ip.get("netmask"), ip.get("prefix")
            if addr and ":" not in addr:
                out.append((n, f"{addr}/{mask or prefix or 24}"))
    return out


def host_ipv4_networks() -> list:
    r = run(["ip", "-j", "-4", "addr", "show"], quiet=True)
    nets = []
    try:
        for d in json.loads(r.stdout or "[]"):
            for a in d.get("addr_info", []):
                if a.get("local") and a.get("prefixlen") is not None:
                    nets.append(ipaddress.ip_interface(f"{a['local']}/{a['prefixlen']}").network)
    except (ValueError, TypeError):
        pass
    return nets


def allocate_vpn(conf: dict, name: str) -> dict:
    """Pick index (routing table / rule / bridge name) and a free /24 for the VM network."""
    managed = wg_managed()
    used_idx = {m.get("idx") for m in managed.values()}
    idx = next(i for i in range(VPN_MAX + 1) if i not in used_idx)
    if idx >= VPN_MAX:
        raise Refused("too many VPN connections")
    taken = host_ipv4_networks()
    taken += [ipaddress.ip_interface(a).network for n, a in libvirt_networks() if n != vpn_net_name(name)]
    taken += [ipaddress.ip_network(m["subnet"]) for m in managed.values() if m.get("subnet")]
    taken += [ipaddress.ip_interface(a).network for a in conf["interface"]["Address"]
              if ipaddress.ip_interface(a).version == 4]
    taken += [ipaddress.ip_network(r) for r in wgconf.routes_v4(conf) if r != "0.0.0.0/0"]
    for second in (250, 251, 252, 253, 249, 248):
        for third in range(256):
            cand = ipaddress.ip_network(f"10.{second}.{third}.0/24")
            if not any(cand.overlaps(t) for t in taken):
                return {"idx": idx, "subnet": str(cand)}
    raise Refused("no free private /24 network found for the VM network")


def vpn_network_xml(name: str, info: dict) -> str:
    net = ipaddress.ip_network(info["subnet"])
    sm = info["summary"]
    mtu = sm.get("mtu") or 1420
    root = ET.Element("network")
    ET.SubElement(root, "name").text = vpn_net_name(name)
    ET.SubElement(root, "forward", mode="nat")
    ET.SubElement(root, "bridge", name=vpn_bridge(info), stp="on", delay="0")
    ET.SubElement(root, "mtu", size=str(mtu))
    ip = ET.SubElement(root, "ip", address=str(net[1]), netmask=str(net.netmask))
    dhcp = ET.SubElement(ip, "dhcp")
    ET.SubElement(dhcp, "range", start=str(net[10]), end=str(net[-6]))
    opts = [f"dhcp-option=option:mtu,{mtu}"]
    if info.get("dns"):
        opts.append("dhcp-option=option:dns-server," + ",".join(info["dns"]))
    if info.get("domains"):
        opts.append("dhcp-option=option:domain-search," + ",".join(info["domains"]))
    dm = ET.SubElement(root, "{http://libvirt.org/schemas/network/dnsmasq/1.0}options")
    for o in opts:
        ET.SubElement(dm, "{http://libvirt.org/schemas/network/dnsmasq/1.0}option", value=o)
    ET.register_namespace("dnsmasq", "http://libvirt.org/schemas/network/dnsmasq/1.0")
    return ET.tostring(root, encoding="unicode")


def vpn_network_define(name: str, info: dict) -> str | None:
    """Define (or update) and start the VM network; returns an error text or None."""
    path = P(STATE_DIR + f"/vpn-{name}.xml")
    write_file(STATE_DIR + f"/vpn-{name}.xml", vpn_network_xml(name, info), 0o600)
    try:
        r = run(VIRSH + ["net-define", path])
        if r.returncode != 0:
            return (r.stderr or r.stdout).strip()
    finally:
        os.unlink(path)
    run(VIRSH + ["net-autostart", vpn_net_name(name)])
    active = run(VIRSH + ["net-info", vpn_net_name(name)], quiet=True)
    if "Active:" in (active.stdout or "") and not re.search(r"Active:\s+yes", active.stdout):
        r = run(VIRSH + ["net-start", vpn_net_name(name)])
        if r.returncode != 0:
            return (r.stderr or r.stdout).strip()
    return None


def vpn_network_remove(name: str) -> None:
    run(VIRSH + ["net-destroy", vpn_net_name(name)], quiet=True)
    run(VIRSH + ["net-undefine", vpn_net_name(name)], quiet=True)


def vpn_network_xml_current(name: str) -> str | None:
    r = run(VIRSH + ["net-dumpxml", "--inactive", vpn_net_name(name)], quiet=True)
    return r.stdout if r.returncode == 0 and r.stdout.strip() else None


def ensure_networkd_conf() -> None:
    if read_file(NETWORKD_CONF) != NETWORKD_CONTENT.strip():
        os.makedirs(os.path.dirname(P(NETWORKD_CONF)), mode=0o755, exist_ok=True)
        # takes effect at networkd's next start – exactly when it would otherwise drop the rules
        write_file(NETWORKD_CONF, NETWORKD_CONTENT, 0o644)


def vpn_routing(info: dict, present: bool = True) -> None:
    """The VM subnet's rule and the blackhole fallbacks (kill switch). Idempotent."""
    table, pref = VPN_TABLE_BASE + info["idx"], VPN_PREF_BASE + info["idx"]
    net = ipaddress.ip_network(info["subnet"])
    try:
        rules = [r for r in json.loads(run(["ip", "-j", "rule", "show", "pref", str(pref)], quiet=True).stdout
                                        or "[]") if r.get("priority") == pref]
    except ValueError:
        rules = []
    if not present:
        for _ in range(8):  # remove ours (and duplicates)
            if run(["ip", "rule", "del", "pref", str(pref)], quiet=True).returncode != 0:
                break
        run(["ip", "route", "flush", "table", str(table)], quiet=True)
        return
    # blackholes first: a rule pointing at an empty table would let VM traffic fall through to main
    for r in info["summary"]["routes"]:
        run(["ip", "route", "replace", "blackhole", r, "table", str(table), "metric", str(BLACKHOLE_METRIC)],
            quiet=True)
    # iif: the bridge may not exist yet (at boot) – the rule then waits for it, still in place
    right = {"src": str(net.network_address), "srclen": net.prefixlen, "iif": vpn_bridge(info),
             "table": str(table)}
    good = [r for r in rules if all(str(r.get(k)) == str(v) for k, v in right.items())]
    if len(good) == 1 and len(rules) == 1:
        return  # already right – never remove it, not even for a moment
    # add the right rule before removing stale ones (e.g. without iif, MyVirt < 1.3.1), so the
    # subnet is never without a rule. Same-pref rules are matched in insertion order, so a
    # delete by a stale rule's own selectors hits that older rule, not the new one.
    run(["ip", "rule", "add", "from", info["subnet"], "iif", vpn_bridge(info),
         "lookup", str(table), "pref", str(pref)])
    for r in rules:
        sel = ["ip", "rule", "del", "pref", str(pref)]
        if r.get("src") and r.get("src") != "all":
            sel += ["from", f"{r['src']}/{r.get('srclen', 32)}"]
        if r.get("iif"):
            sel += ["iif", r["iif"]]
        if r.get("table"):
            sel += ["lookup", str(r["table"])]
        run(sel, quiet=True)


def ensure_all_vpn_routing() -> None:
    for info in wg_managed().values():
        if info.get("subnet") and info.get("idx") is not None:
            vpn_routing(info)


def wg_add_keepalive() -> None:
    """Configs written before 1.3.1 have no PersistentKeepalive when the imported file had
    none: WireGuard then never contacts the server until a VM sends traffic (the
    connection shows "no answer from the VPN server"). Add it to the file and, if the
    tunnel is up, to the live interface (which sends a keepalive at once)."""
    for name in wg_managed():
        path = wg_conf_path(name)
        text = read_file(path)
        if not text.startswith("# Managed by MyVirt"):
            continue
        # written by wgconf.render(): blocks separated by blank lines, one "[Peer]" block
        # per peer, keepalive only written when set (never "0")
        blocks, add = text.split("\n\n"), []
        for i, b in enumerate(blocks):
            m = re.search(r"^PublicKey = (\S+)$", b, re.M)
            if b.startswith("[Peer]") and m and "\nPersistentKeepalive = " not in b:
                blocks[i] = b + f"\nPersistentKeepalive = {wgconf.DEFAULT_KEEPALIVE}"
                add.append(m.group(1))
        if not add:
            continue
        write_file(path, "\n\n".join(blocks) + "\n", 0o600)
        log(f"{name}: added PersistentKeepalive = {wgconf.DEFAULT_KEEPALIVE}")
        if os.path.lexists(sysnet(name)):
            for key in add:
                run(["wg", "set", name, "peer", key, "persistent-keepalive", str(wgconf.DEFAULT_KEEPALIVE)])


# ---- transactions

def wg_snapshot(name: str) -> dict:
    """What a rollback restores. Contains the private key – kept in root-only files only."""
    return {"conf": snapshot([wg_conf_path(name)])[wg_conf_path(name)],
            "active": unit_active(name), "enabled": unit_enabled(name),
            "net_xml": vpn_network_xml_current(name), "info": wg_managed().get(name)}


def wg_rollback(pending: dict, why: str) -> None:
    name, prev = pending["name"], pending.get("prev") or {}
    path = wg_conf_path(name)
    wg_stop(name)
    new_info = pending.get("new_info")
    if new_info and new_info.get("subnet"):
        vpn_routing(new_info, present=False)
    if prev.get("net_xml"):
        tmp = STATE_DIR + f"/vpn-{name}.xml"
        write_file(tmp, prev["net_xml"], 0o600)
        run(VIRSH + ["net-define", P(tmp)])
        os.unlink(P(tmp))
    else:
        vpn_network_remove(name)
    if prev.get("info"):
        vpn_routing(prev["info"])
    if prev.get("conf") is None:
        if os.path.lexists(P(path)):
            os.unlink(P(path))
    else:
        write_file(path, prev["conf"], 0o600)
        if prev.get("active"):
            wg_start(name)
    run(["systemctl", "enable" if prev.get("enabled") else "disable", wg_unit(name)], quiet=True)
    if os.path.exists(P(STATE_DIR + "/pending.json")):
        os.unlink(P(STATE_DIR + "/pending.json"))
    set_status(state="rolled_back", action=pending.get("action"), target=name, nonce=pending.get("nonce"),
               message=f"{why} The previous state was restored.")


def wg_transact(req: dict, *, apply, on_commit, new_info: dict | None = None) -> None:
    """Apply; on failure (or if the helper dies – see recover()) restore the previous state.
    No browser confirmation: these changes never touch the host's own connection."""
    name, nonce = req["name"], req["nonce"]
    pending = {"kind": "wg", "action": req["action"], "name": name, "nonce": nonce,
               "prev": wg_snapshot(name), "new_info": new_info}
    write_file(STATE_DIR + "/pending.json", json.dumps(pending), 0o600)
    err = apply()
    if err:
        wg_rollback(pending, f"It did not work: {err}.")
        return
    os.unlink(P(STATE_DIR + "/pending.json"))
    on_commit()


def wg_require(name: str, managed: bool = True) -> None:
    if not wg_available():
        raise Refused("WireGuard is not installed on this server – run update.sh from the current MyVirt version")
    if managed and name not in wg_managed():
        raise Refused(f"WireGuard connection {name} was not set up by MyVirt – change it by hand")


def do_wg_set(req: dict) -> None:
    name = req["name"]
    wg_require(name, managed=False)
    old = wg_managed().get(name)
    path = wg_conf_path(name)
    if not old:
        if os.path.lexists(P(path)):
            raise Refused(f"{path} already exists and was not created by MyVirt – choose another name")
        if os.path.lexists(sysnet(name)):
            raise Refused(f"a network interface named {name} already exists – choose another name")
        if vpn_network_xml_current(name):
            raise Refused(f"a libvirt network named {vpn_net_name(name)} already exists – choose another name")
    try:
        conf = wgconf.parse(req["config"])
        wgconf.check_vm_use(conf)
    except wgconf.ConfError as e:
        raise Refused(str(e))
    alloc = {"idx": old["idx"], "subnet": old["subnet"]} if old else allocate_vpn(conf, name)
    info = {"created": (old or {}).get("created") or time.time(), "updated": time.time(),
            **alloc, "network": vpn_net_name(name),
            "summary": wgconf.summary(conf), "public_key": wg_pubkey(conf["interface"]["PrivateKey"]),
            "dns": wgconf.dns_v4(conf), "domains": wgconf.search_domains(conf)}
    content = wgconf.render(conf, name=name, table=VPN_TABLE_BASE + info["idx"], subnet=info["subnet"])
    was_active = bool(old) and unit_active(name)

    def apply():
        ensure_networkd_conf()
        os.makedirs(P(WG_DIR), mode=0o700, exist_ok=True)
        write_file(path, content, 0o600)
        if old:
            vpn_routing(old, present=False)   # AllowedIPs may have changed
        vpn_routing(info)                     # kill switch before the network exists
        err = vpn_network_define(name, info)
        if err:
            return f"the VM network could not be created ({err})"
        if req["connect"]:
            return wg_start(name)
        return wg_stop(name) if was_active else None

    def commit():
        run(["systemctl", "enable" if req["autostart"] else "disable", wg_unit(name)])
        wg_set_managed(name, info)
        what = "connected" if req["connect"] else "saved (not connected)"
        note = ""
        if old and old["summary"] != info["summary"]:
            note = (f" Changed DNS/MTU settings take effect when the network {vpn_net_name(name)} is "
                    "stopped and started again (Network page) – then restart the VMs on it.")
        set_status(state="done", action=req["action"], target=name, nonce=req["nonce"],
                   message=f"WireGuard connection {name} {'updated and ' if old else ''}{what}. "
                           f"VMs use it through the network {vpn_net_name(name)}.{note}")

    wg_transact(req, apply=apply, on_commit=commit, new_info=info)


def do_wg_updown(req: dict) -> None:
    name, up = req["name"], req["action"] == "wg-up"
    wg_require(name)

    def apply():
        vpn_routing(wg_managed()[name])
        return wg_start(name) if up else wg_stop(name)

    def commit():
        set_status(state="done", action=req["action"], target=name, nonce=req["nonce"],
                   message=f"WireGuard connection {name} {'connected' if up else 'disconnected'}.")

    wg_transact(req, apply=apply, on_commit=commit)


def do_wg_remove(req: dict) -> None:
    name = req["name"]
    wg_require(name)
    info = wg_managed()[name]

    def apply():
        err = wg_stop(name)
        run(["systemctl", "disable", wg_unit(name)], quiet=True)
        vpn_network_remove(name)
        vpn_routing(info, present=False)
        if os.path.lexists(P(wg_conf_path(name))):
            os.unlink(P(wg_conf_path(name)))
        return err

    def commit():
        wg_set_managed(name, None)
        set_status(state="done", action=req["action"], target=name, nonce=req["nonce"],
                   message=f"WireGuard connection {name} and its VM network {vpn_net_name(name)} were removed.")

    wg_transact(req, apply=apply, on_commit=commit)


def do_wg_autostart(req: dict) -> None:
    name = req["name"]
    wg_require(name)
    r = run(["systemctl", "enable" if req["enabled"] else "disable", wg_unit(name)])
    if r.returncode != 0:
        raise Refused((r.stderr or "systemctl failed").strip())
    set_status(state="done", action=req["action"], target=name, nonce=req["nonce"],
               message=f"{name} {'connects' if req['enabled'] else 'no longer connects'} at boot.")


# ---- status

def wg_dump() -> dict:
    """Live state from `wg show all dump`. Private and preshared keys are dropped here."""
    out: dict = {}
    r = run(["wg", "show", "all", "dump"], quiet=True)
    if r.returncode != 0:
        return out
    for line in (r.stdout or "").splitlines():
        f = line.split("\t")
        if len(f) == 5:    # interface: name, private key, public key, listen port, fwmark
            out[f[0]] = {"public_key": f[2], "listen_port": int(f[3]) if f[3].isdigit() else None, "peers": []}
        elif len(f) == 9 and f[0] in out:  # peer: name, pubkey, psk, endpoint, allowed, handshake, rx, tx, ka
            out[f[0]]["peers"].append({
                "public_key": f[1], "endpoint": None if f[3] == "(none)" else f[3],
                "allowed_ips": [] if f[4] == "(none)" else f[4].split(","),
                "latest_handshake": int(f[5]) if f[5].isdigit() else 0,
                "rx": int(f[6]) if f[6].isdigit() else 0, "tx": int(f[7]) if f[7].isdigit() else 0,
                "keepalive": int(f[8]) if f[8].isdigit() else None})
    return out


def wg_status() -> dict:
    available = wg_available()
    managed = wg_managed()
    dump = wg_dump() if available else {}
    names = set(managed) | set(dump)
    if os.path.isdir(P(WG_DIR)):
        names |= {f[:-5] for f in os.listdir(P(WG_DIR)) if f.endswith(".conf")}
    tunnels = []
    for n in sorted(names):
        m = managed.get(n) or {}
        live = dump.get(n)
        tunnels.append({
            "name": n, "managed": n in managed, "up": live is not None,
            "active": unit_active(n) if available else False,
            "enabled": unit_enabled(n) if available else False,
            "public_key": (live or {}).get("public_key") or m.get("public_key"),
            "network": m.get("network"), "subnet": m.get("subnet"),
            "summary": m.get("summary"), "updated": m.get("updated"),
            "peers": (live or {}).get("peers", []),
        })
    return {"ts": time.time(), "available": available, "tunnels": tunnels}


def write_wg_status() -> None:
    try:
        write_file(WG_STATUS, json.dumps(wg_status()), 0o644)
    except Exception as e:  # noqa: BLE001 – status is informational only
        log(f"WireGuard status failed: {e!r}")


def serve_status_request() -> None:
    if os.path.lexists(P(WG_STATUS_REQ)):
        os.unlink(P(WG_STATUS_REQ))
        write_wg_status()


HANDLERS = {"create": lambda r: do_create(r), "remove": lambda r: do_remove(r),
            "wg-set": do_wg_set, "wg-up": do_wg_updown, "wg-down": do_wg_updown,
            "wg-remove": do_wg_remove, "wg-autostart": do_wg_autostart}


def bridge_ipv4(bridge: str) -> list[str]:
    return [a for a in nic_addresses(bridge) if ":" not in a]


def adopt_identity(wait: float = 40) -> int:
    """One-time repair for bridges created by MyVirt 1.1.0, which did not keep the
    network card's DHCP identity (the router then handed out a new address).
    Run as root:  python3 myvirt-netcfg.py adopt-identity
    Gives the bridge the card's identity and renews the lease; reverts by itself
    if no address arrives. Registered in the backup, so "Remove" deletes it."""
    st = load_json(STATE_DIR + "/state.json", {})
    last = st.get("last_change")
    if not last or not last.get("carries_ip"):
        log("no MyVirt bridge that carries the server's address – nothing to do")
        return 1
    if last.get("dhcp_identity"):
        log("the bridge already uses the network card's DHCP identity")
        return 0
    bridge, nic = last["bridge"], last["nic"]
    iaid = default_iaid(nic)
    if iaid is None:
        log(f"cannot determine the DHCP identity of {nic}")
        return 1
    path = identity_dropin_path(bridge)
    content = identity_dropin(nic, {"iaid": iaid, "mac_client_id": False, "address": None})
    before = bridge_ipv4(bridge)
    log(f"{bridge}: address now {', '.join(before) or 'none'}; switching to the DHCP identity of {nic} (IAID {iaid:#010x})")
    backup_path = f"{STATE_DIR}/backups/{last['backup_id']}.json"
    backup = load_json(backup_path, None)
    if backup is None:
        log("backup of the original configuration is missing – not changing anything")
        return 1
    write_snapshot({path: content})
    backup.setdefault(path, None)  # "Remove" restores the original state = no drop-in
    write_file(backup_path, json.dumps(backup), 0o600)
    run(["networkctl", "reload"])
    run(["networkctl", "reconfigure", bridge])
    deadline = time.time() + wait
    after = []
    while time.time() < deadline:
        time.sleep(2)
        after = bridge_ipv4(bridge)
        if after:
            break
    if not after:
        log("no address received – reverting")
        write_snapshot({path: None})
        run(["networkctl", "reload"])
        run(["networkctl", "reconfigure", bridge])
        return 1
    st = load_json(STATE_DIR + "/state.json", {})
    st["last_change"]["dhcp_identity"] = True
    save_state(st)
    log(f"{bridge}: address now {', '.join(after)}")
    return 0


def main() -> int:
    if sys.argv[1:] == ["adopt-identity"]:
        return adopt_identity()
    if sys.argv[1:] == ["vpn-routes"]:  # myvirt-vpnroutes.service, at boot before libvirt and on update
        ensure_all_vpn_routing()
        wg_add_keepalive()
        return 0
    os.makedirs(P(STATE_DIR), mode=0o755, exist_ok=True)
    if not os.path.exists(P(STATE_DIR + "/state.json")):
        save_state({"status": {"state": "idle", "ts": time.time()}})
    recover()
    serve_status_request()
    req = None
    try:
        req = read_request()
        if req is None:
            return 0
        set_status(state="working", action=req["action"], bridge=req.get("bridge"),
                   target=req.get("bridge") or req.get("name"), nonce=req["nonce"],
                   message="Applying the network change…")
        HANDLERS[req["action"]](req)
    except Refused as e:
        set_status(state="failed", action=(req or {}).get("action"), bridge=(req or {}).get("bridge"),
                   target=(req or {}).get("bridge") or (req or {}).get("name"),
                   nonce=(req or {}).get("nonce"), message=str(e))
    except Exception as e:  # noqa: BLE001 – never leave an unconfirmed change behind
        log(f"unexpected error: {e!r}")
        if os.path.exists(P(STATE_DIR + "/pending.json")):
            rollback(load_json(STATE_DIR + "/pending.json", {}), f"Unexpected error: {e}.")
        else:
            set_status(state="failed", action=(req or {}).get("action"), bridge=(req or {}).get("bridge"),
                       target=(req or {}).get("bridge") or (req or {}).get("name"),
                       nonce=(req or {}).get("nonce"), message=f"Unexpected error: {e}")
        return 1
    finally:
        if req and req["action"] in WG_ACTIONS:
            write_wg_status()
    return 0


if __name__ == "__main__":
    sys.exit(main())
