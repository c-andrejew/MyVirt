#!/usr/bin/env python3
"""MyVirt agent – the few things that need root, for the unprivileged web service.

systemd starts one instance per connection to /run/myvirt/agent.sock (only the
service user and root may connect) with the socket as stdin/stdout. The web
service sends one JSON line {"op": "...", ...}; the agent answers with JSON lines:
    {"progress": 42.0, "message": "..."}   any number of times
    {"result": {...}}  or  {"error": "..."}  exactly once
If the web service goes away or cancels, the connection closes and the running
operation stops and cleans up.

The operations are a fixed list, every argument is validated here again, and no
shell is ever involved:
    agent_net.py      routing/firewall of virtual networks, link to other servers
    agent_backup.py   backup targets (SMB, drives), backup, restore, VM transfer
    agent_disks.py    what is on the disks (before one is handed to a VM)
    agent_update.py   install a new MyVirt version from GitHub

    myvirt-agent.py restore   at boot, before libvirt starts VMs: firewall + routes
    myvirt-agent.py legacy    before a rollback/uninstall: give networks back to libvirt
"""
import json
import os
import select
import socket
import struct
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import agent_backup  # noqa: E402
import agent_disks  # noqa: E402
import agent_net  # noqa: E402
import agent_update  # noqa: E402
from agent_common import AgentError, Cancelled, log  # noqa: E402

MAX_REQUEST = 4 * 1024 * 1024
OPS = {**agent_net.OPS, **agent_backup.OPS, **agent_disks.OPS, **agent_update.OPS}


class Channel:
    """Progress and cancellation for a running operation."""

    def __init__(self, fd_in: int, fd_out: int):
        self.fd_in, self.fd_out = fd_in, fd_out
        self._last, self._msg = 0.0, None

    def send(self, obj: dict) -> None:
        data = json.dumps(obj).encode() + b"\n"
        try:
            while data:
                data = data[os.write(self.fd_out, data):]
        except OSError:
            raise Cancelled() from None

    def check(self) -> None:
        """Raises Cancelled when the web service closed the connection."""
        r, _, _ = select.select([self.fd_in], [], [], 0)
        if r:
            try:
                if not os.read(self.fd_in, 4096):
                    raise Cancelled()
            except OSError:
                raise Cancelled() from None

    def progress(self, percent=None, message: str | None = None) -> None:
        self.check()
        if message != self._msg or time.monotonic() - self._last > 0.7:
            self._last, self._msg = time.monotonic(), message
            self.send({"progress": percent, "message": message})


def read_request(fd: int) -> dict:
    buf = b""
    while b"\n" not in buf:
        chunk = os.read(fd, 65536)
        if not chunk:
            break
        buf += chunk
        if len(buf) > MAX_REQUEST:
            raise AgentError("request too large")
    try:
        req = json.loads(buf.split(b"\n", 1)[0])
    except ValueError:
        raise AgentError("invalid request") from None
    if not isinstance(req, dict) or req.get("op") not in OPS:
        raise AgentError("unknown operation – run update.sh from the current MyVirt version")
    return req


def check_peer(fd: int) -> None:
    """The socket file is only accessible to root and the service user; check it anyway."""
    import pwd
    try:
        s = socket.socket(fileno=os.dup(fd))
        pid, uid, gid = struct.unpack("3i", s.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, 12))
        s.close()
    except OSError:
        return  # not a socket: started by hand by root
    if uid not in (0, pwd.getpwnam("myvirt").pw_uid):
        raise AgentError("not allowed")


def serve() -> int:
    ch = Channel(0, 1)
    try:
        check_peer(0)
        req = read_request(0)
        ch.send({"result": OPS[req["op"]](req, ch) or {}})
    except Cancelled:
        log("cancelled")
        return 0
    except AgentError as e:
        log(f"refused: {e}")
        ch.send({"error": str(e)})
    except Exception as e:  # noqa: BLE001 – the web service must always get an answer
        import traceback
        traceback.print_exc()
        ch.send({"error": f"Unexpected error: {e}"})
    return 0


def main() -> int:
    cmd = sys.argv[1] if len(sys.argv) > 1 else "serve"
    if cmd == "serve":
        return serve()
    if cmd == "restore":
        return agent_net.restore()
    if cmd == "legacy":
        return agent_net.legacy()
    print(__doc__, file=sys.stderr)
    return 2


if __name__ == "__main__":
    sys.exit(main())
