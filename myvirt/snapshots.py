"""Snapshots of VMs: the state of all disks (and of the memory, if the VM is running)
kept inside the QCOW2 images, so going back takes seconds."""
import logging
import re
import time
import xml.etree.ElementTree as ET

import libvirt
from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, Field

from . import agent, db, lv, tasks

log = logging.getLogger("myvirt.snapshots")
router = APIRouter(tags=["snapshots"])

NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,62}$")  # QEMU accepts nothing else
FIRMWARE_STORE = 10010000  # libvirt that can snapshot running UEFI VMs (Ubuntu 25.04 and newer)


class SnapshotCreate(BaseModel):
    name: str = ""
    description: str = Field("", max_length=500)


class Revert(BaseModel):
    save_current: bool = False


def _uefi(root: ET.Element) -> ET.Element | None:
    """The <nvram> element of a UEFI VM."""
    os_el = root.find("./os")
    if os_el is None:
        return None
    loader = os_el.find("./loader")
    if os_el.get("firmware") == "efi" or (loader is not None and loader.get("type") == "pflash"):
        nv = os_el.find("./nvram")
        return nv if nv is not None else ET.Element("nvram")
    return None


def prepare_firmware(dom) -> None:
    """Before a UEFI VM starts: store its firmware settings in the format that allows
    snapshots while it runs. Never prevents the start."""
    try:
        if lv.conn().getLibVersion() < FIRMWARE_STORE or not agent.available() or dom.isActive():
            return
        nv = _uefi(lv.xml(dom, inactive=True))
        if nv is not None and nv.get("format") != "qcow2":
            agent.call("nvram.prepare", uuid=dom.UUIDString())
    except (HTTPException, libvirt.libvirtError) as e:
        log.warning("firmware of %s not prepared for snapshots: %s", dom.name(), getattr(e, "detail", e))


def _disks(root: ET.Element) -> tuple[list[str], list[str]]:
    """(disks a snapshot covers, disks it cannot cover: raw images and physical disks)"""
    inside, outside = [], []
    for d in root.findall("./devices/disk"):
        if d.get("device") not in (None, "disk") or d.find("./source") is None:
            continue
        drv = d.find("./driver")
        fmt = drv.get("type") if drv is not None else "raw"
        (inside if fmt == "qcow2" and d.find("./source").get("file") else outside).append(d.find("./target").get("dev"))
    return inside, outside


def check(dom) -> dict:
    """Can this VM be snapshotted right now, and what will be missing?"""
    root = lv.xml(dom) if dom.isActive() else lv.xml(dom, inactive=True)
    inside, outside = _disks(root)
    reason = None
    if not inside:
        reason = "This VM has no QCOW2 disk – snapshots are stored inside QCOW2 images."
    elif dom.isActive():
        nv = _uefi(root)
        if root.findall("./devices/hostdev"):
            reason = "The VM uses passed-through devices, whose state cannot be saved. Shut it down to take a snapshot."
        elif outside:
            reason = f"Disk {', '.join(outside)} is not a QCOW2 image. Shut the VM down to take a snapshot of the other disks."
        elif nv is not None and lv.conn().getLibVersion() < FIRMWARE_STORE:
            reason = ("Running VMs with UEFI firmware can only be snapshotted on Ubuntu 25.04 and newer. "
                      "Shut the VM down first, then take the snapshot.")
        elif nv is not None and nv.get("format") != "qcow2":
            reason = "Shut this VM down and start it here once – after that, snapshots work while it is running."
    return {"possible": reason is None, "reason": reason, "excluded": outside, "memory": bool(dom.isActive())}


def _info(s, current: str | None) -> dict:
    root = ET.fromstring(s.getXMLDesc(0))
    return {"name": s.getName(), "description": root.findtext("./description") or "",
            "created": int(root.findtext("./creationTime") or 0), "parent": root.findtext("./parent/name"),
            "memory": (root.findtext("./state") or "") in ("running", "paused"), "current": s.getName() == current}


def _snapshot(dom, name: str):
    try:
        return dom.snapshotLookupByName(name, 0)
    except libvirt.libvirtError:
        raise HTTPException(404, f"The snapshot '{name}' does not exist any more") from None


def _create(dom, name: str, description: str) -> str:
    c = check(dom)
    if not c["possible"]:
        raise HTTPException(409, c["reason"])
    root = ET.Element("domainsnapshot")
    ET.SubElement(root, "name").text = name
    if description:
        ET.SubElement(root, "description").text = description
    disks = ET.SubElement(root, "disks")
    inside, outside = _disks(lv.xml(dom, inactive=not dom.isActive()))
    for d in inside:
        ET.SubElement(disks, "disk", name=d, snapshot="internal")
    for d in outside:
        ET.SubElement(disks, "disk", name=d, snapshot="no")
    dom.snapshotCreateXML(lv.tostring(root), 0)
    db.log_event("snapshot_created", name=dom.name(), uuid=dom.UUIDString(), detail=name)
    return name


def _free_name(dom, base: str) -> str:
    have = {s.getName() for s in dom.listAllSnapshots(0)}
    name, n = base, 2
    while name in have:
        name, n = f"{base}-{n}", n + 1
    return name


def _locked_task(uuid: str, kind: str, text: str, fn) -> dict:
    """Run fn(domain) as a task while no other change to the VM is possible."""
    def job(_task):
        lock = lv.vm_lock(uuid)
        if not lock.acquire(timeout=60):
            raise RuntimeError("Another change to this VM is still in progress – try again")
        try:
            return fn(lv.domain(uuid))
        except libvirt.libvirtError as e:
            raise RuntimeError(e.get_error_message()) from None
        finally:
            lock.release()
    return {"task": tasks.start(kind, text, job)}


@router.get("/{uuid}/snapshots")
def list_snapshots(uuid: str):
    dom = lv.domain(uuid)
    current = dom.snapshotCurrent(0).getName() if dom.hasCurrentSnapshot(0) else None
    items = [_info(s, current) for s in dom.listAllSnapshots(0)]
    items.sort(key=lambda s: -s["created"])
    return {"snapshots": items, **check(dom)}


@router.post("/{uuid}/snapshots")
def create_snapshot(uuid: str, body: SnapshotCreate):
    dom = lv.domain(uuid)
    name = re.sub(r"\s+", "_", body.name.strip()) or _free_name(dom, time.strftime("%Y-%m-%d_%H-%M"))
    if not NAME_RE.match(name):
        raise HTTPException(400, "Snapshot name: letters, digits and . _ - (at most 63 characters)")
    if any(s.getName() == name for s in dom.listAllSnapshots(0)):
        raise HTTPException(409, f"A snapshot named '{name}' already exists")
    c = check(dom)
    if not c["possible"]:
        raise HTTPException(409, c["reason"])
    return _locked_task(uuid, "snapshot", f"Snapshot of {dom.name()}",
                        lambda d: f"Snapshot '{_create(d, name, body.description.strip())}' created")


@router.post("/{uuid}/snapshots/{name}/revert")
def revert_snapshot(uuid: str, name: str, body: Revert):
    dom = lv.domain(uuid)
    _snapshot(dom, name)

    def fn(d):
        snap = _snapshot(d, name)
        saved = ""
        if body.save_current:
            saved = _create(d, _free_name(d, f"before-{name}"[:55]), f"Automatic, before going back to '{name}'")
        if d.isActive():
            d.destroy()  # the running state is thrown away anyway; libvirt would refuse some combinations
        d.revertToSnapshot(snap, 0)
        db.log_event("snapshot_reverted", name=d.name(), uuid=uuid, detail=name)
        return f"{d.name()} is back at '{name}'" + (f"; the previous state is saved as '{saved}'" if saved else "")
    return _locked_task(uuid, "snapshot", f"Go back to snapshot '{name}' of {dom.name()}", fn)


@router.delete("/{uuid}/snapshots/{name}")
def delete_snapshot(uuid: str, name: str):
    dom = lv.domain(uuid)
    _snapshot(dom, name)

    def fn(d):
        _snapshot(d, name).delete(0)
        db.log_event("snapshot_deleted", name=d.name(), uuid=uuid, detail=name)
        return f"Snapshot '{name}' deleted"
    return _locked_task(uuid, "snapshot", f"Delete snapshot '{name}' of {dom.name()}", fn)
