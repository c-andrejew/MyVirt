"""Background sampler for host + VM metrics, history queries and uptime stats."""
import logging
import os
import threading
import time

import libvirt
import psutil
from fastapi import APIRouter, HTTPException

from . import config, containers, db, lv

log = logging.getLogger("myvirt.metrics")
router = APIRouter(prefix="/api/metrics", tags=["metrics"])

_CLK_TCK = os.sysconf("SC_CLK_TCK") if hasattr(os, "sysconf") else 100

latest_host: dict = {}
latest_vm: dict[str, dict] = {}
_prev_vm: dict[str, dict] = {}
_prev_host: dict = {}
_stop = threading.Event()

RANGES = {  # range -> (seconds, chart bucket seconds)
    "1h": (3600, 20),
    "24h": (86400, 300),
    "7d": (7 * 86400, 1800),
    "30d": (30 * 86400, 7200),
}
UPTIME_SEGMENTS = {"24h": 48, "7d": 84, "30d": 90}


# ------------------------------------------------------------------ helpers

def process_start_time(pid: int) -> float | None:
    try:
        with open(f"/proc/{pid}/stat") as f:
            data = f.read()
        fields = data[data.rindex(")") + 2:].split()
        start_ticks = int(fields[19])  # field 22 overall
        return psutil.boot_time() + start_ticks / _CLK_TCK
    except (OSError, ValueError, IndexError):
        return None


_qemu_pids: dict[str, int] = {}


def _qemu_start_by_uuid(uuid: str) -> float | None:
    """Find the QEMU process by its -uuid argument (works without root)."""
    pid = _qemu_pids.get(uuid)
    if pid:
        try:
            p = psutil.Process(pid)
            if uuid in p.cmdline():
                return p.create_time()
        except psutil.Error:
            pass
        _qemu_pids.pop(uuid, None)
    for p in psutil.process_iter(["cmdline"]):
        cl = p.info.get("cmdline") or []
        if "-uuid" in cl and uuid in cl:
            try:
                _qemu_pids[uuid] = p.pid
                return p.create_time()
            except psutil.Error:
                return None
    return None


def vm_started_at(name: str, uuid: str | None = None) -> float | None:
    try:
        with open(f"/run/libvirt/qemu/{name}.pid") as f:
            pid = int(f.read().strip())
        started = process_start_time(pid)
        if started:
            return started
    except (OSError, ValueError):
        pass
    return _qemu_start_by_uuid(uuid) if uuid else None


def _physical_nics() -> list[str]:
    return [n for n in os.listdir("/sys/class/net")
            if os.path.exists(f"/sys/class/net/{n}/device")] if os.path.isdir("/sys/class/net") else []


# ------------------------------------------------------------------ sampling

def _sample_host(now: float) -> tuple:
    global _prev_host
    cpu = psutil.cpu_percent(interval=None)
    vm = psutil.virtual_memory()
    load1 = os.getloadavg()[0] if hasattr(os, "getloadavg") else 0.0
    nics = set(_physical_nics())
    pernic = psutil.net_io_counters(pernic=True)
    rx = sum(c.bytes_recv for n, c in pernic.items() if n in nics)
    tx = sum(c.bytes_sent for n, c in pernic.items() if n in nics)
    dio = psutil.disk_io_counters()
    rd, wr = (dio.read_bytes, dio.write_bytes) if dio else (0, 0)
    cur = {"t": now, "rx": rx, "tx": tx, "rd": rd, "wr": wr}
    p = _prev_host
    rates = [0.0, 0.0, 0.0, 0.0]
    if p:
        dt = max(now - p["t"], 0.001)
        rates = [max(0.0, (cur[k] - p[k]) / dt) for k in ("rx", "tx", "rd", "wr")]
    _prev_host = cur
    latest_host.update({
        "ts": now, "cpu": cpu, "mem_used": vm.total - vm.available, "mem_total": vm.total,
        "load1": load1, "net_rx": rates[0], "net_tx": rates[1],
        "disk_rd": rates[2], "disk_wr": rates[3],
    })
    return (int(now), cpu, vm.total - vm.available, vm.total, load1, *rates)


def _sample_vms(now: float) -> list[tuple]:
    rows = []
    seen = set()
    try:
        stats = lv.conn().getAllDomainStats(0, 0)
    except Exception as e:  # libvirt down – record nothing for VMs
        log.warning("domain stats failed: %s", e)
        return rows
    for dom, s in stats:
        try:
            uuid = dom.UUIDString()
        except libvirt.libvirtError:
            continue
        seen.add(uuid)
        state = s.get("state.state", 0)
        running = state in (libvirt.VIR_DOMAIN_RUNNING, libvirt.VIR_DOMAIN_BLOCKED)
        if not running and state != libvirt.VIR_DOMAIN_PAUSED:
            latest_vm[uuid] = {"ts": now, "running": False}
            _prev_vm.pop(uuid, None)
            rows.append((int(now), uuid, 0, None, None, None, None, None, None, None))
            continue
        vcpus = s.get("vcpu.current") or 1
        cur = {
            "t": now,
            "cpu": s.get("cpu.time", 0),
            "rd": sum(s.get(f"block.{i}.rd.bytes", 0) for i in range(s.get("block.count", 0))),
            "wr": sum(s.get(f"block.{i}.wr.bytes", 0) for i in range(s.get("block.count", 0))),
            "rx": sum(s.get(f"net.{i}.rx.bytes", 0) for i in range(s.get("net.count", 0))),
            "tx": sum(s.get(f"net.{i}.tx.bytes", 0) for i in range(s.get("net.count", 0))),
        }
        p = _prev_vm.get(uuid)
        cpu = rd = wr = rx = tx = 0.0
        if p:
            dt = max(now - p["t"], 0.001)
            cpu = min(100.0, max(0.0, (cur["cpu"] - p["cpu"]) / (dt * 1e9 * vcpus) * 100))
            rd, wr, rx, tx = (max(0.0, (cur[k] - p[k]) / dt) for k in ("rd", "wr", "rx", "tx"))
        _prev_vm[uuid] = cur
        mem_total = s.get("balloon.current", 0) * 1024
        if "balloon.available" in s and "balloon.unused" in s:
            mem_used = (s["balloon.available"] - s["balloon.unused"]) * 1024
            if "balloon.disk_caches" in s:
                mem_used -= s["balloon.disk_caches"] * 1024
        else:
            mem_used = s.get("balloon.rss", 0) * 1024
        mem_used = max(0, min(mem_used, mem_total or mem_used))
        latest_vm[uuid] = {"ts": now, "running": True, "cpu": cpu, "mem_used": mem_used,
                           "mem_total": mem_total, "disk_rd": rd, "disk_wr": wr,
                           "net_rx": rx, "net_tx": tx}
        rows.append((int(now), uuid, 1 if running else 0, cpu, mem_used, mem_total, rd, wr, rx, tx))
    for gone in set(latest_vm) - seen - containers.known_ids():
        latest_vm.pop(gone, None)
        _prev_vm.pop(gone, None)
    return rows


def _loop():
    psutil.cpu_percent(interval=None)  # prime
    last_prune = 0.0
    while not _stop.is_set():
        start = time.time()
        try:
            host_row = _sample_host(start)
            vm_rows = _sample_vms(start)
            try:
                vm_rows += containers.sample(start)
            except Exception as e:  # noqa: BLE001 – Incus down: VMs are still recorded
                log.warning("container stats failed: %s", e)
            db.execute("INSERT INTO metrics_host (ts,cpu,mem_used,mem_total,load1,net_rx,net_tx,"
                       "disk_rd,disk_wr) VALUES (?,?,?,?,?,?,?,?,?)", host_row)
            if vm_rows:
                db.executemany("INSERT INTO metrics_vm (ts,uuid,running,cpu,mem_used,mem_total,"
                               "disk_rd,disk_wr,net_rx,net_tx) VALUES (?,?,?,?,?,?,?,?,?,?)",
                               vm_rows)
            if start - last_prune > 3600:
                cutoff = start - config.METRICS_RETENTION_DAYS * 86400
                db.execute("DELETE FROM metrics_host WHERE ts < ?", (cutoff,))
                db.execute("DELETE FROM metrics_vm WHERE ts < ?", (cutoff,))
                db.execute("DELETE FROM events WHERE ts < ?", (cutoff,))
                last_prune = start
        except Exception:
            log.exception("metrics sampling failed")
        _stop.wait(max(1.0, config.METRICS_INTERVAL - (time.time() - start)))


def start() -> None:
    threading.Thread(target=_loop, name="metrics", daemon=True).start()


def stop() -> None:
    _stop.set()


# ------------------------------------------------------------------ queries

def _range(r: str) -> tuple[int, int]:
    if r not in RANGES:
        raise HTTPException(400, f"range must be one of {', '.join(RANGES)}")
    return RANGES[r]


@router.get("/host")
def host_history(range: str = "1h"):  # noqa: A002 – query param name
    span, bucket = _range(range)
    since = int(time.time()) - span
    return db.query(
        "SELECT (ts / ?) * ? AS t, AVG(cpu) AS cpu, AVG(mem_used) AS mem_used, "
        "MAX(mem_total) AS mem_total, AVG(load1) AS load1, AVG(net_rx) AS net_rx, "
        "AVG(net_tx) AS net_tx, AVG(disk_rd) AS disk_rd, AVG(disk_wr) AS disk_wr "
        "FROM metrics_host WHERE ts >= ? GROUP BY t ORDER BY t", (bucket, bucket, since))


@router.get("/vm/{uuid}")
def vm_history(uuid: str, range: str = "1h"):  # noqa: A002
    span, bucket = _range(range)
    since = int(time.time()) - span
    return db.query(
        "SELECT (ts / ?) * ? AS t, AVG(cpu) AS cpu, AVG(mem_used) AS mem_used, "
        "MAX(mem_total) AS mem_total, AVG(net_rx) AS net_rx, AVG(net_tx) AS net_tx, "
        "AVG(disk_rd) AS disk_rd, AVG(disk_wr) AS disk_wr "
        "FROM metrics_vm WHERE uuid = ? AND ts >= ? AND running = 1 GROUP BY t ORDER BY t",
        (bucket, bucket, uuid, since))


def uptime_report(r: str) -> dict:
    if r not in UPTIME_SEGMENTS:
        raise HTTPException(400, f"range must be one of {', '.join(UPTIME_SEGMENTS)}")
    span = RANGES[r][0]
    nseg = UPTIME_SEGMENTS[r]
    seg = span // nseg
    now = int(time.time())
    start = now - span
    interval = config.METRICS_INTERVAL

    first_host = db.query_one("SELECT MIN(ts) AS t FROM metrics_host")
    first_ts = first_host["t"] if first_host and first_host["t"] is not None else now

    def expected(b: int) -> float:
        b_start = start + b * seg
        b_end = min(start + (b + 1) * seg, now)
        b_start = max(b_start, first_ts)
        return max(0.0, (b_end - b_start) / interval)

    host_rows = {row["b"]: row["n"] for row in db.query(
        "SELECT (ts - ?) / ? AS b, COUNT(*) AS n FROM metrics_host WHERE ts >= ? GROUP BY b",
        (start, seg, start))}
    host_bars = []
    up_n = exp_n = 0.0
    for b in range(nseg):
        exp = expected(b)
        if exp < 1:
            host_bars.append(None)
            continue
        n = host_rows.get(b, 0)
        host_bars.append(min(1.0, n / exp))
        up_n += min(n, exp)
        exp_n += exp
    host = {"bars": host_bars, "availability": (up_n / exp_n) if exp_n else None}

    vms = []
    machines = []
    for dom in lv.conn().listAllDomains(0):
        uuid = dom.UUIDString()
        started = vm_started_at(dom.name(), uuid) if dom.isActive() else None
        machines.append({"uuid": uuid, "name": dom.name(), "type": "vm", "state": lv.state_name(dom),
                         "autostart": bool(dom.autostart()), "uptime": (time.time() - started) if started else None})
    machines += [{k: c[k] for k in ("uuid", "name", "type", "state", "autostart", "uptime")} for c in containers.summaries()]
    for m in machines:
        uuid = m["uuid"]
        rows = {row["b"]: row for row in db.query(
            "SELECT (ts - ?) / ? AS b, COUNT(*) AS n, SUM(running) AS r FROM metrics_vm "
            "WHERE uuid = ? AND ts >= ? GROUP BY b", (start, seg, uuid, start))}
        bars = []
        tot_n = tot_r = 0
        for b in range(nseg):
            row = rows.get(b)
            if not row or not row["n"]:
                bars.append(None)
                continue
            bars.append(row["r"] / row["n"])
            tot_n += row["n"]
            tot_r += row["r"]
        vms.append({**m, "bars": bars, "availability": (tot_r / tot_n) if tot_n else None})
    vms.sort(key=lambda v: v["name"].lower())
    return {"range": r, "segment_seconds": seg, "start": start, "end": now,
            "host": host, "vms": vms}


@router.get("/uptime")
def uptime(range: str = "24h"):  # noqa: A002
    return uptime_report(range)
