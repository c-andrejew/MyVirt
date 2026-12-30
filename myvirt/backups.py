"""Backups: targets (SMB share, connected drive, folder), scheduled jobs, retention, restore.

The root agent does the work (helpers/agent_backup.py: mounting, reading disks, writing);
this module keeps the settings, decides when a job runs and reports the result."""
import calendar
import datetime as dt
import logging
import secrets
import threading
import time
import xml.etree.ElementTree as ET

import libvirt
from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, Field

from . import agent, config, containers, db, devices, lv, network, storage, tasks

log = logging.getLogger("myvirt.backups")
router = APIRouter(prefix="/api/backups", tags=["backups"])

_one_at_a_time = threading.Lock()  # backups run one after another, so they do not slow down the server
_cache: dict[str, dict] = {}       # target id -> last known listing
_running: set[str] = set()         # jobs that are queued or running
CACHE_SECONDS = 120


# ================================================================== models

class TargetBody(BaseModel):
    name: str = Field(min_length=1, max_length=60)
    type: str
    share: str = ""
    username: str = ""
    password: str | None = None  # None = keep the saved one
    domain: str = ""
    encrypt: bool = False
    uuid: str = ""
    subdir: str = ""
    path: str = ""


class Keep(BaseModel):
    last: int = Field(0, ge=0, le=1000)
    days: int = Field(0, ge=0, le=3650)
    daily: int = Field(0, ge=0, le=366)
    weekly: int = Field(0, ge=0, le=260)
    monthly: int = Field(0, ge=0, le=120)


class Schedule(BaseModel):
    kind: str = "days"  # days | hours | month | manual
    days: list[int] = Field(default_factory=lambda: list(range(7)))  # 0 = Monday
    time: str = "02:00"
    every: int = Field(6, ge=1, le=24)
    day: int = Field(1, ge=1, le=31)


class JobBody(BaseModel):
    name: str = Field(min_length=1, max_length=60)
    target: str
    all_guests: bool = False
    guests: list[str] = Field(default_factory=list)  # with all_guests: these are left out
    schedule: Schedule = Schedule()
    keep: Keep = Keep(daily=7, weekly=4)
    compress: bool = True
    verify: bool = False
    freeze: bool = True
    enabled: bool = True


class RunBody(BaseModel):
    guest: str
    target: str
    note: str = Field("", max_length=500)
    compress: bool = True
    verify: bool = False
    freeze: bool = True


class ItemRef(BaseModel):
    target: str
    backup: str


class ProtectBody(ItemRef):
    protected: bool


class RestoreBody(ItemRef):
    mode: str = "new"  # new | replace
    name: str = ""
    pool: str = config.IMAGE_POOL
    network: str = ""
    start: bool = False


# ================================================================== guests

def guests() -> list[dict]:
    """Every VM and container: {id, name, type, running}."""
    out = []
    try:
        for d in lv.conn().listAllDomains(0):
            out.append({"id": d.UUIDString(), "name": d.name(), "type": "vm", "running": bool(d.isActive())})
    except (HTTPException, libvirt.libvirtError):
        pass
    out += [{"id": c["uuid"], "name": c["name"], "type": "ct", "running": c["state"] == "running"}
            for c in containers.summaries()]
    return sorted(out, key=lambda g: g["name"].lower())


def _target(tid: str) -> dict:
    t = db.get(f"target:{tid}")
    if not t:
        raise HTTPException(404, "This backup target does not exist any more")
    return {**t, "id": tid}


# ================================================================== schedule

def _time(s: str) -> tuple[int, int]:
    try:
        h, m = (int(x) for x in s.split(":"))
        dt.time(h, m)
        return h, m
    except ValueError:
        raise HTTPException(400, "The time must look like 02:30") from None


def next_run(s: dict, after: float) -> float | None:
    """The first time after `after` (seconds) that matches the schedule, in the server's local time."""
    now = dt.datetime.fromtimestamp(after)
    if s["kind"] == "manual":
        return None
    if s["kind"] == "hours":
        h = now.replace(minute=0, second=0, microsecond=0)
        for _ in range(49):
            h += dt.timedelta(hours=1)
            if h.hour % s["every"] == 0:
                return h.timestamp()
    hh, mm = _time(s["time"])
    for i in range(0, 800):
        day = now.date() + dt.timedelta(days=i)
        if s["kind"] == "month":
            if day.day != min(s["day"], calendar.monthrange(day.year, day.month)[1]):
                continue
        elif day.weekday() not in s["days"]:
            continue
        t = dt.datetime.combine(day, dt.time(hh, mm))
        if t > now:
            return t.timestamp()
    return None


def _scheduler() -> None:
    """Starts due jobs. The time of the next run is stored, so a run that was missed
    because the server was off is made up for a few minutes after it is back."""
    time.sleep(120)
    while True:
        try:
            for jid, job in db.scan("job:").items():
                if not job["enabled"] or jid in _running:
                    continue
                due = db.get(f"next:{jid}")
                if due is None:
                    db.put(f"next:{jid}", next_run(job["schedule"], time.time()))
                elif due <= time.time():
                    db.put(f"next:{jid}", next_run(job["schedule"], time.time()))
                    _start_job(jid)
        except Exception:  # noqa: BLE001 – the scheduler must survive everything
            log.exception("backup scheduler")
        time.sleep(20)


def start() -> None:
    threading.Thread(target=_scheduler, name="backup-scheduler", daemon=True).start()


# ================================================================== running

def _backup_guest(g: dict, target: str, task: tasks.Task, lo: float, hi: float, opts: dict) -> dict:
    def progress(p, msg):
        task.update(lo + (hi - lo) * (p or 0) / 100, f"{g['name']}: {msg or ''}")
    m = agent.call("backup.run", uuid=g["id"], kind=g["type"], target=target, on_progress=progress,
                   cancelled=lambda: task.cancelled, **opts)
    _cache.pop(target, None)
    return m


def _wait_turn(task: tasks.Task) -> None:
    while not _one_at_a_time.acquire(timeout=1):
        task.update(message="Waiting for another backup to finish")
        if task.cancelled:
            raise RuntimeError("cancelled")


def _job_guests(job: dict) -> tuple[list[dict], list[str]]:
    """(guests to back up, ids that no longer exist)"""
    have = {g["id"]: g for g in guests()}
    if job["all_guests"]:
        return [g for i, g in have.items() if i not in job["guests"]], []
    return [have[i] for i in job["guests"] if i in have], [i for i in job["guests"] if i not in have]


def _start_job(jid: str) -> str:
    job = db.get(f"job:{jid}")
    if not job:
        raise HTTPException(404, "This backup job does not exist any more")
    if jid in _running:
        raise HTTPException(409, "This job is already running")
    _running.add(jid)

    def work(task: tasks.Task) -> str:
        started, items, removed, errors = time.time(), [], 0, []
        db.put(f"run:{jid}", {**(db.get(f"run:{jid}") or {}), "started": started, "task": task.id})
        locked = False
        try:
            _wait_turn(task)
            locked = True
            todo, gone = _job_guests(job)
            if gone:
                errors.append(f"{len(gone)} selected machine(s) no longer exist – edit the job")
            opts = {"job": jid, "job_name": job["name"], "compress": job["compress"], "verify": job["verify"],
                    "freeze": job["freeze"]}
            for n, g in enumerate(todo):
                t0 = time.time()
                try:
                    m = _backup_guest(g, job["target"], task, n / len(todo) * 100, (n + 1) / len(todo) * 100, opts)
                    items.append({"id": g["id"], "name": g["name"], "ok": True, "size": m["size"],
                                  "seconds": time.time() - t0, "skipped": m["skipped"]})
                except Exception as e:  # noqa: BLE001 – go on with the next machine
                    msg = str(getattr(e, "detail", e))
                    items.append({"id": g["id"], "name": g["name"], "ok": False, "error": msg, "seconds": time.time() - t0})
                    errors.append(f"{g['name']}: {msg}")
                    db.log_event("backup_failed", name=g["name"], uuid=g["id"], detail=msg)
                    if task.cancelled:
                        break
                    continue
                try:  # old backups are only removed after a new one succeeded
                    removed += len(agent.call("backup.prune", uuid=g["id"], target=job["target"], job=jid,
                                              keep=job["keep"], timeout=1800)["removed"])
                except HTTPException as e:
                    errors.append(f"{g['name']}: old backups could not be removed: {e.detail}")
        except Exception as e:  # noqa: BLE001
            errors.append(str(getattr(e, "detail", e)))
        finally:
            if locked:
                _one_at_a_time.release()
            _running.discard(jid)
            _cache.pop(job["target"], None)
            good = [i for i in items if i["ok"]]
            db.put(f"run:{jid}", {"started": started, "finished": time.time(), "ok": not errors, "items": items,
                                  "removed": removed, "errors": errors[:20], "size": sum(i["size"] for i in good)})
        if errors:
            raise RuntimeError("; ".join(errors[:3]))
        db.log_event("backup_done", name=job["name"], detail=f"{len(good)} machine(s)")
        return f"{len(good)} backed up" + (f", {removed} old removed" if removed else "")

    try:
        return tasks.start("backup", f"Backup job '{job['name']}'", work)
    except BaseException:
        _running.discard(jid)
        raise


def problems() -> list[str]:
    """For the dashboard: jobs whose last run failed."""
    out = []
    for jid, job in db.scan("job:").items():
        run = db.get(f"run:{jid}") or {}
        if job["enabled"] and run.get("finished") and not run.get("ok"):
            when = time.strftime("%d %b %H:%M", time.localtime(run["finished"]))
            out.append(f"Backup job '{job['name']}' had errors ({when}): {'; '.join(run['errors'][:2])}")
    return out


# ================================================================== targets

def _list(tid: str, fresh: bool = False) -> dict:
    hit = _cache.get(tid)
    if hit and not fresh and time.time() - hit["ts"] < CACHE_SECONDS:
        return hit
    try:
        r = agent.call("backup.list", target=tid, timeout=75)
        res = {"ts": time.time(), "error": None, **r}
    except HTTPException as e:
        res = {"ts": time.time(), "error": str(e.detail), "backups": [], "total": None, "free": None}
    _cache[tid] = res
    return res


@router.get("/targets")
def list_targets():
    return [{**t, "id": tid, "jobs": [j["name"] for j in db.scan("job:").values() if j["target"] == tid]}
            for tid, t in db.scan("target:").items()]


def _save_target(tid: str, body: TargetBody) -> dict:
    settings = body.model_dump(exclude={"name"})
    info = agent.call("target.save", target=tid, settings=settings, timeout=90)
    shown = {"smb": {"share": body.share, "username": body.username, "domain": body.domain, "encrypt": body.encrypt},
             "drive": {"uuid": body.uuid, "subdir": body.subdir}, "folder": {"path": body.path}}[body.type]
    db.put(f"target:{tid}", {"name": body.name.strip(), "type": body.type, **shown})
    _cache.pop(tid, None)
    return {"ok": True, "id": tid, **info}


@router.post("/targets")
def add_target(body: TargetBody):
    return _save_target(secrets.token_hex(5), body)


@router.put("/targets/{tid}")
def change_target(tid: str, body: TargetBody):
    _target(tid)
    return _save_target(tid, body)


@router.delete("/targets/{tid}")
def delete_target(tid: str):
    t = _target(tid)
    used = [j["name"] for j in db.scan("job:").values() if j["target"] == tid]
    if used:
        raise HTTPException(409, f"'{t['name']}' is used by the job(s) {', '.join(used)}")
    agent.call("target.delete", target=tid)
    db.drop(f"target:{tid}")
    _cache.pop(tid, None)
    return {"ok": True, "note": "The target was removed from MyVirt. The backups on it were kept."}


@router.get("/drives")
def drives():
    """Partitions with a file system that this server does not need itself."""
    system = {"/", "/boot", "/boot/efi", "/home", "/var", "/usr", "[SWAP]"}
    out = []
    usable = {"ext2", "ext3", "ext4", "xfs", "btrfs", "vfat", "exfat", "ntfs", "f2fs"}

    def walk(d, disk):
        mounts = [m for m in d.get("mountpoints") or [] if m]
        if d.get("fstype") in usable and d.get("uuid") and not system & set(mounts) \
                and not any(m.startswith(("/var/lib/", "/snap")) for m in mounts):
            out.append({"uuid": d["uuid"], "label": d.get("label") or "", "fstype": d["fstype"], "size": d.get("size"),
                        "name": d.get("kname"), "disk": (disk.get("model") or "").strip() or "Disk",
                        "usb": disk.get("tran") == "usb", "mounted": mounts})
        for c in d.get("children") or []:
            walk(c, disk)
    for d in devices.lsblk("KNAME,TYPE,SIZE,MODEL,TRAN,FSTYPE,LABEL,UUID,MOUNTPOINTS"):
        if d.get("type") == "disk":
            walk(d, d)
    return sorted(out, key=lambda x: (not x["usb"], x["name"]))


# ================================================================== backups on a target

@router.get("/items")
def items(target: str, refresh: bool = False):
    _target(target)
    return _list(target, refresh)


@router.get("/guest/{gid}")
def guest_items(gid: str):
    """All backups of one VM/container, on every target that can be reached."""
    out, errors = [], []
    for tid, t in db.scan("target:").items():
        r = _list(tid)
        if r["error"]:
            errors.append(f"{t['name']}: {r['error']}")
        out += [{**b, "target": tid, "target_name": t["name"]} for b in r["backups"] if b["guest_id"] == gid]
    out.sort(key=lambda b: -b["ts"])
    return {"backups": out, "errors": errors}


@router.post("/run")
def run_now(body: RunBody):
    _target(body.target)
    g = next((x for x in guests() if x["id"] == body.guest), None)
    if not g:
        raise HTTPException(404, "This machine does not exist any more")

    def work(task):
        _wait_turn(task)
        try:
            m = _backup_guest(g, body.target, task, 0, 100, {"note": body.note, "compress": body.compress,
                                                            "verify": body.verify, "freeze": body.freeze})
        except HTTPException as e:
            db.log_event("backup_failed", name=g["name"], uuid=g["id"], detail=str(e.detail))
            raise
        finally:
            _one_at_a_time.release()
        db.log_event("backup_done", name=g["name"], uuid=g["id"], detail="by hand")
        note = f" – not included: {', '.join(m['skipped'])}" if m["skipped"] else ""
        return f"Backup finished ({m['size'] / 1024 ** 2:.0f} MiB){note}"
    return {"task": tasks.start("backup", f"Backup of {g['name']}", work)}


@router.post("/items/delete")
def delete_item(body: ItemRef):
    _target(body.target)
    agent.call("backup.delete", target=body.target, backup=body.backup, timeout=1800)
    _cache.pop(body.target, None)
    return {"ok": True}


@router.post("/items/protect")
def protect_item(body: ProtectBody):
    _target(body.target)
    agent.call("backup.protect", target=body.target, backup=body.backup, protected=body.protected)
    _cache.pop(body.target, None)
    return {"ok": True}


@router.post("/items/restore")
def restore_item(body: RestoreBody):
    t = _target(body.target)
    b = next((x for x in _list(body.target)["backups"] if x["id"] == body.backup), None)
    if not b:
        raise HTTPException(404, "This backup does not exist any more")
    if body.mode not in ("new", "replace"):
        raise HTTPException(400, "Unknown kind of restore")
    if body.network:
        network.validate_spec(body.network)
    folder = "" if b["kind"] == "ct" else storage.pool_path(storage.pool(body.pool))
    gid, replace = b["guest_id"], body.mode == "replace"
    current = next((g for g in guests() if g["id"] == gid), None)
    if replace and current and current["running"]:
        raise HTTPException(409, f"Shut {current['name']} down first – it is replaced by the backup")

    def work(task):
        lock = lv.vm_lock(gid)
        if replace and not lock.acquire(timeout=60):
            raise RuntimeError("Another change to this machine is still in progress")
        try:
            r = agent.call("backup.restore", target=body.target, backup=body.backup, mode=body.mode,
                           name=body.name.strip() or None, folder=folder, network=body.network or None,
                           on_progress=lambda p, m: task.update(p, m), cancelled=lambda: task.cancelled)
        finally:
            if replace:
                lock.release()
        db.log_event("backup_restored", name=r["name"], uuid=r["uuid"],
                     detail=f"from {time.strftime('%d %b %Y %H:%M', time.localtime(b['ts']))} on {t['name']}")
        network.sync_guests()
        if body.start:
            if b["kind"] == "ct":
                containers.power_by_id(r["uuid"], "start")
            else:
                lv.domain(r["uuid"]).create()
        return f"{r['name']} restored" + (" and started" if body.start else "")
    return {"task": tasks.start("restore", f"Restore {b['name']}", work)}


# ================================================================== jobs

def _job_view(jid: str, j: dict) -> dict:
    todo, gone = _job_guests(j)
    return {**j, "id": jid, "next": db.get(f"next:{jid}") if j["enabled"] else None, "last": db.get(f"run:{jid}"),
            "running": jid in _running, "machines": [g["name"] for g in todo], "missing": len(gone),
            "target_name": (db.get(f"target:{j['target']}") or {}).get("name", "?")}


def _check_job(body: JobBody) -> dict:
    _target(body.target)
    s = body.schedule
    if s.kind not in ("days", "hours", "month", "manual"):
        raise HTTPException(400, "Unknown schedule")
    if s.kind == "days" and (not s.days or any(d not in range(7) for d in s.days)):
        raise HTTPException(400, "Choose at least one day")
    if s.kind == "hours" and 24 % s.every:
        raise HTTPException(400, "Every 1, 2, 3, 4, 6, 8, 12 or 24 hours")
    _time(s.time)
    if not body.all_guests and not body.guests:
        raise HTTPException(400, "Choose at least one machine")
    return body.model_dump()


@router.get("/jobs")
def list_jobs():
    return sorted((_job_view(jid, j) for jid, j in db.scan("job:").items()), key=lambda j: j["name"].lower())


def _put_job(jid: str, body: JobBody) -> dict:
    j = _check_job(body)
    db.put(f"job:{jid}", j)
    db.put(f"next:{jid}", next_run(j["schedule"], time.time()))
    return {"ok": True, "id": jid}


@router.post("/jobs")
def add_job(body: JobBody):
    return _put_job(secrets.token_hex(5), body)


@router.put("/jobs/{jid}")
def change_job(jid: str, body: JobBody):
    if not db.get(f"job:{jid}"):
        raise HTTPException(404, "This backup job does not exist any more")
    return _put_job(jid, body)


@router.delete("/jobs/{jid}")
def delete_job(jid: str):
    if jid in _running:
        raise HTTPException(409, "The job is running – cancel it under Tasks first")
    for k in ("job", "next", "run"):
        db.drop(f"{k}:{jid}")
    return {"ok": True, "note": "The job was deleted. Its backups were kept."}


@router.post("/jobs/{jid}/run")
def run_job(jid: str):
    return {"task": _start_job(jid)}


@router.get("/guests")
def list_guests():
    return guests()


def disk_pool(gid: str) -> str | None:
    """Storage pool of a VM's first disk (default for restoring it)."""
    try:
        for s in ET.fromstring(lv.domain(gid).XMLDesc(0)).findall("./devices/disk[@device='disk']/source"):
            vol = storage.volume_by_path(s.get("file") or "")
            if vol is not None:
                return vol.storagePoolLookupByVolume().name()
    except (HTTPException, libvirt.libvirtError):
        pass
    return None
