"""Host device discovery (USB / PCI) for passthrough."""
import functools
import glob
import json
import os
import re
import socket
import subprocess
import xml.etree.ElementTree as ET

import libvirt
import psutil
from fastapi import APIRouter, HTTPException

from . import agent, db, lv

router = APIRouter(prefix="/api/host", tags=["host-devices"])

USB_SYS = "/sys/bus/usb/devices"
PCI_SYS = "/sys/bus/pci/devices"

_PCI_CLASSES = {
    "01": "Storage controller", "02": "Network controller", "03": "Display / GPU",
    "04": "Multimedia / audio", "05": "Memory controller", "06": "Bridge",
    "07": "Communication controller", "08": "System peripheral", "09": "Input device",
    "0c": "Serial bus (USB/SMBus/...)", "0d": "Wireless controller",
}


def _read(path: str) -> str:
    try:
        with open(path) as f:
            return f.read().strip()
    except OSError:
        return ""


@functools.lru_cache(maxsize=512)
def _pci_ids_name(vendor: str, device: str) -> str:
    """Look up vendor/device names in the system pci.ids database if present."""
    for path in ("/usr/share/misc/pci.ids", "/usr/share/hwdata/pci.ids"):
        if not os.path.exists(path):
            continue
        vname = dname = ""
        try:
            with open(path, encoding="utf-8", errors="replace") as f:
                in_vendor = False
                for line in f:
                    if line.startswith("#") or not line.strip():
                        continue
                    if not line.startswith("\t"):
                        if in_vendor:
                            break
                        if line[:4].lower() == vendor:
                            vname, in_vendor = line[4:].strip(), True
                    elif in_vendor and not line.startswith("\t\t") and line[1:5].lower() == device:
                        dname = line[5:].strip()
                        break
        except OSError:
            pass
        if vname:
            return f"{vname} {dname}".strip()
    return ""


def _assignments() -> tuple[dict[str, list[str]], dict[str, list[str]]]:
    """Which VM each USB (vendor:product) / PCI address is assigned to."""
    usb: dict[str, list[str]] = {}
    pci: dict[str, list[str]] = {}
    for d in lv.conn().listAllDomains(0):
        try:
            root = ET.fromstring(d.XMLDesc(libvirt.VIR_DOMAIN_XML_INACTIVE))
        except libvirt.libvirtError:
            continue
        for h in root.findall("./devices/hostdev"):
            if h.get("type") == "usb":
                v = h.find("./source/vendor")
                p = h.find("./source/product")
                if v is not None and p is not None:
                    key = f"{int(v.get('id'), 16):04x}:{int(p.get('id'), 16):04x}"
                    usb.setdefault(key, []).append(d.name())
            elif h.get("type") == "pci":
                a = h.find("./source/address")
                if a is not None:
                    key = "%04x:%02x:%02x.%x" % tuple(int(a.get(k), 16) for k in
                                                     ("domain", "bus", "slot", "function"))
                    pci.setdefault(key, []).append(d.name())
    return usb, pci


def usb_devices() -> list[dict]:
    usb_assign, _ = _assignments()
    out = []
    if not os.path.isdir(USB_SYS):
        return out
    for name in sorted(os.listdir(USB_SYS)):
        base = os.path.join(USB_SYS, name)
        vendor = _read(os.path.join(base, "idVendor"))
        product = _read(os.path.join(base, "idProduct"))
        if not vendor or ":" in name:  # skip interfaces
            continue
        dev_class = _read(os.path.join(base, "bDeviceClass"))
        if dev_class == "09":  # hubs (incl. root hubs) cannot be passed through usefully
            continue
        key = f"{vendor}:{product}"
        out.append({
            "id": key,
            "vendor": vendor,
            "product": product,
            "manufacturer": _read(os.path.join(base, "manufacturer")),
            "name": _read(os.path.join(base, "product")) or "USB device",
            "serial": _read(os.path.join(base, "serial")),
            "bus": int(_read(os.path.join(base, "busnum")) or 0),
            "device": int(_read(os.path.join(base, "devnum")) or 0),
            "port": name,
            "speed": _read(os.path.join(base, "speed")),
            "assigned_to": usb_assign.get(key, []),
        })
    # flag duplicates (same vendor:product) – those need bus/device addressing
    counts: dict[str, int] = {}
    for d in out:
        counts[d["id"]] = counts.get(d["id"], 0) + 1
    for d in out:
        d["duplicate"] = counts[d["id"]] > 1
    return out


# ---------------------------------------------------------------- host-critical PCI devices
# With managed='yes' libvirt unbinds the host driver when the VM starts. Doing
# that to the NIC carrying the management IP or to the controller of a mounted
# disk takes the host offline, so such devices are flagged and need consent.

def _default_route_ifaces() -> set[str]:
    out = set()
    try:
        with open("/proc/net/route") as f:
            for line in f.readlines()[1:]:
                parts = line.split()
                if len(parts) > 2 and parts[1] == "00000000":
                    out.add(parts[0])
    except OSError:
        pass
    try:
        with open("/proc/net/ipv6_route") as f:
            for line in f:
                parts = line.split()
                if len(parts) == 10 and parts[0] == "0" * 32 and parts[1] == "00" and parts[9] != "lo":
                    out.add(parts[9])
    except OSError:
        pass
    return out


def _iface_in_use(name: str, addrs: dict, default: set[str]) -> bool:
    """True if the interface, or the bridge/bond it is enslaved to, carries host traffic."""
    seen = set()
    while name and name not in seen:
        seen.add(name)
        if name in default:
            return True
        for a in addrs.get(name, []):
            if a.family in (socket.AF_INET, socket.AF_INET6) and not a.address.startswith("fe80"):
                return True
        master = os.path.join("/sys/class/net", name, "master")
        name = os.path.basename(os.readlink(master)) if os.path.islink(master) else ""
    return False


def _block_names_in_use() -> set[str]:
    """Kernel names (sda1, nvme0n1p2, dm-0 …) of mounted and swap devices plus everything
    they are built on (LVM, RAID, LUKS, the other disks of a btrfs or ZFS pool, whole disks)."""
    devs = [p.device for p in psutil.disk_partitions(all=False)]
    try:
        with open("/proc/swaps") as f:
            devs += [line.split()[0] for line in f.readlines()[1:] if line.strip()]
    except OSError:
        pass
    queue = [os.path.basename(os.path.realpath(d)) for d in devs if d.startswith("/dev/")]
    # a file system on several disks is mounted under the name of just one of them
    queue += [os.path.basename(p) for p in glob.glob("/sys/fs/btrfs/*/devices/*")]
    if glob.glob("/proc/spl/kstat/zfs/*/"):  # imported ZFS pools
        queue += [x["kname"] for d in lsblk("KNAME,FSTYPE") for x in _tree(d) if x.get("fstype") == "zfs_member"]
    names: set[str] = set()
    while queue:
        n = queue.pop()
        if n in names or not os.path.exists(f"/sys/class/block/{n}"):
            continue
        names.add(n)
        if os.path.exists(f"/sys/class/block/{n}/partition"):  # sda1 -> sda
            queue.append(os.path.basename(os.path.dirname(os.path.realpath(f"/sys/class/block/{n}"))))
        slaves = f"/sys/class/block/{n}/slaves"
        if os.path.isdir(slaves):
            queue.extend(os.listdir(slaves))
    return names


def _host_usage() -> list[tuple[str, str]]:
    """(sysfs device path, description) of things the host needs."""
    out = []
    for n in _block_names_in_use():
        out.append((os.path.realpath(f"/sys/class/block/{n}"), f"holds the host disk /dev/{n}"))
    if os.path.isdir("/sys/class/net"):
        addrs = psutil.net_if_addrs()
        default = _default_route_ifaces()
        for n in os.listdir("/sys/class/net"):
            if os.path.exists(f"/sys/class/net/{n}/device") and _iface_in_use(n, addrs, default):
                out.append((os.path.realpath(f"/sys/class/net/{n}"),
                            f"is the host network interface {n} (you would lose the connection)"))
    return out


def host_use_reasons(address: str, usage: list[tuple[str, str]] | None = None) -> list[str]:
    usage = _host_usage() if usage is None else usage
    marker = f"/{address}/"
    reasons = [desc for path, desc in usage if marker in path + "/"]
    if _read(os.path.join(PCI_SYS, address, "boot_vga")) == "1":
        reasons.append("is the host's primary graphics adapter (local console)")
    return reasons


def pci_devices() -> list[dict]:
    _, pci_assign = _assignments()
    out = []
    if not os.path.isdir(PCI_SYS):
        return out
    usage = _host_usage()
    for addr in sorted(os.listdir(PCI_SYS)):
        base = os.path.join(PCI_SYS, addr)
        cls = _read(os.path.join(base, "class"))  # 0x030000
        cls_code = cls[2:4] if cls.startswith("0x") else ""
        if cls_code == "06":  # host/PCI bridges are never useful to pass through
            continue
        vendor = _read(os.path.join(base, "vendor")).removeprefix("0x")
        device = _read(os.path.join(base, "device")).removeprefix("0x")
        group_link = os.path.join(base, "iommu_group")
        group = os.path.basename(os.readlink(group_link)) if os.path.islink(group_link) else None
        drv_link = os.path.join(base, "driver")
        driver = os.path.basename(os.readlink(drv_link)) if os.path.islink(drv_link) else None
        out.append({
            "address": addr,
            "vendor": vendor,
            "device": device,
            "class": _PCI_CLASSES.get(cls_code, f"Class {cls}"),
            "name": _pci_ids_name(vendor, device) or f"{vendor}:{device}",
            "iommu_group": group,
            "driver": driver,
            "assigned_to": pci_assign.get(addr, []),
            "host_use": host_use_reasons(addr, usage),
        })
    return out


# ---------------------------------------------------------------- physical disks
# A whole disk (SATA, SAS, USB or NVMe) can be handed to a VM as a block device. The
# guest sees its real content, and unlike PCI passthrough this needs no IOMMU.

BY_ID = "/dev/disk/by-id"
DISK_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:+=@-]{2,200}$")
_MEMBER_OF = {"LVM2_member": "LVM", "linux_raid_member": "software RAID", "zfs_member": "ZFS",
              "ddf_raid_member": "RAID", "isw_raid_member": "RAID", "ceph_bluestore": "Ceph"}
_PCI_IN_PATH = re.compile(r"/([0-9a-f]{4}:[0-9a-f]{2}:[0-9a-f]{2}\.[0-7])/")


def _disk_ids() -> dict[str, str]:
    """Kernel name (sda, nvme0n1) -> its most readable permanent name below /dev/disk/by-id."""
    found: dict[str, list[str]] = {}
    try:
        names = os.listdir(BY_ID)
    except OSError:
        return {}
    for n in names:
        if DISK_ID_RE.match(n) and not re.search(r"-part\d+$", n):
            found.setdefault(os.path.basename(os.path.realpath(os.path.join(BY_ID, n))), []).append(n)

    def rank(n: str):  # names with model + serial number first, bare numbers last
        kinds = ("ata-", "nvme-", "usb-", "virtio-", "scsi-", "")
        bare = n.startswith(("wwn-", "nvme-eui.", "nvme-nvme.", "nvme-uuid."))
        return bare, next(i for i, k in enumerate(kinds) if n.startswith(k)), len(n), n
    return {k: min(v, key=rank) for k, v in found.items()}


def lsblk(cols: str) -> list[dict]:
    """Disks with their partitions etc. as "children" (lsblk nests them only if NAME is asked for)."""
    try:
        r = subprocess.run(["lsblk", "-J", "-b", "-o", "NAME," + cols], capture_output=True, text=True, timeout=15,
                           env={**os.environ, "LC_ALL": "C.UTF-8"})
        return json.loads(r.stdout)["blockdevices"]
    except (OSError, ValueError, KeyError, subprocess.SubprocessError):
        return []


def _tree(d: dict):
    yield d
    for c in d.get("children") or []:
        yield from _tree(c)


def physical_disks() -> list[dict]:
    """Every disk of this server with its content and why it can (not) be given to a VM."""
    ids, busy, out = _disk_ids(), _block_names_in_use(), []
    assigned: dict[str, list[str]] = {}
    for path, vms in lv.disk_paths_in_use().items():
        if path.startswith("/dev/"):
            assigned.setdefault(os.path.basename(os.path.realpath(path)), []).extend(vms)

    targets = {t["uuid"]: t["name"] for t in db.scan("target:").values() if t.get("uuid")}

    try:  # read from the disks themselves; udev's notes can be outdated
        real = agent.call("disks.scan", timeout=60)["signatures"]
    except HTTPException:
        real = {}

    for d in lsblk("KNAME,TYPE,SIZE,MODEL,SERIAL,TRAN,ROTA,RM,RO,FSTYPE,LABEL,UUID"):
        name = d.get("kname") or ""
        if d.get("type") != "disk" or not d.get("size") or name.startswith(("zram", "ram", "nbd", "loop", "rbd")):
            continue
        for x in _tree(d):
            if x["kname"] in real:
                x.update(fstype=real[x["kname"]]["type"], label=real[x["kname"]]["label"] or x.get("label"))
        parts = [x for x in _tree(d) if x is not d]
        reasons = []
        if any(x["kname"] in busy for x in _tree(d)):
            reasons.append("holds file systems this server is using")
        for x in _tree(d):
            member = _MEMBER_OF.get(x.get("fstype") or "")
            if member and f"is part of {member}" not in reasons:
                reasons.append(f"is part of {member}")
            if not member and x.get("type") in ("part", "disk") and os.path.isdir(f"/sys/class/block/{x['kname']}/holders") \
                    and os.listdir(f"/sys/class/block/{x['kname']}/holders") and not reasons:
                reasons.append("is used by this server")
        reasons += [f"is the backup target '{targets[x['uuid']]}'" for x in _tree(d) if x.get("uuid") in targets]
        if d.get("ro"):
            reasons.append("is read-only")
        if name not in ids:
            reasons.append("has no permanent name (serial number), so it could be mixed up with another disk")
        pci = _PCI_IN_PATH.findall(os.path.realpath(f"/sys/class/block/{name}") + "/")
        content = [{"name": x["kname"], "size": x.get("size"), "fstype": x.get("fstype") or "", "label": x.get("label") or ""}
                   for x in (parts or ([d] if d.get("fstype") else [])) if x.get("type") in ("part", "disk")]
        out.append({
            "name": name, "id": ids.get(name), "size": d["size"], "model": (d.get("model") or "").strip() or "Disk",
            "serial": (d.get("serial") or "").strip(), "tran": d.get("tran") or "", "ssd": not d.get("rota"),
            "removable": bool(d.get("rm")) or d.get("tran") == "usb", "content": content,
            "pci": pci[-1] if pci and (d.get("tran") == "nvme" or name.startswith("nvme")) else None,
            "blocked": reasons, "assigned_to": sorted(set(assigned.get(name, []))),
        })
    out.sort(key=lambda x: (bool(x["blocked"]), x["name"]))
    return out


def find_disk(disk_id: str) -> dict:
    """The free physical disk with this permanent name, or an HTTP error that says why not."""
    d = next((x for x in physical_disks() if x["id"] == disk_id), None)
    if not d:
        raise HTTPException(404, "This disk is not connected to the server")
    if d["blocked"]:
        raise HTTPException(409, f"{d['model']} ({d['name']}) cannot be passed through: it {' and '.join(d['blocked'])}")
    if d["assigned_to"]:
        raise HTTPException(409, f"{d['model']} is already assigned to {', '.join(d['assigned_to'])}")
    return d


def iommu_enabled() -> bool:
    g = "/sys/kernel/iommu_groups"
    return os.path.isdir(g) and len(os.listdir(g)) > 0


@router.get("/usb")
def get_usb():
    return usb_devices()


@router.get("/pci")
def get_pci():
    return {"iommu": iommu_enabled(), "devices": pci_devices()}


@router.get("/disks")
def get_disks():
    return physical_disks()
