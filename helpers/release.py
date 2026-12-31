"""The newest MyVirt version on GitHub. Used by the web service (to show it) and by the root agent
(to install it). Nothing here runs by itself: GitHub is only asked when somebody checks for updates."""
import json
import re
import urllib.error
import urllib.request

REPO = "c-andrejew/MyVirt"
BRANCH = "main"
PAGE = f"https://github.com/{REPO}"
MAX_ARCHIVE = 50 * 1024 * 1024
COMMIT_RE = re.compile(r"^[0-9a-f]{40}$")
VERSION_RE = re.compile(r'^__version__ = "(\d+(?:\.\d+){1,3})"', re.M)


class ReleaseError(Exception):
    """GitHub could not be asked; the text is shown to the user."""


def fetch(url: str, limit: int = 2 * 1024 * 1024, timeout: int = 20) -> bytes:
    req = urllib.request.Request(url, headers={"User-Agent": "MyVirt"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:  # noqa: S310 – fixed https addresses
            data = r.read(limit + 1)
    except urllib.error.HTTPError as e:
        if e.code in (403, 429):
            raise ReleaseError("GitHub accepts only a limited number of requests per hour. Try again later.") from None
        raise ReleaseError(f"GitHub answered with an error ({e.code} {e.reason})") from None
    except OSError as e:
        raise ReleaseError(f"GitHub cannot be reached ({getattr(e, 'reason', None) or e}). "
                           "Does this server have internet access?") from None
    if len(data) > limit:
        raise ReleaseError("The download from GitHub is larger than expected")
    return data


def version_in(text: str) -> str | None:
    m = VERSION_RE.search(text)
    return m.group(1) if m else None


def newer(a: str, b: str) -> bool:
    """Is version a newer than version b?"""
    def key(v):
        n = [int(x) for x in re.findall(r"\d+", v)]
        return n + [0] * (4 - len(n))
    return key(a) > key(b)


def latest() -> dict:
    """Version, commit and its text of the current state of the main branch."""
    try:
        c = json.loads(fetch(f"https://api.github.com/repos/{REPO}/commits/{BRANCH}"))
        commit, date = str(c["sha"]), str(c["commit"]["committer"]["date"])
        message = (str(c["commit"]["message"]).strip().splitlines() or [""])[0][:200]
    except (ValueError, KeyError, TypeError):
        raise ReleaseError("GitHub sent an answer that MyVirt does not understand") from None
    if not COMMIT_RE.match(commit):
        raise ReleaseError("GitHub sent an answer that MyVirt does not understand")
    # asked for by commit, so version and download always belong together
    init = fetch(f"https://raw.githubusercontent.com/{REPO}/{commit}/myvirt/__init__.py")
    version = version_in(init.decode("utf-8", "replace"))
    if not version:
        raise ReleaseError("No version number was found on GitHub")
    return {"version": version, "commit": commit, "date": date, "message": message}


def archive(commit: str) -> bytes:
    return fetch(f"https://codeload.github.com/{REPO}/tar.gz/{commit}", MAX_ARCHIVE, 60)
