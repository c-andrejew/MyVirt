"""WebSocket <-> VNC TCP bridge for the in-browser noVNC console."""
import asyncio
import logging

from fastapi import APIRouter, WebSocket, WebSocketDisconnect
from starlette.concurrency import run_in_threadpool

from . import auth, lv

log = logging.getLogger("myvirt.console")
router = APIRouter(tags=["console"])


def _vnc_port(uuid: str) -> int | None:
    dom = lv.domain(uuid)
    if not dom.isActive():
        return None
    g = lv.xml(dom).find("./devices/graphics[@type='vnc']")
    if g is None:
        return None
    port = int(g.get("port", "-1"))
    return port if port > 0 else None


@router.websocket("/api/vms/{uuid}/vnc")
async def vnc_proxy(ws: WebSocket, uuid: str):
    user = await run_in_threadpool(auth.websocket_user, ws)
    if not user:
        await ws.close(code=4401)
        return
    try:
        port = await run_in_threadpool(_vnc_port, uuid)
    except Exception:
        port = None
    if not port:
        await ws.close(code=4404)
        return

    requested = ws.scope.get("subprotocols") or []
    await ws.accept(subprotocol="binary" if "binary" in requested else None)
    try:
        reader, writer = await asyncio.open_connection("127.0.0.1", port)
    except OSError:
        await ws.close(code=1011)
        return

    async def ws_to_vnc():
        try:
            while True:
                msg = await ws.receive()
                if msg["type"] == "websocket.disconnect":
                    break
                data = msg.get("bytes")
                if data is None and msg.get("text") is not None:
                    data = msg["text"].encode("latin-1")
                if data:
                    writer.write(data)
                    await writer.drain()
        except (WebSocketDisconnect, ConnectionError):
            pass

    async def vnc_to_ws():
        try:
            while True:
                data = await reader.read(65536)
                if not data:
                    break
                await ws.send_bytes(data)
        except (WebSocketDisconnect, ConnectionError, RuntimeError):
            pass

    tasks = [asyncio.create_task(ws_to_vnc()), asyncio.create_task(vnc_to_ws())]
    try:
        await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
    finally:
        for t in tasks:
            t.cancel()
        writer.close()
        try:
            await ws.close()
        except Exception:
            pass
