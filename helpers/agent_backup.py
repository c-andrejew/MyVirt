"""Agent operations for backups, restore and moving VMs between servers.

A backup is an ordinary folder on the target:
    MyVirt-Backups/<name>_<id>/<date-time>/
        manifest.json      what, when, from which server
        domain.xml         VM configuration (or container.tar for a container)
        vda.qcow2 …        disk images, compressed; usable without MyVirt
        nvram.img, tpm.tar UEFI variables and TPM state, if the VM has them
It is written as .partial-… and renamed when complete, so every folder with a
manifest is a complete backup.

Running VMs are backed up without stopping them: libvirt freezes a point in time
(QEMU keeps the original data of blocks the VM overwrites meanwhile), and qemu-img
reads that state through a private socket."""
import base64
import contextlib
import fcntl
import grp
import io
import hashlib
import json
import os
import pwd
import re
import select
import shutil
import signal
import socket
import stat
import subprocess
import tarfile
import tempfile
import time
import uuid as uuidlib
import xml.etree.ElementTree as ET

import incus
from agent_common import AgentError, Cancelled, load_json, log, lv, run, uuid_arg, write_file

TARGETS = "/etc/myvirt/targets.json"       # root only: contains the SMB passwords
MOUNTS = "/run/myvirt-mnt"
ROOT_NAME = "MyVirt-Backups"
NVRAM_DIR = "/var/lib/libvirt/qemu/nvram"
TPM_DIR = "/var/lib/libvirt/swtpm"
XFER_DIR = "/run/myvirt"
# only folders below these may be used as a backup target
FOLDER_ROOTS = ("/mnt", "/media", "/srv", "/data", "/backup", "/var/lib/myvirt/backups")
ID_RE = re.compile(r"^[a-z0-9]{6,32}$")
ENTRY_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,80}_[0-9a-f]{8}/[0-9]{8}-[0-9]{6}$")
NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,62}$")
FS_UUID_RE = re.compile(r"^[A-Za-z0-9-]{4,40}$")
GiB = 1024 ** 3
FS_TYPES = {"ext2", "ext3", "ext4", "xfs", "btrfs", "vfat", "exfat", "ntfs", "ntfs3", "f2fs"}


# ================================================================== targets

def _targets() -> dict:
    return load_json(TARGETS, {})


def _target(req: dict) -> dict:
    tid = str(req.get("target") or "")
    t = _targets().get(tid)
    if not ID_RE.match(tid) or not t:
        raise AgentError("This backup target does not exist any more")
    return {**t, "id": tid}


def _line(v, what: str, limit: int = 256) -> str:
    v = str(v or "")
    if len(v) > limit or any(ord(c) < 32 for c in v):
        raise AgentError(f"{what} contains invalid characters")
    return v


def _subdir(v) -> str:
    parts = [p for p in _line(v, "The folder").replace("\\", "/").split("/") if p]
    if any(p in (".", "..") for p in parts):
        raise AgentError("The folder must not contain '..'")
    return "/".join(parts)


def check_target(t: dict, old: dict | None = None) -> dict:
    kind = t.get("type")
    if kind == "smb":
        raw = _line(t.get("share"), "The share").strip().replace("\\", "/").strip("/")
        parts = [p for p in raw.split("/") if p]
        if len(parts) < 2 or not re.match(r"^[A-Za-z0-9._-]{1,253}$", parts[0]) or \
                any(p in (".", "..") for p in parts) or "," in raw:
            raise AgentError(r"The share must look like \\nas\backup or //192.168.1.5/backup")
        pw = t.get("password")
        if pw is None and old:  # unchanged in the dialog
            pw = old.get("password", "")
        return {"type": "smb", "host": parts[0], "share": parts[1], "subdir": _subdir("/".join(parts[2:])),
                "username": _line(t.get("username"), "The user name"), "password": _line(pw, "The password"),
                "domain": _line(t.get("domain"), "The domain"), "encrypt": bool(t.get("encrypt"))}
    if kind == "drive":
        fs = str(t.get("uuid") or "")
        if not FS_UUID_RE.match(fs):
            raise AgentError("Choose a drive")
        return {"type": "drive", "uuid": fs, "subdir": _subdir(t.get("subdir"))}
    if kind == "folder":
        path = os.path.realpath(_line(t.get("path"), "The folder", 1024))
        if not os.path.isabs(str(t.get("path") or "")) or path in FOLDER_ROOTS[:5] and not os.path.ismount(path) \
                or not _folder_ok(path):
            raise AgentError(f"Use a folder below {', '.join(FOLDER_ROOTS[:5])}, e.g. /mnt/data/backups")
        return {"type": "folder", "path": path}
    raise AgentError("Unknown kind of backup target")


def _folder_ok(path: str) -> bool:
    return any(path == r or path.startswith(r + "/") for r in FOLDER_ROOTS)


def op_target_save(req: dict, _ch) -> dict:
    tid = str(req.get("target") or "")
    if not ID_RE.match(tid):
        raise AgentError("invalid id")
    all_t = _targets()
    new = check_target(req.get("settings") or {}, all_t.get(tid))
    with mounted({**new, "id": tid + "new"}) as root:  # must work before it is saved
        probe = os.path.join(root, ".myvirt-write-test")
        try:
            with open(probe, "w") as f:
                f.write("ok")
            os.unlink(probe)
        except OSError as e:
            raise AgentError(f"The target is reachable, but not writable: {e.strerror}") from None
        info = _space(root)
    all_t[tid] = new
    write_file(TARGETS, json.dumps(all_t, indent=1))
    return info


def op_target_delete(req: dict, _ch) -> dict:
    all_t = _targets()
    all_t.pop(str(req.get("target")), None)
    write_file(TARGETS, json.dumps(all_t, indent=1))
    return {}


def _space(path: str) -> dict:
    u = shutil.disk_usage(path)
    return {"total": u.total, "free": u.free}


@contextlib.contextmanager
def mounted(t: dict):
    """Mount the target if needed and yield MyVirt's folder on it. It is unmounted again
    when the last user is done, so a USB drive can be unplugged between backups."""
    if t["type"] == "folder":
        if not _folder_ok(os.path.realpath(t["path"])):
            raise AgentError("This folder is not allowed as a backup target")
        root = os.path.join(t["path"], ROOT_NAME)
        if os.path.islink(root):
            raise AgentError("The backup folder is a link")
        try:
            os.makedirs(root, mode=0o700, exist_ok=True)
        except OSError as e:
            raise AgentError(f"The folder {t['path']} cannot be used: {e.strerror}") from None
        yield root
        return
    os.makedirs(MOUNTS, mode=0o700, exist_ok=True)
    mnt = f"{MOUNTS}/{t['id']}"
    lock = open(f"{MOUNTS}/{t['id']}.lock", "w")
    try:
        fcntl.flock(lock, fcntl.LOCK_EX)
        os.makedirs(mnt, mode=0o700, exist_ok=True)
        if not os.path.ismount(mnt):
            _mount(t, mnt)
        fcntl.flock(lock, fcntl.LOCK_SH)
        root = os.path.join(mnt, *[p for p in t["subdir"].split("/") if p], ROOT_NAME)
        try:
            os.makedirs(root, exist_ok=True)
        except OSError as e:
            raise AgentError(f"The backup folder cannot be created on the target: {e.strerror}") from None
        if not os.path.realpath(root).startswith(os.path.realpath(mnt) + "/"):
            raise AgentError("The backup folder is a link that leads out of the target")
        yield root
    finally:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            if os.path.ismount(mnt):
                if run(["umount", mnt], quiet=True).returncode != 0:
                    run(["umount", "-l", mnt])
            if not os.path.ismount(mnt):
                os.rmdir(mnt)
        except OSError:
            pass  # another operation still uses it
        lock.close()


def _mount(t: dict, mnt: str) -> None:
    opts = "nosuid,nodev,noexec"
    if t["type"] == "smb":
        cred = f"{MOUNTS}/{t['id']}.cred"
        lines = [f"username={t['username'] or 'guest'}", f"password={t['password']}"]
        if t["domain"]:
            lines.append(f"domain={t['domain']}")
        write_file(cred, "\n".join(lines) + "\n")
        # nobrl: the locks of qemu-img stay local; on the NAS they would block its own writing
        opts += f",credentials={cred},uid=0,gid=0,file_mode=0600,dir_mode=0700,soft,nobrl"
        opts += ",seal" if t["encrypt"] else ""
        opts += "" if t["username"] else ",sec=none"
        try:
            r = run(["mount", "-t", "cifs", f"//{t['host']}/{t['share']}", mnt, "-o", opts], timeout=60)
        finally:
            os.unlink(cred)
        if r.returncode != 0:
            raise AgentError(_smb_error(t, r.stderr))
        return
    dev = f"/dev/disk/by-uuid/{t['uuid']}"
    if not os.path.exists(dev):
        raise AgentError("The backup drive is not connected")
    fs = run(["blkid", "-o", "value", "-s", "TYPE", dev], quiet=True).stdout.strip()
    if fs not in FS_TYPES:
        raise AgentError(f"The drive has no usable file system ({fs or 'none'})")
    cmd = ["mount", "-o", opts, dev, mnt]
    if fs in ("ntfs", "ntfs3"):
        cmd = ["mount", "-t", "ntfs3", "-o", opts, dev, mnt]
    r = run(cmd)
    if r.returncode != 0:
        raise AgentError("The drive could not be mounted: " + (r.stderr or r.stdout).strip()[:300])


def _smb_error(t: dict, err: str) -> str:
    where = f"//{t['host']}/{t['share']}"
    if "(13)" in err:
        return f"{where}: access denied – check user name and password"
    if "(2)" in err or "(6)" in err:
        return f"{where}: this share does not exist on the server"
    if "(113)" in err or "(110)" in err or "(111)" in err or "(112)" in err or "could not resolve" in err:
        return f"{where}: the server does not answer – check its name or address"
    return f"{where} could not be connected: {err.strip().splitlines()[0][:300] if err.strip() else 'unknown error'}"


def op_target_status(req: dict, _ch) -> dict:
    with mounted(_target(req)) as root:
        return _space(root)


# ================================================================== list / delete / retention

def _entries(root: str) -> list[dict]:
    out = []
    for folder in sorted(os.listdir(root)):
        fp = os.path.join(root, folder)
        if folder.startswith(".") or not os.path.isdir(fp):
            continue
        for ts in sorted(os.listdir(fp)):
            eid = f"{folder}/{ts}"
            if ENTRY_RE.match(eid):
                m = load_json(os.path.join(fp, ts, "manifest.json"), None)
                if isinstance(m, dict) and m.get("format") == 1:
                    out.append({**m, "id": eid})
    return out


def _entry(root: str, req: dict) -> tuple[str, dict]:
    eid = str(req.get("backup") or "")
    path = os.path.join(root, eid)
    if not ENTRY_RE.match(eid) or os.path.realpath(path) != os.path.join(os.path.realpath(root), eid):
        raise AgentError("invalid backup")
    m = load_json(os.path.join(path, "manifest.json"), None)
    if not isinstance(m, dict) or m.get("format") != 1:
        raise AgentError("This backup does not exist any more")
    return path, {**m, "id": eid}


def op_list(req: dict, _ch) -> dict:
    with mounted(_target(req)) as root:
        return {"backups": _entries(root), **_space(root)}


def _remove(path: str) -> None:
    # without its manifest an interrupted deletion is not taken for a backup
    m = os.path.join(path, "manifest.json")
    if os.path.exists(m):
        os.unlink(m)
    shutil.rmtree(path)
    with contextlib.suppress(OSError):
        os.rmdir(os.path.dirname(path))  # last backup of this VM


def op_delete(req: dict, _ch) -> dict:
    with mounted(_target(req)) as root:
        path, m = _entry(root, req)
        if m.get("protected"):
            raise AgentError("This backup is protected – remove the protection first")
        _remove(path)
    return {}


def op_protect(req: dict, _ch) -> dict:
    with mounted(_target(req)) as root:
        path, m = _entry(root, req)
        m.pop("id")
        m["protected"] = bool(req.get("protected"))
        write_file(os.path.join(path, "manifest.json"), json.dumps(m, indent=1))
    return {}


def retention(entries: list[dict], keep: dict, now: float | None = None) -> set[str]:
    """Ids to delete. A backup stays if ANY rule wants it: the newest `last`, everything
    younger than `days`, and the newest one of each of the most recent `daily` days /
    `weekly` weeks / `monthly` months that have a backup. The newest backup always stays."""
    now = time.time() if now is None else now
    k = {n: max(0, int(keep.get(n) or 0)) for n in ("last", "days", "daily", "weekly", "monthly")}
    if not any(k.values()):
        return set()
    items = sorted(entries, key=lambda e: -e["ts"])
    stay = {e["id"] for e in items[:max(1, k["last"])]} | {e["id"] for e in items if e.get("protected")}
    if k["days"]:
        stay |= {e["id"] for e in items if now - e["ts"] < k["days"] * 86400}
    for rule, fmt in (("daily", "%Y-%j"), ("weekly", "%G-%V"), ("monthly", "%Y-%m")):
        seen: set[str] = set()
        for e in items:
            slot = time.strftime(fmt, time.localtime(e["ts"]))
            if slot not in seen and len(seen) < k[rule]:
                seen.add(slot)
                stay.add(e["id"])
    return {e["id"] for e in items} - stay


def op_prune(req: dict, _ch) -> dict:
    """Apply the retention of one job to the backups this job made of one VM on this server."""
    gid, job, removed = uuid_arg(req), str(req.get("job") or ""), []
    if not job:
        raise AgentError("invalid job")
    with mounted(_target(req)) as root:
        mine = [e for e in _entries(root) if e.get("guest_id") == gid and e.get("job") == job]
        for eid in sorted(retention(mine, req.get("keep") or {})):
            _remove(os.path.join(root, eid))
            removed.append(eid)
    return {"removed": removed}


# ================================================================== qemu-img with progress

def _qemu_img(args: list[str], ch, lo: float, hi: float, msg: str) -> None:
    """Run `qemu-img … -p`, map its progress to lo..hi percent, stop it when cancelled."""
    log("+ qemu-img " + " ".join(args))
    p = subprocess.Popen(["qemu-img"] + args, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                         stderr=subprocess.PIPE, env=dict(os.environ, LC_ALL="C"))
    tail, err, last = b"", b"", 0.0
    try:
        fds = {p.stdout.fileno(), p.stderr.fileno()}
        while fds:
            r, _, _ = select.select(list(fds), [], [], 1)
            for fd in r:
                data = os.read(fd, 65536)
                if not data:
                    fds.discard(fd)
                elif fd == p.stderr.fileno():
                    err = (err + data)[-2000:]
                else:
                    tail = (tail + data)[-64:]
            m = re.findall(rb"\((\d+\.\d+)/100%\)", tail)
            if m and time.time() - last > 0.8:
                last = time.time()
                ch.progress(lo + (hi - lo) * float(m[-1]) / 100, msg)
            else:
                ch.check()
        if p.wait() != 0:
            raise AgentError("Copying the disk failed: " + (err.decode(errors="replace").strip()[-400:] or "unknown error"))
    finally:
        if p.poll() is None:
            p.kill()
            p.wait()


def _img_info(path: str) -> dict:
    r = run(["qemu-img", "info", "-U", "--output=json", path], quiet=True, check=True)
    return json.loads(r.stdout)


# ================================================================== reading a VM

def _libvirt_new() -> bool:
    """libvirt >= 10.10 stores UEFI variables as QCOW2, needed for snapshots of running UEFI VMs."""
    return lv().getLibVersion() >= 10010000


def _domain(gid: str):
    import libvirt
    try:
        return lv().lookupByUUIDString(gid)
    except libvirt.libvirtError:
        raise AgentError("The VM does not exist any more") from None


def _disks(root: ET.Element) -> tuple[list[dict], list[str]]:
    """(disk images to save, disks that are left out)"""
    out, skipped = [], []
    for d in root.findall("./devices/disk"):
        if d.get("device") not in (None, "disk"):
            continue
        dev, src, drv = d.find("./target").get("dev"), d.find("./source"), d.find("./driver")
        if src is None or not src.get("file"):
            skipped.append(f"{dev} (physical disk {src.get('dev') if src is not None else '?'})")
            continue
        if not re.match(r"^[a-z]{2,4}[a-z0-9]{1,8}$", dev):
            raise AgentError(f"unexpected disk name {dev}")
        out.append({"dev": dev, "path": src.get("file"), "fmt": (drv.get("type") if drv is not None else "") or "raw"})
    return out, skipped


@contextlib.contextmanager
def _vm_source(dom, disks: list[dict], freeze: bool, ch):
    """Yield {dev: qemu-img arguments to read that disk}, all disks from the same moment."""
    import libvirt
    if not dom.isActive() or not disks:
        yield {d["dev"]: ["-f", d["fmt"], d["path"]] for d in disks}, "stopped"
        return
    if dom.jobInfo()[0] != libvirt.VIR_DOMAIN_JOB_NONE:
        raise AgentError("Another backup or snapshot of this VM is still running")
    sock = f"/var/lib/libvirt/qemu/domain-{dom.ID()}-{dom.name()[:20]}/mvbackup.sock"
    if not os.path.isdir(os.path.dirname(sock)):
        raise AgentError("The VM's runtime folder was not found")
    b = ET.Element("domainbackup", mode="pull")
    ET.SubElement(b, "server", transport="unix", socket=sock)
    bd = ET.SubElement(b, "disks")
    names = {d["dev"] for d in disks}
    scratch = []
    for d in ET.fromstring(dom.XMLDesc(0)).findall("./devices/disk"):
        dev = d.find("./target").get("dev")
        if dev in names:
            path = next(x["path"] for x in disks if x["dev"] == dev) + ".backup-tmp"
            if os.path.exists(path):
                os.unlink(path)  # left behind by a crash
            scratch.append(path)
            e = ET.SubElement(bd, "disk", name=dev, backup="yes", type="file", exportname=dev)
            ET.SubElement(e, "scratch", file=path)
            names.discard(dev)
        else:
            ET.SubElement(bd, "disk", name=dev, backup="no")
    if names:
        raise AgentError(f"The disk {', '.join(sorted(names))} was added while the VM was running – restart the VM first")
    frozen = False
    if freeze and dom.state()[0] == libvirt.VIR_DOMAIN_RUNNING:
        try:
            dom.fsFreeze()
            frozen = True
        except libvirt.libvirtError:
            pass  # no guest agent: like a power cut, which every modern file system survives
    try:
        dom.backupBegin(ET.tostring(b, encoding="unicode"), None)
    except libvirt.libvirtError as e:
        raise AgentError(f"The backup could not be started: {e.get_error_message()}") from None
    finally:
        if frozen:
            with contextlib.suppress(libvirt.libvirtError):
                dom.fsThaw()
    try:
        yield ({d["dev"]: ["-f", "raw", f"nbd+unix:///{d['dev']}?socket={sock}"] for d in disks},
               "running, file systems frozen" if frozen else "running")
    finally:
        with contextlib.suppress(libvirt.libvirtError):
            dom.abortJob()
        for p in scratch:
            for _ in range(20):
                if not os.path.exists(p):
                    break
                time.sleep(0.1)
            with contextlib.suppress(OSError):
                os.unlink(p)


def _nvram_path(root: ET.Element) -> str | None:
    el = root.find("./os/nvram")
    p = el.text.strip() if el is not None and el.text else None
    return p if p and os.path.isfile(p) else None


def _tpm_tar(gid: str) -> bytes | None:
    d = f"{TPM_DIR}/{gid}"
    if not os.path.isdir(d):
        return None
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w") as t:
        t.add(d, arcname=".", filter=lambda i: i if i.isfile() or i.isdir() else None)
    return buf.getvalue()


# ================================================================== backup

def op_run(req: dict, ch) -> dict:
    gid = uuid_arg(req)
    with mounted(_target(req)) as root:
        if _space(root)["free"] < GiB:
            raise AgentError("The backup target is full (less than 1 GiB free)")
        if req.get("kind") == "ct":
            return _backup_ct(req, gid, root, ch)
        return _backup_vm(req, gid, root, ch)


@contextlib.contextmanager
def _new_entry(root: str, name: str, gid: str):
    """A folder that becomes visible as a backup only when everything in it is complete."""
    safe = re.sub(r"[^A-Za-z0-9._-]", "-", name)[:80].lstrip("._-") or "vm"
    folder = os.path.join(root, f"{safe}_{gid[:8]}")
    os.makedirs(folder, mode=0o700, exist_ok=True)
    mine = f".partial-{socket.gethostname()}-"
    for old in os.listdir(folder):  # an interrupted run of this server
        if old.startswith(mine):
            shutil.rmtree(os.path.join(folder, old), ignore_errors=True)
    ts = time.time()
    while True:  # a small machine can be backed up twice within a second
        stamp = time.strftime("%Y%m%d-%H%M%S", time.localtime(ts))
        if not os.path.exists(os.path.join(folder, stamp)):
            break
        ts += 1
    tmp = os.path.join(folder, mine + stamp)
    os.mkdir(tmp, 0o700)
    m = {"format": 1, "ts": ts, "name": name, "guest_id": gid, "host": socket.gethostname(), "protected": False}
    try:
        yield tmp, m
        m["size"] = sum(os.path.getsize(os.path.join(tmp, f)) for f in os.listdir(tmp))
        write_file(os.path.join(tmp, "manifest.json"), json.dumps(m, indent=1))
        final = os.path.join(folder, stamp)
        if os.path.exists(final):
            raise AgentError("A backup with the same time already exists")
        os.rename(tmp, final)
        m["id"] = f"{os.path.basename(folder)}/{stamp}"
    except BaseException:
        shutil.rmtree(tmp, ignore_errors=True)
        with contextlib.suppress(OSError):
            os.rmdir(folder)
        raise


def _backup_vm(req: dict, gid: str, root: str, ch) -> dict:
    import libvirt
    dom = _domain(gid)
    xml = dom.XMLDesc(libvirt.VIR_DOMAIN_XML_INACTIVE | libvirt.VIR_DOMAIN_XML_SECURE)
    conf = ET.fromstring(xml)
    disks, skipped = _disks(conf)
    with _new_entry(root, dom.name(), gid) as (tmp, m):
        m.update(kind="vm", job=str(req.get("job") or ""), job_name=_line(req.get("job_name"), "The job name"),
                 note=_line(req.get("note"), "The note", 500), skipped=skipped, disks=[])
        with _vm_source(dom, disks, req.get("freeze", True), ch) as (src, how):
            m["state"] = how
            write_file(os.path.join(tmp, "domain.xml"), xml)
            nv = _nvram_path(conf)
            if nv:
                shutil.copyfile(nv, os.path.join(tmp, "nvram.img"))
            tpm = _tpm_tar(gid)
            if tpm:
                with open(os.path.join(tmp, "tpm.tar"), "wb") as f:
                    f.write(tpm)
            sizes = [_img_info(d["path"]) for d in disks]
            total = sum(max(1, s.get("actual-size", 1)) for s in sizes) or 1
            share = 0.5 if req.get("verify") else 1.0
            done = 0.0
            for d, s in zip(disks, sizes):
                part = max(1, s.get("actual-size", 1)) / total * 100
                out = os.path.join(tmp, d["dev"] + ".qcow2")
                opts = ["-c", "-o", "compression_type=zstd"] if req.get("compress", True) else []
                _qemu_img(["convert", "-p", "-m", "8"] + opts +
                          src[d["dev"]][:2] + ["-O", "qcow2", src[d["dev"]][2], out],
                          ch, done, done + part * share, f"Saving disk {d['dev']}")
                if req.get("verify"):
                    _qemu_img(["compare", "-p", "-f", src[d["dev"]][1], "-F", "qcow2", src[d["dev"]][2], out],
                              ch, done + part * share, done + part, f"Checking disk {d['dev']}")
                done += part
                m["disks"].append({"dev": d["dev"], "fmt": d["fmt"], "capacity": s["virtual-size"],
                                   "file": d["dev"] + ".qcow2", "size": os.path.getsize(out)})
            m["verified"] = bool(req.get("verify"))
    return m


def _backup_ct(req: dict, gid: str, root: str, ch) -> dict:
    inst = _instance(gid)
    name = inst["name"]
    with _new_entry(root, name, gid) as (tmp, m):
        m.update(kind="ct", job=str(req.get("job") or ""), job_name=_line(req.get("job_name"), "The job name"),
                 note=_line(req.get("note"), "The note", 500), skipped=[], disks=[],
                 state="running" if inst["status"] == "Running" else "stopped")
        size, out, sha = 0, os.path.join(tmp, "container.tar"), hashlib.sha256()
        with ct_export(name, bool(req.get("compress", True)), ch) as (length, stream):
            with open(out, "wb") as f:
                while True:
                    buf = stream.read(1024 * 1024)
                    if not buf:
                        break
                    f.write(buf)
                    sha.update(buf)
                    size += len(buf)
                    ch.progress(50 + 40 * size / max(length, size, 1), "Saving to the target")
                f.flush()
                os.fsync(f.fileno())
                with contextlib.suppress(OSError):  # so that checking reads the target, not the memory
                    os.posix_fadvise(f.fileno(), 0, 0, os.POSIX_FADV_DONTNEED)
        if length and size != length:
            raise AgentError("The container was not saved completely")
        if req.get("verify"):
            back, done = hashlib.sha256(), 0
            with open(out, "rb") as f:
                while buf := f.read(4 * 1024 * 1024):
                    back.update(buf)
                    done += len(buf)
                    ch.progress(90 + 10 * done / max(size, 1), "Checking the backup")
            if back.digest() != sha.digest():
                raise AgentError("The backup differs from the container after writing it – check the target drive")
        m["verified"] = bool(req.get("verify"))
    return m


def _instance(gid: str) -> dict:
    try:
        for i in incus.call("GET", "/1.0/instances?recursion=1"):
            if (i.get("config") or {}).get("volatile.uuid") == gid:
                return i
    except incus.IncusError as e:
        raise AgentError(str(e)) from None
    raise AgentError("The container does not exist any more")


@contextlib.contextmanager
def ct_export(name: str, compress: bool, ch):
    """(size, readable stream) of a complete export of a container, without its snapshots."""
    bname = "myvirt-" + uuidlib.uuid4().hex[:8]
    base = f"/1.0/instances/{incus.q(name)}/backups"
    conn = None
    try:
        incus.run("POST", base, {"name": bname, "instance_only": True, "optimized_storage": False,
                                 "compression_algorithm": "zstd" if compress else "none"},
                  on_wait=lambda _op: ch.progress(10, "Packing the container"))
        conn, r = incus.open_request("GET", f"{base}/{bname}/export", timeout=300)
        yield int(r.headers.get("Content-Length") or 0), r
    except incus.IncusError as e:
        raise AgentError(f"The container could not be exported: {e}") from None
    finally:
        if conn:
            conn.close()
        with contextlib.suppress(incus.IncusError):
            incus.run("DELETE", f"{base}/{bname}")


# ================================================================== creating a VM from saved data

class Plan:
    """New VM (or replacement of an existing one) from a saved configuration.
    prepare() decides names and paths, the caller fills the disks, finish() defines the VM.
    Nothing existing is touched before finish()."""

    def __init__(self, xml: str, *, name: str | None, replace: bool, folder: str, network: str | None,
                 disks: list[dict], new_identity: bool):
        import libvirt
        self.root = ET.fromstring(xml)
        if self.root.tag != "domain":
            raise AgentError("The saved configuration is not usable")
        self.replace, self.old = replace, None
        gid = (self.root.findtext("./uuid") or "").strip().lower()
        self.name = name or self.root.findtext("./name")
        if not NAME_RE.match(self.name or ""):
            raise AgentError("The VM name is not valid")
        if replace:
            with contextlib.suppress(libvirt.libvirtError):
                self.old = lv().lookupByUUIDString(gid)
            if self.old:
                if self.old.isActive():
                    raise AgentError("Shut the VM down before replacing it")
                self.name = self.old.name()
        if not self.old:
            for d in lv().listAllDomains(0):
                if d.name() == self.name:
                    raise AgentError(f"A VM named '{self.name}' already exists")
                if d.UUIDString() == gid:
                    new_identity = True  # the original still exists on this server
        self.uuid = str(uuidlib.uuid4()) if new_identity or not gid else gid
        self.new_identity = new_identity
        self.created: list[str] = []
        self._pool_folder(folder)
        self.disks = self._plan_disks(disks)
        self._adapt(network)

    def _pool_folder(self, folder: str) -> None:
        """Disks may only be created in the folder of a libvirt storage pool."""
        for p in lv().listAllStoragePools(0):
            path = ET.fromstring(p.XMLDesc(0)).findtext("./target/path")
            if path and p.isActive() and os.path.realpath(path) == os.path.realpath(folder):
                self.folder, self.pool = path, p
                return
        raise AgentError("The storage pool does not exist")

    def _plan_disks(self, disks: list[dict]) -> list[dict]:
        out, n = [], 0
        want = sum(d["capacity"] for d in disks if d.get("size") is None) or sum(d.get("size") or 0 for d in disks)
        free = shutil.disk_usage(self.folder).free
        if free < min(want, 2 * GiB) + GiB:
            raise AgentError(f"Not enough free space in {self.folder} ({free / GiB:.1f} GiB)")
        for d in disks:
            fmt = d["fmt"] if d["fmt"] in ("qcow2", "raw") else "qcow2"
            ext = ".qcow2" if fmt == "qcow2" else ".img"
            while os.path.exists(f"{self.folder}/{self.name}-disk{n}{ext}"):
                n += 1
            path = f"{self.folder}/{self.name}-disk{n}{ext}"
            n += 1
            cap = int(d["capacity"])
            if not 0 < cap <= 1024 ** 5:
                raise AgentError("invalid disk size")
            self.created.append(path)
            r = run(["qemu-img", "create", "-q", "-f", fmt, path, str(cap)], check=False)
            if r.returncode != 0:
                self.cancel()
                raise AgentError("The disk could not be created: " + r.stderr.strip()[-300:])
            os.chmod(path, 0o600)
            out.append({"dev": d["dev"], "path": path, "fmt": fmt})
        return out

    def _adapt(self, network: str | None) -> None:
        """Make the configuration fit this server and the new identity."""
        r = self.root
        r.find("./name").text = self.name
        u = r.find("./uuid")
        if u is None:
            u = ET.Element("uuid")
            r.insert(1, u)
        u.text = self.uuid
        r.attrib.pop("id", None)
        dev = r.find("./devices")
        by_dev = {d["dev"]: d["path"] for d in self.disks}
        for d in list(dev.findall("./disk")):
            t, src = d.find("./target").get("dev"), d.find("./source")
            if d.get("device") in (None, "disk"):
                if t in by_dev:
                    for k in list(src.attrib):
                        del src.attrib[k]
                    src.set("file", by_dev[t])
                    for b in d.findall("./backingStore"):
                        d.remove(b)
                elif self.new_identity or src is None or not os.path.exists(src.get("dev") or "/nonexistent"):
                    dev.remove(d)  # physical disk: stays with the original VM
            elif src is not None and not os.path.exists(src.get("file") or "/nonexistent"):
                d.remove(src)  # the ISO is not on this server: empty drive
        if self.new_identity:
            for h in dev.findall("./hostdev"):
                dev.remove(h)
        nets = {n.name() for n in lv().listAllNetworks(0)}
        for i in dev.findall("./interface"):
            if self.new_identity and i.find("./mac") is not None:
                i.remove(i.find("./mac"))
            src = i.find("./source")
            if src is None:
                continue
            if i.get("type") == "network" and src.get("network") not in nets or \
                    i.get("type") == "bridge" and not os.path.isdir(f"/sys/class/net/{src.get('bridge')}/bridge"):
                kind, _, target = (network or "network:default").partition(":")
                for k in list(src.attrib):
                    del src.attrib[k]
                i.set("type", "bridge" if kind == "bridge" else "network")
                src.set("bridge" if kind == "bridge" else "network", target)
        if lv().getLibVersion() < 9001000:  # newer versions add this watchdog to every VM by themselves
            for w in dev.findall("./watchdog[@model='itco']"):
                dev.remove(w)
        typ = r.find("./os/type")
        if typ is not None and typ.get("machine"):
            caps = lv().getCapabilities()
            if f">{typ.get('machine')}<" not in caps:  # made by a newer QEMU
                typ.set("machine", "q35" if "q35" in typ.get("machine") else "pc")

    def finish(self, nvram: bytes | None, tpm: bytes | None, final_paths: bool = True) -> str:
        """Define the VM. For a replacement the old disks are removed afterwards."""
        import libvirt
        old_files: list[str] = []
        if self.old:
            old_files = [d["path"] for d in _disks(ET.fromstring(self.old.XMLDesc(libvirt.VIR_DOMAIN_XML_INACTIVE)))[0]]
            if self.old.isActive():
                raise AgentError("The VM was started meanwhile – nothing was changed")
        self._nvram(nvram)
        xml = ET.tostring(self.root, encoding="unicode")
        if self.old:
            for s in self.old.listAllSnapshots(0):  # they belong to the disks that are replaced
                s.delete(libvirt.VIR_DOMAIN_SNAPSHOT_DELETE_METADATA_ONLY)
        try:
            dom = lv().defineXML(xml)
        except libvirt.libvirtError as e:
            raise AgentError(f"libvirt refused the configuration: {e.get_error_message()}") from None
        if tpm:
            self._tpm(tpm)
        self.created = []
        for f in old_files:
            if not self._used(f):
                with contextlib.suppress(OSError):
                    os.unlink(f)
        with contextlib.suppress(libvirt.libvirtError):
            self.pool.refresh(0)
        return dom.UUIDString()

    @staticmethod
    def _used(path: str) -> bool:
        import libvirt
        return any(f"'{path}'" in d.XMLDesc(libvirt.VIR_DOMAIN_XML_INACTIVE) for d in lv().listAllDomains(0))

    def _nvram(self, data: bytes | None) -> None:
        el = self.root.find("./os/nvram")
        if el is None:
            return
        path = f"{NVRAM_DIR}/{self.name}_VARS.fd"
        el.text = path
        if data is None:
            return
        os.makedirs(NVRAM_DIR, exist_ok=True)
        tmp = path + ".new"
        with open(tmp, "wb") as f:
            f.write(data)
        qcow = data[:4] == b"QFI\xfb"
        if qcow and not _libvirt_new():
            run(["qemu-img", "convert", "-f", "qcow2", "-O", "raw", tmp, tmp + "2"], check=True)
            os.replace(tmp + "2", tmp)
            qcow = False
        if not _libvirt_new():
            for e in (el, self.root.find("./os/loader")):
                for k in ("format", "templateFormat") if e is not None else ():
                    e.attrib.pop(k, None)
        else:
            el.set("format", "qcow2" if qcow else "raw")
        _own_by_qemu(tmp)
        os.replace(tmp, path)

    def _tpm(self, data: bytes) -> None:
        d = f"{TPM_DIR}/{self.uuid}"
        shutil.rmtree(d, ignore_errors=True)
        os.makedirs(d)
        for p in (TPM_DIR, d):  # the TPM emulator runs as its own user and must get through (the agent's umask is 077)
            os.chmod(p, 0o711)
        with tarfile.open(fileobj=io.BytesIO(data)) as t:
            t.extractall(d, filter="data")  # refuses paths outside, links and devices
        os.chmod(d, 0o711)  # the archive contains the folder itself, too
        user = next((u for u in ("swtpm", "tss") if _user(u)), "root")
        pw = pwd.getpwnam(user)
        for base, _dirs, files in os.walk(d):
            if base != d:
                os.chown(base, pw.pw_uid, pw.pw_gid)
                os.chmod(base, 0o700)
            for f in files:
                os.chown(os.path.join(base, f), pw.pw_uid, pw.pw_gid)
                os.chmod(os.path.join(base, f), 0o600)

    def cancel(self) -> None:
        for p in self.created:
            with contextlib.suppress(OSError):
                os.unlink(p)
        self.created = []


def _tpm_readable(data: bytes) -> bool:
    """Can the TPM emulator of this server read this state? Older versions cannot read that of newer ones."""
    d = tempfile.mkdtemp(prefix="check-", dir=TPM_DIR if os.path.isdir(TPM_DIR) else None)
    p = None
    try:
        with tarfile.open(fileobj=io.BytesIO(data)) as t:
            t.extractall(d, filter="data")
        if not os.path.isdir(f"{d}/tpm2"):
            return True
        ctl = f"{d}/ctl"
        p = subprocess.Popen(["swtpm", "socket", "--tpm2", "--tpmstate", f"dir={d}/tpm2", "--ctrl", f"type=unixio,path={ctl}"],
                             stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        for _ in range(100):
            if os.path.exists(ctl) or p.poll() is not None:
                break
            time.sleep(0.05)
        r = subprocess.run(["swtpm_ioctl", "--unix", ctl, "-i"], capture_output=True, text=True, timeout=20)
        return r.returncode == 0 or "TPM result" not in r.stdout + r.stderr  # anything else says nothing about the data
    except (OSError, tarfile.TarError, subprocess.TimeoutExpired) as e:
        log(f"checking the TPM state: {e}")
        return True
    finally:
        if p:
            p.kill()
            p.wait()
        shutil.rmtree(d, ignore_errors=True)


def _user(name: str) -> bool:
    try:
        pwd.getpwnam(name)
        return True
    except KeyError:
        return False


def _own_by_qemu(path: str) -> None:
    os.chown(path, pwd.getpwnam("libvirt-qemu").pw_uid, grp.getgrnam("kvm").gr_gid)
    os.chmod(path, 0o600)


# ================================================================== restore

def op_restore(req: dict, ch) -> dict:
    with mounted(_target(req)) as root:
        path, m = _entry(root, req)
        if m["kind"] == "ct":
            return _restore_ct(req, path, m, ch)
        with open(os.path.join(path, "domain.xml")) as f:
            xml = f.read()
        for d in m["disks"]:
            if not re.match(r"^[a-z0-9]{2,12}\.qcow2$", d["file"]) or \
                    os.path.getsize(os.path.join(path, d["file"])) != d["size"]:
                raise AgentError(f"The backup is damaged: {d['file']} is incomplete")
        replace = req.get("mode") == "replace"
        plan = Plan(xml, name=req.get("name") or None, replace=replace, folder=str(req.get("folder") or ""),
                    network=req.get("network"), disks=m["disks"], new_identity=not replace)
        try:
            total = sum(d["size"] for d in m["disks"]) or 1
            done = 0.0
            for d, p in zip(m["disks"], plan.disks):
                part = d["size"] / total * 98
                _qemu_img(["convert", "-p", "-n", "-m", "8", "-f", "qcow2", "-O", p["fmt"],
                           os.path.join(path, d["file"]), p["path"]], ch, done, done + part, f"Restoring disk {d['dev']}")
                done += part
            gid = plan.finish(_read(os.path.join(path, "nvram.img")), _read(os.path.join(path, "tpm.tar")))
        except BaseException:
            plan.cancel()
            raise
        return {"uuid": gid, "name": plan.name}


def _read(path: str) -> bytes | None:
    try:
        with open(path, "rb") as f:
            return f.read()
    except FileNotFoundError:
        return None


def _restore_ct(req: dict, path: str, m: dict, ch) -> dict:
    size = os.path.getsize(os.path.join(path, "container.tar"))
    with open(os.path.join(path, "container.tar"), "rb") as f:
        return ct_import(f, size, name=str(req.get("name") or m["name"]), old_id=m["guest_id"],
                         replace=req.get("mode") == "replace", network=req.get("network"), ch=ch)


def ct_import(stream, size: int, *, name: str, old_id: str, replace: bool, network: str | None, ch,
              move: bool = False) -> dict:
    """Create a container from an export. A replaced container is removed only after the import worked."""
    if not re.match(r"^[A-Za-z][A-Za-z0-9-]{0,61}[A-Za-z0-9]?$", name):
        raise AgentError("The container name may contain only letters, digits and '-'")

    class Reader:
        done = 0

        def read(self, n=-1):
            buf = stream.read(n if n and n > 0 else 1024 * 1024)
            self.done += len(buf)
            ch.progress(min(95, 95 * self.done / max(size, 1)), "Unpacking the container")
            return buf

    try:
        have = {(i.get("config") or {}).get("volatile.uuid"): i for i in incus.call("GET", "/1.0/instances?recursion=1")}
        names = {i["name"] for i in have.values()}
        old = have.get(old_id) if replace else None
        if old:
            name = old["name"]
            if old["status"] == "Running":
                raise AgentError("Stop the container before replacing it")
        elif name in names:
            raise AgentError(f"A container named '{name}' already exists")
        tmp = f"{name[:50]}-restore" if old else name
        incus.run("POST", "/1.0/instances", body=_Sized(Reader(), size),
                  headers={"Content-Type": "application/octet-stream", "X-Incus-name": tmp, "X-Incus-pool": incus.POOL},
                  on_wait=lambda _o: ch.check(), timeout=600)
        try:
            inst = incus.call("GET", f"/1.0/instances/{incus.q(tmp)}")
            if old_id in have and not old or not (replace or move):  # a copy: new identity
                c = inst["config"]
                for k in [k for k in c if k.startswith("volatile.") and k.endswith(".hwaddr")]:
                    c.pop(k)  # Incus chooses new ones, but it never replaces a missing id
                c["volatile.uuid"] = c["volatile.uuid.generation"] = str(uuidlib.uuid4())
                c["volatile.cloud-init.instance-id"] = str(uuidlib.uuid4())
            for d in inst["devices"].values():
                if d.get("type") == "nic" and d.get("parent") and not os.path.isdir(f"/sys/class/net/{d['parent']}"):
                    d["parent"] = _bridge(network or "network:default")
            incus.run("PUT", f"/1.0/instances/{incus.q(tmp)}",
                      {k: inst[k] for k in ("architecture", "config", "devices", "ephemeral", "profiles", "description")})
            if old:
                incus.run("DELETE", f"/1.0/instances/{incus.q(name)}")
                incus.run("POST", f"/1.0/instances/{incus.q(tmp)}", {"name": name})
        except BaseException:
            if not old or old["name"] in {i["name"] for i in incus.call("GET", "/1.0/instances?recursion=1")}:
                with contextlib.suppress(incus.IncusError):
                    incus.run("DELETE", f"/1.0/instances/{incus.q(tmp)}")
            raise
        inst = incus.call("GET", f"/1.0/instances/{incus.q(name)}")
        return {"uuid": inst["config"].get("volatile.uuid"), "name": name}
    except incus.IncusError as e:
        raise AgentError(f"The container could not be created: {e}") from None


class _Sized:
    """File-like request body with a known length for http.client."""

    def __init__(self, reader, size: int):
        self._r, self._size = reader, size

    def read(self, n=-1):
        return self._r.read(n)

    def __len__(self):
        return self._size


def _bridge(spec: str) -> str:
    import libvirt
    kind, _, name = spec.partition(":")
    if kind == "bridge" and re.match(r"^[A-Za-z0-9._-]{1,15}$", name):
        return name
    try:
        return ET.fromstring(lv().networkLookupByName(name).XMLDesc(0)).find("./bridge").get("name")
    except (libvirt.libvirtError, AttributeError):
        raise AgentError(f"The network {name} does not exist on this server") from None


# ================================================================== firmware

def op_nvram_prepare(req: dict, _ch) -> dict:
    """Store the UEFI variables of a stopped VM as QCOW2, so that it can be snapshotted while
    running. The old file stays next to it as .raw-backup."""
    import libvirt
    dom = _domain(uuid_arg(req))
    root = ET.fromstring(dom.XMLDesc(libvirt.VIR_DOMAIN_XML_INACTIVE | libvirt.VIR_DOMAIN_XML_SECURE))
    el = root.find("./os/nvram")
    if not _libvirt_new() or el is None or not el.text or el.get("format") == "qcow2" or dom.isActive():
        return {"changed": False}
    path = el.text.strip()
    if os.path.dirname(os.path.realpath(path)) != os.path.realpath(NVRAM_DIR):
        return {"changed": False}
    src = path if os.path.isfile(path) else el.get("template")
    if not src or not os.path.isfile(src) or el.get("templateFormat", "raw") != "raw" and src != path:
        return {"changed": False}
    tmp = path + ".new"
    run(["qemu-img", "convert", "-f", "raw", "-O", "qcow2", src, tmp], check=True)
    _own_by_qemu(tmp)
    had = os.path.isfile(path)
    if had:
        os.replace(path, path + ".raw-backup")
    os.replace(tmp, path)
    el.set("format", "qcow2")
    try:
        lv().defineXML(ET.tostring(root, encoding="unicode"))
    except libvirt.libvirtError as e:
        if had:
            os.replace(path + ".raw-backup", path)
        else:
            os.unlink(path)
        raise AgentError(f"The firmware settings could not be changed: {e.get_error_message()}") from None
    return {"changed": True}


# ================================================================== moving a VM to another server
# Source:       transfer.describe -> configuration, firmware, disk list
# Destination:  transfer.receive  -> creates empty disks and serves them on private sockets
# Source:       transfer.send     -> copies each disk into a socket the web service tunnels
#                                    to the destination over the authenticated HTTPS connection
# Destination:  "commit" on the same connection -> the VM is defined

def op_describe(req: dict, _ch) -> dict:
    import libvirt
    gid = uuid_arg(req)
    dom = _domain(gid)
    xml = dom.XMLDesc(libvirt.VIR_DOMAIN_XML_INACTIVE | libvirt.VIR_DOMAIN_XML_SECURE)
    root = ET.fromstring(xml)
    disks, skipped = _disks(root)
    nv = _nvram_path(root)
    tpm = _tpm_tar(gid)
    out = []
    for d in disks:
        info = _img_info(d["path"])
        out.append({"dev": d["dev"], "fmt": d["fmt"], "capacity": info["virtual-size"], "size": info.get("actual-size", 0)})
    return {"xml": xml, "disks": out, "skipped": skipped,
            "nvram": base64.b64encode(_read(nv)).decode() if nv else None,
            "tpm": base64.b64encode(tpm).decode() if tpm else None}


def op_send(req: dict, ch) -> dict:
    dom = _domain(uuid_arg(req))
    import libvirt
    disks, _ = _disks(ET.fromstring(dom.XMLDesc(libvirt.VIR_DOMAIN_XML_INACTIVE)))
    socks = req.get("sockets") or {}
    for d in disks:
        s = str(socks.get(d["dev"]) or "")
        if not re.match(r"^/var/lib/myvirt/transfer/[a-z0-9-]{1,60}\.sock$", s) or not stat.S_ISSOCK(os.stat(s).st_mode):
            raise AgentError("invalid transfer socket")
    sizes = [max(1, _img_info(d["path"]).get("actual-size", 1)) for d in disks]
    done = 0.0
    with _vm_source(dom, disks, True, ch) as (src, how):
        for d, s in zip(disks, sizes):
            part = s / sum(sizes) * 100
            _qemu_img(["convert", "-p", "-n", "-m", "16", "-W", *src[d["dev"]][:2], "-O", "raw", src[d["dev"]][2],
                       f"nbd+unix:///{d['dev']}?socket={socks[d['dev']]}"], ch, done, done + part, f"Copying disk {d['dev']}")
            done += part
    return {"state": how}


def op_receive(req: dict, ch) -> dict:
    d = req.get("vm") or {}
    disks = [{"dev": str(x["dev"]), "fmt": str(x["fmt"]), "capacity": int(x["capacity"]), "size": int(x.get("size") or 0)}
             for x in d.get("disks") or []]
    if any(not re.match(r"^[a-z]{2,4}[a-z0-9]{1,8}$", x["dev"]) for x in disks) or len(disks) > 64:
        raise AgentError("invalid disk list")
    plan = Plan(str(d.get("xml") or ""), name=req.get("name") or None, replace=False,
                folder=str(req.get("folder") or ""), network=req.get("network"), disks=disks,
                new_identity=not req.get("move"))
    b64 = lambda k: base64.b64decode(d[k]) if d.get(k) else None  # noqa: E731
    procs, socks = [], {}
    svc = pwd.getpwnam("myvirt")
    try:
        if d.get("tpm") and not _tpm_readable(b64("tpm")):
            raise AgentError("The TPM of this VM (Windows 11 needs it) was used with a newer Ubuntu and cannot be read "
                             "by this server. Upgrade Ubuntu on this server first.")
        if req.get("check"):  # only asked whether it would work
            plan.cancel()
            return {"checked": True}
        for p in plan.disks:
            s = f"{XFER_DIR}/xfer-{uuidlib.uuid4().hex[:12]}.sock"
            procs.append(subprocess.Popen(
                ["qemu-nbd", "--persistent", "--shared=1", "--discard=unmap", "--detect-zeroes=unmap", "-x", p["dev"],
                 "-f", p["fmt"], "-k", s, p["path"]], stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL))
            for _ in range(100):
                if os.path.exists(s) or procs[-1].poll() is not None:
                    break
                time.sleep(0.05)
            if not os.path.exists(s):
                raise AgentError("The disk could not be opened for receiving")
            os.chown(s, svc.pw_uid, svc.pw_gid)
            socks[p["dev"]] = s
        ch.send({"progress": 0, "message": "ready", "sockets": socks})
        line = b""
        while not line.endswith(b"\n"):  # "commit", or end of file when the transfer failed
            r, _, _ = select.select([ch.fd_in], [], [], 5)
            if r:
                c = os.read(ch.fd_in, 64)
                if not c:
                    raise Cancelled()
                line += c
        if line.strip() != b"commit":
            raise Cancelled()
        for p in procs:  # writes everything to disk before it ends
            p.send_signal(signal.SIGTERM)
        for p in procs:
            if p.wait(timeout=600) not in (0, -signal.SIGTERM):
                raise AgentError("The copied disk could not be completed")
        return {"uuid": plan.finish(b64("nvram"), b64("tpm")), "name": plan.name}
    except BaseException:
        for p in procs:
            if p.poll() is None:
                p.kill()
                p.wait()
        plan.cancel()
        raise
    finally:
        for s in socks.values():
            with contextlib.suppress(OSError):
                os.unlink(s)


def op_ct_send(req: dict, ch) -> dict:
    """Export a container into a socket: 16 digits with the size, a newline, the data."""
    s = str(req.get("socket") or "")
    if not re.match(r"^/var/lib/myvirt/transfer/[a-z0-9-]{1,60}\.sock$", s) or not stat.S_ISSOCK(os.stat(s).st_mode):
        raise AgentError("invalid transfer socket")
    inst, sent = _instance(uuid_arg(req)), 0
    with ct_export(inst["name"], True, ch) as (length, stream), socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as c:
        if not length:
            raise AgentError("The size of the container export is unknown")
        c.connect(s)
        try:
            c.sendall(b"%016d\n" % length)
            while buf := stream.read(1024 * 1024):
                c.sendall(buf)
                sent += len(buf)
                ch.progress(20 + 75 * sent / length, "Copying the container")
        except OSError:
            raise AgentError("The connection to the other server was lost") from None
    if sent != length:
        raise AgentError("The container was not read completely")
    return {"state": "running" if inst["status"] == "Running" else "stopped"}


def op_ct_receive(req: dict, ch) -> dict:
    s = f"{XFER_DIR}/xfer-{uuidlib.uuid4().hex[:12]}.sock"
    svc = pwd.getpwnam("myvirt")
    srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    try:
        srv.bind(s)
        os.chown(s, svc.pw_uid, svc.pw_gid)
        srv.listen(1)
        ch.send({"progress": 0, "message": "ready", "sockets": {"ct": s}})
        while not select.select([srv], [], [], 2)[0]:
            ch.check()
        conn, _ = srv.accept()
        with conn, conn.makefile("rb") as f:
            head = f.read(17)
            if not re.match(rb"^\d{16}\n$", head):
                raise Cancelled()
            size = int(head)

            class Exact:  # a connection that ends early must not look like a complete export
                left = size

                def read(self, n=-1):
                    buf = f.read(min(self.left, n if n and n > 0 else 1024 * 1024))
                    if not buf and self.left:
                        raise AgentError("The connection to the other server was lost")
                    self.left -= len(buf)
                    return buf
            return ct_import(Exact(), size, name=str(req.get("name") or ""), old_id=uuid_arg(req), replace=False,
                             network=req.get("network"), ch=ch, move=bool(req.get("move")))
    finally:
        srv.close()
        with contextlib.suppress(OSError):
            os.unlink(s)


OPS = {"transfer.ct_send": op_ct_send, "transfer.ct_receive": op_ct_receive, "target.save": op_target_save, "target.delete": op_target_delete, "target.status": op_target_status,
       "backup.run": op_run, "backup.list": op_list, "backup.delete": op_delete, "backup.protect": op_protect,
       "backup.prune": op_prune, "backup.restore": op_restore, "nvram.prepare": op_nvram_prepare,
       "transfer.describe": op_describe, "transfer.send": op_send, "transfer.receive": op_receive}
