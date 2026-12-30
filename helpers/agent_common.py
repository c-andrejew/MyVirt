"""Shared pieces of the root agent (see myvirt-agent.py)."""
import json
import os
import re
import subprocess
import sys

STATE_DIR = "/var/lib/myvirt-netcfg"
UUID_RE = re.compile(r"^[0-9a-f]{8}(-[0-9a-f]{4}){3}-[0-9a-f]{12}$")


class AgentError(Exception):
    """The operation was refused or failed; the text is shown to the user."""


class Cancelled(Exception):
    """The web service closed the connection."""


def log(msg: str) -> None:
    print(msg, file=sys.stderr, flush=True)


def run(cmd: list[str], stdin: str | None = None, timeout: int = 120, env: dict | None = None,
        check: bool = False, quiet: bool = False) -> subprocess.CompletedProcess:
    if not quiet:
        log("+ " + " ".join(cmd))
    e = dict(os.environ, LC_ALL="C.UTF-8", **(env or {}))
    kw = {"input": stdin} if stdin is not None else {"stdin": subprocess.DEVNULL}
    try:
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout, env=e, **kw)
    except FileNotFoundError:
        raise AgentError(f"The program {cmd[0]} is not installed – run update.sh from the current "
                         "MyVirt version") from None
    except subprocess.TimeoutExpired:
        raise AgentError(f"{cmd[0]} did not finish within {timeout} seconds") from None
    if check and r.returncode != 0:
        raise AgentError((r.stderr or r.stdout).strip() or f"{cmd[0]} failed")
    return r


def write_file(path: str, content: str, mode: int = 0o600) -> None:
    tmp = path + ".myvirt-tmp"
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, mode)
    with os.fdopen(fd, "w") as f:
        f.write(content)
        f.flush()
        os.fsync(f.fileno())
    os.chmod(tmp, mode)
    os.replace(tmp, path)


def load_json(path: str, default):
    try:
        with open(path) as f:
            return json.load(f)
    except (OSError, ValueError):
        return default


def uuid_arg(req: dict, key: str = "uuid") -> str:
    v = str(req.get(key) or "").lower()
    if not UUID_RE.match(v):
        raise AgentError("invalid id")
    return v


_lv = None


def lv():
    """libvirt connection (python3-libvirt from Ubuntu)."""
    global _lv
    if _lv is None:
        import libvirt
        libvirt.registerErrorHandler(lambda *_: None, None)
        try:
            _lv = libvirt.open("qemu:///system")
        except libvirt.libvirtError as e:
            raise AgentError(f"libvirt is not reachable: {e}") from None
    return _lv
