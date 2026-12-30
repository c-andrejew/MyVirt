"""Virtual machine API: list/create/delete, power, hardware and options."""
import copy
import functools
import logging
import os
import re
import threading
import time
import xml.etree.ElementTree as ET
from typing import Literal

import libvirt
from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, Field

from . import config, db, devices, isos, lv, metrics, network, snapshots, storage, tasks, xmlgen

router = APIRouter(prefix="/api/vms", tags=["vms"])
router.include_router(snapshots.router)
log = logging.getLogger("myvirt.vms")

NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,62}$")
MAC_RE = re.compile(r"^([0-9a-f]{2}:){5}[0-9a-f]{2}$")
PCI_RE = re.compile(r"^[0-9a-f]{4}:[0-9a-f]{2}:[0-9a-f]{2}\.[0-7]$")
HEX4_RE = re.compile(r"^(0x)?[0-9a-fA-F]{4}$")
GiB = 1024 ** 3
NS = {"m": config.XML_NS}
LOCK_TIMEOUT = 60

OsType = Literal["linux", "windows", "windows11", "other"]

# libvirt memory units -> bytes (upper-case 'KB'/'MB'/... are decimal units)
_UNITS = {"b": 1, "bytes": 1, "k": 1024, "kib": 1024, "kb": 1000, "m": 1024 ** 2, "mib": 1024 ** 2,
          "mb": 1000 ** 2, "g": 1024 ** 3, "gib": 1024 ** 3, "gb": 1000 ** 3, "t": 1024 ** 4,
          "tib": 1024 ** 4, "tb": 1000 ** 4}

# Errors that mean "this device can't be hot-plugged" – only then is it right to
# save the change for the next start instead of failing.
_HOTPLUG_UNSUPPORTED = {getattr(libvirt, n) for n in (
    "VIR_ERR_OPERATION_UNSUPPORTED", "VIR_ERR_CONFIG_UNSUPPORTED",
    "VIR_ERR_ARGUMENT_UNSUPPORTED", "VIR_ERR_NO_SUPPORT") if hasattr(libvirt, n)}
_HOTPLUG_PHRASES = ("hotplug", "hot plug", "hot-plug", "hotunplug", "no more available pci")


# ================================================================== helpers

def _check_name(name: str) -> None:
    if not NAME_RE.match(name):
        raise HTTPException(400, "Name may contain letters, digits, '.', '_' and '-' "
                                 "(max 63 chars, must start with a letter or digit)")


def _name_free(name: str) -> None:
    try:
        lv.conn().lookupByName(name)
    except libvirt.libvirtError:
        return
    raise HTTPException(409, f"A VM named '{name}' already exists")


def _locked(fn):
    """Serialise changes to one VM (read-modify-write of its config)."""
    @functools.wraps(fn)
    def wrapper(*args, **kwargs):
        lock = lv.vm_lock(kwargs["uuid"])
        if not lock.acquire(timeout=LOCK_TIMEOUT):
            raise HTTPException(409, "Another change to this VM is still in progress – try again")
        try:
            return fn(*args, **kwargs)
        finally:
            lock.release()
    return wrapper


def _meta(root: ET.Element, key: str) -> str | None:
    el = root.find(f"./metadata/m:info/m:{key}", NS)
    return el.text if el is not None else None


def _set_meta(root: ET.Element, key: str, value: str) -> None:
    md = root.find("./metadata")
    if md is None:
        md = ET.SubElement(root, "metadata")
    info = md.find("./m:info", NS)
    if info is None:
        info = ET.SubElement(md, f"{{{config.XML_NS}}}info")
    el = info.find(f"./m:{key}", NS)
    if el is None:
        el = ET.SubElement(info, f"{{{config.XML_NS}}}{key}")
    el.text = value


def _mem_mib(el: ET.Element | None) -> int:
    if el is None or not el.text:
        return 0
    unit = (el.get("unit") or "KiB").lower()
    return int(int(el.text) * _UNITS.get(unit, 1024) // (1024 ** 2))


def _firmware(root: ET.Element) -> str:
    os_el = root.find("./os")
    if os_el is None:
        return "bios"
    loader = os_el.find("./loader")
    efi = os_el.get("firmware") == "efi" or (loader is not None and loader.get("type") == "pflash")
    if not efi:
        return "bios"
    feats = {f.get("name"): f.get("enabled") for f in os_el.findall("./firmware/feature")}
    if feats:
        # Secure Boot is enforced only with enrolled keys. loader secure="yes" alone just
        # means SMM-protected flash, which libvirt sets for every Secure-Boot-capable build.
        secure = feats.get("enrolled-keys") == "yes" or (
            "enrolled-keys" not in feats and feats.get("secure-boot") == "yes")
    else:
        secure = loader is not None and loader.get("secure") == "yes"
    return "uefi-secure" if secure else "uefi"


_UNUSABLE_FW = re.compile(r"amdsev|inteltdx|tdx", re.I)


def repair_firmware() -> list[str]:
    """MyVirt < 1.3.2 asked libvirt for UEFI with "secure-boot=no", which on Ubuntu
    selects OVMF.amdsev.fd – AppArmor refuses it and the VM cannot start ("cannot load
    AppArmor profile"). Let libvirt pick the firmware again with the request VMs get
    now (no enrolled keys). Only touches VMs without AMD SEV / Intel TDX configured.
    Returns the names of the repaired VMs."""
    fixed = []
    for dom in lv.conn().listAllDomains(0):
        try:
            root = lv.xml(dom, inactive=True)
            os_el = root.find("./os")
            loader = os_el.find("./loader") if os_el is not None else None
            if loader is None or root.find("./launchSecurity") is not None:
                continue
            if not (loader.get("stateless") == "yes" or _UNUSABLE_FW.search(loader.text or "")):
                continue
            for el in os_el.findall("./loader") + os_el.findall("./nvram"):
                os_el.remove(el)
            os_el.set("firmware", "efi")
            fw = os_el.find("./firmware")
            if fw is None:
                fw = ET.Element("firmware")
                os_el.insert(1, fw)
            for f in fw.findall("./feature"):
                if f.get("name") == "secure-boot" and f.get("enabled") == "no":
                    fw.remove(f)
            if not any(f.get("name") == "enrolled-keys" for f in fw.findall("./feature")):
                ET.SubElement(fw, "feature", enabled="no", name="enrolled-keys")
            _redefine(root)
            fixed.append(dom.name())
            db.log_event("vm_firmware_repaired", name=dom.name(),
                         detail=f"replaced unusable UEFI firmware {loader.text}")
        except libvirt.libvirtError as e:
            log.warning("firmware repair of %s failed: %s", dom.name(), e)
    return fixed


def _hotplug_unsupported(e: libvirt.libvirtError) -> bool:
    if e.get_error_code() in _HOTPLUG_UNSUPPORTED:
        return True
    msg = (e.get_error_message() or "").lower()
    return any(p in msg for p in _HOTPLUG_PHRASES)


def _apply(dom, op: str, xml: str, live: bool = True) -> dict:
    """attach/detach/update a device on config and, when possible, live.

    Detach falls back to config-only on any live error (the device simply leaves
    at the next restart). Attach/update fall back only when the device type
    can't be hot-plugged; any other error (missing bridge, IOMMU group not
    viable, permissions …) is reported now instead of breaking the next start."""
    fn = {"attach": dom.attachDeviceFlags, "detach": dom.detachDeviceFlags,
          "update": dom.updateDeviceFlags}[op]
    active = bool(dom.isActive())
    if active and live:
        try:
            fn(xml, libvirt.VIR_DOMAIN_AFFECT_CONFIG | libvirt.VIR_DOMAIN_AFFECT_LIVE)
            return {"ok": True, "pending_restart": False}
        except libvirt.libvirtError as e:
            if op != "detach" and not _hotplug_unsupported(e):
                raise
    fn(xml, libvirt.VIR_DOMAIN_AFFECT_CONFIG)
    return {"ok": True, "pending_restart": active}


def _redefine(root: ET.Element) -> None:
    lv.conn().defineXML(lv.tostring(root))


def _find_disk(root: ET.Element, target: str) -> ET.Element:
    for d in root.findall("./devices/disk"):
        t = d.find("./target")
        if t is not None and t.get("dev") == target:
            return d
    raise HTTPException(404, f"Disk '{target}' not found")


def _all_targets(dom) -> set[str]:
    used = xmlgen.used_targets(lv.xml(dom, inactive=True))
    if dom.isActive():
        used |= xmlgen.used_targets(lv.xml(dom))
    return used


def _uptime(dom) -> float | None:
    if not dom.isActive():
        return None
    started = metrics.vm_started_at(dom.name(), dom.UUIDString())
    return time.time() - started if started else None


def _hostdev_key(h: ET.Element) -> str:
    if h.get("type") == "usb":
        v, p = h.find("./source/vendor"), h.find("./source/product")
        if v is not None and p is not None:
            return f"usb:{int(v.get('id'), 16):04x}:{int(p.get('id'), 16):04x}"
    a = h.find("./source/address")
    if h.get("type") == "pci" and a is not None:
        return "pci:" + ":".join(str(int(a.get(k), 16)) for k in ("domain", "bus", "slot", "function"))
    return "other"


def _signature(root: ET.Element) -> tuple:
    """Fingerprint of the config-relevant hardware, used to detect pending changes."""
    disks = []
    for d in root.findall("./devices/disk"):
        t = d.find("./target")
        disks.append((t.get("dev") if t is not None else "", d.get("device") or ""))
    macs = sorted(m.get("address", "") for m in root.findall("./devices/interface/mac"))
    hostdevs = sorted(_hostdev_key(h) for h in root.findall("./devices/hostdev"))
    return (_mem_mib(root.find("./memory")), (root.findtext("./vcpu") or "").strip(),
            sorted(disks), macs, hostdevs)


# ------------------------------------------------------------------ guest IPs
# Asking the guest agent can block for seconds when it hangs (e.g. Windows
# updating). The VM page polls every 5 s, so results are cached and at most one
# query per VM runs at a time.
_IP_TTL, _IP_TTL_EMPTY = 30, 10
_ip_cache: dict[str, tuple[float, list]] = {}
_ip_busy: set[str] = set()
_ip_lock = threading.Lock()


def _agent_connected(live: ET.Element) -> bool:
    for ch in live.findall("./devices/channel"):
        t = ch.find("./target")
        if t is not None and t.get("name") == "org.qemu.guest_agent.0":
            return t.get("state", "connected") == "connected"
    return False


def _query_ips(dom, use_agent: bool) -> list[dict]:
    sources = ([libvirt.VIR_DOMAIN_INTERFACE_ADDRESSES_SRC_AGENT] if use_agent else []) + \
        [libvirt.VIR_DOMAIN_INTERFACE_ADDRESSES_SRC_LEASE]
    for src in sources:
        try:
            ifaces = dom.interfaceAddresses(src, 0)
        except libvirt.libvirtError:
            continue
        ips = []
        for name, val in (ifaces or {}).items():
            if name == "lo":
                continue
            addrs = [a["addr"] for a in (val.get("addrs") or [])
                     if not a["addr"].startswith(("127.", "::1", "fe80"))]
            if addrs:
                ips.append({"name": name, "mac": val.get("hwaddr"), "addrs": addrs})
        if ips:
            return ips
    return []


def _guest_ips(dom, uuid: str, live: ET.Element) -> list[dict]:
    now = time.time()
    with _ip_lock:
        hit = _ip_cache.get(uuid)
        if hit and now - hit[0] < (_IP_TTL if hit[1] else _IP_TTL_EMPTY):
            return hit[1]
        if uuid in _ip_busy:
            return hit[1] if hit else []
        _ip_busy.add(uuid)
    try:
        ips = _query_ips(dom, _agent_connected(live))
        with _ip_lock:
            _ip_cache[uuid] = (time.time(), ips)
        return ips
    finally:
        with _ip_lock:
            _ip_busy.discard(uuid)


# ================================================================== summaries

def vm_summary(dom) -> dict:
    root = lv.xml(dom, inactive=True)
    uuid = dom.UUIDString()
    stats = metrics.latest_vm.get(uuid, {})
    return {
        "uuid": uuid,
        "name": dom.name(),
        "type": "vm",
        "state": lv.state_name(dom),
        "state_reason": lv.state_reason(dom),
        "autostart": bool(dom.autostart()),
        "vcpus": int(root.findtext("./vcpu") or 1),
        "memory_mb": _mem_mib(root.find("./memory")),
        "os_type": _meta(root, "os_type") or "other",
        "description": root.findtext("./description") or "",
        "uptime": _uptime(dom),
        "cpu": stats.get("cpu"),
        "mem_used": stats.get("mem_used"),
        "mem_total": stats.get("mem_total"),
    }


def list_vms() -> list[dict]:
    out = []
    for dom in lv.conn().listAllDomains(0):
        try:
            out.append(vm_summary(dom))
        except libvirt.libvirtError:
            continue  # domain vanished while listing
    out.sort(key=lambda v: v["name"].lower())
    return out


def _disk_detail(d: ET.Element, dom, active: bool) -> dict:
    t = d.find("./target")
    src = d.find("./source")
    drv = d.find("./driver")
    boot = d.find("./boot")
    path = (src.get("file") or src.get("dev")) if src is not None else None
    cap = alloc = None
    pool_name = None
    if path:
        vol = storage.volume_by_path(path)
        if vol is not None:
            try:
                _, cap, alloc = vol.info()
                pool_name = vol.storagePoolLookupByVolume().name()
            except libvirt.libvirtError:
                pass
        if src.get("dev"):
            try:
                with open(f"/sys/class/block/{os.path.basename(os.path.realpath(path))}/size") as f:
                    cap = int(f.read()) * 512
            except (OSError, ValueError):
                pass
        elif cap is None and active and d.get("device") == "disk":
            try:
                cap, alloc, _ = dom.blockInfo(t.get("dev"))
            except libvirt.libvirtError:
                pass
    return {
        "target": t.get("dev") if t is not None else None,
        "bus": t.get("bus") if t is not None else None,
        "device": d.get("device"),
        "path": path,
        "physical": d.get("type") == "block",
        "present": not (src is not None and src.get("dev")) or os.path.exists(src.get("dev")),
        "format": drv.get("type") if drv is not None else None,
        "capacity": cap,
        "allocation": alloc,
        "pool": pool_name,
        "boot_order": int(boot.get("order")) if boot is not None else None,
    }


def vm_detail(dom) -> dict:
    root = lv.xml(dom, inactive=True)
    uuid = dom.UUIDString()
    active = bool(dom.isActive())
    live = lv.xml(dom) if active else None
    info = vm_summary(dom)

    disks = [_disk_detail(d, dom, active) for d in root.findall("./devices/disk")]

    live_tap = {}
    if live is not None:
        for i in live.findall("./devices/interface"):
            m = i.find("./mac")
            tgt = i.find("./target")
            if m is not None and tgt is not None:
                live_tap[m.get("address")] = tgt.get("dev")
    nics = []
    for i in root.findall("./devices/interface"):
        src = i.find("./source")
        model = i.find("./model")
        boot = i.find("./boot")
        mac = i.find("./mac").get("address") if i.find("./mac") is not None else ""
        source = ""
        if src is not None:
            source = src.get("network") or src.get("bridge") or src.get("dev") or ""
        nics.append({
            "mac": mac, "type": i.get("type"), "source": source,
            "model": model.get("type") if model is not None else "",
            "boot_order": int(boot.get("order")) if boot is not None else None,
            "tap": live_tap.get(mac),
        })

    host_usb = {d["id"]: d for d in devices.usb_devices()}
    usb, pci = [], []
    for h in root.findall("./devices/hostdev"):
        if h.get("type") == "usb":
            v, p = h.find("./source/vendor"), h.find("./source/product")
            if v is None or p is None:
                continue
            key = f"{int(v.get('id'), 16):04x}:{int(p.get('id'), 16):04x}"
            hd = host_usb.get(key)
            usb.append({"id": key, "name": hd["name"] if hd else "(not connected)",
                        "manufacturer": hd["manufacturer"] if hd else "",
                        "present": hd is not None,
                        "by_address": h.find("./source/address") is not None})
        elif h.get("type") == "pci":
            a = h.find("./source/address")
            if a is None:
                continue
            addr = "%04x:%02x:%02x.%x" % tuple(int(a.get(k), 16) for k in
                                              ("domain", "bus", "slot", "function"))
            pci.append({"address": addr})

    vnc_port = None
    if live is not None:
        g = live.find("./devices/graphics[@type='vnc']")
        if g is not None and g.get("port") and g.get("port") != "-1":
            vnc_port = int(g.get("port"))

    if live is not None and lv.state_name(dom) == "running":
        ips = _guest_ips(dom, uuid, live)
    else:
        ips = []
        with _ip_lock:
            _ip_cache.pop(uuid, None)

    created = _meta(root, "created")
    info.update({
        "firmware": _firmware(root),
        "machine": (root.find("./os/type").get("machine") if root.find("./os/type") is not None else ""),
        "tpm": root.find("./devices/tpm") is not None,
        "snapshots": dom.snapshotNum(0),
        "created": float(created) if created else None,
        "disks": disks,
        "nics": nics,
        "usb": usb,
        "pci": pci,
        "vnc_port": vnc_port,
        "ips": ips,
        "pending_restart": bool(live is not None and _signature(live) != _signature(root)),
        "stats": metrics.latest_vm.get(uuid, {}),
    })
    return info


# ================================================================== models

class VMCreate(BaseModel):
    name: str
    description: str = ""
    os_type: OsType = "linux"
    firmware: Literal["bios", "uefi", "uefi-secure"] = "bios"
    vcpus: int = Field(2, ge=1, le=512)
    memory_mb: int = Field(2048, ge=128)
    disk_gb: float = Field(32, ge=0)
    disk_pool: str = config.IMAGE_POOL
    disk_bus: Literal["virtio", "sata", "scsi"] = "virtio"
    existing_disk: str | None = None
    physical_disk: str | None = None  # permanent name of a whole disk of the server
    iso: str | None = None
    driver_iso: str | None = None
    network: str = "network:default"
    nic_model: Literal["virtio", "e1000e", "e1000", "rtl8139"] = "virtio"
    autostart: bool = False
    start: bool = True


class ConfigUpdate(BaseModel):
    name: str | None = None
    description: str | None = None
    os_type: OsType | None = None
    vcpus: int | None = Field(None, ge=1, le=512)
    memory_mb: int | None = Field(None, ge=128)
    autostart: bool | None = None


class BootOrder(BaseModel):
    order: list[str]  # "disk:vda", "net:52:54:00:..."


class DiskAdd(BaseModel):
    size_gb: float | None = Field(None, gt=0)
    pool: str = config.IMAGE_POOL
    bus: Literal["virtio", "sata", "scsi"] = "virtio"
    existing: str | None = None


class PhysicalDiskAdd(BaseModel):
    disk: str
    bus: Literal["virtio", "sata", "scsi"] = "virtio"


class DiskResize(BaseModel):
    size_gb: float = Field(gt=0)


class CdromSet(BaseModel):
    iso: str | None = None


class NicAdd(BaseModel):
    network: str = "network:default"
    model: Literal["virtio", "e1000e", "e1000", "rtl8139"] = "virtio"


class NicSet(BaseModel):
    network: str


class UsbAdd(BaseModel):
    vendor: str
    product: str
    bus: int | None = None
    device: int | None = None


class PciAdd(BaseModel):
    address: str
    force: bool = False  # pass a device the host itself uses (after a warning)


class CloneBody(BaseModel):
    name: str


# ================================================================== list / create

@router.get("")
def get_vms():
    return list_vms()


@router.post("")
def create_vm(body: VMCreate):
    _check_name(body.name)
    c = lv.conn()
    _name_free(body.name)
    if body.network != "none":
        network.validate_spec(body.network)

    iso = isos.iso_path(body.iso)
    driver_iso = isos.iso_path(body.driver_iso)
    note = None
    disks = []
    with storage.provisional_volumes() as prov:
        if body.existing_disk:
            vol = storage.volume_by_path(body.existing_disk)
            if vol is None:
                raise HTTPException(400, "Existing disk must be a volume in a storage pool")
            if lv.disk_paths_in_use().get(body.existing_disk):
                raise HTTPException(409, "That disk is already used by another VM")
            fmt = "qcow2"
            f = ET.fromstring(vol.XMLDesc(0)).find("./target/format")
            if f is not None:
                fmt = f.get("type")
            disks.append({"path": body.existing_disk, "bus": body.disk_bus, "fmt": fmt})
        elif body.physical_disk:
            pd = devices.find_disk(body.physical_disk)
            disks.append({"disk_id": pd["id"], "serial": pd["serial"], "bus": body.disk_bus})
        elif body.disk_gb > 0:
            size = int(body.disk_gb * GiB)
            note = storage.thin_warning(body.disk_pool, size)
            vname = storage.unique_volume_name(body.disk_pool, body.name)
            path = prov.create(body.disk_pool, vname, size)
            disks.append({"path": path, "bus": body.disk_bus, "fmt": "qcow2"})

        cdroms: list[str | None] = [iso] if iso else [None]
        if driver_iso:
            cdroms.append(driver_iso)
        nics = [] if body.network == "none" else [{"network": body.network, "model": body.nic_model}]
        xml = xmlgen.domain_xml(name=body.name, vcpus=body.vcpus, memory_mb=body.memory_mb,
                                os_type=body.os_type, firmware=body.firmware, disks=disks,
                                cdroms=cdroms, nics=nics, description=body.description)
        dom = c.defineXML(xml)

    if body.autostart:
        dom.setAutostart(1)
    result = {"uuid": dom.UUIDString(), "name": dom.name(), "started": False, "note": note}
    if body.start:
        snapshots.prepare_firmware(dom)
        try:
            dom.create()
            result["started"] = True
        except libvirt.libvirtError as e:
            result["warning"] = f"VM created but could not be started: {e.get_error_message()}"
    return result


# ================================================================== single VM

@router.get("/{uuid}")
def get_vm(uuid: str):
    return vm_detail(lv.domain(uuid))


@router.post("/{uuid}/power/{action}")
def power(uuid: str, action: str):
    dom = lv.domain(uuid)
    ops = {
        "start": lambda: dom.create(),
        "shutdown": lambda: dom.shutdown(),
        "reboot": lambda: dom.reboot(0),
        "stop": lambda: dom.destroy(),
        "reset": lambda: dom.reset(0),
        "pause": lambda: dom.suspend(),
        "resume": lambda: dom.resume(),
    }
    if action not in ops:
        raise HTTPException(400, f"Unknown action '{action}'")
    if action == "start":
        snapshots.prepare_firmware(dom)
    try:
        ops[action]()
    except libvirt.libvirtError as e:
        if action == "start" and 'Failed to get "write" lock' in (e.get_error_message() or ""):
            raise HTTPException(409, "The VM's disk is being read by a backup or copy – try again when it is finished "
                                     "(see Tasks)") from None
        raise
    return {"ok": True, "state": lv.state_name(dom)}


@router.delete("/{uuid}")
@_locked
def delete_vm(uuid: str, delete_disks: bool = True):
    dom = lv.domain(uuid)
    name = dom.name()
    root = lv.xml(dom, inactive=True)
    disk_paths = [s.get("file") for s in root.findall("./devices/disk[@device='disk']/source")
                  if s.get("file")]
    if dom.isActive():
        dom.destroy()
    flags = 0
    for f in ("VIR_DOMAIN_UNDEFINE_MANAGED_SAVE", "VIR_DOMAIN_UNDEFINE_SNAPSHOTS_METADATA",
              "VIR_DOMAIN_UNDEFINE_NVRAM", "VIR_DOMAIN_UNDEFINE_CHECKPOINTS_METADATA",
              "VIR_DOMAIN_UNDEFINE_TPM"):
        flags |= getattr(libvirt, f, 0)
    dom.undefineFlags(flags)
    deleted, kept = [], []
    if delete_disks:
        in_use = lv.disk_paths_in_use()
        for p in disk_paths:
            if in_use.get(p):
                kept.append(p)
                continue
            try:
                if storage.delete_volume_path(p):
                    deleted.append(p)
                else:
                    kept.append(p)
            except libvirt.libvirtError:
                kept.append(p)
    network.forget_guest(uuid)
    db.log_event("vm_deleted", name=name, uuid=uuid,
                 detail=f"disks deleted: {len(deleted)}" if delete_disks else "disks kept")
    return {"ok": True, "deleted_disks": deleted, "kept_disks": kept}


@router.put("/{uuid}/config")
@_locked
def update_config(uuid: str, body: ConfigUpdate):
    dom = lv.domain(uuid)
    # Validate everything first, so a rejected change never leaves the rest half-applied.
    rename = body.name is not None and body.name != dom.name()
    if rename:
        _check_name(body.name)
        if dom.isActive():
            raise HTTPException(409, "Stop the VM before renaming it")
        _name_free(body.name)
        if dom.snapshotNum(0):
            raise HTTPException(409, "A VM with snapshots cannot be renamed – delete its snapshots first")
        dom.rename(body.name, 0)
        dom = lv.domain(uuid)

    root = lv.xml(dom, inactive=True)
    changed = False
    if body.vcpus is not None:
        v = root.find("./vcpu")
        v.text = str(body.vcpus)
        v.attrib.pop("current", None)
        changed = True
    if body.memory_mb is not None:
        for tag in ("memory", "currentMemory"):
            el = root.find(f"./{tag}")
            if el is None:
                el = ET.SubElement(root, tag)
            el.text = str(body.memory_mb)
            el.set("unit", "MiB")
        changed = True
    if body.description is not None:
        el = root.find("./description")
        if el is None:
            el = ET.Element("description")
            root.insert(2, el)
        el.text = body.description
        changed = True
    if body.os_type is not None:
        _set_meta(root, "os_type", body.os_type)
        changed = True
    if changed:
        _redefine(root)
        dom = lv.domain(uuid)
    if body.autostart is not None:
        dom.setAutostart(1 if body.autostart else 0)
    return {"ok": True, "pending_restart": bool(dom.isActive() and
                                                (body.vcpus is not None or body.memory_mb is not None))}


@router.put("/{uuid}/boot")
@_locked
def set_boot_order(uuid: str, body: BootOrder):
    if not body.order:
        raise HTTPException(400, "Select at least one boot device")
    if len(set(body.order)) != len(body.order):
        raise HTTPException(400, "Each boot device may appear only once")
    dom = lv.domain(uuid)
    root = lv.xml(dom, inactive=True)
    os_el = root.find("./os")
    if os_el is not None:
        for b in os_el.findall("./boot"):
            os_el.remove(b)
    devs = {}
    for d in root.findall("./devices/disk"):
        t = d.find("./target")
        if t is not None:
            devs[f"disk:{t.get('dev')}"] = d
    for i in root.findall("./devices/interface"):
        m = i.find("./mac")
        if m is not None:
            devs[f"net:{m.get('address')}"] = i
    for h in root.findall("./devices/hostdev"):
        for b in h.findall("./boot"):
            h.remove(b)
    for el in devs.values():
        for b in el.findall("./boot"):
            el.remove(b)
    order = 1
    for key in body.order:
        el = devs.get(key)
        if el is None:
            raise HTTPException(400, f"Unknown boot device '{key}'")
        b = ET.SubElement(el, "boot")
        b.set("order", str(order))
        order += 1
    _redefine(root)
    return {"ok": True, "pending_restart": bool(dom.isActive())}


# ------------------------------------------------------------------ disks

@router.post("/{uuid}/disks")
@_locked
def add_disk(uuid: str, body: DiskAdd):
    dom = lv.domain(uuid)
    root = lv.xml(dom, inactive=True)
    note = None
    with storage.provisional_volumes() as prov:
        if body.existing:
            vol = storage.volume_by_path(body.existing)
            if vol is None:
                raise HTTPException(400, "Volume not found in any storage pool")
            if lv.disk_paths_in_use().get(body.existing):
                raise HTTPException(409, "Volume is already attached to a VM")
            f = ET.fromstring(vol.XMLDesc(0)).find("./target/format")
            path, fmt = body.existing, (f.get("type") if f is not None else "raw")
        elif body.size_gb:
            size = int(body.size_gb * GiB)
            note = storage.thin_warning(body.pool, size)
            vname = storage.unique_volume_name(body.pool, dom.name())
            path, fmt = prov.create(body.pool, vname, size), "qcow2"
        else:
            raise HTTPException(400, "Give either size_gb or existing")
        if body.bus == "scsi" and root.find("./devices/controller[@type='scsi']") is None:
            _apply(dom, "attach", "<controller type='scsi' model='virtio-scsi'/>")
        target = xmlgen.next_target(body.bus, _all_targets(dom))
        res = _apply(dom, "attach", lv.tostring(xmlgen.disk_xml(path, target, body.bus, fmt)),
                     live=body.bus != "sata")
    res["target"] = target
    if note:
        res["note"] = note
    return res


@router.post("/{uuid}/physical-disks")
@_locked
def add_physical_disk(uuid: str, body: PhysicalDiskAdd):
    """Hand a whole SATA/SAS/USB/NVMe disk of the server to the VM."""
    dom = lv.domain(uuid)
    d = devices.find_disk(body.disk)
    root = lv.xml(dom, inactive=True)
    if body.bus == "scsi" and root.find("./devices/controller[@type='scsi']") is None:
        _apply(dom, "attach", "<controller type='scsi' model='virtio-scsi'/>")
    target = xmlgen.next_target(body.bus, _all_targets(dom))
    res = _apply(dom, "attach", lv.tostring(xmlgen.block_disk_xml(d["id"], target, body.bus, d["serial"])),
                 live=body.bus != "sata")
    db.log_event("disk_attached", name=dom.name(), uuid=uuid, detail=f"{d['model']} {d['serial']}".strip())
    return {**res, "target": target}


@router.post("/{uuid}/disks/{target}/resize")
@_locked
def resize_disk(uuid: str, target: str, body: DiskResize):
    dom = lv.domain(uuid)
    d = _find_disk(lv.xml(dom, inactive=True), target)
    if d.get("device") != "disk":
        raise HTTPException(400, "Only hard disks can be resized")
    src = d.find("./source")
    path = src.get("file") if src is not None else None
    if not path:
        raise HTTPException(400, "A physical disk cannot be resized" if src is not None and src.get("dev")
                            else "Disk has no file source")
    new = int(body.size_gb * GiB)
    vol = storage.volume_by_path(path)
    current = vol.info()[1] if vol is not None else None
    if current is not None and new <= current:
        raise HTTPException(400, "Disks can only grow (shrinking would destroy data)")
    if dom.isActive():
        dom.blockResize(target, new, libvirt.VIR_DOMAIN_BLOCK_RESIZE_BYTES)
    elif vol is not None:
        vol.resize(new, 0)
    else:
        raise HTTPException(400, "Disk image is not part of a storage pool")
    db.log_event("disk_resized", name=dom.name(), uuid=uuid, detail=f"{target} -> {body.size_gb} GiB")
    return {"ok": True, "note": "Grow the partition/filesystem inside the guest to use the new space."}


@router.delete("/{uuid}/disks/{target}")
@_locked
def remove_disk(uuid: str, target: str, delete_volume: bool = False):
    dom = lv.domain(uuid)
    d = _find_disk(lv.xml(dom, inactive=True), target)
    t = d.find("./target")
    src = d.find("./source")
    path = src.get("file") if src is not None else None
    res = _apply(dom, "detach", lv.tostring(d), live=t.get("bus") != "sata")
    if delete_volume and path and d.get("device") == "disk":
        # Hot-unplug is only a request to the guest: until it lets go, the disk
        # is still in the live config and QEMU still writes to the file.
        users = lv.disk_paths_in_use().get(path)
        if users:
            why = ("the VM is still using it (the guest has not released it yet)"
                   if dom.name() in users else f"it is also used by {', '.join(users)}")
            res["note"] = f"The disk image was kept because {why}. Delete it from Storage later."
        else:
            storage.delete_volume_path(path)
            res["deleted"] = path
    return res


@router.post("/{uuid}/cdroms")
@_locked
def add_cdrom(uuid: str, body: CdromSet):
    dom = lv.domain(uuid)
    target = xmlgen.next_target("sata", _all_targets(dom))
    el = xmlgen.cdrom_xml(isos.iso_path(body.iso), target)
    res = _apply(dom, "attach", lv.tostring(el), live=False)
    res["target"] = target
    return res


@router.put("/{uuid}/cdroms/{target}")
@_locked
def set_cdrom(uuid: str, target: str, body: CdromSet):
    dom = lv.domain(uuid)
    d = copy.deepcopy(_find_disk(lv.xml(dom, inactive=True), target))
    if d.get("device") != "cdrom":
        raise HTTPException(400, "Not a CD/DVD drive")
    iso = isos.iso_path(body.iso)
    for s in d.findall("./source"):
        d.remove(s)
    if iso:
        src = ET.Element("source", file=iso)
        d.insert(1, src)
    # A drive added while the VM runs exists only in the saved config until the
    # next start – change the medium there only.
    in_live = dom.isActive() and target in xmlgen.used_targets(lv.xml(dom))
    return _apply(dom, "update", lv.tostring(d), live=in_live)


# ------------------------------------------------------------------ network

@router.post("/{uuid}/nics")
@_locked
def add_nic(uuid: str, body: NicAdd):
    network.validate_spec(body.network)
    dom = lv.domain(uuid)
    res = _apply(dom, "attach", lv.tostring(xmlgen.nic_xml(body.network, body.model)))
    network.sync_guests()
    return res


@router.put("/{uuid}/nics/{mac}")
@_locked
def change_nic(uuid: str, mac: str, body: NicSet):
    """Plug a network card into another network; it keeps its MAC address."""
    network.validate_spec(body.network)
    dom, mac = lv.domain(uuid), mac.lower()

    def update(live: bool) -> bool:
        for i in lv.xml(dom, inactive=not live).findall("./devices/interface"):
            m, src = i.find("./mac"), i.find("./source")
            if m is None or src is None or m.get("address", "").lower() != mac:
                continue
            kind, _, name = body.network.partition(":")
            src.attrib.clear()
            src.set("bridge" if kind == "bridge" else "network", name)
            i.set("type", "bridge" if kind == "bridge" else "network")
            for old in i.findall("./target") + i.findall("./actual"):
                i.remove(old)
            dom.updateDeviceFlags(lv.tostring(i), libvirt.VIR_DOMAIN_AFFECT_LIVE if live else libvirt.VIR_DOMAIN_AFFECT_CONFIG)
            return True
        return False
    if not update(False):
        raise HTTPException(404, "Network interface not found")
    pending = False
    if dom.isActive():
        try:
            pending = not update(True)
        except libvirt.libvirtError as e:
            log.info("%s: card %s cannot be moved while running: %s", dom.name(), mac, e.get_error_message())
            pending = True
        if not pending:
            threading.Thread(target=network.replug, kwargs={"mac": mac}, daemon=True).start()
    network.sync_guests()
    return {"ok": True, "pending_restart": pending}


@router.delete("/{uuid}/nics/{mac}")
@_locked
def remove_nic(uuid: str, mac: str):
    mac = mac.lower()
    if not MAC_RE.match(mac):
        raise HTTPException(400, "Invalid MAC")
    dom = lv.domain(uuid)
    for i in lv.xml(dom, inactive=True).findall("./devices/interface"):
        m = i.find("./mac")
        if m is not None and m.get("address", "").lower() == mac:
            res = _apply(dom, "detach", lv.tostring(i))
            network.sync_guests()
            return res
    raise HTTPException(404, "Network interface not found")


# ------------------------------------------------------------------ passthrough

@router.post("/{uuid}/usb")
@_locked
def add_usb(uuid: str, body: UsbAdd):
    if not HEX4_RE.match(body.vendor) or not HEX4_RE.match(body.product):
        raise HTTPException(400, "vendor/product must be 4-digit hex ids")
    dom = lv.domain(uuid)
    el = xmlgen.usb_hostdev_xml(body.vendor, body.product, body.bus, body.device)
    res = _apply(dom, "attach", lv.tostring(el))
    if body.bus is not None and body.device is not None:
        res["note"] = ("Several identical devices are plugged in, so this one is matched by its USB "
                       "port number. After re-plugging it or rebooting the host the VM starts "
                       "without it – then remove and add it again.")
    db.log_event("usb_attached", name=dom.name(), uuid=uuid, detail=f"{body.vendor}:{body.product}")
    return res


@router.delete("/{uuid}/usb/{dev_id}")
@_locked
def remove_usb(uuid: str, dev_id: str):
    try:
        vendor, product = (int(x, 16) for x in dev_id.split(":"))
    except ValueError:
        raise HTTPException(400, "Expected vendor:product")
    dom = lv.domain(uuid)
    for h in lv.xml(dom, inactive=True).findall("./devices/hostdev[@type='usb']"):
        v, p = h.find("./source/vendor"), h.find("./source/product")
        if v is not None and p is not None and int(v.get("id"), 16) == vendor \
                and int(p.get("id"), 16) == product:
            res = _apply(dom, "detach", lv.tostring(h))
            db.log_event("usb_detached", name=dom.name(), uuid=uuid, detail=dev_id)
            return res
    raise HTTPException(404, "USB device not assigned to this VM")


@router.post("/{uuid}/pci")
@_locked
def add_pci(uuid: str, body: PciAdd):
    addr = body.address.lower()
    if not PCI_RE.match(addr):
        raise HTTPException(400, "PCI address must look like 0000:01:00.0")
    if not devices.iommu_enabled():
        raise HTTPException(400, "IOMMU is not enabled on the host (see Host Devices page)")
    if os.path.isdir(devices.PCI_SYS) and not os.path.isdir(os.path.join(devices.PCI_SYS, addr)):
        raise HTTPException(404, f"No PCI device {addr} on this host")
    reasons = devices.host_use_reasons(addr)
    if reasons and not body.force:
        raise HTTPException(409, f"{addr} {'; '.join(reasons)}. The host loses this device while "
                                 "the VM runs.")
    dom = lv.domain(uuid)
    res = _apply(dom, "attach", lv.tostring(xmlgen.pci_hostdev_xml(addr)))
    db.log_event("pci_attached", name=dom.name(), uuid=uuid,
                 detail=addr + (" (host device, confirmed)" if reasons else ""))
    return res


@router.delete("/{uuid}/pci/{address}")
@_locked
def remove_pci(uuid: str, address: str):
    address = address.lower()
    dom = lv.domain(uuid)
    for h in lv.xml(dom, inactive=True).findall("./devices/hostdev[@type='pci']"):
        a = h.find("./source/address")
        if a is None:
            continue
        addr = "%04x:%02x:%02x.%x" % tuple(int(a.get(k), 16) for k in
                                          ("domain", "bus", "slot", "function"))
        if addr == address:
            return _apply(dom, "detach", lv.tostring(h))
    raise HTTPException(404, "PCI device not assigned to this VM")


# ------------------------------------------------------------------ clone

@router.post("/{uuid}/clone")
def clone_vm(uuid: str, body: CloneBody):
    _check_name(body.name)
    dom = lv.domain(uuid)
    if dom.isActive():
        raise HTTPException(409, "Stop the VM before cloning it")
    _name_free(body.name)
    src_root = lv.xml(dom, inactive=True)
    src_name = dom.name()

    def job(task: tasks.Task):
        root = copy.deepcopy(src_root)
        root.find("./name").text = body.name
        for tag in ("uuid",):
            el = root.find(f"./{tag}")
            if el is not None:
                root.remove(el)
        os_el = root.find("./os")
        if os_el is not None:
            for nv in os_el.findall("./nvram"):
                os_el.remove(nv)
        for i in root.findall("./devices/interface"):
            for m in i.findall("./mac"):
                i.remove(m)
        devs = root.find("./devices")
        for h in devs.findall("./hostdev"):
            devs.remove(h)
        for d in devs.findall("./disk[@type='block']"):
            devs.remove(d)  # a physical disk stays with the original
        _set_meta(root, "created", str(int(time.time())))
        disks = [d for d in root.findall("./devices/disk[@device='disk']")
                 if d.find("./source") is not None and d.find("./source").get("file")]
        with storage.provisional_volumes() as prov:
            for n, d in enumerate(disks, 1):
                src = d.find("./source")
                vol = storage.volume_by_path(src.get("file"))
                if vol is None:
                    raise RuntimeError(f"{src.get('file')} is not in a storage pool")
                pool = vol.storagePoolLookupByVolume()
                vx = ET.fromstring(vol.XMLDesc(0))
                fmt_el = vx.find("./target/format")
                fmt = fmt_el.get("type") if fmt_el is not None else "raw"
                ext = ".qcow2" if fmt == "qcow2" else ".img"
                new_name = storage.unique_volume_name(pool.name(), body.name, ext)
                nv = ET.Element("volume")
                ET.SubElement(nv, "name").text = new_name
                ET.SubElement(nv, "capacity", unit="bytes").text = str(vol.info()[1])
                t = ET.SubElement(nv, "target")
                ET.SubElement(t, "format", type=fmt)
                task.update((n - 1) * 100 / max(1, len(disks)), f"Copying disk {n}/{len(disks)}")
                prov.register(pool, new_name)
                new_vol = pool.createXMLFrom(ET.tostring(nv, encoding="unicode"), vol, 0)
                src.set("file", new_vol.path())
            if lv.domain(uuid).isActive():
                raise RuntimeError(f"{src_name} was started while its disks were copied – "
                                   "the copy would be inconsistent. Stop it and clone again.")
            _name_free(body.name)
            lv.conn().defineXML(lv.tostring(root))
        db.log_event("vm_cloned", name=body.name, detail=f"from {src_name}")
        return f"Cloned {src_name} -> {body.name}"

    return {"task": tasks.start("vm-clone", f"Clone {src_name} to {body.name}", job)}
