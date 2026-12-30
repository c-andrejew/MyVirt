"""Move or copy a VM/container to a linked server.

This server reads the disks (a running VM is copied from a frozen point in time, a move
shuts it down first), the other one creates them. The data travels through the same
pinned HTTPS connection as everything else: one WebSocket controls the transfer, one per
disk carries the data. The original is deleted only after the other server has confirmed
that the machine is complete and defined there."""
import asyncio
import json
import logging
import os
import secrets
import threading
import time

import libvirt
from fastapi import APIRouter, HTTPException, WebSocket, WebSocketDisconnect
from pydantic import BaseModel, Field
from starlette.concurrency import run_in_threadpool

from . import agent, auth, config, containers, db, lv, network, nodes, storage, tasks

log = logging.getLogger("myvirt.transfer")
router = APIRouter(prefix="/api/transfer", tags=["transfer"])
ws_router = APIRouter(tags=["transfer"])
SOCKETS = config.DATA_DIR / "transfer"
CHUNK = 512 * 1024
SHUTDOWN_WAIT = 300
_streams: dict[str, dict] = {}  # running receives: id -> {"peer", "sockets"}


class TransferBody(BaseModel):
    guest: str
    node: str
    move: bool = False
    name: str = Field("", max_length=63)
    pool: str = config.IMAGE_POOL
    network: str = Field("network:default", max_length=80)  # used if a card's network does not exist there
    start: bool = True


# ================================================================== sending

async def _pump_socket_to_ws(reader, ws) -> None:
    while data := await reader.read(CHUNK):
        await ws.send(data)


async def _answer(ctl, node: dict, task: tasks.Task) -> dict:
    from websockets.exceptions import ConnectionClosed
    try:
        while True:
            m = json.loads(await ctl.recv())
            if m.get("error"):
                raise RuntimeError(f"{node['name']}: {m['error']}")
            if m.get("message") and "result" not in m and "ready" not in m:
                task.update(None, m["message"])
                continue
            return m
    except ConnectionClosed:
        raise RuntimeError(f"The connection to {node['name']} was lost") from None


def _control(node: dict):
    return nodes.ws_connect(node, "/api/nodes/peer/receive", ping_interval=5, ping_timeout=15, close_timeout=5)


def _request(body: TransferBody, g: dict, desc: dict, **more) -> str:
    vm = {k: v for k, v in desc.items() if k != "autostart"}
    return json.dumps({"kind": g["type"], "vm": vm, "uuid": g["id"], "name": body.name or g["name"], "pool": body.pool,
                       "network": body.network, "move": body.move, "start": body.start, "autostart": desc["autostart"],
                       "firewall": db.get(f"fw:{g['id']}"), **more})


async def _check(node: dict, body: TransferBody, g: dict, desc: dict, task: tasks.Task) -> None:
    """Would the other server take this machine? Asked before a running one is shut down."""
    async with _control(node) as ctl:
        await ctl.send(_request(body, g, desc, check=True))
        await _answer(ctl, node, task)


async def _send(node: dict, body: TransferBody, g: dict, desc: dict, task: tasks.Task) -> dict:
    SOCKETS.mkdir(mode=0o700, exist_ok=True)
    xid, listeners, paths = secrets.token_hex(8), [], {}
    loop = asyncio.get_running_loop()
    conns = []  # data connections; a dead one is dropped, never waited for
    async with _control(node) as ctl:
        await ctl.send(_request(body, g, desc))
        ready = await _answer(ctl, node, task)

        def bridge(dev):
            async def on_connect(reader, writer):
                data = None
                try:
                    data = await nodes.ws_connect(node, f"/api/nodes/peer/stream/{ready['ready']}/{dev}", ping_interval=None)
                    conns.append(data)
                    up = asyncio.create_task(_pump_socket_to_ws(reader, data))

                    async def down():
                        async for m in data:
                            writer.write(m)
                            await writer.drain()
                    dn = asyncio.create_task(down())
                    try:
                        await asyncio.wait([up, dn], return_when=asyncio.FIRST_COMPLETED)
                    finally:
                        for t in (up, dn):
                            t.cancel()
                        await asyncio.gather(up, dn, return_exceptions=True)
                    await asyncio.wait_for(data.close(), 60)  # delivers what is still on the way
                except Exception as e:  # noqa: BLE001 – the reading side notices the closed socket
                    log.warning("stream %s: %r", dev, e)
                finally:
                    writer.close()
                    if data:
                        data.transport.abort()
            return on_connect

        try:
            for dev in ready["devs"]:
                paths[dev] = str(SOCKETS / f"{xid}-{dev}.sock")
                listeners.append(await asyncio.start_unix_server(bridge(dev), paths[dev], limit=4 * 1024 * 1024))
            args = {"op": "transfer.ct_send", "socket": paths.get("ct")} if g["type"] == "ct" else \
                {"op": "transfer.send", "sockets": paths}
            stop = threading.Event()
            sending = loop.run_in_executor(None, lambda: agent.call(
                args.pop("op"), uuid=g["id"], on_progress=lambda p, m: task.update((p or 0) * 0.95, m),
                cancelled=lambda: task.cancelled or stop.is_set(), **args))
            result = asyncio.create_task(_answer(ctl, node, task))  # an error over there must stop the sending here
            await asyncio.wait([sending, result], return_when=asyncio.FIRST_COMPLETED)
            if result.done() and not sending.done() and result.exception():
                stop.set()
                await asyncio.gather(sending, return_exceptions=True)
                raise result.exception()
            try:
                sent = await sending
            except HTTPException as e:
                done, _ = await asyncio.wait([result], timeout=3)
                result.cancel()
                if done and not result.cancelled() and result.exception():
                    raise result.exception() from None  # the real reason
                raise RuntimeError(str(e.detail)) from None
            task.update(96, f"{node['name']} is finishing")
            if g["type"] == "vm":
                await ctl.send(json.dumps({"commit": True}))
            return {**(await result)["result"], "state": sent["state"]}
        finally:
            for srv in listeners:
                srv.close()
            for c in conns:
                c.transport.abort()
            for p in paths.values():
                if os.path.exists(p):
                    os.unlink(p)


def _shut_down(g: dict, task: tasks.Task) -> None:
    task.update(0, f"Shutting {g['name']} down")
    if g["type"] == "ct":
        containers.power_by_id(g["id"], "shutdown")
    else:
        lv.domain(g["id"]).shutdown()
    end = time.time() + SHUTDOWN_WAIT
    while time.time() < end:
        if task.cancelled:
            raise RuntimeError("cancelled")
        time.sleep(2)
        if g["type"] == "ct" and containers._find(g["id"])["status"] == "Stopped" or \
                g["type"] == "vm" and not lv.domain(g["id"]).isActive():
            return
    raise RuntimeError(f"{g['name']} did not shut down within {SHUTDOWN_WAIT // 60} minutes. Shut it down by hand, then move it.")


@router.post("")
def transfer(body: TransferBody):
    from . import backups, vms
    g = next((x for x in backups.guests() if x["id"] == body.guest), None)
    if not g:
        raise HTTPException(404, "This machine does not exist any more")
    try:
        node = nodes._node(body.node)
    except HTTPException as e:
        if e.status_code == 404:
            raise HTTPException(409, "This server is not linked with the target server itself. Link the two directly "
                                     "(Servers page), then try again.") from None
        raise
    verb = "Move" if body.move else "Copy"

    def describe() -> dict:
        if g["type"] == "ct":
            return {"autostart": containers._find(g["id"])["config"].get("boot.autostart") == "true"}
        return {**agent.call("transfer.describe", uuid=g["id"]), "autostart": bool(lv.domain(g["id"]).autostart())}

    def work(task: tasks.Task) -> str:
        was_running = g["running"]
        lock = lv.vm_lock(g["id"])
        if not lock.acquire(timeout=60):
            raise RuntimeError("Another change to this machine is still in progress – try again")
        try:
            if body.move and was_running:
                task.update(0, f"Asking {node['name']}")
                try:
                    asyncio.run(_check(node, body, g, describe(), task))
                except (OSError, asyncio.TimeoutError) as e:
                    raise RuntimeError(nodes._explain(e, node)) from None
                _shut_down(g, task)
            task.update(0, "Preparing")
            desc = describe()
            left = desc.pop("skipped", [])
            try:
                res = asyncio.run(_send(node, body, g, desc, task))
            except BaseException as e:
                if body.move and was_running:  # nothing was deleted: carry on here
                    (containers.power_by_id(g["id"], "start") if g["type"] == "ct" else lv.domain(g["id"]).create())
                if isinstance(e, (OSError, asyncio.TimeoutError)):
                    raise RuntimeError(nodes._explain(e, node)) from None
                raise
            if body.move:
                if g["type"] == "ct":
                    containers.delete_container(g["id"])
                else:
                    vms.delete_vm.__wrapped__(uuid=g["id"], delete_disks=True)
        finally:
            lock.release()
        db.log_event("vm_moved" if body.move else "vm_copied", name=g["name"], uuid=g["id"], detail=f"to {node['name']}")
        text = f"{res['name']} is now on {node['name']}"
        if left:
            text += f" (without {', '.join(left)})"
        return text + (f". {res['warning']}" if res.get("warning") else "")
    return {"task": tasks.start("transfer", f"{verb} {g['name']} to {node['name']}", work)}


# ================================================================== receiving (called by a linked server)

async def _agent_line(reader) -> dict:
    line = await reader.readline()
    if not line:
        raise RuntimeError("The MyVirt agent stopped unexpectedly")
    return json.loads(line)


def _finish(req: dict, res: dict) -> dict:
    """Things around the new machine: firewall, autostart, start."""
    gid, out = res["uuid"], dict(res)
    try:
        if req.get("firewall"):
            fw = req["firewall"]
            clean = network.netfw.guest({k: fw.get(k) for k in ("in", "out", "rules")})
            db.put(f"fw:{gid}", {"enabled": bool(fw.get("enabled")), **clean})
        containers._changed()
        network.sync_guests()
        if req["kind"] == "vm" and req.get("autostart") and req.get("move"):
            lv.domain(gid).setAutostart(1)
        if req.get("start"):
            containers.power_by_id(gid, "start") if req["kind"] == "ct" else lv.domain(gid).create()
    except (HTTPException, libvirt.libvirtError, network.netfw.NetError, containers.incus.IncusError) as e:
        out["warning"] = f"It could not be started there: {getattr(e, 'detail', e)}"
    return out


@ws_router.websocket("/api/nodes/peer/receive")
async def receive(ws: WebSocket):
    peer = await run_in_threadpool(auth.linked_server, ws.headers.get("authorization"))
    if not peer:
        await ws.close(code=4401)
        return
    await ws.accept()
    writer, xid = None, secrets.token_hex(12)
    try:
        req = json.loads(await ws.receive_text())
        name = (await run_in_threadpool(db.get, f"node:{peer}") or {}).get("name", "?")
        if req["kind"] == "vm":
            folder = await run_in_threadpool(lambda: storage.pool_path(storage.pool(req["pool"])))
            call = {"op": "transfer.receive", "vm": req["vm"], "name": req["name"], "folder": folder,
                    "network": req["network"], "move": bool(req["move"]), "check": bool(req.get("check"))}
        else:
            if not containers.available():
                raise HTTPException(400, containers.NOT_AVAILABLE)
            if req.get("check") and any(c["name"] == req["name"] for c in await run_in_threadpool(containers.summaries)):
                raise HTTPException(400, f"A container named '{req['name']}' already exists")
            call = {"op": "transfer.ct_receive", "uuid": req["uuid"], "name": req["name"], "network": req["network"], "move": bool(req["move"])}
            if req.get("check"):
                await ws.send_text(json.dumps({"ready": "", "devs": []}))
                return
        try:
            reader, writer = await asyncio.open_unix_connection(agent.SOCKET, limit=16 * 1024 * 1024)
        except OSError:
            raise HTTPException(503, agent.NOT_INSTALLED) from None
        writer.write(json.dumps(call).encode() + b"\n")
        await writer.drain()
        first = await _agent_line(reader)
        if "error" in first:
            raise HTTPException(400, first["error"])
        if req.get("check"):
            await ws.send_text(json.dumps({"ready": "", "devs": []}))
            return
        _streams[xid] = {"peer": peer, "sockets": first["sockets"]}
        await ws.send_text(json.dumps({"ready": xid, "devs": list(first["sockets"])}))

        async def from_agent():
            while True:
                m = await _agent_line(reader)
                if "error" in m:
                    raise HTTPException(400, m["error"])
                if "result" in m:
                    return m["result"]

        async def from_sender():
            if json.loads(await ws.receive_text()).get("commit"):
                writer.write(b"commit\n")
                await writer.drain()
            await ws.receive_text()  # nothing more is expected: returns only when the sender is gone

        done_job, sender = asyncio.create_task(from_agent()), asyncio.create_task(from_sender())
        await asyncio.wait([done_job, sender], return_when=asyncio.FIRST_COMPLETED)
        if not done_job.done():
            done_job.cancel()
            await asyncio.gather(done_job, sender, return_exceptions=True)
            log.warning("transfer from %s was interrupted", name)
            return  # closing the agent connection makes it clean up
        sender.cancel()
        await asyncio.gather(sender, return_exceptions=True)
        res = await run_in_threadpool(_finish, req, done_job.result())
        await run_in_threadpool(db.log_event, "vm_received", res["name"], res["uuid"], f"from {name}")
        await ws.send_text(json.dumps({"result": res}))
    except (HTTPException, RuntimeError) as e:
        await _tell(ws, str(getattr(e, "detail", e)))
    except (WebSocketDisconnect, KeyError, ValueError, TypeError) as e:
        log.warning("transfer: %r", e)
        await _tell(ws, "The request was not understood – do both servers run the same MyVirt version?")
    finally:
        _streams.pop(xid, None)
        if writer:
            writer.close()
        try:
            await ws.close()
        except (RuntimeError, WebSocketDisconnect):
            pass


async def _tell(ws: WebSocket, msg: str) -> None:
    try:
        await ws.send_text(json.dumps({"error": msg}))
    except (RuntimeError, WebSocketDisconnect):
        pass


@ws_router.websocket("/api/nodes/peer/stream/{xid}/{dev}")
async def stream(ws: WebSocket, xid: str, dev: str):
    peer = await run_in_threadpool(auth.linked_server, ws.headers.get("authorization"))
    s = _streams.get(xid)
    if not peer or not s or s["peer"] != peer or dev not in s["sockets"]:
        await ws.close(code=4404)
        return
    await ws.accept()
    try:
        reader, writer = await asyncio.open_unix_connection(s["sockets"][dev], limit=4 * 1024 * 1024)
    except OSError:
        await ws.close(code=1011)
        return

    async def to_disk():
        while True:
            m = await ws.receive()
            if m["type"] == "websocket.disconnect":
                return
            if m.get("bytes"):
                writer.write(m["bytes"])
                await writer.drain()

    async def from_disk():
        while data := await reader.read(CHUNK):
            await ws.send_bytes(data)
    jobs = [asyncio.create_task(to_disk()), asyncio.create_task(from_disk())]
    try:
        await asyncio.wait(jobs, return_when=asyncio.FIRST_COMPLETED)
    finally:
        for t in jobs:
            t.cancel()
        await asyncio.gather(*jobs, return_exceptions=True)
        writer.close()
        try:
            await ws.close()
        except (RuntimeError, WebSocketDisconnect):
            pass
