"""Virtual networks (libvirt) and host bridges."""
import os
import re
import xml.etree.ElementTree as ET

import libvirt
from fastapi import APIRouter, HTTPException

from . import lv

router = APIRouter(prefix="/api/networks", tags=["network"])


SYS_NET = "/sys/class/net"


def host_bridges() -> list[str]:
    base = SYS_NET
    if not os.path.isdir(base):
        return []
    return sorted(n for n in os.listdir(base)
                  if os.path.isdir(os.path.join(base, n, "bridge")) and not n.startswith("virbr"))


SPEC_RE = re.compile(r"^(network|bridge):[A-Za-z0-9._-]+$")


def validate_spec(spec: str) -> None:
    """Check a NIC target ('network:<name>' / 'bridge:<if>') before it is written
    into a VM config – otherwise the VM only fails at its next start."""
    if not SPEC_RE.match(spec):
        raise HTTPException(400, "network must be 'network:<name>' or 'bridge:<if>'")
    kind, _, name = spec.partition(":")
    if kind == "network":
        try:
            lv.conn().networkLookupByName(name)
        except libvirt.libvirtError:
            raise HTTPException(400, f"Virtual network '{name}' does not exist")
    elif os.path.isdir(SYS_NET) and not os.path.isdir(f"{SYS_NET}/{name}/bridge"):
        raise HTTPException(400, f"'{name}' is not a bridge on this host (see the Network page)")


def ensure_default_network() -> None:
    try:
        net = lv.conn().networkLookupByName("default")
    except libvirt.libvirtError:
        return
    try:
        if not net.isActive():
            net.create()
        if not net.autostart():
            net.setAutostart(1)
    except libvirt.libvirtError:
        pass


@router.get("")
def list_networks():
    from .hostnet import _state  # late import: hostnet imports this module's neighbours
    vpns = set((_state().get("wireguard") or {}))
    nets = []
    for n in lv.conn().listAllNetworks(0):
        root = ET.fromstring(n.XMLDesc(0))
        fwd = root.find("./forward")
        ip = root.find("./ip")
        dhcp = root.find("./ip/dhcp/range")
        nets.append({
            "name": n.name(),
            "active": bool(n.isActive()),
            "autostart": bool(n.autostart()),
            "bridge": root.find("./bridge").get("name") if root.find("./bridge") is not None else "",
            "forward": fwd.get("mode") if fwd is not None else "isolated",
            "address": f"{ip.get('address')}/{ip.get('netmask') or ip.get('prefix')}" if ip is not None else "",
            "dhcp": f"{dhcp.get('start')} - {dhcp.get('end')}" if dhcp is not None else "",
            # WireGuard connection whose VM network this is (VMs on it go through the VPN)
            "vpn": n.name()[4:] if n.name().startswith("vpn-") and n.name()[4:] in vpns else None,
        })
    return {"networks": nets, "bridges": host_bridges()}


@router.post("/{name}/{action}")
def network_action(name: str, action: str):
    try:
        n = lv.conn().networkLookupByName(name)
    except libvirt.libvirtError:
        raise HTTPException(404, "Network not found")
    if action == "start":
        n.create()
    elif action == "stop":
        n.destroy()
    elif action == "autostart-on":
        n.setAutostart(1)
    elif action == "autostart-off":
        n.setAutostart(0)
    else:
        raise HTTPException(400, "Unknown action")
    return {"ok": True}
