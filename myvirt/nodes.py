"""Linked MyVirt servers: manage all of them from one page, connect their virtual networks.

Linking: the login of the other server is used once, over a connection whose certificate
the user has confirmed. The servers then exchange long random tokens; passwords are not
stored. Afterwards the browser only talks to this server, which passes requests on
(/api/nodes/<id>/p/…) and presents its token. Certificates are pinned.

Virtual networks marked "reachable from other servers" can be connected per server:
  home       plain routes, both servers are in the same home network
  wireguard  through an encrypted tunnel between the two servers (interface mvlink);
             it carries nothing but the traffic between those networks"""
import asyncio
import hashlib
import hmac
import http.client
import ipaddress
import json
import logging
import os
import re
import secrets
import socket
import ssl
import threading
import time
from concurrent.futures import ThreadPoolExecutor

import h11
import psutil
from fastapi import APIRouter, Depends, HTTPException, Request, WebSocket, WebSocketDisconnect
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, Field
from starlette.concurrency import run_in_threadpool

from . import __version__, agent, auth, config, db, network

log = logging.getLogger("myvirt.nodes")
router = APIRouter(prefix="/api/nodes", tags=["nodes"])       # for the browser
peer_router = APIRouter(prefix="/api/nodes/peer", tags=["nodes"])  # for linked servers
ws_router = APIRouter(tags=["nodes"])

LINK_PORT = 51821
ID_RE = re.compile(r"^[0-9a-f]{16}$")
HOST_RE = re.compile(r"^[A-Za-z0-9]([A-Za-z0-9.-]{0,251}[A-Za-z0-9])?$")
_status: dict[str, dict] = {}   # node id -> {"online", "error", "ts", "latency"}
_lock = threading.RLock()


# ================================================================== this server

def self_id() -> str:
    v = db.get("self")
    if not v:
        v = {"id": secrets.token_hex(8)}
        db.put("self", v)
    return v["id"]


def _own_cert() -> str:
    try:
        with open(config.TLS_CERT) as f:
            pem = f.read()
        return pem[pem.index("-----BEGIN CERTIFICATE"):pem.index("-----END CERTIFICATE-----") + 25] + "\n"
    except (OSError, ValueError):
        return ""


def fingerprint(pem: str) -> str:
    try:
        h = hashlib.sha256(ssl.PEM_cert_to_DER_cert(pem)).hexdigest().upper()
    except ValueError:
        return ""
    return ":".join(h[i:i + 2] for i in range(0, len(h), 2))


def addresses() -> list[dict]:
    """IPv4 addresses other servers could use to reach this one."""
    from . import hostnet
    vm_vpns = set(hostnet._state().get("wireguard") or {})  # belong to VM networks, not to this server
    out, stats = [], psutil.net_if_stats()
    for name, addrs in psutil.net_if_addrs().items():
        if name == "lo" or name in vm_vpns or not (stats.get(name) and stats[name].isup) or \
                name.startswith(("virbr", "mvn", "mvpn", "mvlink", "docker", "br-", "veth", "vnet", "tap", "incusbr", "lxcbr", "lxdbr")):
            continue
        try:
            with open(f"/sys/class/net/{name}/uevent") as f:
                kind = "wireguard" if "DEVTYPE=wireguard" in f.read() else "home"
        except OSError:
            kind = "home"
        for a in addrs:
            if a.family == socket.AF_INET and a.netmask and not a.address.startswith("169.254."):
                net = ipaddress.ip_interface(f"{a.address}/{a.netmask}")
                out.append({"ip": a.address, "iface": name, "kind": kind, "net": str(net.network)})
    return out


def shared_networks() -> list[str]:
    return [n["subnet"] for n in network.managed().values() if n.get("shared")]


def _tunnel_ip() -> str:
    """This server's address inside the tunnel, derived from its id."""
    n = int(self_id()[:8], 16)
    return f"10.249.{n >> 8 & 0xFF}.{n % 253 + 1}"


def _info() -> dict:
    return {"id": self_id(), "name": socket.gethostname(), "version": __version__, "port": config.LISTEN_PORT,
            "addresses": addresses(), "shared": shared_networks()}


# ================================================================== connections to a linked server

class NodeError(HTTPException):
    def __init__(self, msg: str, status: int = 502):
        super().__init__(status, msg)


def _context(node: dict) -> ssl.SSLContext:
    """TLS that accepts exactly the certificate confirmed when linking (or, if that was a
    publicly valid one, any valid certificate for the name)."""
    if node.get("tls") == "ca":
        return ssl.create_default_context()
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    ctx.check_hostname = False
    ctx.load_verify_locations(cadata=node["cert"])
    ctx.verify_flags |= getattr(ssl, "VERIFY_X509_PARTIAL_CHAIN", 0x80000)
    return ctx


def _explain(e: Exception, node: dict) -> str:
    name = node.get("name") or node["host"]
    if isinstance(e, ssl.SSLCertVerificationError):
        return (f"{name} shows a different certificate than the one you confirmed. If it was reinstalled or got a new "
                "certificate, link it again; otherwise somebody may be intercepting the connection.")
    if isinstance(e, (TimeoutError, socket.timeout)):
        return f"{name} ({node['host']}) does not answer"
    return f"{name} ({node['host']}) cannot be reached: {getattr(e, 'strerror', None) or e}"


def _call(node: dict, method: str, path: str, body=None, timeout: float = 15, headers: dict | None = None):
    """JSON request to a linked server (for this server's own needs, not the proxy)."""
    c = http.client.HTTPSConnection(node["host"], node["port"], timeout=timeout, context=_context(node))
    h = {"X-MyVirt": "1", "Content-Type": "application/json", **(headers or {})}
    if node.get("token"):
        h["Authorization"] = "Bearer " + node["token"]
    try:
        c.request(method, path, body=json.dumps(body) if body is not None else None, headers=h)
        r = c.getresponse()
        data = r.read(16 * 1024 * 1024)
    except (OSError, http.client.HTTPException) as e:
        raise NodeError(_explain(e, node)) from None
    finally:
        c.close()
    try:
        d = json.loads(data) if data else None
    except ValueError:
        d = None
    if r.status == 401:
        raise NodeError(f"{node.get('name') or node['host']} does not know this server any more – link it again", 424)
    if r.status >= 400:
        raise NodeError(str((d or {}).get("detail") or r.reason) if isinstance(d, dict) or d is None else r.reason,
                        r.status if r.status < 500 else 502)
    return d if d is not None else {}, r


def _node(nid: str, need_token: bool = True) -> dict:
    n = db.get(f"node:{nid}") if ID_RE.match(nid) else None
    if not n:
        raise HTTPException(404, "This server is not linked")
    if need_token and not n.get("token"):
        raise HTTPException(409, f"{n['name']} can manage this server, but not the other way round. Link it here to change that.")
    return {**n, "id": nid}


def _save(nid: str, **changes) -> dict:
    with _lock:
        n = {**(db.get(f"node:{nid}") or {}), **changes}
        n.pop("id", None)
        db.put(f"node:{nid}", n)
        return {**n, "id": nid}


# ================================================================== linking

class ProbeBody(BaseModel):
    address: str = Field(max_length=300)


class LinkBody(ProbeBody):
    fingerprint: str
    username: str = Field(max_length=256)
    password: str = Field(max_length=1024)
    mutual: bool = True


class PairBody(BaseModel):
    id: str
    name: str = Field(max_length=100)
    version: str = Field(max_length=30)
    port: int = Field(ge=1, le=65535)
    cert: str = Field(max_length=20000)
    token: str | None = Field(None, max_length=200)
    addresses: list[dict] = Field(default_factory=list, max_length=50)
    shared: list[str] = Field(default_factory=list, max_length=200)


def _parse_address(s: str) -> tuple[str, int]:
    s = re.sub(r"^https?://", "", s.strip()).split("/")[0]
    host, _, port = s.partition(":")
    if not HOST_RE.match(host) or port and not (port.isdigit() and 0 < int(port) < 65536):
        raise HTTPException(400, "The address must look like 192.168.1.20 or server.home:8006")
    return host, int(port or 8006)


def _fetch_cert(host: str, port: int) -> tuple[str, bool]:
    """(certificate, is it publicly valid for this name)"""
    try:
        with socket.create_connection((host, port), timeout=6) as s, \
                ssl.create_default_context().wrap_socket(s, server_hostname=host) as t:
            return ssl.DER_cert_to_PEM_cert(t.getpeercert(True)), True
    except ssl.SSLError:
        pass
    except OSError as e:
        raise NodeError(_explain(e, {"host": host})) from None
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    ctx.check_hostname, ctx.verify_mode = False, ssl.CERT_NONE  # only reads the certificate, sends nothing
    try:
        with socket.create_connection((host, port), timeout=6) as s, ctx.wrap_socket(s, server_hostname=host) as t:
            return ssl.DER_cert_to_PEM_cert(t.getpeercert(True)), False
    except OSError as e:
        raise NodeError(f"{host}:{port} does not answer like a MyVirt server ({e})") from None


@router.get("/self")
def this_server():
    i = _info()
    return {**i, "fingerprint": fingerprint(_own_cert())}


@router.post("/probe")
def probe(body: ProbeBody):
    """Certificate of a server that is about to be linked, so that the user can compare it."""
    host, port = _parse_address(body.address)
    pem, valid = _fetch_cert(host, port)
    if fingerprint(pem) == fingerprint(_own_cert()):
        raise HTTPException(400, "That is this server itself")
    return {"host": host, "port": port, "fingerprint": fingerprint(pem), "trusted": valid}


@router.post("")
def link(body: LinkBody):
    host, port = _parse_address(body.address)
    pem, valid = _fetch_cert(host, port)
    if not hmac.compare_digest(fingerprint(pem), body.fingerprint):
        raise HTTPException(409, "The certificate changed since you confirmed it – start again")
    node = {"host": host, "port": port, "cert": pem, "tls": "ca" if valid else "pin", "name": host}
    try:
        _, r = _call(node, "POST", "/api/auth/login", {"username": body.username, "password": body.password})
    except NodeError as e:
        raise HTTPException(400, "Wrong user name or password for the other server" if e.status_code == 424
                            else e.detail) from None
    cookie = (r.getheader("set-cookie") or "").split(";")[0]
    theirs = secrets.token_urlsafe(32) if body.mutual else None
    me = _info()
    try:
        got, _ = _call(node, "POST", "/api/nodes/pair", {**me, "cert": _own_cert(), "token": theirs}, headers={"Cookie": cookie})
    except NodeError as e:
        if e.status_code in (404, 405):
            raise HTTPException(400, "MyVirt on that server is older than 2.0 – update it first (update.sh)") from None
        raise
    finally:
        try:
            _call(node, "POST", "/api/auth/logout", headers={"Cookie": cookie})
        except NodeError:
            pass
    nid = got["id"]
    if not ID_RE.match(nid) or nid == me["id"]:
        raise HTTPException(400, "That is this server itself")
    _forget_token(nid)
    _save(nid, **{**node, **{k: got[k] for k in ("name", "version", "addresses", "shared")}},
          token=got["token"], in_hash=_allow(theirs, nid), vms="off", added=time.time())
    db.log_event("server_linked", name=got["name"], detail=host)
    _refresh(nid)
    return {"ok": True, "id": nid, "name": got["name"]}


def _allow(token: str | None, nid: str) -> str | None:
    """Accept this token from the linked server `nid`; returns its hash."""
    if not token:
        return None
    h = auth.link_token_hash(token)
    db.put("link:" + h, nid)
    return h


def _forget_token(nid: str) -> None:
    old = db.get(f"node:{nid}") or {}
    if old.get("in_hash"):
        db.drop("link:" + old["in_hash"])


@router.post("/pair")
def pair(body: PairBody, request: Request, user: str = Depends(auth.require_user)):
    """Called by the other server with a normal login of this one."""
    if not ID_RE.match(body.id) or body.id == self_id():
        raise HTTPException(400, "A server cannot be linked with itself")
    if body.token and not fingerprint(body.cert):
        raise HTTPException(400, "The other server has no usable certificate")
    token = secrets.token_urlsafe(32)
    _forget_token(body.id)
    old = db.get(f"node:{body.id}") or {}
    _save(body.id, name=body.name, version=body.version, addresses=body.addresses, shared=body.shared,
          host=request.client.host, port=body.port, cert=body.cert, tls="pin", token=body.token or old.get("token"),
          in_hash=_allow(token, body.id), vms="off", added=time.time())
    db.log_event("server_linked", name=body.name, detail=f"by {user} from {request.client.host}")
    _apply_links()
    return {**_info(), "token": token}


@router.delete("/{nid}")
def unlink(nid: str):
    n = _node(nid, need_token=False)
    note = None
    if n.get("token"):
        try:
            _call(n, "POST", "/api/nodes/peer/unlink", {})
        except HTTPException as e:
            note = f"{n['name']} could not be told ({e.detail}). Remove the link there as well."
    _drop(nid)
    db.log_event("server_unlinked", name=n["name"])
    return {"ok": True, "note": note}


def _drop(nid: str) -> None:
    _forget_token(nid)
    db.drop(f"node:{nid}")
    _status.pop(nid, None)
    _apply_links()


# ================================================================== list, status, way to the server

def _refresh(nid: str) -> None:
    """Ask a linked server how it is and note what changed."""
    n = db.get(f"node:{nid}")
    if not n or not n.get("token"):
        return
    t0 = time.time()
    try:
        d, _ = _call(n, "GET", "/api/nodes/peer/info", timeout=8)
    except HTTPException as e:
        _status[nid] = {"online": False, "error": str(e.detail), "ts": time.time(), "latency": None}
        return
    _status[nid] = {"online": True, "error": None, "ts": time.time(), "latency": time.time() - t0}
    new = {k: d[k] for k in ("name", "version", "addresses", "shared")}
    if any(n.get(k) != v for k, v in new.items()):
        _save(nid, **new)
        if n.get("shared") != new["shared"] and n.get("vms", "off") != "off":
            _apply_links()


def _poll() -> None:
    time.sleep(3)
    first = True
    while True:
        nodes = db.scan("node:")
        if nodes:
            if first:
                try:
                    _apply_links()
                except Exception as e:  # noqa: BLE001
                    log.warning("links: %s", getattr(e, "detail", e))
                first = False
            with ThreadPoolExecutor(max_workers=8) as ex:
                for f in [ex.submit(_refresh, nid) for nid in nodes]:
                    try:
                        f.result()
                    except Exception as e:  # noqa: BLE001
                        log.warning("status of a linked server: %s", e)
        time.sleep(20)


def start() -> None:
    threading.Thread(target=_poll, name="linked-servers", daemon=True).start()


def _path_kind(n: dict) -> str:
    return next((a["kind"] for a in n.get("addresses") or [] if a["ip"] == n["host"]), "other")


@router.get("")
def list_nodes():
    tunnels = {}
    nodes = db.scan("node:")
    if any(n.get("vms") == "wireguard" for n in nodes.values()):
        try:
            tunnels = agent.call("link.status", timeout=10)["peers"]
        except HTTPException:
            pass
    out, usable = [], _usable(nodes)
    for nid, n in nodes.items():
        st = _status.get(nid) or {"online": None, "error": None, "latency": None}
        out.append({"id": nid, "name": n["name"], "host": n["host"], "port": n["port"], "version": n.get("version"),
                    "addresses": n.get("addresses") or [], "path": _path_kind(n), "shared": n.get("shared") or [],
                    "vms": n.get("vms", "off"), "conflicts": usable[nid][1], "manage": bool(n.get("token")), "managed_by": bool(n.get("in_hash")),
                    "fingerprint": fingerprint(n["cert"]) if n.get("cert") else "", "added": n.get("added"),
                    "tunnel": tunnels.get((n.get("wg") or {}).get("key")), **st})
    return sorted(out, key=lambda x: x["name"].lower())


@router.get("/{nid}/paths")
def paths(nid: str):
    """Which addresses of the linked server can be reached from here?"""
    n = _node(nid)
    cand = {a["ip"]: a for a in n.get("addresses") or []}
    cand.setdefault(n["host"], {"ip": n["host"], "iface": "", "kind": "other"})

    def test(a):
        t0 = time.time()
        try:
            d, _ = _call({**n, "host": a["ip"]}, "GET", "/api/nodes/peer/info", timeout=4)
            good = d.get("id") == nid
        except HTTPException:
            good = False
        return {**a, "reachable": good, "latency": time.time() - t0 if good else None, "current": a["ip"] == n["host"]}
    with ThreadPoolExecutor(max_workers=8) as ex:
        return list(ex.map(test, cand.values()))


class NodeUpdate(BaseModel):
    host: str | None = Field(None, max_length=253)
    vms: str | None = None  # off | home | wireguard


@router.put("/{nid}")
def change_node(nid: str, body: NodeUpdate):
    n = _node(nid)
    if body.host and body.host != n["host"]:
        host, _ = _parse_address(body.host)
        d, _ = _call({**n, "host": host}, "GET", "/api/nodes/peer/info", timeout=6)  # raises if unreachable
        if d.get("id") != nid:
            raise HTTPException(400, f"{host} is a different server")
        n = _save(nid, host=host)
    if body.vms is not None or n.get("vms") == "wireguard":
        _connect_vms(n, body.vms if body.vms is not None else "wireguard")
    _refresh(nid)
    return {"ok": True}


# ================================================================== connecting the virtual networks

def _home_ip(n: dict) -> str:
    """Address of the other server in the same home network, or ''."""
    mine = [ipaddress.ip_network(a["net"]) for a in addresses() if a["kind"] == "home"]
    for a in n.get("addresses") or []:
        if a["kind"] == "home" and any(ipaddress.ip_address(a["ip"]) in m for m in mine):
            return a["ip"]
    return ""


def _usable(nodes: dict[str, dict]) -> dict[str, tuple[list[str], list[str]]]:
    """Per server: networks that can be connected, and why others cannot. A linked server may
    announce whatever it likes – nothing that exists here (home network, own VM networks, VPNs)
    or belongs to another linked server is ever routed to it."""
    taken, out = network._taken(linked=False), {}
    for nid, n in sorted(nodes.items(), key=lambda x: x[1].get("added") or 0):
        good, bad = [], []
        if n.get("vms", "off") != "off":
            for s in n.get("shared") or []:
                try:
                    net = network.netfw.subnet(s)
                except network.netfw.NetError as e:
                    bad.append(f"{s}: {e}")
                    continue
                hit = next(((what, t) for what, t in taken if t.overlaps(net)), None)
                if hit:
                    bad.append(f"The network {net} of {n['name']} overlaps {hit[0]} ({hit[1]}) of {socket.gethostname()}")
                else:
                    good.append(str(net))
                    taken.append((f"a network of {n['name']}", net))
        out[nid] = (good, bad)
    return out


def _check_overlap(nid: str, n: dict, shared: list[str]) -> None:
    bad = _usable({**db.scan("node:"), nid: {**n, "vms": "home", "shared": shared, "added": time.time()}})[nid][1]
    if bad:
        raise HTTPException(409, bad[0] + ". Give one of them another subnet, then connect the servers.")


def _connect_vms(n: dict, mode: str) -> None:
    """Switch the connection of the virtual networks on both servers."""
    if mode not in ("off", "home", "wireguard"):
        raise HTTPException(400, "Unknown kind of connection")
    offer = {"mode": mode, "shared": shared_networks(), "addresses": addresses(), "port": LINK_PORT,
             "ip": _tunnel_ip(), "key": agent.call("link.key")["public_key"] if mode == "wireguard" else ""}
    if mode == "home" and not _home_ip(n):
        raise HTTPException(400, f"{n['name']} is not in the same home network as this server – choose WireGuard instead")
    if mode != "off":
        d, _ = _call(n, "GET", "/api/nodes/peer/info")
        n = _save(n["id"], shared=d["shared"], addresses=d["addresses"])
        _check_overlap(n["id"], n, n["shared"])
    answer, _ = _call(n, "POST", "/api/nodes/peer/connect", offer, timeout=60)
    old = {k: n.get(k) for k in ("vms", "wg")}
    try:
        _save(n["id"], vms=mode, shared=answer["shared"], wg=_wg(answer, n["host"]) if mode == "wireguard" else None)
        _apply_links()
    except HTTPException:
        _save(n["id"], **old)
        try:
            _call(n, "POST", "/api/nodes/peer/connect", {**offer, "mode": "off"})
            _apply_links()
        except HTTPException as e:
            log.warning("undoing the connection: %s", e.detail)
        raise
    db.log_event("server_networks", name=n["name"], detail={"off": "disconnected", "home": "home network"}.get(mode, "WireGuard"))


def _wg(offer: dict, host: str) -> dict:
    return {"key": str(offer["key"]), "ip": str(ipaddress.IPv4Address(offer["ip"])), "endpoint": f"{host}:{int(offer['port'])}"}


def _apply_links() -> None:
    """Tunnel first, then routes + firewall."""
    nodes = db.scan("node:")
    usable = _usable(nodes)
    peers = [{"public_key": n["wg"]["key"], "address": n["wg"]["ip"], "endpoint": n["wg"]["endpoint"], "networks": usable[nid][0]}
             for nid, n in nodes.items() if n.get("vms") == "wireguard" and n.get("wg")]
    if peers or os.path.isdir("/sys/class/net/mvlink"):
        agent.call("link.set", address=_tunnel_ip(), port=LINK_PORT, peers=peers)
    network.push()


def remote_networks() -> list[dict]:
    """Networks of linked servers for the firewall/route state."""
    out, nodes = [], db.scan("node:")
    if not any(n.get("vms", "off") != "off" for n in nodes.values()):
        return out
    usable = _usable(nodes)
    for nid, n in nodes.items():
        mode = n.get("vms", "off")
        via = _home_ip(n) if mode == "home" else ""
        for s in usable[nid][0]:
            if mode == "wireguard":
                out.append({"subnet": s, "via": "", "dev": "mvlink"})
            elif via:
                out.append({"subnet": s, "via": via, "dev": ""})
    return out


def known_networks() -> list[str]:
    return [r["subnet"] for r in remote_networks()]


def networks_changed() -> None:
    """A virtual network was added, changed or removed: tell the connected servers."""
    def tell():
        shared = shared_networks()
        for nid, n in db.scan("node:").items():
            if n.get("vms", "off") != "off" and n.get("token"):
                try:
                    _call(n, "POST", "/api/nodes/peer/shared", {"shared": shared})
                except HTTPException as e:  # it asks for the list itself every few seconds
                    log.warning("telling %s: %s", n["name"], e.detail)
    threading.Thread(target=tell, daemon=True).start()


# ================================================================== called by linked servers

def require_peer(request: Request) -> str:
    peer = auth.linked_server(request.headers.get("authorization"))
    if not peer or not db.get(f"node:{peer}"):
        raise HTTPException(401, "This server is not linked any more")
    return peer


class ConnectBody(BaseModel):
    mode: str
    shared: list[str] = Field(max_length=200)
    addresses: list[dict] = Field(max_length=50)
    port: int = Field(ge=1024, le=65535)
    ip: str = ""
    key: str = ""


class SharedBody(BaseModel):
    shared: list[str] = Field(max_length=200)


def _clean_subnets(items: list[str]) -> list[str]:
    try:
        return [str(network.netfw.subnet(s)) for s in items]
    except network.netfw.NetError as e:
        raise HTTPException(400, str(e)) from None


@peer_router.get("/info")
def peer_info(_peer: str = Depends(require_peer)):
    return _info()


@peer_router.post("/connect")
def peer_connect(body: ConnectBody, request: Request, peer: str = Depends(require_peer)):
    n = _node(peer, need_token=False)
    if body.mode not in ("off", "home", "wireguard"):
        raise HTTPException(400, "Unknown kind of connection")
    shared = _clean_subnets(body.shared)
    me = socket.gethostname()
    if body.mode != "off":
        _check_overlap(peer, n, shared)
    if body.mode == "home" and not _home_ip({**n, "addresses": body.addresses}):
        raise HTTPException(400, f"{me} is not in the same home network – choose WireGuard instead")
    old = {k: n.get(k) for k in ("vms", "wg", "shared", "addresses")}
    try:
        _save(peer, vms=body.mode, shared=shared, addresses=body.addresses,
              wg=_wg(body.model_dump(), request.client.host) if body.mode == "wireguard" else None)
        _apply_links()
        key = agent.call("link.key")["public_key"] if body.mode == "wireguard" else ""
    except (HTTPException, ValueError) as e:
        _save(peer, **old)
        try:
            _apply_links()
        except HTTPException:
            pass
        raise HTTPException(400, f"{me}: {getattr(e, 'detail', e)}") from None
    db.log_event("server_networks", name=n["name"], detail={"off": "disconnected", "home": "home network"}.get(body.mode, "WireGuard"))
    return {"shared": shared_networks(), "ip": _tunnel_ip(), "key": key, "port": LINK_PORT}


@peer_router.post("/shared")
def peer_shared(body: SharedBody, peer: str = Depends(require_peer)):
    shared = _clean_subnets(body.shared)
    if (db.get(f"node:{peer}") or {}).get("shared") != shared:
        _save(peer, shared=shared)
        _apply_links()
    return {"ok": True}


@peer_router.post("/unlink")
def peer_unlink(peer: str = Depends(require_peer)):
    n = _node(peer, need_token=False)
    _drop(peer)
    db.log_event("server_unlinked", name=n["name"], detail="by the other server")
    return {"ok": True}


# ================================================================== proxy: browser -> this server -> linked server

_REQ_HEADERS = {"accept", "content-type", "content-length", "range", "if-none-match", "x-myvirt"}
_RES_HEADERS = {"content-type", "content-length", "content-disposition", "cache-control", "etag", "content-range"}


def _target_path(scope: dict, nid: str) -> str:
    """Path behind /p/ exactly as the browser encoded it."""
    raw = (scope.get("raw_path") or scope["path"].encode()).decode("ascii", "strict")
    rest = raw.split(f"/api/nodes/{nid}/p/", 1)[-1]
    if rest.startswith(("auth", "nodes", "update")) or ".." in rest or "//" in rest:
        raise HTTPException(403, "Not allowed for linked servers")
    q = scope.get("query_string", b"").decode("ascii", "replace")
    return "/api/" + rest + (f"?{q}" if q else "")


async def _open(node: dict):
    try:
        return await asyncio.wait_for(asyncio.open_connection(
            node["host"], node["port"], ssl=_context(node), server_hostname=node["host"], limit=1024 * 1024), 8)
    except (OSError, asyncio.TimeoutError) as e:
        raise NodeError(_explain(e if not isinstance(e, asyncio.TimeoutError) else TimeoutError(), node)) from None


@router.api_route("/{nid}/p/{path:path}", methods=["GET", "POST", "PUT", "DELETE", "PATCH"])
async def proxy(nid: str, path: str, request: Request):
    node = await run_in_threadpool(_node, nid)
    target = _target_path(request.scope, nid)
    reader, writer = await _open(node)
    conn = h11.Connection(our_role=h11.CLIENT)
    headers = [(k, v) for k, v in request.headers.items() if k.lower() in _REQ_HEADERS]
    has_body = any(k.lower() == "content-length" for k, _ in headers)
    if not has_body and "chunked" in request.headers.get("transfer-encoding", ""):
        headers.append(("transfer-encoding", "chunked"))
        has_body = True
    headers += [("host", f"{node['host']}:{node['port']}"), ("authorization", "Bearer " + node["token"]), ("connection", "close")]

    async def send(event):
        data = conn.send(event)
        if data:
            writer.write(data)
            await writer.drain()

    async def receive(timeout):
        while True:
            ev = conn.next_event()
            if ev is not h11.NEED_DATA:
                return ev
            conn.receive_data(await asyncio.wait_for(reader.read(256 * 1024), timeout))

    try:
        await send(h11.Request(method=request.method, target=target, headers=headers))
        if has_body:
            async for chunk in request.stream():
                if chunk:
                    await send(h11.Data(data=chunk))
        await send(h11.EndOfMessage())
        res = await receive(300)
        while isinstance(res, h11.InformationalResponse):
            res = await receive(300)
        if not isinstance(res, h11.Response):
            raise NodeError(f"{node['name']} closed the connection")
    except (OSError, asyncio.TimeoutError, h11.ProtocolError) as e:
        writer.close()
        raise NodeError(_explain(e, node)) from None
    except BaseException:
        writer.close()
        raise

    async def body():
        try:
            while True:
                ev = await receive(300)
                if isinstance(ev, h11.Data):
                    yield bytes(ev.data)
                elif isinstance(ev, (h11.EndOfMessage, h11.ConnectionClosed)):
                    return
        finally:
            writer.close()

    if res.status_code == 401:  # a 401 would make the browser show the login page of THIS server
        writer.close()
        raise NodeError(f"{node['name']} does not know this server any more – link it again", 424)
    out = {k.decode(): v.decode("latin-1") for k, v in res.headers if k.decode().lower() in _RES_HEADERS}
    return StreamingResponse(body(), status_code=res.status_code, headers=out)


def ws_connect(node: dict, path: str, subprotocols: list[str] | None = None, **kw):
    """WebSocket to a linked server; the pinned certificate is checked before the token is sent."""
    from websockets.asyncio.client import connect
    host = f"[{node['host']}]" if ":" in node["host"] else node["host"]
    return connect(f"wss://{host}:{node['port']}{path}", ssl=_context(node), server_hostname=node["host"],
                   additional_headers={"Authorization": "Bearer " + node["token"]}, subprotocols=subprotocols or None,
                   max_size=None, compression=None, open_timeout=15, user_agent_header=None, proxy=None, **kw)


@ws_router.websocket("/api/nodes/{nid}/p/{path:path}")
async def ws_proxy(ws: WebSocket, nid: str, path: str):
    from websockets.exceptions import ConnectionClosed, WebSocketException
    if not await run_in_threadpool(auth.websocket_user, ws):
        await ws.close(code=4401)
        return
    try:
        node = await run_in_threadpool(_node, nid)
        target = _target_path(ws.scope, nid)
    except HTTPException:
        await ws.close(code=4404)
        return
    wanted = ws.scope.get("subprotocols") or []
    try:
        async with ws_connect(node, target, wanted) as up:
            await ws.accept(subprotocol=up.subprotocol)

            async def down_to_up():
                while True:
                    m = await ws.receive()
                    if m["type"] == "websocket.disconnect":
                        return
                    await up.send(m["bytes"] if m.get("bytes") is not None else m.get("text") or "")

            async def up_to_down():
                async for m in up:
                    await (ws.send_text(m) if isinstance(m, str) else ws.send_bytes(m))
            jobs = [asyncio.create_task(down_to_up()), asyncio.create_task(up_to_down())]
            _done, rest = await asyncio.wait(jobs, return_when=asyncio.FIRST_COMPLETED)
            for t in rest:
                t.cancel()
            await asyncio.gather(*jobs, return_exceptions=True)
    except (OSError, asyncio.TimeoutError, WebSocketException, ConnectionClosed, WebSocketDisconnect) as e:
        log.info("console of %s: %s", node["name"], e)
    try:
        await ws.close()
    except (RuntimeError, WebSocketDisconnect):
        pass
