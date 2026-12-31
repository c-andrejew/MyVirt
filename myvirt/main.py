"""FastAPI application: wires routers, static files and background services."""
import logging
import os
import platform
import socket
import threading
import time
from contextlib import asynccontextmanager

import libvirt
import psutil
from fastapi import Depends, FastAPI, HTTPException, Request
from fastapi.responses import FileResponse, JSONResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles

from . import (__version__, auth, backups, config, console, containers, db, devices, hostnet, isos, lv,
               metrics, network, nodes, storage, tasks, transfer, updates, vms)

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
log = logging.getLogger("myvirt")


# Configuration problems found at startup; shown on the dashboard.
startup_problems: list[str] = []


def _libvirt_setup() -> None:
    """Connect to libvirt and create default pools/network. At boot libvirtd may
    not be ready yet, so keep retrying in the background until it works."""
    delay = 2
    while True:
        try:
            lv.init()
            startup_problems.extend(storage.ensure_default_pools())
            network.ensure_default_network()
            log.info("libvirt ready (%s)", config.LIBVIRT_URI)
            break
        except Exception as e:  # noqa: BLE001
            log.warning("libvirt not ready (%s) – retrying in %ss", e, delay)
            time.sleep(delay)
            delay = min(delay * 2, 30)
    try:
        storage.cleanup_provisional()
    except Exception:  # noqa: BLE001
        log.exception("cleanup of unfinished volumes failed")
    network.start()
    containers.start()
    backups.start()
    nodes.start()
    try:
        for name in vms.repair_firmware():
            log.info("%s: unusable UEFI firmware (AMD SEV build) replaced – the VM can start again", name)
    except Exception:  # noqa: BLE001
        log.exception("UEFI firmware repair failed")


@asynccontextmanager
async def lifespan(_app: FastAPI):
    db.init()
    for d in (config.ISO_DIR, config.IMAGE_DIR):
        try:
            d.mkdir(parents=True, exist_ok=True)
        except OSError as e:
            log.warning("cannot create %s: %s", d, e)
    # No upload/download/clone can be running yet, so leftovers are orphans.
    isos.cleanup_partials()
    # Must happen before any thread opens a libvirt connection.
    lv.start_event_loop()
    threading.Thread(target=_libvirt_setup, name="libvirt-setup", daemon=True).start()
    metrics.start()
    db.log_event("service_started", detail=f"myvirt {__version__}")
    yield
    metrics.stop()


app = FastAPI(title="MyVirt", version=__version__, lifespan=lifespan,
              docs_url=None, redoc_url=None, openapi_url=None)


@app.exception_handler(libvirt.libvirtError)
async def libvirt_error(_req: Request, exc: libvirt.libvirtError):
    return JSONResponse(status_code=400, content={"detail": exc.get_error_message() or str(exc)})


@app.exception_handler(containers.incus.IncusError)
async def incus_error(_req: Request, exc):
    return JSONResponse(status_code=exc.code if exc.code in (404, 409, 503, 504) else 400, content={"detail": str(exc)})


@app.middleware("http")
async def security_headers(request: Request, call_next):
    resp = await call_next(request)
    resp.headers.setdefault("X-Content-Type-Options", "nosniff")
    resp.headers.setdefault("X-Frame-Options", "SAMEORIGIN")
    resp.headers.setdefault("Referrer-Policy", "same-origin")
    if request.url.path.startswith("/api/"):
        resp.headers.setdefault("Cache-Control", "no-store")
    elif not request.url.path.startswith(("/novnc/", "/xterm/")):
        resp.headers.setdefault("Cache-Control", "no-cache")  # after an update never mix old and new files
    return resp


# ------------------------------------------------------------------ API
protected = [Depends(auth.require_user)]
app.include_router(auth.router)
for r in (vms.router, storage.router, isos.router, devices.router, network.router,
          network.guest_router, hostnet.router, metrics.router, tasks.router, backups.router,
          containers.router, transfer.router, updates.router):
    app.include_router(r, dependencies=protected)
app.include_router(console.router)
app.include_router(containers.ws_router)
# before nodes.router: /api/nodes/peer/… must not be taken for a server id
app.include_router(nodes.peer_router)
app.include_router(transfer.ws_router)
app.include_router(nodes.ws_router)
app.include_router(nodes.router, dependencies=protected)


def _os_pretty() -> str:
    try:
        with open("/etc/os-release") as f:
            for line in f:
                if line.startswith("PRETTY_NAME="):
                    return line.split("=", 1)[1].strip().strip('"')
    except OSError:
        pass
    return platform.platform()


def _cpu_model() -> str:
    try:
        with open("/proc/cpuinfo") as f:
            for line in f:
                if line.startswith("model name"):
                    return line.split(":", 1)[1].strip()
    except OSError:
        pass
    return platform.processor()


def _ver(n: int) -> str:
    return f"{n // 1_000_000}.{(n // 1000) % 1000}.{n % 1000}"


@app.get("/api/dashboard", dependencies=protected)
def dashboard():
    problems = list(startup_problems)
    vm = psutil.virtual_memory()
    sw = psutil.swap_memory()
    vm_list, pools = [], []
    try:
        c = lv.conn()
        libvirt_v, qemu_v = _ver(c.getLibVersion()), _ver(c.getVersion())
        vm_list = vms.list_vms()
        pools = storage.list_pools()
    except (HTTPException, libvirt.libvirtError) as e:
        libvirt_v = qemu_v = "unavailable"
        detail = getattr(e, "detail", None) or (e.get_error_message() if hasattr(e, "get_error_message") else str(e))
        problems.append(f"libvirt is not reachable – VMs cannot be shown or managed right now ({detail}). "
                        "Check: systemctl status libvirtd")
    vm_list += containers.summaries()
    problems += backups.problems()
    events = db.query("SELECT ts, name, kind, detail FROM events ORDER BY ts DESC LIMIT 25")
    running = [v for v in vm_list if v["state"] == "running"]
    return {
        "version": __version__,
        "host": {
            "hostname": socket.gethostname(),
            "os": _os_pretty(),
            "kernel": platform.release(),
            "cpu_model": _cpu_model(),
            "cpus": psutil.cpu_count(logical=True),
            "cores": psutil.cpu_count(logical=False),
            "uptime": time.time() - psutil.boot_time(),
            "load": list(os.getloadavg()) if hasattr(os, "getloadavg") else [0, 0, 0],
            "mem_total": vm.total,
            "mem_used": vm.total - vm.available,
            "swap_total": sw.total,
            "swap_used": sw.used,
            "kvm": os.path.exists("/dev/kvm"),
            "iommu": devices.iommu_enabled(),
            "libvirt": libvirt_v,
            "qemu": qemu_v,
            "current": metrics.latest_host,
        },
        "vms": {
            "total": len(vm_list),
            "running": len(running),
            "stopped": len([v for v in vm_list if v["state"] == "stopped"]),
            "containers": len([v for v in vm_list if v.get("type") == "ct"]),
            "vcpus_allocated": sum(v["vcpus"] for v in running),
            "mem_allocated": sum(v["memory_mb"] for v in running) * 1024 * 1024,
            "list": vm_list,
        },
        "pools": pools,
        "filesystems": storage.filesystems(),
        "events": events,
        "problems": problems,
    }


# ------------------------------------------------------------------ static web UI
if config.NOVNC_DIR.is_dir():
    app.mount("/novnc", StaticFiles(directory=str(config.NOVNC_DIR)), name="novnc")
if config.XTERM_DIR.is_dir():
    app.mount("/xterm", StaticFiles(directory=str(config.XTERM_DIR)), name="xterm")


@app.get("/", include_in_schema=False)
def index():
    return FileResponse(config.WEB_DIR / "index.html")


@app.get("/console", include_in_schema=False)
def console_page():
    return FileResponse(config.WEB_DIR / "console.html")


@app.get("/terminal", include_in_schema=False)
def terminal_page():
    return FileResponse(config.WEB_DIR / "terminal.html")


@app.get("/login", include_in_schema=False)
def login_page():
    return RedirectResponse("/")


app.mount("/static", StaticFiles(directory=str(config.WEB_DIR)), name="static")
