"""Storage pools and volumes (libvirt directory pools)."""
import logging
import os
import re
import time
import xml.etree.ElementTree as ET
from contextlib import contextmanager
from pathlib import Path

import libvirt
import psutil
from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, Field

from . import config, db, lv

log = logging.getLogger("myvirt.storage")
router = APIRouter(prefix="/api/storage", tags=["storage"])

NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
GiB = 1024 ** 3

# A pool lists (and lets the UI delete) every file directly inside its folder,
# so it must never point at a system directory or at MyVirt's own data folder.
_FORBIDDEN_TREES = ("/proc", "/sys", "/dev", "/run", "/boot", "/etc", "/usr", "/bin", "/sbin",
                    "/lib", "/lib32", "/lib64", "/libx32", "/snap", "/tmp", "/var/tmp",
                    "/var/run", "/var/lock", "/var/log", "/var/cache", "/var/lib/dpkg",
                    "/var/lib/apt", "/var/lib/libvirt/qemu", "/root", "/opt/myvirt")
_FORBIDDEN_EXACT = ("/", "/var", "/var/lib", "/home", "/mnt", "/media", "/srv", "/opt",
                    "/var/lib/libvirt")


def _pool_xml(name: str, path: str) -> str:
    p = ET.Element("pool", type="dir")
    ET.SubElement(p, "name").text = name
    t = ET.SubElement(p, "target")
    ET.SubElement(t, "path").text = path
    return ET.tostring(p, encoding="unicode")


def ensure_pool(name: str, path: Path) -> str:
    """Define/activate a directory pool. Returns the path the pool really uses,
    which differs from `path` if a pool of that name already existed."""
    c = lv.conn()
    try:
        path.mkdir(parents=True, exist_ok=True)
    except PermissionError:
        pass  # the service runs unprivileged; libvirt's pool build creates it
    try:
        pool = c.storagePoolLookupByName(name)
    except libvirt.libvirtError:
        pool = c.storagePoolDefineXML(_pool_xml(name, str(path)), 0)
        try:
            pool.build(0)
        except libvirt.libvirtError:
            pass
    if not pool.isActive():
        pool.create(0)
    if not pool.autostart():
        pool.setAutostart(1)
    return pool_path(pool)


def ensure_default_pools() -> list[str]:
    """Create the built-in pools. Returns configuration problems (empty = fine)."""
    problems = []
    for name, wanted, var in ((config.ISO_POOL, config.ISO_DIR, "MYVIRT_ISO_DIR"),
                              (config.IMAGE_POOL, config.IMAGE_DIR, "MYVIRT_IMAGE_DIR")):
        actual = ensure_pool(name, wanted)
        if os.path.realpath(actual) != os.path.realpath(str(wanted)):
            msg = (f"Storage pool '{name}' points to {actual}, but {var} in /etc/myvirt/myvirt.env "
                   f"is {wanted}. Set {var} back to {actual}, or remove the old pool with "
                   f"'virsh pool-destroy {name}; virsh pool-undefine {name}' and restart MyVirt.")
            log.error(msg)
            problems.append(msg)
    return problems


def pool(name: str) -> "libvirt.virStoragePool":
    try:
        return lv.conn().storagePoolLookupByName(name)
    except libvirt.libvirtError:
        raise HTTPException(404, f"Storage pool '{name}' not found")


def pool_path(p) -> str:
    el = ET.fromstring(p.XMLDesc(0)).find("./target/path")
    return el.text if el is not None and el.text else ""


def refresh(p) -> None:
    try:
        if p.isActive():
            p.refresh(0)
    except libvirt.libvirtError:
        pass


def pool_info(p) -> dict:
    root = ET.fromstring(p.XMLDesc(0))
    active = bool(p.isActive())
    _, capacity, allocation, available = p.info() if active else (0, 0, 0, 0)
    return {
        "name": p.name(),
        "type": root.get("type"),
        "path": pool_path(p),
        "active": active,
        "autostart": bool(p.autostart()),
        "capacity": capacity,
        "allocation": allocation,
        "available": available,
        "volumes": p.numOfVolumes() if active else 0,
        "protected": p.name() in config.PROTECTED_POOLS,
    }


def volume_info(v, used: dict[str, list[str]]) -> dict:
    root = ET.fromstring(v.XMLDesc(0))
    fmt = root.find("./target/format")
    _, capacity, allocation = v.info()
    path = v.path()
    return {
        "name": v.name(),
        "path": path,
        "capacity": capacity,
        "allocation": allocation,
        "format": fmt.get("type") if fmt is not None else "raw",
        "used_by": used.get(path, []),
    }


def create_volume(pool_name: str, name: str, size_bytes: int, fmt: str = "qcow2") -> str:
    """Create a sparse volume and return its path."""
    p = pool(pool_name)
    refresh(p)
    v = ET.Element("volume")
    ET.SubElement(v, "name").text = name
    ET.SubElement(v, "capacity", unit="bytes").text = str(size_bytes)
    ET.SubElement(v, "allocation", unit="bytes").text = "0"
    t = ET.SubElement(v, "target")
    ET.SubElement(t, "format", type=fmt)
    flags = libvirt.VIR_STORAGE_VOL_CREATE_PREALLOC_METADATA if fmt == "qcow2" else 0
    vol = p.createXML(ET.tostring(v, encoding="unicode"), flags)
    return vol.path()


def unique_volume_name(pool_name: str, base: str, ext: str = ".qcow2") -> str:
    p = pool(pool_name)
    refresh(p)
    existing = set(p.listVolumes())
    i = 0
    while True:
        n = f"{base}-disk{i}{ext}"
        if n not in existing:
            return n
        i += 1


def volume_by_path(path: str):
    try:
        return lv.conn().storageVolLookupByPath(path)
    except libvirt.libvirtError:
        return None


def delete_volume_path(path: str) -> bool:
    v = volume_by_path(path)
    if v is None:
        # Not in a pool (e.g. a pool was removed) – delete the file directly
        # only if it lives below one of our data directories.
        rp = os.path.realpath(path)
        data_dir = os.path.realpath(str(config.DATA_DIR))
        if rp.startswith(data_dir + os.sep) and os.path.isfile(rp) \
                and not rp.startswith(os.path.realpath(str(config.DB_PATH))):
            try:
                os.unlink(rp)
            except OSError:
                return False
            return True
        return False
    v.delete(0)
    return True


def thin_warning(pool_name: str, size_bytes: int) -> str | None:
    """Warn when a thin disk could grow beyond the free space of its pool:
    QEMU pauses the VM with an I/O error once the storage is full."""
    try:
        p = pool(pool_name)
        if not p.isActive():
            return None
        available = p.info()[3]
    except (HTTPException, libvirt.libvirtError):
        return None
    if size_bytes > available:
        return (f"The disk ({size_bytes / GiB:.0f} GiB) is larger than the free space in pool "
                f"'{pool_name}' ({available / GiB:.1f} GiB). It only uses space as data is written, "
                f"but the VM is paused if the pool runs full.")
    return None


# ------------------------------------------------------------------ provisional volumes

def _track(path: str) -> None:
    db.execute("INSERT OR REPLACE INTO pending_volumes (path, ts) VALUES (?, ?)", (path, time.time()))


def _untrack(path: str) -> None:
    db.execute("DELETE FROM pending_volumes WHERE path = ?", (path,))


class _Provisional:
    def __init__(self):
        self.paths: list[str] = []

    def register(self, pool_obj, name: str) -> str:
        """Call BEFORE creating the volume `name` in `pool_obj`; returns its path."""
        path = os.path.join(pool_path(pool_obj), name)
        _track(path)
        self.paths.append(path)
        return path

    def create(self, pool_name: str, name: str, size_bytes: int, fmt: str = "qcow2") -> str:
        self.register(pool(pool_name), name)
        return create_volume(pool_name, name, size_bytes, fmt)


@contextmanager
def provisional_volumes():
    """Volumes registered inside the block are deleted again if the block
    fails, and at the next service start if the process dies in between."""
    prov = _Provisional()
    try:
        yield prov
    except BaseException:
        for p in prov.paths:
            try:
                delete_volume_path(p)
                _untrack(p)
            except Exception:  # noqa: BLE001 – keep it tracked, retried at next start
                log.warning("could not remove unfinished volume %s", p)
        raise
    for p in prov.paths:
        _untrack(p)


def cleanup_provisional() -> None:
    """Delete volumes left behind by an interrupted create/clone."""
    rows = db.query("SELECT path FROM pending_volumes")
    if not rows:
        return
    in_use = lv.disk_paths_in_use()
    for row in rows:
        p = row["path"]
        if in_use.get(p):
            _untrack(p)
            continue
        try:
            for pl in lv.conn().listAllStoragePools(0):
                refresh(pl)
            if delete_volume_path(p):
                log.info("removed unfinished volume %s", p)
                db.log_event("volume_cleanup", detail=f"removed unfinished disk {p}")
            _untrack(p)
        except Exception as e:  # noqa: BLE001 – e.g. libvirt still copying; retry next start
            log.warning("could not remove unfinished volume %s: %s", p, e)


# ------------------------------------------------------------------ routes

class PoolCreate(BaseModel):
    name: str
    path: str


class VolumeCreate(BaseModel):
    name: str
    size_gb: float = Field(gt=0)
    format: str = Field("qcow2", pattern="^(qcow2|raw)$")


class VolumeResize(BaseModel):
    size_gb: float = Field(gt=0)


def _check_pool_path(raw: str) -> str:
    if not os.path.isabs(raw):
        raise HTTPException(400, "Path must be absolute")
    path = os.path.realpath(raw)
    if path in _FORBIDDEN_EXACT or any(path == t or path.startswith(t + "/") for t in _FORBIDDEN_TREES):
        raise HTTPException(400, f"{path} is a system directory – use a dedicated folder, "
                                 "e.g. /mnt/data/vms")
    data = os.path.realpath(str(config.DATA_DIR))
    if path == data:
        raise HTTPException(400, f"{path} holds MyVirt's own data – use a sub-folder instead")
    for p in lv.conn().listAllStoragePools(0):
        if os.path.realpath(pool_path(p) or "/nonexistent") == path:
            raise HTTPException(409, f"Pool '{p.name()}' already uses {path}")
    return path


@router.get("/pools")
def list_pools():
    out = []
    for p in lv.conn().listAllStoragePools(0):
        refresh(p)
        out.append(pool_info(p))
    out.sort(key=lambda x: (not x["protected"], x["name"]))
    return out


@router.post("/pools")
def add_pool(body: PoolCreate):
    if not NAME_RE.match(body.name):
        raise HTTPException(400, "Invalid pool name")
    try:
        lv.conn().storagePoolLookupByName(body.name)
        raise HTTPException(409, f"A pool named '{body.name}' already exists")
    except libvirt.libvirtError:
        pass
    path = _check_pool_path(body.path)
    ensure_pool(body.name, Path(path))
    return pool_info(pool(body.name))


@router.delete("/pools/{name}")
def remove_pool(name: str):
    if name in config.PROTECTED_POOLS:
        raise HTTPException(400, "Built-in pools cannot be removed")
    p = pool(name)
    root = os.path.realpath(pool_path(p) or "/nonexistent")
    users = sorted({vm for path, vms in lv.disk_paths_in_use().items()
                    if os.path.dirname(os.path.realpath(path)) == root for vm in vms})
    if users:
        raise HTTPException(409, f"Disks in this pool are used by: {', '.join(users)}. "
                                 "Detach them first.")
    if p.isActive():
        p.destroy()
    p.undefine()
    return {"ok": True, "note": "Pool removed from management; files on disk were kept."}


@router.get("/pools/{name}/volumes")
def list_volumes(name: str):
    p = pool(name)
    if not p.isActive():
        return []
    refresh(p)
    used = lv.disk_paths_in_use()
    vols = [volume_info(v, used) for v in p.listAllVolumes(0)]
    vols.sort(key=lambda v: v["name"])
    return vols


@router.post("/pools/{name}/volumes")
def add_volume(name: str, body: VolumeCreate):
    if not NAME_RE.match(body.name):
        raise HTTPException(400, "Invalid volume name")
    vol_name = body.name
    ext = "." + body.format if body.format == "qcow2" else ".img"
    if not vol_name.endswith((".qcow2", ".img", ".raw")):
        vol_name += ext
    size = int(body.size_gb * GiB)
    path = create_volume(name, vol_name, size, body.format)
    return {"path": path, "note": thin_warning(name, size)}


@router.delete("/pools/{name}/volumes/{vol}")
def remove_volume(name: str, vol: str):
    p = pool(name)
    try:
        v = p.storageVolLookupByName(vol)
    except libvirt.libvirtError:
        raise HTTPException(404, "Volume not found")
    users = lv.disk_paths_in_use().get(v.path())
    if users:
        raise HTTPException(409, f"Volume is used by: {', '.join(users)}")
    v.delete(0)
    return {"ok": True}


@router.post("/pools/{name}/volumes/{vol}/resize")
def resize_volume(name: str, vol: str, body: VolumeResize):
    p = pool(name)
    try:
        v = p.storageVolLookupByName(vol)
    except libvirt.libvirtError:
        raise HTTPException(404, "Volume not found")
    new = int(body.size_gb * GiB)
    if new <= v.info()[1]:
        raise HTTPException(400, "Volumes can only grow")
    if lv.disk_paths_in_use().get(v.path()):
        raise HTTPException(409, "Volume is attached to a VM – resize it from the VM's hardware tab")
    v.resize(new, 0)
    return {"ok": True}


@router.get("/filesystems")
def filesystems():
    out = []
    seen = set()
    for part in psutil.disk_partitions(all=False):
        if part.fstype in ("squashfs", "tmpfs", "devtmpfs", "overlay") or part.device in seen:
            continue
        seen.add(part.device)
        try:
            u = psutil.disk_usage(part.mountpoint)
        except OSError:
            continue
        out.append({"device": part.device, "mount": part.mountpoint, "fstype": part.fstype,
                    "total": u.total, "used": u.used, "free": u.free, "percent": u.percent})
    return out
