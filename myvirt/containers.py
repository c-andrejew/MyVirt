"""LXC containers, managed through Incus (the LXC project's own manager).

MyVirt talks to the local Incus service over its unix socket. Containers are always
unprivileged, live in the storage pool 'myvirt' and are plugged into the same networks
as VMs, so routing, port forwards and firewall work the same for both."""
import asyncio
import json
import logging
import platform
import re
import threading
import time
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from typing import Literal

import libvirt
import psutil
from fastapi import APIRouter, HTTPException, WebSocket, WebSocketDisconnect
from pydantic import BaseModel, Field
from starlette.concurrency import run_in_threadpool

from . import agent, auth, ctsetup, db, lv, network, tasks

log = logging.getLogger("myvirt.containers")
router = APIRouter(prefix="/api/containers", tags=["containers"])
ws_router = APIRouter(tags=["containers"])
incus = agent.load_helper("incus")

IMAGE_SERVER = "https://images.linuxcontainers.org"
NAME_RE = re.compile(r"^[A-Za-z]([A-Za-z0-9-]{0,61}[A-Za-z0-9])?$")
ALIAS_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._/-]{1,80}$")
STATES = {"Running": "running", "Stopped": "stopped", "Frozen": "paused", "Error": "crashed",
          "Starting": "running", "Stopping": "shutting-down", "Freezing": "paused"}
NOT_AVAILABLE = ("Containers need Incus, which is part of Ubuntu 24.04 and newer. Run update.sh from the current "
                 "MyVirt version to install it, or check: systemctl status incus")
try:
    if platform.freedesktop_os_release().get("VERSION_ID", "").startswith("22."):
        NOT_AVAILABLE = "Containers need Ubuntu 24.04 or newer; this server runs Ubuntu 22.04."
except OSError:
    pass
_cache: tuple[float, list] = (0.0, [])
_cache_lock = threading.Lock()


# ================================================================== reading

def available() -> bool:
    return incus.available()


def _require() -> None:
    if not available():
        raise HTTPException(503, NOT_AVAILABLE)


def _complete(i: dict) -> dict | None:
    """While a container is stopping or being deleted, Incus may list it without its settings."""
    for wait in (0.1, 0.3, 0.8):
        if i.get("config") is not None:
            return i
        time.sleep(wait)
        try:
            i = {**i, **incus.call("GET", _url(i, "?recursion=1"))}
        except incus.IncusError as e:
            if e.code == 404:
                return None
    return i if i.get("config") is not None else None


def _all(max_age: float = 2.0) -> list[dict]:
    """All containers with their current state (cached for a moment: several pages ask at once)."""
    global _cache
    if not available():
        return []
    with _cache_lock:
        if time.time() - _cache[0] > max_age:
            items = [_complete(i) for i in incus.call("GET", "/1.0/instances?recursion=2", timeout=30)]
            _cache = (time.time(), [i for i in items if i and i.get("type", "container") == "container"
                                    and i["config"].get("volatile.uuid")])
        return _cache[1]


def _changed() -> None:
    global _cache
    _cache = (0.0, [])


def _find(cid: str) -> dict:
    _require()
    for age in (2.0, 0.0):  # just created: look again without the cache
        for i in _all(age):
            if i["config"]["volatile.uuid"] == cid:
                return i
    raise HTTPException(404, "Container not found")


def _url(i: dict, rest: str = "") -> str:
    return f"/1.0/instances/{incus.q(i['name'])}{rest}"


def _mib(v: str | None) -> int:
    m = re.match(r"^(\d+)\s*([KMGT]i?B)?$", v or "")
    if not m:
        return 0
    f = {"KiB": 1 / 1024, "MiB": 1, "GiB": 1024, "TiB": 1024 ** 2, "KB": 1000 / 1024 ** 2, "MB": 1000 ** 2 / 1024 ** 2,
         "GB": 1000 ** 3 / 1024 ** 2, "TB": 1000 ** 4 / 1024 ** 2, None: 1 / 1024 ** 2}[m.group(2)]
    return int(int(m.group(1)) * f)


def _devices(i: dict) -> dict:
    return i.get("expanded_devices") or i.get("devices") or {}


def _uptime(i: dict) -> float | None:
    pid = (i.get("state") or {}).get("pid") or 0
    if STATES.get(i["status"]) not in ("running", "paused") or pid <= 0:
        return None
    try:
        return time.time() - psutil.Process(pid).create_time()
    except psutil.Error:
        return None


def _summary(i: dict) -> dict:
    from . import metrics
    c, uuid = i["config"], i["config"]["volatile.uuid"]
    stats = metrics.latest_vm.get(uuid, {})
    os_name = c.get("image.os") or ""
    return {
        "uuid": uuid, "name": i["name"], "type": "ct", "state": STATES.get(i["status"], "unknown"),
        "state_reason": None, "autostart": c.get("boot.autostart") == "true",
        "vcpus": int(c["limits.cpu"]) if (c.get("limits.cpu") or "").isdigit() else psutil.cpu_count() or 1,
        "memory_mb": _mib(c.get("limits.memory")) or psutil.virtual_memory().total // 1024 ** 2,
        "os": " ".join(x for x in (os_name[:1].upper() + os_name[1:], c.get("image.release") or "") if x),
        "description": i.get("description") or "", "uptime": _uptime(i),
        "cpu": stats.get("cpu"), "mem_used": stats.get("mem_used"), "mem_total": stats.get("mem_total"),
    }


def summaries() -> list[dict]:
    try:
        return sorted((_summary(i) for i in _all()), key=lambda c: c["name"].lower())
    except incus.IncusError as e:
        log.warning("containers cannot be listed: %s", e)
        return []


def _bridge_names() -> dict[str, str]:
    """bridge interface -> name of the virtual network it belongs to"""
    out = {}
    try:
        for n in lv.conn().listAllNetworks(0):
            el = ET.fromstring(n.XMLDesc(0)).find("./bridge")
            if el is not None:
                out[el.get("name")] = n.name()
    except (HTTPException, libvirt.libvirtError):
        pass
    return out


def _nics(i: dict, bridges: dict) -> list[dict]:
    out = []
    net_state = (i.get("state") or {}).get("network") or {}
    for dev, d in sorted(_devices(i).items()):
        if d.get("type") != "nic":
            continue
        mac = (d.get("hwaddr") or i["config"].get(f"volatile.{dev}.hwaddr") or "").lower()
        parent = d.get("parent") or ""
        st = net_state.get(d.get("name") or dev) or {}
        out.append({"dev": dev, "mac": mac, "network": bridges.get(parent, ""), "bridge": parent,
                    "source": bridges.get(parent) or parent,
                    "ips": [a["address"] for a in st.get("addresses") or [] if a.get("scope") == "global"]})
    return out


def attachments() -> list[dict]:
    """Network cards of all containers, in the same form as network.attachments()."""
    try:
        items = _all()
    except incus.IncusError:
        return []
    if not items:
        return []
    bridges = _bridge_names()
    return [{"id": i["config"]["volatile.uuid"], "name": i["name"], "type": "ct", "mac": n["mac"],
             "network": n["network"], "bridge": "" if n["network"] else n["bridge"],
             "running": STATES.get(i["status"]) in ("running", "paused")}
            for i in items for n in _nics(i, bridges) if n["mac"]]


# ================================================================== metrics + events (called by metrics.py)

_prev: dict[str, dict] = {}
_last_state: dict[str, str] = {}


def sample(now: float) -> list[tuple]:
    """One row per container for the metrics table; also notices starts and stops."""
    from . import metrics
    rows = []
    if not available():
        return rows
    seen = set()
    for i in _all(1.0):
        uuid, st, state = i["config"]["volatile.uuid"], i.get("state") or {}, STATES.get(i["status"], "unknown")
        seen.add(uuid)
        before = _last_state.get(uuid)
        _last_state[uuid] = state
        if before and before != state and state in ("running", "stopped", "paused"):
            kind = "resumed" if before == "paused" and state == "running" else {"running": "started"}.get(state, state)
            db.log_event("vm_" + kind, name=i["name"], uuid=uuid, detail="container")
        if state not in ("running", "paused"):
            metrics.latest_vm[uuid] = {"ts": now, "running": False}
            _prev.pop(uuid, None)
            rows.append((int(now), uuid, 0, None, None, None, None, None, None, None))
            continue
        s = _summary(i)
        nets = [n for name, n in (st.get("network") or {}).items() if name != "lo"]
        cur = {"t": now, "cpu": (st.get("cpu") or {}).get("usage") or 0,
               "rx": sum(n["counters"]["bytes_received"] for n in nets), "tx": sum(n["counters"]["bytes_sent"] for n in nets)}
        p = _prev.get(uuid)
        cpu = rx = tx = 0.0
        if p:
            dt = max(now - p["t"], 0.001)
            cpu = min(100.0, max(0.0, (cur["cpu"] - p["cpu"]) / (dt * 1e9 * s["vcpus"]) * 100))
            rx, tx = (max(0.0, (cur[k] - p[k]) / dt) for k in ("rx", "tx"))
        _prev[uuid] = cur
        used, total = (st.get("memory") or {}).get("usage") or 0, s["memory_mb"] * 1024 ** 2
        metrics.latest_vm[uuid] = {"ts": now, "running": True, "cpu": cpu, "mem_used": used, "mem_total": total,
                                   "disk_rd": None, "disk_wr": None, "net_rx": rx, "net_tx": tx}
        rows.append((int(now), uuid, 1 if state == "running" else 0, cpu, used, total, None, None, rx, tx))
    for gone in set(_last_state) - seen:
        _last_state.pop(gone, None)
        _prev.pop(gone, None)
        metrics.latest_vm.pop(gone, None)
    return rows


def known_ids() -> set[str]:
    return set(_last_state)


def start() -> None:
    """At boot Incus may be faster than libvirt and find the virtual networks missing;
    start what should be running once the networks are there."""
    def late():
        if time.time() - psutil.boot_time() > 600:
            return
        for _ in range(6):
            time.sleep(20)
            try:
                for i in _all(0):
                    if i["config"].get("boot.autostart") == "true" and i["status"] == "Stopped":
                        log.info("starting container %s (not started at boot)", i["name"])
                        incus.run("PUT", _url(i, "/state"), {"action": "start", "timeout": 60})
            except (incus.IncusError, OSError) as e:
                log.warning("autostart of containers: %s", e)
    if available():
        threading.Thread(target=late, name="container-autostart", daemon=True).start()


# ================================================================== images

# Services of a recent systemd (also the one that asks for an IP address) start in a user namespace of their own. Without
# nesting, AppArmor does not let them, and they hang: the container stays without network. These systems have no systemd:
NO_SYSTEMD = {"alpine", "busybox", "devuan", "openwrt", "plamo", "slackware", "voidlinux"}


def _needs_nesting(alias: str) -> bool:
    return alias.split("/")[0].lower() not in NO_SYSTEMD


_images: tuple[float, list] = (0.0, [])
# shown when the image server cannot be asked
_FALLBACK = [("Ubuntu", "26.04", "ubuntu/26.04"), ("Ubuntu", "24.04", "ubuntu/24.04"), ("Debian", "13", "debian/13"),
             ("Debian", "12", "debian/12"), ("Alpine", "3.24", "alpine/3.24"), ("Fedora", "44", "fedora/44")]


def _load_images() -> list[dict]:
    req = urllib.request.Request(IMAGE_SERVER + "/streams/v1/images.json", headers={"User-Agent": "MyVirt"})
    with urllib.request.urlopen(req, timeout=20) as r:  # noqa: S310 – fixed https address
        products = json.loads(r.read(64 * 1024 * 1024))["products"]
    arch = {"x86_64": "amd64", "aarch64": "arm64"}.get(platform.machine(), "amd64")
    out = []
    for p in products.values():
        if p.get("arch") != arch or p.get("variant") not in ("default", "cloud") or not p.get("versions"):
            continue
        items = p["versions"][max(p["versions"])].get("items") or {}
        root = next((v for v in items.values() if v.get("ftype") in ("squashfs", "root.tar.xz")), None)
        aliases = [a.strip() for a in (p.get("aliases") or "").split(",") if a.strip()]
        # the shortest alias, preferring numbers: ubuntu/24.04 instead of ubuntu/noble/default
        aliases.sort(key=lambda a: (a.count("/"), not any(c.isdigit() for c in a), len(a)))
        if root and aliases and ALIAS_RE.match(aliases[0]):
            out.append({"os": p.get("os") or "?", "release": p.get("release_title") or p.get("release") or "",
                        "variant": p["variant"], "alias": aliases[0], "size": root.get("size"),
                        "nesting": _needs_nesting(aliases[0]), "install": ctsetup.offered(aliases[0])})
    def newest_first(x):  # 3.10 before 3.9, names like "edge" after the numbers
        num = re.match(r"\d+(\.\d+)*", (x["alias"].split("/") + [""])[1])
        ver = [int(n) for n in num.group().split(".")] if num else []
        return x["os"].lower(), x["variant"] != "default", not ver, [-n for n in ver]
    out.sort(key=lambda x: x["alias"], reverse=True)
    out.sort(key=newest_first)
    return out


@router.get("/images")
def images():
    """Container images of linuxcontainers.org (Ubuntu, Debian, Alpine, Fedora, …)."""
    global _images
    if time.time() - _images[0] > 86400:
        try:
            _images = (time.time(), _load_images())
        except Exception as e:  # noqa: BLE001 – offline etc.
            log.warning("image list: %s", e)
            if not _images[1]:
                return {"images": [{"os": o, "release": r, "variant": "default", "alias": a, "size": None,
                                    "nesting": _needs_nesting(a), "install": ctsetup.offered(a)}
                                   for o, r, a in _FALLBACK],
                        "warning": "The image server images.linuxcontainers.org did not answer – this is a short built-in list."}
    return {"images": _images[1], "warning": None}


# ================================================================== models

class ContainerCreate(BaseModel):
    name: str
    image: str
    description: str = Field("", max_length=2000)
    vcpus: int = Field(1, ge=1, le=512)
    memory_mb: int = Field(512, ge=64)
    disk_gb: int = Field(8, ge=1, le=100000)
    network: str = "network:default"
    password: str = Field("", max_length=200)
    ssh_key: str = Field("", max_length=8000)
    nesting: bool | None = None  # None: if the system needs it
    install: list[Literal["openssh", "wireguard", "htop", "nano"]] = Field(default_factory=list, max_length=10)
    root_login: bool = False  # SSH accepts root with the password
    autostart: bool = False
    start: bool = True


class ContainerUpdate(BaseModel):
    name: str | None = None
    description: str | None = Field(None, max_length=2000)
    vcpus: int | None = Field(None, ge=1, le=512)
    memory_mb: int | None = Field(None, ge=64)
    disk_gb: int | None = Field(None, ge=1, le=100000)
    nesting: bool | None = None
    autostart: bool | None = None


class NicBody(BaseModel):
    network: str


class CopyBody(BaseModel):
    name: str


class SnapshotCreate(BaseModel):
    name: str = ""
    description: str = Field("", max_length=500)


class Revert(BaseModel):
    save_current: bool = False


# ================================================================== list / create

@router.get("")
def list_containers():
    return {"available": available(), "reason": None if available() else NOT_AVAILABLE, "containers": summaries()}


@router.get("/storage")
def container_storage():
    """Space used by containers (one thin image file on the server)."""
    if not available():
        return None
    try:
        p = incus.call("GET", f"/1.0/storage-pools/{incus.POOL}")
        s = incus.call("GET", f"/1.0/storage-pools/{incus.POOL}/resources")["space"]
    except incus.IncusError:
        return None
    return {"driver": p["driver"], "total": s.get("total"), "used": s.get("used"), "path": p["config"].get("source", "")}


def _check_name(name: str) -> None:
    if not NAME_RE.match(name):
        raise HTTPException(400, "Container name: letters, digits and '-', starting with a letter (at most 63 characters)")
    if any(i["name"] == name for i in _all(0)):
        raise HTTPException(409, f"A container named '{name}' already exists")


def _nic_device(spec: str, dev: str) -> dict:
    return {"type": "nic", "nictype": "bridged", "parent": network.bridge_of(spec), "name": dev}


def _exec(name: str, command: list[str], env: dict, on_wait=None) -> int:
    op = incus.run("POST", f"/1.0/instances/{incus.q(name)}/exec",
                   {"command": command, "environment": env, "wait-for-websocket": False, "interactive": False,
                    "record-output": False}, on_wait)
    return ((op.get("metadata") or {}).get("return")) or 0


def _install(name: str, wanted: list[str], root_login: bool, task: tasks.Task) -> str:
    """Install programs in the running container. Returns the end of the task's message: the container
    itself is ready, so a program that cannot be installed is reported but is no error."""
    done, failed, login, why = [], [], not root_login, f"see {ctsetup.LOG} in the container"

    def step(what: str) -> bool:
        end = time.monotonic() + 900

        def tick(_op):
            if task.cancelled or time.monotonic() > end:
                raise TimeoutError
        return _exec(name, ["/bin/sh", "-c", ctsetup.SCRIPT, "sh", what], ctsetup.ENV, tick) == 0

    try:
        task.update(92, "Waiting for the container's network")
        if step("prepare"):
            for n, p in enumerate(wanted):
                task.update(94 + 5 * n / len(wanted), f"Installing {ctsetup.PROGRAMS[p]}")
                (done if step(p) else failed).append(p)
                if p == "openssh" and p in done and root_login:
                    login = step("root-login")
        else:
            why = "the container did not reach the package servers on the internet"
    except TimeoutError:
        why = "cancelled" if task.cancelled else "it took too long"
    except incus.IncusError as e:
        why = str(e)
    failed = [p for p in wanted if p not in done]
    names = lambda items: ", ".join(ctsetup.PROGRAMS[p] for p in items)  # noqa: E731
    return ((f" with {names(done)}" if done else "") + (f" (not installed: {names(failed)} – {why})" if failed else "")
            + ("" if login or "openssh" in failed else f" (root login with password could not be allowed – see {ctsetup.LOG} in the container)"))


def _put_ssh_key(name: str, keys: str) -> None:
    base = f"/1.0/instances/{incus.q(name)}/files?path="
    h = {"X-Incus-uid": "0", "X-Incus-gid": "0"}
    try:
        incus.call("POST", base + "/root/.ssh", b"", {**h, "X-Incus-type": "directory", "X-Incus-mode": "0700"})
    except incus.IncusError:
        pass  # exists already
    incus.call("POST", base + "/root/.ssh/authorized_keys", (keys.strip() + "\n").encode(),
               {**h, "X-Incus-type": "file", "X-Incus-mode": "0600", "Content-Type": "application/octet-stream"})


@router.post("")
def create_container(body: ContainerCreate):
    _require()
    _check_name(body.name)
    if not ALIAS_RE.match(body.image):
        raise HTTPException(400, "Choose an image")
    keys = [k.strip() for k in body.ssh_key.splitlines() if k.strip()]
    if any(not re.match(r"^(ssh-|ecdsa-|sk-)[a-z0-9@.-]+ [A-Za-z0-9+/=]+( .*)?$", k) for k in keys):
        raise HTTPException(400, "That is not an SSH public key (it starts with ssh-ed25519 or ssh-rsa)")
    if any(ord(c) < 32 for c in body.password):
        raise HTTPException(400, "The password contains invalid characters")
    programs = [p for p in ctsetup.PROGRAMS if p in body.install]
    if programs and not ctsetup.offered(body.image):
        raise HTTPException(400, "MyVirt cannot install programs in this system")
    if programs and body.network == "none":
        raise HTTPException(400, "Without a network the chosen programs cannot be installed")
    if body.root_login and not (body.password and "openssh" in programs):
        raise HTTPException(400, "Root login with password needs a root password and OpenSSH server")
    config = {"limits.cpu": str(body.vcpus), "limits.memory": f"{body.memory_mb}MiB",
              "boot.autostart": "true" if body.autostart else "false", "user.myvirt.created": str(int(time.time()))}
    if _needs_nesting(body.image) if body.nesting is None else body.nesting:
        config["security.nesting"] = "true"
    devs = {"root": {"type": "disk", "path": "/", "pool": incus.POOL, "size": f"{body.disk_gb}GiB"}}
    if body.network != "none":
        devs["eth0"] = _nic_device(body.network, "eth0")
    req = {"name": body.name, "type": "container", "description": body.description, "profiles": [], "config": config,
           "devices": devs, "source": {"type": "image", "mode": "pull", "server": IMAGE_SERVER,
                                       "protocol": "simplestreams", "alias": body.image}}

    def work(task: tasks.Task) -> str:
        def progress(op):
            if task.cancelled:
                raise RuntimeError("cancelled")
            text = (op.get("metadata") or {}).get("download_progress") or (op.get("metadata") or {}).get("create_instance_from_image_unpack_progress") or ""
            m = re.search(r"(\d+)%", text)
            task.update(float(m.group(1)) * 0.8 if m else None,
                        ("Downloading the image" if "download" in str(op.get("metadata")) else "Creating the container")
                        + (f" ({text.split(':', 1)[-1].strip()})" if text else ""))
        task.update(1, "Preparing")
        incus.run("POST", "/1.0/instances", req, on_wait=progress)
        _changed()
        try:
            if keys:
                _put_ssh_key(body.name, "\n".join(keys))
            network.sync_guests()
            warn = ""
            if body.start or body.password or programs:
                task.update(90, "Starting")
                incus.run("PUT", f"/1.0/instances/{incus.q(body.name)}/state", {"action": "start", "timeout": 60})
                if body.password:
                    rc = _exec(body.name, ["/bin/sh", "-c", "printf 'root:%s\\n' \"$MV_PW\" | chpasswd"],
                               {"MV_PW": body.password, "PATH": "/usr/sbin:/usr/bin:/sbin:/bin"})
                    warn = "" if rc == 0 else " (the root password could not be set)"
                if programs:
                    warn = _install(body.name, programs, body.root_login, task) + warn
                if not body.start:
                    incus.run("PUT", f"/1.0/instances/{incus.q(body.name)}/state", {"action": "stop", "timeout": 30, "force": True})
        finally:
            _changed()
        db.log_event("ct_created", name=body.name, detail=body.image)
        return f"Container {body.name} created{warn}"
    return {"task": tasks.start("container", f"Create container {body.name}", work), "name": body.name}


# ================================================================== single container

@router.get("/{cid}")
def get_container(cid: str):
    from . import metrics
    i = _find(cid)
    st, root = i.get("state") or {}, _devices(i).get("root") or {}
    disk = (st.get("disk") or {}).get("root") or {}
    return {**_summary(i), "image": i["config"].get("image.description") or "",
            "arch": i.get("architecture"), "created": i["config"].get("user.myvirt.created") or i.get("created_at"),
            "nesting": i["config"].get("security.nesting") == "true", "nics": _nics(i, _bridge_names()),
            "disk_gb": round(_mib(root.get("size")) / 1024) or None, "disk_used": disk.get("usage"),
            "processes": st.get("processes"), "snapshots": len(i.get("snapshots") or []),
            "stats": metrics.latest_vm.get(cid, {})}


def power_by_id(cid: str, action: str) -> None:
    i = _find(cid)
    want = {"start": ("start", False), "stop": ("stop", True), "shutdown": ("stop", False), "reboot": ("restart", False),
            "reset": ("restart", True), "pause": ("freeze", False), "resume": ("unfreeze", False)}.get(action)
    if not want:
        raise HTTPException(400, f"Unknown action '{action}'")
    if action == "start" and i["status"] == "Frozen":
        want = ("unfreeze", False)
    req = {"action": want[0], "force": want[1], "timeout": 120 if want == ("stop", False) else 60}
    try:
        op = incus.call("PUT", _url(i, "/state"), req)
        if action not in ("shutdown", "reboot"):
            incus.wait(op)  # a clean shutdown can take minutes – the page shows when it is done
        elif op.get("status_code") == 400:
            raise incus.IncusError(op.get("err") or "failed")
    finally:
        _changed()


@router.post("/{cid}/power/{action}")
def power(cid: str, action: str):
    power_by_id(cid, action)
    return {"ok": True}


def _put(i: dict, change) -> None:
    """Read the current settings, change them, write them back (guarded by the ETag of Incus)."""
    cur = incus.call("GET", _url(i))
    new = {k: cur[k] for k in ("architecture", "config", "devices", "ephemeral", "profiles", "description")}
    change(new)
    try:
        incus.run("PUT", _url(i), new)
    finally:
        _changed()


@router.put("/{cid}/config")
def update_container(cid: str, body: ContainerUpdate):
    i = _find(cid)
    rename = body.name is not None and body.name != i["name"]
    if rename:
        _check_name(body.name)
        if i["status"] != "Stopped":
            raise HTTPException(409, "Stop the container before renaming it")
    used = ((i.get("state") or {}).get("disk") or {}).get("root", {}).get("usage") or 0
    if body.disk_gb is not None and body.disk_gb * 1024 ** 3 < used:
        raise HTTPException(400, f"The container already uses {used / 1024 ** 3:.1f} GiB")

    def change(n):
        c = n["config"]
        if body.vcpus is not None:
            c["limits.cpu"] = str(body.vcpus)
        if body.memory_mb is not None:
            c["limits.memory"] = f"{body.memory_mb}MiB"
        if body.autostart is not None:
            c["boot.autostart"] = "true" if body.autostart else "false"
        if body.nesting is not None:
            c["security.nesting"] = "true" if body.nesting else "false"
        if body.description is not None:
            n["description"] = body.description
        if body.disk_gb is not None:
            n["devices"]["root"]["size"] = f"{body.disk_gb}GiB"
    _put(i, change)
    if rename:
        incus.run("POST", _url(i), {"name": body.name})
        _changed()
    note = "The change to nesting takes effect after a restart." if body.nesting is not None and i["status"] == "Running" \
        and body.nesting != (i["config"].get("security.nesting") == "true") else None
    return {"ok": True, "note": note}


@router.delete("/{cid}")
def delete_container(cid: str):
    i = _find(cid)
    try:
        if i["status"] != "Stopped":
            incus.run("PUT", _url(i, "/state"), {"action": "stop", "force": True, "timeout": 30})
        incus.run("DELETE", _url(i))
    finally:
        _changed()
    network.forget_guest(cid)
    db.log_event("ct_deleted", name=i["name"], uuid=cid)
    return {"ok": True}


@router.post("/{cid}/nics")
def add_nic(cid: str, body: NicBody):
    i = _find(cid)
    n = 0
    while f"eth{n}" in _devices(i):
        n += 1
    dev = _nic_device(body.network, f"eth{n}")
    _put(i, lambda x: x["devices"].update({f"eth{n}": dev}))
    network.sync_guests()
    return {"ok": True, "note": f"Added as eth{n}. Most images configure only eth0 automatically." if n else None}


@router.put("/{cid}/nics/{dev}")
def change_nic(cid: str, dev: str, body: NicBody):
    i = _find(cid)
    if _devices(i).get(dev, {}).get("type") != "nic":
        raise HTTPException(404, "Network card not found")
    parent = network.bridge_of(body.network)
    _put(i, lambda x: x["devices"][dev].update({"parent": parent}))
    network.sync_guests()
    return {"ok": True, "note": "Restart the container so that it asks for an address in the new network."
            if i["status"] == "Running" else None}


@router.delete("/{cid}/nics/{dev}")
def remove_nic(cid: str, dev: str):
    i = _find(cid)
    if _devices(i).get(dev, {}).get("type") != "nic":
        raise HTTPException(404, "Network card not found")
    _put(i, lambda x: x["devices"].pop(dev, None))
    network.sync_guests()
    return {"ok": True}


@router.post("/{cid}/clone")
def clone_container(cid: str, body: CopyBody):
    i = _find(cid)
    _check_name(body.name)

    def work(task):
        task.update(10, "Copying")
        incus.run("POST", "/1.0/instances", {"name": body.name, "source": {"type": "copy", "source": i["name"], "instance_only": True}},
                  on_wait=lambda _o: None)
        _changed()
        network.sync_guests()
        db.log_event("vm_cloned", name=body.name, detail=f"from {i['name']}")
        return f"Cloned {i['name']} -> {body.name}"
    return {"task": tasks.start("container", f"Clone {i['name']} to {body.name}", work)}


# ------------------------------------------------------------------ snapshots (same API as for VMs)

SNAP_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,62}$")


def _snaps(i: dict) -> list[dict]:
    return incus.call("GET", _url(i, "/snapshots?recursion=1")) or []


def _ts(s: str) -> float:
    import datetime
    try:
        return datetime.datetime.fromisoformat(re.sub(r"\.\d+", "", s).replace("Z", "+00:00")).timestamp()
    except ValueError:
        return 0


@router.get("/{cid}/snapshots")
def list_snapshots(cid: str):
    i = _find(cid)
    items = [{"name": s["name"].split("/")[-1], "description": s["config"].get("user.myvirt.note") or "",
              "created": _ts(s["created_at"]), "parent": None, "memory": False, "current": False} for s in _snaps(i)]
    items.sort(key=lambda s: -s["created"])
    return {"snapshots": items, "possible": True, "reason": None, "excluded": [], "memory": False}


def _new_snapshot(i: dict, name: str, note: str = "") -> str:
    # a snapshot has no description of its own, but it keeps the settings of the container
    if note != (incus.call("GET", _url(i))["config"].get("user.myvirt.note") or ""):
        incus.call("PATCH", _url(i), {"config": {"user.myvirt.note": note}})
    have = {s["name"].split("/")[-1] for s in _snaps(i)}
    base, n = name, 2
    while name in have:
        name, n = f"{base}-{n}", n + 1
    incus.run("POST", _url(i, "/snapshots"), {"name": name, "stateful": False})
    _changed()
    db.log_event("snapshot_created", name=i["name"], uuid=i["config"]["volatile.uuid"], detail=name)
    return name


@router.post("/{cid}/snapshots")
def create_snapshot(cid: str, body: SnapshotCreate):
    i = _find(cid)
    name = re.sub(r"\s+", "_", body.name.strip()) or time.strftime("%Y-%m-%d_%H-%M")
    if not SNAP_RE.match(name):
        raise HTTPException(400, "Snapshot name: letters, digits and . _ - (at most 63 characters)")
    if body.name.strip() and any(s["name"].split("/")[-1] == name for s in _snaps(i)):
        raise HTTPException(409, f"A snapshot named '{name}' already exists")

    def work(_t):
        made = _new_snapshot(i, name, body.description.strip())
        return f"Snapshot '{made}' created"
    return {"task": tasks.start("snapshot", f"Snapshot of {i['name']}", work)}


@router.post("/{cid}/snapshots/{name}/revert")
def revert_snapshot(cid: str, name: str, body: Revert):
    i = _find(cid)

    def work(_t):
        saved = _new_snapshot(i, f"before-{name}"[:55]) if body.save_current else ""
        incus.run("PUT", _url(i), {"restore": name})
        _changed()
        db.log_event("snapshot_reverted", name=i["name"], uuid=cid, detail=name)
        return f"{i['name']} is back at '{name}'" + (f"; the previous state is saved as '{saved}'" if saved else "")
    return {"task": tasks.start("snapshot", f"Go back to snapshot '{name}' of {i['name']}", work)}


@router.delete("/{cid}/snapshots/{name}")
def delete_snapshot(cid: str, name: str):
    i = _find(cid)

    def work(_t):
        incus.run("DELETE", _url(i, f"/snapshots/{incus.q(name)}"))
        _changed()
        db.log_event("snapshot_deleted", name=i["name"], uuid=cid, detail=name)
        return f"Snapshot '{name}' deleted"
    return {"task": tasks.start("snapshot", f"Delete snapshot '{name}' of {i['name']}", work)}


# ================================================================== terminal

_SHELL = ["/bin/sh", "-c", "cd /root 2>/dev/null; command -v bash >/dev/null && exec bash -l || exec sh -l"]


def _open_shell(cid: str, cols: int, rows: int) -> tuple[str, dict]:
    i = _find(cid)
    if i["status"] != "Running":
        raise HTTPException(409, "The container is not running")
    op = incus.call("POST", _url(i, "/exec"), {
        "command": _SHELL, "interactive": True, "wait-for-websocket": True, "width": cols, "height": rows,
        "environment": {"TERM": "xterm-256color", "HOME": "/root", "USER": "root", "LANG": "C.UTF-8",
                        "PATH": "/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin"}})
    return op["id"], op["metadata"]["fds"]


@ws_router.websocket("/api/containers/{cid}/terminal")
async def terminal(ws: WebSocket, cid: str, cols: int = 80, rows: int = 24):
    """Browser <-> root shell in the container. Binary messages are terminal data, text
    messages are {"cols": n, "rows": n} when the window changes."""
    from websockets.asyncio.client import unix_connect
    from websockets.exceptions import ConnectionClosed
    if not await run_in_threadpool(auth.websocket_user, ws):
        await ws.close(code=4401)
        return
    cols, rows = max(2, min(cols, 500)), max(2, min(rows, 300))
    await ws.accept()
    try:
        oid, fds = await run_in_threadpool(_open_shell, cid, cols, rows)
    except (HTTPException, incus.IncusError) as e:
        await ws.send_bytes(f"\r\n{getattr(e, 'detail', e)}\r\n".encode())
        await ws.close(code=4404)
        return
    url = f"ws://incus/1.0/operations/{oid}/websocket?secret="
    opts = {"max_size": None, "compression": None, "open_timeout": 15}
    try:
        async with unix_connect(incus.SOCKET, url + urllib.parse.quote(fds["0"]), **opts) as data, \
                unix_connect(incus.SOCKET, url + urllib.parse.quote(fds["control"]), **opts) as control:
            async def to_container():
                while True:
                    msg = await ws.receive()
                    if msg["type"] == "websocket.disconnect":
                        return
                    if msg.get("bytes"):
                        await data.send(msg["bytes"])
                    elif msg.get("text"):
                        size = json.loads(msg["text"])
                        await control.send(json.dumps({"command": "window-resize", "args": {
                            "width": str(max(2, min(int(size["cols"]), 500))), "height": str(max(2, min(int(size["rows"]), 300)))}}))

            async def to_browser():
                async for chunk in data:
                    if isinstance(chunk, str):  # empty text message = the shell ended
                        return
                    await ws.send_bytes(chunk)

            jobs = [asyncio.create_task(to_container()), asyncio.create_task(to_browser())]
            _done, rest = await asyncio.wait(jobs, return_when=asyncio.FIRST_COMPLETED)
            for t in rest:
                t.cancel()
            await asyncio.gather(*jobs, return_exceptions=True)
    except (WebSocketDisconnect, ConnectionClosed, OSError, ValueError, KeyError, TypeError) as e:
        log.info("terminal of %s closed: %s", cid, e)
    try:
        await ws.close()
    except (RuntimeError, WebSocketDisconnect):
        pass
