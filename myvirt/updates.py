"""Settings → Updates: look for a new version on GitHub and install it. Both only on request."""
import json
import subprocess
import time

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel

from . import __version__, agent, tasks

router = APIRouter(prefix="/api/update", tags=["update"])
release = agent.load_helper("release")
STATUS = "/var/lib/myvirt-update/status.json"  # written by helpers/agent_update.py
_found: dict | None = None  # result of the last check


def _last() -> dict | None:
    """The update that is running, or how the last one ended."""
    try:
        with open(STATUS, encoding="utf-8") as f:
            st = json.load(f)
    except (OSError, ValueError):
        return None
    if st.get("state") == "running" and time.time() - st.get("started", 0) > 20:
        try:
            alive = subprocess.run(["systemctl", "is-active", "--quiet", "myvirt-update.service"], timeout=10).returncode == 0
        except (OSError, subprocess.TimeoutExpired):
            alive = True
        if not alive:
            # it may have ended between reading the file and asking systemd
            try:
                with open(STATUS, encoding="utf-8") as f:
                    st = json.load(f)
            except (OSError, ValueError):
                return None
            if st.get("state") == "running":
                st.update(state="error", log="", message="The update was interrupted, for example by a restart of the server. "
                          "Check for updates again, or see: journalctl -u myvirt-update")
    # a failure is history once that version (or a newer one) is installed
    if st.get("state") == "error" and not release.newer(st.get("version", "0"), __version__):
        return None
    return st


@router.get("")
def overview():
    found = _found and {**_found, "newer": release.newer(_found["version"], __version__)}
    return {"installed": __version__, "found": found, "last": _last(), "page": release.PAGE}


@router.post("/check")
def check():
    global _found
    try:
        _found = {**release.latest(), "checked": time.time()}
    except release.ReleaseError as e:
        raise HTTPException(502, str(e)) from None
    return overview()


class InstallBody(BaseModel):
    commit: str


@router.post("/install")
def install(body: InstallBody):
    busy = [t["description"] for t in tasks.list_tasks() if t["status"] == "running"]
    if busy:
        raise HTTPException(409, "Wait until the running tasks have finished (Tasks page): " + ", ".join(busy[:3]))
    return agent.call("update_install", commit=body.commit, timeout=180)
