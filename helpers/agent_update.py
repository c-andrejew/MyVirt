"""Install the newest MyVirt version from GitHub (part of the root agent, see myvirt-agent.py).

The web service only says "install the version I showed". Which files that means is decided here: always the
current state of the main branch of the fixed repository, and only if its version is newer than the installed one.
update.sh restarts MyVirt and this agent, so it runs in a systemd unit of its own (myvirt-update.service):

    agent_update.py run <old version> <new version>
"""
import codecs
import io
import json
import os
import re
import shutil
import subprocess
import sys
import tarfile
import time

import release
from agent_common import AgentError, load_json, log, run, write_file

APP_DIR = "/opt/myvirt/app"
DIR = "/var/lib/myvirt-update"
SRC = f"{DIR}/MyVirt"           # stays there, so that "update.sh --rollback" is at hand
STATUS = f"{DIR}/status.json"   # read by the web service
UNIT = "myvirt-update.service"
NEEDED = ("install.sh", "update.sh", "requirements.txt", "myvirt/main.py", "helpers/myvirt-agent.py",
          "packaging/myvirt.service", "web/index.html")
MAX_UNPACKED = 200 * 1024 * 1024
STEP_RE = re.compile(r"\[(\d+)/(\d+)\] (.+?) …")
ERROR_RE = re.compile(r"^Error: (.+)$", re.M)


def _version(folder: str) -> str:
    try:
        with open(f"{folder}/myvirt/__init__.py", encoding="utf-8") as f:
            return release.version_in(f.read()) or "0"
    except OSError:
        return "0"


def _status(**values) -> None:
    write_file(STATUS, json.dumps(values), 0o644)


def _folder(path: str) -> None:
    os.makedirs(path, exist_ok=True)
    os.chmod(path, 0o755)  # the agent's umask is 077, but the web service must be able to read this


def _unpack(data: bytes, target: str) -> None:
    """Only plain files and folders, without the top folder GitHub adds."""
    _folder(target)
    size = 0
    try:
        with tarfile.open(fileobj=io.BytesIO(data), mode="r:gz") as t:
            for m in t:
                parts = m.name.strip("/").split("/")[1:]
                if not parts:
                    continue
                if any(p in ("", ".", "..") for p in parts) or not (m.isdir() or m.isreg()):
                    raise AgentError(f"The download contains something unexpected: {m.name}")
                size += m.size
                if size > MAX_UNPACKED:
                    raise AgentError("The download is larger than expected")
                path = target
                for p in parts if m.isdir() else parts[:-1]:
                    path = f"{path}/{p}"
                    _folder(path)
                if m.isreg():
                    path = f"{target}/{'/'.join(parts)}"
                    with open(path, "wb") as f:
                        shutil.copyfileobj(t.extractfile(m), f)
                    os.chmod(path, 0o644)
    except (tarfile.TarError, EOFError, OSError) as e:
        raise AgentError(f"The download could not be unpacked: {e}") from None


def op_install(req: dict, ch) -> dict:
    commit = str(req.get("commit") or "")
    if not release.COMMIT_RE.match(commit):
        raise AgentError("invalid version")
    if run(["systemctl", "is-active", "--quiet", UNIT], quiet=True).returncode == 0:
        raise AgentError("An update is already running")
    old = _version(APP_DIR)
    try:
        info = release.latest()
        # not taken over from the request: GitHub also delivers commits of foreign copies under this address
        if info["commit"] != commit:
            raise AgentError("There is something newer on GitHub than the version you saw. Check for updates again.")
        new = info["version"]
        if not release.newer(new, old):
            raise AgentError(f"MyVirt {old} is installed already, GitHub has {new}")
        data = release.archive(commit)
    except release.ReleaseError as e:
        raise AgentError(str(e)) from None
    _folder(DIR)
    tmp = f"{DIR}/new"
    shutil.rmtree(tmp, ignore_errors=True)
    try:
        _unpack(data, tmp)
        missing = [f for f in NEEDED if not os.path.isfile(f"{tmp}/{f}")]
        if missing or _version(tmp) != new:
            raise AgentError(f"The download is not complete{': ' + ', '.join(missing) + ' is missing' if missing else ''}")
        shutil.rmtree(SRC, ignore_errors=True)
        os.rename(tmp, SRC)
    except OSError as e:
        raise AgentError(f"The download could not be stored in {DIR}: {e}") from None
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
    _status(state="running", version=new, old=old, started=time.time(), step=0, total=0, message="Starting")
    # needrestart (part of Ubuntu) would restart this unit in the middle of the update if apt renews a library
    r = run(["systemd-run", f"--unit={UNIT}", "--collect", "--quiet", f"--description=MyVirt update to {new}",
             "--setenv=HOME=/root", "--setenv=LANG=C.UTF-8", "--setenv=NEEDRESTART_SUSPEND=1",
             "--setenv=NEEDRESTART_MODE=l", "/usr/bin/python3", "-B", os.path.abspath(__file__), "run", old, new])
    if r.returncode != 0:
        text = (r.stderr or r.stdout).strip() or "systemd-run failed"
        _status(state="error", version=new, old=old, started=time.time(), finished=time.time(), message=text, log="")
        raise AgentError(f"The update could not be started: {text}")
    return {"version": new}


# ------------------------------------------------------------------ in myvirt-update.service

def _script(args: list[str], on_output) -> tuple[int, str]:
    out, dec = "", codecs.getincrementaldecoder("utf-8")("replace")
    p = subprocess.Popen(["bash", f"{SRC}/update.sh", *args], stdin=subprocess.DEVNULL,
                         stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
    while chunk := os.read(p.stdout.fileno(), 4096):
        text = dec.decode(chunk)
        print(text, end="", flush=True)  # journal
        out += text
        on_output(out)
    return p.wait(), out


def run_update(old: str, new: str) -> int:
    base = {"version": new, "old": old, "started": time.time()}
    seen = [None]

    def progress(out: str) -> None:
        steps = STEP_RE.findall(out)
        if steps and steps[-1] != seen[0]:
            seen[0] = steps[-1]
            _status(state="running", **base, step=int(steps[-1][0]), total=int(steps[-1][1]), message=steps[-1][2])

    out = ""
    try:
        # update.sh refuses while the agent is busy; the request that started this is just ending
        for _ in range(30):
            if not run(["systemctl", "list-units", "--no-legend", "--state=running", "myvirt-agent@*"],
                       quiet=True).stdout.strip():
                break
            time.sleep(0.5)
        rc, out = _script(["--yes"], progress)
        if rc == 0:
            _status(state="ok", **base, finished=time.time(), message=f"MyVirt {new} is installed")
            return 0
        message = (ERROR_RE.findall(out) or ["The update did not finish."])[-1]
        if _version(APP_DIR) != old:  # program files were replaced already: do not leave it half done
            _status(state="running", **base, step=0, total=0, message=f"The update failed, going back to {old}")
            rc, more = _script(["--rollback", "--yes"], lambda _out: None)
            out += more
            message += (f" MyVirt {old} was restored." if rc == 0 else
                        f" Going back to {old} failed too. On the server, run: sudo bash {SRC}/update.sh --rollback")
        else:
            message += " Nothing was changed in MyVirt."
    except Exception as e:  # noqa: BLE001 – the web page must learn about it
        log(f"update failed: {e!r}")
        message = f"Unexpected error: {e}"
    _status(state="error", **base, finished=time.time(), message=message,
            log="\n".join(out.strip().splitlines()[-40:]))
    return 1


OPS = {"update_install": op_install}

if __name__ == "__main__":
    if len(sys.argv) != 4 or sys.argv[1] != "run":
        sys.exit(__doc__)
    sys.exit(run_update(sys.argv[2], sys.argv[3]))
