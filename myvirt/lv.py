"""Shared libvirt connection, event loop and small helpers."""
import logging
import threading
import xml.etree.ElementTree as ET

import libvirt
from fastapi import HTTPException

from . import config, db

log = logging.getLogger("myvirt.libvirt")

_lock = threading.RLock()
_conn: "libvirt.virConnect | None" = None
_loop_started = False

STATE_NAMES = {
    libvirt.VIR_DOMAIN_NOSTATE: "unknown",
    libvirt.VIR_DOMAIN_RUNNING: "running",
    libvirt.VIR_DOMAIN_BLOCKED: "running",
    libvirt.VIR_DOMAIN_PAUSED: "paused",
    libvirt.VIR_DOMAIN_SHUTDOWN: "shutting-down",
    libvirt.VIR_DOMAIN_SHUTOFF: "stopped",
    libvirt.VIR_DOMAIN_CRASHED: "crashed",
    libvirt.VIR_DOMAIN_PMSUSPENDED: "suspended",
}

_LIFECYCLE = {
    libvirt.VIR_DOMAIN_EVENT_DEFINED: "defined",
    libvirt.VIR_DOMAIN_EVENT_UNDEFINED: "undefined",
    libvirt.VIR_DOMAIN_EVENT_STARTED: "started",
    libvirt.VIR_DOMAIN_EVENT_SUSPENDED: "paused",
    libvirt.VIR_DOMAIN_EVENT_RESUMED: "resumed",
    libvirt.VIR_DOMAIN_EVENT_STOPPED: "stopped",
    libvirt.VIR_DOMAIN_EVENT_SHUTDOWN: "shutdown",
    libvirt.VIR_DOMAIN_EVENT_CRASHED: "crashed",
}
_STOP_DETAIL = {
    libvirt.VIR_DOMAIN_EVENT_STOPPED_SHUTDOWN: "guest shutdown",
    libvirt.VIR_DOMAIN_EVENT_STOPPED_DESTROYED: "forced off",
    libvirt.VIR_DOMAIN_EVENT_STOPPED_CRASHED: "crashed",
    libvirt.VIR_DOMAIN_EVENT_STOPPED_FAILED: "failed",
}
IOERROR_TEXT = "disk I/O error – the storage is probably full"
_SUSPEND_IOERROR = getattr(libvirt, "VIR_DOMAIN_EVENT_SUSPENDED_IOERROR", -1)
_PAUSED_IOERROR = getattr(libvirt, "VIR_DOMAIN_PAUSED_IOERROR", -1)


def _silence(_ctx, _err):  # libvirt prints every error to stderr otherwise
    pass


def _run_event_loop():
    while True:
        try:
            libvirt.virEventRunDefaultImpl()
        except Exception:  # pragma: no cover
            log.exception("libvirt event loop error")


def _on_lifecycle(_conn, dom, event, detail, _opaque):
    kind = _LIFECYCLE.get(event)
    if not kind or kind == "shutdown":  # "shutdown" is followed by "stopped"
        return
    text = ""
    if kind == "stopped":
        text = _STOP_DETAIL.get(detail, "")
    elif kind == "paused" and detail == _SUSPEND_IOERROR:
        text = IOERROR_TEXT
    try:
        db.log_event("vm_" + kind, name=dom.name(), uuid=dom.UUIDString(), detail=text)
    except Exception:
        log.exception("could not record event")


def start_event_loop() -> None:
    """libvirt needs its event implementation registered BEFORE the first
    connection is opened, otherwise that connection gets neither keepalive nor
    lifecycle events. conn() calls this too, so the order can't go wrong."""
    global _loop_started
    with _lock:
        if _loop_started:
            return
        libvirt.registerErrorHandler(_silence, None)
        libvirt.virEventRegisterDefaultImpl()
        threading.Thread(target=_run_event_loop, name="libvirt-events", daemon=True).start()
        _loop_started = True


def init() -> None:
    start_event_loop()
    conn()


def conn() -> "libvirt.virConnect":
    global _conn
    start_event_loop()
    with _lock:
        if _conn is not None:
            try:
                if _conn.isAlive():
                    return _conn
            except libvirt.libvirtError:
                pass
            try:
                _conn.close()
            except Exception:
                pass
            _conn = None
        try:
            c = libvirt.open(config.LIBVIRT_URI)
        except libvirt.libvirtError as e:
            raise HTTPException(503, f"Cannot connect to libvirt ({config.LIBVIRT_URI}): {e}")
        try:
            c.setKeepAlive(5, 3)
            c.domainEventRegisterAny(None, libvirt.VIR_DOMAIN_EVENT_ID_LIFECYCLE, _on_lifecycle, None)
        except libvirt.libvirtError:
            log.warning("could not register libvirt events")
        _conn = c
        return c


def domain(uuid: str) -> "libvirt.virDomain":
    try:
        return conn().lookupByUUIDString(uuid)
    except libvirt.libvirtError:
        raise HTTPException(404, "VM not found")


def state_name(dom) -> str:
    return STATE_NAMES.get(dom.state()[0], "unknown")


def state_reason(dom) -> str | None:
    """Human-readable explanation for states the user must act on."""
    state, reason = dom.state()[:2]
    if state == libvirt.VIR_DOMAIN_PAUSED and reason == _PAUSED_IOERROR:
        return "Paused because of a " + IOERROR_TEXT + ". Free up space, then resume the VM."
    return None


# ------------------------------------------------------------------ per-VM locks
# Hardware edits read the config, change it and write it back. Two of them at
# the same time would silently drop one change, so they run one after another.
_vm_locks: dict[str, threading.Lock] = {}
_vm_locks_guard = threading.Lock()


def vm_lock(uuid: str) -> threading.Lock:
    with _vm_locks_guard:
        return _vm_locks.setdefault(uuid.lower(), threading.Lock())


def is_active(dom) -> bool:
    return bool(dom.isActive())


def xml(dom, inactive: bool = False) -> ET.Element:
    flags = libvirt.VIR_DOMAIN_XML_INACTIVE if inactive else 0
    return ET.fromstring(dom.XMLDesc(flags))


def tostring(el: ET.Element) -> str:
    return ET.tostring(el, encoding="unicode")


def disk_paths_in_use(device: str | None = None) -> dict[str, list[str]]:
    """Map of file path -> names of VMs that reference it.

    Looks at the saved config AND, for running VMs, the live config: a disk
    whose hot-unplug the guest has not completed yet is gone from the saved
    config but still open in QEMU. device='disk' or 'cdrom' limits the search."""
    used: dict[str, list[str]] = {}
    for d in conn().listAllDomains(0):
        try:
            name = d.name()
            docs = [d.XMLDesc(libvirt.VIR_DOMAIN_XML_INACTIVE)]
            if d.isActive():
                docs.append(d.XMLDesc(0))
        except libvirt.libvirtError:
            continue  # domain vanished while listing
        paths: set[str] = set()
        for doc in docs:
            for disk in ET.fromstring(doc).findall("./devices/disk"):
                if device and disk.get("device") != device:
                    continue
                src = disk.find("./source")
                p = (src.get("file") or src.get("dev")) if src is not None else None
                if p:
                    paths.add(p)
        for p in paths:
            used.setdefault(p, []).append(name)
    return used
