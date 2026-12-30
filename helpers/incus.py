"""Minimal client for Incus (the LXC container manager) over its local unix socket.
Shared by the web service and the root agent; standard library only."""
import http.client
import json
import os
import socket
import urllib.parse

SOCKET = os.environ.get("MYVIRT_INCUS_SOCKET", "/var/lib/incus/unix.socket")
POOL = "myvirt"


class IncusError(Exception):
    def __init__(self, msg: str, code: int = 400):
        super().__init__(msg)
        self.code = code


class _Conn(http.client.HTTPConnection):
    def __init__(self, timeout):
        super().__init__("incus", timeout=timeout)

    def connect(self):
        s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        s.settimeout(self.timeout)
        s.connect(SOCKET)
        self.sock = s


def available() -> bool:
    return os.path.exists(SOCKET)


def q(name: str) -> str:
    return urllib.parse.quote(str(name), safe="")


def open_request(method: str, path: str, body=None, headers: dict | None = None, timeout: float | None = 60):
    """(connection, response) for streaming; the caller closes the connection."""
    c = _Conn(timeout)
    h = dict(headers or {})
    if isinstance(body, (dict, list)):
        body = json.dumps(body).encode()
        h.setdefault("Content-Type", "application/json")
    try:
        c.request(method, path, body=body, headers=h)
        r = c.getresponse()
    except (FileNotFoundError, ConnectionRefusedError, PermissionError):
        c.close()
        raise IncusError("The container service (Incus) is not running – check: systemctl status incus", 503) from None
    except OSError as e:
        c.close()
        raise IncusError(f"The container service (Incus) did not answer: {e}", 504) from None
    if r.status >= 400:
        try:
            msg = json.loads(r.read()).get("error") or r.reason
        except ValueError:
            msg = r.reason
        c.close()
        raise IncusError(msg, r.status)
    return c, r


def call(method: str, path: str, body=None, headers: dict | None = None, timeout: float | None = 60):
    """Returns the metadata of the answer. For background operations: the operation."""
    c, r = open_request(method, path, body, headers, timeout)
    try:
        d = json.loads(r.read())
    finally:
        c.close()
    if d.get("type") == "error":
        raise IncusError(d.get("error") or "unknown error", d.get("error_code") or 400)
    return d.get("metadata")


def wait(op: dict, on_wait=None) -> dict:
    """Wait for an operation; on_wait(operation) is called every second and may raise to cancel."""
    oid = op["id"]
    try:
        while True:
            try:
                cur = call("GET", f"/1.0/operations/{oid}/wait?timeout=1", timeout=30)
            except IncusError as e:
                if "deadline exceeded" not in str(e):
                    raise
                cur = call("GET", f"/1.0/operations/{oid}", timeout=30)  # Incus 6.0.0: "not finished yet" is an error
            if cur.get("status_code", 0) >= 200:
                if cur["status_code"] != 200:
                    raise IncusError(cur.get("err") or "The operation failed")
                return cur
            if on_wait:
                on_wait(cur)
    except IncusError:
        raise
    except BaseException:
        try:
            call("DELETE", f"/1.0/operations/{oid}", timeout=10)
        except IncusError:
            pass
        raise


def run(method: str, path: str, body=None, on_wait=None, headers: dict | None = None,
        timeout: float | None = 60) -> dict:
    """Start a background operation and wait for its result."""
    return wait(call(method, path, body, headers, timeout), on_wait)
