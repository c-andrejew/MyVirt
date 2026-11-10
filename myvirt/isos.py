"""ISO image library: list, streamed upload, download from URL, delete."""
import logging
import os
import re
import secrets
import shutil
import threading
import urllib.parse
import urllib.request

from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel
from starlette.concurrency import run_in_threadpool

from . import config, lv, storage, tasks

log = logging.getLogger("myvirt.isos")
router = APIRouter(prefix="/api/isos", tags=["isos"])

ISO_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9 ._+()-]{0,200}\.(iso|img)$", re.IGNORECASE)
PART_RE = re.compile(r"^\..+\.[0-9a-f]{8}\.part$")
CHUNK = 1024 * 1024
WRITE_BUFFER = 4 * CHUNK
# ISOs often share a filesystem with thin VM disks; a full filesystem pauses
# the VMs, so uploads/downloads stop before less than this is left.
MIN_FREE = 2 * 1024 ** 3
SPACE_CHECK_EVERY = 256 * CHUNK

_reserved: set[str] = set()
_reserved_lock = threading.Lock()


def _safe_name(name: str) -> str:
    name = name.strip()
    if "/" in name or "\\" in name or not ISO_NAME_RE.match(name):
        raise HTTPException(400, "File name must end in .iso or .img and contain only "
                                 "letters, digits, spaces and . _ + ( ) -")
    return name


def _refresh_pool() -> None:
    try:
        storage.refresh(storage.pool(config.ISO_POOL))
    except HTTPException:
        pass


def _reserve(fname: str) -> None:
    """Claim a file name for the duration of an upload/download."""
    with _reserved_lock:
        if fname.lower() in _reserved or (config.ISO_DIR / fname).exists():
            raise HTTPException(409, "An ISO with this name already exists or is being uploaded")
        _reserved.add(fname.lower())


def _release(fname: str) -> None:
    with _reserved_lock:
        _reserved.discard(fname.lower())


def _free() -> int:
    return shutil.disk_usage(config.ISO_DIR).free


def _check_space(incoming: int) -> None:
    free = _free()
    if free - incoming < MIN_FREE:
        raise HTTPException(507, f"Not enough free space in {config.ISO_DIR}: "
                                 f"{free / 1024 ** 3:.1f} GiB free, the file needs "
                                 f"{incoming / 1024 ** 3:.1f} GiB and 2 GiB must stay free "
                                 "so running VMs do not run out of space.")


def _tmp_path(fname: str):
    return config.ISO_DIR / f".{fname}.{secrets.token_hex(4)}.part"


def _publish(tmp, final) -> None:
    """Move tmp to final without ever overwriting an existing file."""
    try:
        os.link(tmp, final)
    except FileExistsError:
        raise HTTPException(409, "An ISO with this name already exists")
    except OSError:
        # filesystem without hard links – the reservation still protects us
        if final.exists():
            raise HTTPException(409, "An ISO with this name already exists")
        os.replace(tmp, final)
        return
    os.unlink(tmp)


def cleanup_partials() -> None:
    """Remove leftovers of uploads/downloads interrupted by a restart."""
    try:
        entries = list(os.scandir(config.ISO_DIR))
    except OSError:
        return
    for e in entries:
        if e.is_file() and PART_RE.match(e.name):
            try:
                os.unlink(e.path)
                log.info("removed unfinished upload %s", e.name)
            except OSError:
                pass


def list_isos() -> list[dict]:
    if not config.ISO_DIR.is_dir():
        return []
    used = lv.disk_paths_in_use()
    out = []
    for entry in os.scandir(config.ISO_DIR):
        if entry.is_file() and not entry.name.startswith(".") and ISO_NAME_RE.match(entry.name):
            st = entry.stat()
            out.append({"name": entry.name, "path": entry.path, "size": st.st_size,
                        "modified": st.st_mtime, "used_by": used.get(entry.path, [])})
    out.sort(key=lambda x: x["name"].lower())
    return out


@router.get("")
def get_isos():
    return list_isos()


@router.put("/upload")
async def upload(request: Request, name: str):
    """Raw streamed upload (body = file bytes). Avoids buffering multi-GB files;
    disk writes run in a worker thread so the event loop (and open VNC
    consoles) never wait for the disk."""
    fname = _safe_name(name)
    final = config.ISO_DIR / fname
    try:
        length = int(request.headers.get("content-length") or 0)
    except ValueError:
        length = 0
    await run_in_threadpool(_check_space, length)
    _reserve(fname)
    tmp = _tmp_path(fname)
    size = 0
    try:
        f = await run_in_threadpool(open, tmp, "xb")
        try:
            buf = bytearray()
            since_check = 0
            async for chunk in request.stream():
                buf += chunk
                if len(buf) >= WRITE_BUFFER:
                    await run_in_threadpool(f.write, bytes(buf))
                    size += len(buf)
                    since_check += len(buf)
                    buf.clear()
                    if since_check >= SPACE_CHECK_EVERY:
                        since_check = 0
                        if await run_in_threadpool(_free) < MIN_FREE:
                            raise HTTPException(507, "Upload stopped: the storage is almost full")
            if buf:
                await run_in_threadpool(f.write, bytes(buf))
                size += len(buf)
        finally:
            await run_in_threadpool(f.close)
        if size == 0:
            raise HTTPException(400, "Empty upload")
        if length and size != length:
            raise HTTPException(400, "Upload incomplete")
        await run_in_threadpool(_publish, tmp, final)
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise
    finally:
        _release(fname)
    await run_in_threadpool(_refresh_pool)
    return {"name": fname, "size": size}


class DownloadBody(BaseModel):
    url: str
    name: str | None = None


@router.post("/download")
def download(body: DownloadBody):
    u = urllib.parse.urlparse(body.url)
    if u.scheme not in ("http", "https") or not u.netloc:
        raise HTTPException(400, "Only http(s) URLs are supported")
    fname = _safe_name(body.name or os.path.basename(urllib.parse.unquote(u.path)) or "download.iso")
    final = config.ISO_DIR / fname
    _check_space(0)
    _reserve(fname)

    def job(task: tasks.Task):
        tmp = _tmp_path(fname)
        req = urllib.request.Request(body.url, headers={"User-Agent": "myvirt-iso-downloader"})
        try:
            with urllib.request.urlopen(req, timeout=60) as resp, open(tmp, "xb") as f:
                total = int(resp.headers.get("Content-Length") or 0)
                if total:
                    try:
                        _check_space(total)
                    except HTTPException as e:
                        raise RuntimeError(e.detail)
                done = since_check = 0
                while True:
                    if task.cancelled:
                        raise RuntimeError("cancelled")
                    buf = resp.read(CHUNK)
                    if not buf:
                        break
                    f.write(buf)
                    done += len(buf)
                    since_check += len(buf)
                    if since_check >= SPACE_CHECK_EVERY:
                        since_check = 0
                        if _free() < MIN_FREE:
                            raise RuntimeError("stopped: the storage is almost full")
                    if total:
                        task.update(done * 100 / total, f"{done // CHUNK} / {total // CHUNK} MiB")
                    else:
                        task.update(None, f"{done // CHUNK} MiB")
            if done == 0:
                raise RuntimeError("the server sent an empty file")
            try:
                _publish(tmp, final)
            except HTTPException as e:
                raise RuntimeError(e.detail)
        except BaseException:
            tmp.unlink(missing_ok=True)
            raise
        finally:
            _release(fname)
        _refresh_pool()
        return f"Saved {fname}"

    try:
        tid = tasks.start("iso-download", f"Download {fname}", job)
    except BaseException:
        _release(fname)
        raise
    return {"task": tid}


@router.delete("/{name}")
def delete(name: str):
    fname = _safe_name(name)
    path = config.ISO_DIR / fname
    if not path.exists():
        raise HTTPException(404, "ISO not found")
    users = lv.disk_paths_in_use().get(str(path))
    if users:
        raise HTTPException(409, f"ISO is inserted in: {', '.join(users)} – eject it first")
    path.unlink()
    _refresh_pool()
    return {"ok": True}


def iso_path(name_or_path: str | None) -> str | None:
    """Resolve an ISO given as file name in the ISO library, or as the path of a
    storage-pool volume that no VM uses as a hard disk. Arbitrary host files
    (or another VM's disk image) can't be inserted as a CD."""
    if not name_or_path:
        return None
    if os.path.isabs(name_or_path):
        real = os.path.realpath(name_or_path)
        if os.path.dirname(real) == os.path.realpath(str(config.ISO_DIR)):
            name_or_path = os.path.basename(real)  # in the library -> canonical path below
        else:
            if storage.volume_by_path(name_or_path) is None or not os.path.isfile(name_or_path):
                raise HTTPException(400, "The ISO must be in the ISO library or a storage pool")
            users = lv.disk_paths_in_use("disk").get(name_or_path)
            if users:
                raise HTTPException(409, f"That file is a hard disk of: {', '.join(users)}")
            return name_or_path
    p = config.ISO_DIR / _safe_name(name_or_path)
    if not p.is_file():
        raise HTTPException(400, f"ISO not found: {name_or_path}")
    return str(p)
