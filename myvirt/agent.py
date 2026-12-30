"""Client for the root agent (helpers/myvirt-agent.py) – one connection per operation."""
import importlib.util
import json
import logging
import os
import socket
import sys
from pathlib import Path
from typing import Callable

from fastapi import HTTPException

log = logging.getLogger("myvirt.agent")
SOCKET = os.environ.get("MYVIRT_AGENT_SOCKET", "/run/myvirt/agent.sock")
NOT_INSTALLED = ("The MyVirt agent is not running. Run update.sh (or install.sh) from the current MyVirt "
                 "version, or check: systemctl status myvirt-agent.socket")


class AgentFailed(HTTPException):
    def __init__(self, msg: str, status: int = 400):
        super().__init__(status, msg)


def load_helper(name: str):
    """A module from helpers/ that the web service and the root helpers share."""
    key = f"myvirt_helper_{name}"
    if key not in sys.modules:
        path = Path(__file__).resolve().parent.parent / "helpers" / f"{name}.py"
        spec = importlib.util.spec_from_file_location(key, path)
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        sys.modules[key] = mod
    return sys.modules[key]


def available() -> bool:
    return os.path.exists(SOCKET)


def call(op: str, *, on_progress: Callable | None = None, cancelled: Callable[[], bool] | None = None,
         timeout: float | None = 90, **args) -> dict:
    """Run one agent operation and return its result. Closing the connection (cancelled()
    returns True, or this process ends) makes the agent stop and clean up."""
    s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    try:
        s.settimeout(10)
        try:
            s.connect(SOCKET)
        except OSError:
            raise AgentFailed(NOT_INSTALLED, 503) from None
        s.sendall(json.dumps({"op": op, **args}).encode() + b"\n")
        # with cancelled(): wake up every second to look at it
        s.settimeout(1 if cancelled else timeout)
        buf = b""
        while True:
            try:
                chunk = s.recv(65536)
            except TimeoutError:
                if cancelled:
                    if cancelled():
                        raise AgentFailed("cancelled")
                    continue
                raise AgentFailed(f"The MyVirt agent did not answer in time ({op})", 504) from None
            if not chunk:
                raise AgentFailed("The MyVirt agent stopped unexpectedly – see: journalctl -t myvirt-agent", 502)
            buf += chunk
            while b"\n" in buf:
                line, buf = buf.split(b"\n", 1)
                msg = json.loads(line)
                if "error" in msg:
                    raise AgentFailed(msg["error"])
                if "result" in msg:
                    return msg["result"]
                if on_progress:
                    on_progress(msg.get("progress"), msg.get("message"))
                if cancelled and cancelled():
                    raise AgentFailed("cancelled")
    finally:
        s.close()
