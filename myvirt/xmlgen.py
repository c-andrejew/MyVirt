"""Builders for libvirt domain / device XML."""
import time
import xml.etree.ElementTree as ET

from . import config

ET.register_namespace("myvirt", config.XML_NS)

SPARE_ROOT_PORTS = 8  # free PCIe slots so disks/NICs can be hot-plugged on q35


def sub(parent: ET.Element, tag: str, text: str | None = None, **attrs) -> ET.Element:
    el = ET.SubElement(parent, tag, {k.rstrip("_"): str(v) for k, v in attrs.items()})
    if text is not None:
        el.text = str(text)
    return el


# ------------------------------------------------------------------ targets

def next_target(bus: str, used: set[str]) -> str:
    """Pick the next free target dev name. SATA and SCSI share the sdX namespace."""
    prefix = "vd" if bus == "virtio" else "sd"
    for i in range(26 * 27):
        if i < 26:
            suffix = chr(ord("a") + i)
        else:
            suffix = chr(ord("a") + i // 26 - 1) + chr(ord("a") + i % 26)
        name = prefix + suffix
        if name not in used:
            return name
    raise ValueError("no free disk target names left")


def used_targets(dom_root: ET.Element) -> set[str]:
    return {t.get("dev") for t in dom_root.findall("./devices/disk/target") if t.get("dev")}


# ------------------------------------------------------------------ devices

def disk_xml(path: str, target: str, bus: str, fmt: str = "qcow2",
             boot_order: int | None = None) -> ET.Element:
    d = ET.Element("disk", type="file", device="disk")
    # Default cache mode on purpose: cache=none/io=native need O_DIRECT, which
    # some filesystems (ZFS, tmpfs, some network FS) lack -> VM would not start.
    sub(d, "driver", name="qemu", type=fmt, discard="unmap")
    sub(d, "source", file=path)
    sub(d, "target", dev=target, bus=bus)
    if boot_order:
        sub(d, "boot", order=boot_order)
    return d


def block_disk_xml(disk_id: str, target: str, bus: str, serial: str = "",
                   boot_order: int | None = None) -> ET.Element:
    """A whole physical disk, addressed by its permanent name (sda/sdb can swap at a reboot)."""
    d = ET.Element("disk", type="block", device="disk")
    sub(d, "driver", name="qemu", type="raw", cache="none", io="native", discard="unmap")
    sub(d, "source", dev=f"/dev/disk/by-id/{disk_id}")
    sub(d, "target", dev=target, bus=bus)
    serial = "".join(c for c in serial if c.isalnum() or c in "_-")[:20]
    if serial:  # guests that identify disks by serial number (TrueNAS, ZFS) see the real one
        sub(d, "serial", serial)
    if boot_order:
        sub(d, "boot", order=boot_order)
    return d


def cdrom_xml(iso_path: str | None, target: str, boot_order: int | None = None) -> ET.Element:
    d = ET.Element("disk", type="file", device="cdrom")
    sub(d, "driver", name="qemu", type="raw")
    if iso_path:
        sub(d, "source", file=iso_path)
    sub(d, "target", dev=target, bus="sata")
    sub(d, "readonly")
    if boot_order:
        sub(d, "boot", order=boot_order)
    return d


def nic_xml(network: str, model: str, mac: str | None = None,
            boot_order: int | None = None) -> ET.Element | None:
    """network: 'network:<name>' or 'bridge:<ifname>'."""
    kind, _, name = network.partition(":")
    if kind == "bridge":
        i = ET.Element("interface", type="bridge")
        sub(i, "source", bridge=name)
    elif kind == "network":
        i = ET.Element("interface", type="network")
        sub(i, "source", network=name)
    else:
        return None
    if mac:
        sub(i, "mac", address=mac)
    sub(i, "model", type=model)
    if boot_order:
        sub(i, "boot", order=boot_order)
    return i


def usb_hostdev_xml(vendor: str, product: str, bus: int | None = None,
                    device: int | None = None) -> ET.Element:
    h = ET.Element("hostdev", mode="subsystem", type="usb", managed="yes")
    # optional: the VM still starts when the device is unplugged (or, with
    # bus/device addressing, was re-plugged and got a new device number).
    src = sub(h, "source", startupPolicy="optional")
    sub(src, "vendor", id="0x" + vendor.lower().removeprefix("0x"))
    sub(src, "product", id="0x" + product.lower().removeprefix("0x"))
    if bus is not None and device is not None:
        sub(src, "address", bus=bus, device=device)
    return h


def pci_hostdev_xml(address: str) -> ET.Element:
    """address: '0000:01:00.0'"""
    dom_s, bus_s, rest = address.split(":")
    slot_s, func_s = rest.split(".")
    h = ET.Element("hostdev", mode="subsystem", type="pci", managed="yes")
    src = sub(h, "source")
    sub(src, "address", domain="0x" + dom_s, bus="0x" + bus_s, slot="0x" + slot_s,
        function="0x" + func_s)
    return h


# ------------------------------------------------------------------ domain

def domain_xml(*, name: str, vcpus: int, memory_mb: int, os_type: str, firmware: str,
               disks: list[dict], cdroms: list[str | None], nics: list[dict],
               description: str = "") -> str:
    """disks: [{path, bus, fmt} or {disk_id, serial, bus}], cdroms: [iso_path|None], nics: [{network, model}].
    Boot order: first CD-ROM, then first disk, then network."""
    windows = os_type.startswith("windows")
    win11 = os_type == "windows11"
    if win11:
        firmware = "uefi-secure"

    dom = ET.Element("domain", type="kvm")
    sub(dom, "name", name)
    if description:
        sub(dom, "description", description)
    md = sub(dom, "metadata")
    info = ET.SubElement(md, f"{{{config.XML_NS}}}info")
    ET.SubElement(info, f"{{{config.XML_NS}}}os_type").text = os_type
    ET.SubElement(info, f"{{{config.XML_NS}}}created").text = str(int(time.time()))

    sub(dom, "memory", memory_mb, unit="MiB")
    sub(dom, "currentMemory", memory_mb, unit="MiB")
    sub(dom, "vcpu", vcpus, placement="static")

    os_el = sub(dom, "os")
    if firmware in ("uefi", "uefi-secure"):
        os_el.set("firmware", "efi")
    sub(os_el, "type", "hvm", arch="x86_64", machine="q35")
    if firmware in ("uefi", "uefi-secure"):
        # libvirt picks the firmware from the distribution's descriptors. Secure Boot is
        # switched off by enrolling no keys – NOT by asking for "secure-boot=no": on
        # Ubuntu every normal OVMF build supports Secure Boot, so that request only
        # matches OVMF.amdsev.fd (AMD SEV, stateless), which AppArmor refuses to load.
        fw = sub(os_el, "firmware")
        if firmware == "uefi-secure":
            sub(fw, "feature", enabled="yes", name="secure-boot")
        sub(fw, "feature", enabled="yes" if firmware == "uefi-secure" else "no", name="enrolled-keys")

    feats = sub(dom, "features")
    sub(feats, "acpi")
    sub(feats, "apic")
    if windows:
        hv = sub(feats, "hyperv")
        for f in ("relaxed", "vapic", "vpindex", "synic", "stimer", "reset", "frequencies"):
            sub(hv, f, state="on")
        sub(hv, "spinlocks", state="on", retries=8191)
    if firmware == "uefi-secure":
        sub(feats, "smm", state="on")
    sub(feats, "vmport", state="off")

    sub(dom, "cpu", mode="host-passthrough", check="none", migratable="on")

    clock = sub(dom, "clock", offset="localtime" if windows else "utc")
    sub(clock, "timer", name="rtc", tickpolicy="catchup")
    sub(clock, "timer", name="pit", tickpolicy="delay")
    sub(clock, "timer", name="hpet", present="no")
    if windows:
        sub(clock, "timer", name="hypervclock", present="yes")

    sub(dom, "on_poweroff", "destroy")
    sub(dom, "on_reboot", "restart")
    sub(dom, "on_crash", "destroy")
    pm = sub(dom, "pm")
    sub(pm, "suspend-to-mem", enabled="no")
    sub(pm, "suspend-to-disk", enabled="no")

    dev = sub(dom, "devices")
    used: set[str] = set()
    boot = 1
    for iso in cdroms:
        t = next_target("sata", used)
        used.add(t)
        dev.append(cdrom_xml(iso, t, boot_order=boot if iso else None))
        if iso:
            boot += 1
    if any(d["bus"] == "scsi" for d in disks):
        sub(dev, "controller", type="scsi", model="virtio-scsi")
    for d in disks:
        t = next_target(d["bus"], used)
        used.add(t)
        if d.get("disk_id"):
            dev.append(block_disk_xml(d["disk_id"], t, d["bus"], d.get("serial", ""), boot_order=boot))
        else:
            dev.append(disk_xml(d["path"], t, d["bus"], d.get("fmt", "qcow2"), boot_order=boot))
        boot += 1
    for n in nics:
        el = nic_xml(n["network"], n["model"])
        if el is not None:
            dev.append(el)

    sub(dev, "controller", type="usb", model="qemu-xhci", ports=15)
    # q35 requires PCI controller index 0 to be the PCIe root. Without explicit
    # indexes, libvirt numbers the first root port 0 and rejects the domain.
    sub(dev, "controller", type="pci", index=0, model="pcie-root")
    for i in range(1, SPARE_ROOT_PORTS + 1):
        sub(dev, "controller", type="pci", index=i, model="pcie-root-port")

    serial = sub(dev, "serial", type="pty")
    sub(serial, "target", port=0)
    con = sub(dev, "console", type="pty")
    sub(con, "target", type="serial", port=0)
    ch = sub(dev, "channel", type="unix")
    sub(ch, "target", type="virtio", name="org.qemu.guest_agent.0")

    sub(dev, "input", type="tablet", bus="usb")
    sub(dev, "input", type="keyboard", bus="ps2")
    g = sub(dev, "graphics", type="vnc", port="-1", autoport="yes", listen="127.0.0.1")
    sub(g, "listen", type="address", address="127.0.0.1")
    video = sub(dev, "video")
    if windows or os_type == "other":
        sub(video, "model", type="vga", vram=16384, heads=1, primary="yes")
    else:
        sub(video, "model", type="virtio", heads=1, primary="yes")

    if win11:
        tpm = sub(dev, "tpm", model="tpm-crb")
        sub(tpm, "backend", type="emulator", version="2.0")

    bal = sub(dev, "memballoon", model="virtio")
    sub(bal, "stats", period=10)
    rng = sub(dev, "rng", model="virtio")
    sub(rng, "backend", "/dev/urandom", model="random")

    return ET.tostring(dom, encoding="unicode")
