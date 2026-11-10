"""Host device discovery (USB / PCI) for passthrough."""
import functools
import os
import socket
import xml.etree.ElementTree as ET

import libvirt
import psutil
from fastapi import APIRouter

from . import lv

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
    for db in ("/usr/share/misc/pci.ids", "/usr/share/hwdata/pci.ids"):
        if not os.path.exists(db):
            continue
        vname = dname = ""
        try:
            with open(db, encoding="utf-8", errors="replace") as f:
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
    """Kernel names (sda1, nvme0n1p2, dm-0 …) of mounted and swap devices plus
    everything they are built on (LVM, RAID, LUKS)."""
    devs = [p.device for p in psutil.disk_partitions(all=False)]
    try:
        with open("/proc/swaps") as f:
            devs += [line.split()[0] for line in f.readlines()[1:] if line.strip()]
    except OSError:
        pass
    queue = [os.path.basename(os.path.realpath(d)) for d in devs if d.startswith("/dev/")]
    names: set[str] = set()
    while queue:
        n = queue.pop()
        if n in names or not os.path.exists(f"/sys/class/block/{n}"):
            continue
        names.add(n)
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


def iommu_enabled() -> bool:
    g = "/sys/kernel/iommu_groups"
    return os.path.isdir(g) and len(os.listdir(g)) > 0


@router.get("/usb")
def get_usb():
    return usb_devices()


@router.get("/pci")
def get_pci():
    return {"iommu": iommu_enabled(), "devices": pci_devices()}
