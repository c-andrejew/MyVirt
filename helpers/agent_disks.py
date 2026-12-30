"""Agent operation: what is really on the disks of this server.

lsblk without root only knows what udev noted earlier, which can be outdated (e.g. after
pvcreate). Before a whole disk is handed to a VM, its signatures are read directly."""
import os
import re

from agent_common import run

DISK_RE = re.compile(r"^(sd[a-z]{1,3}|vd[a-z]{1,2}|xvd[a-z]|hd[a-z]|nvme\d{1,3}n\d{1,3}|mmcblk\d{1,2})$")


def op_scan(_req: dict, _ch) -> dict:
    """{kernel name: {type, label}} of every disk and partition that has a signature."""
    out = {}
    for disk in sorted(os.listdir("/sys/block")):
        if not DISK_RE.match(disk):
            continue
        parts = [p for p in os.listdir(f"/sys/block/{disk}") if os.path.exists(f"/sys/block/{disk}/{p}/partition")]
        for name in [disk] + sorted(parts):
            r = run(["blkid", "-p", "-o", "export", f"/dev/{name}"], quiet=True, timeout=20)
            kv = dict(ln.split("=", 1) for ln in r.stdout.splitlines() if "=" in ln)
            if kv.get("TYPE"):
                out[name] = {"type": kv["TYPE"], "label": kv.get("LABEL", "")}
    return {"signatures": out}


OPS = {"disks.scan": op_scan}
