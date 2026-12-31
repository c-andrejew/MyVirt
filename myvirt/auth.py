"""Authentication: local users (scrypt hashes), cookie sessions, CSRF guard."""
import base64
import hashlib
import hmac
import secrets
import threading
import time

from fastapi import APIRouter, Depends, HTTPException, Request, Response, WebSocket
from pydantic import BaseModel, Field

from . import config, db

COOKIE = "myvirt_session"
CSRF_HEADER = "x-myvirt"

# ---------------------------------------------------------------- passwords

_N, _R, _P = 2**14, 8, 1


def hash_password(password: str) -> str:
    salt = secrets.token_bytes(16)
    dk = hashlib.scrypt(password.encode(), salt=salt, n=_N, r=_R, p=_P, dklen=32)
    return "scrypt$%d$%d$%d$%s$%s" % (
        _N, _R, _P, base64.b64encode(salt).decode(), base64.b64encode(dk).decode())


def verify_password(password: str, stored: str) -> bool:
    try:
        _, n, r, p, salt_b64, dk_b64 = stored.split("$")
        salt = base64.b64decode(salt_b64)
        expected = base64.b64decode(dk_b64)
        dk = hashlib.scrypt(password.encode(), salt=salt, n=int(n), r=int(r), p=int(p),
                            dklen=len(expected))
        return hmac.compare_digest(dk, expected)
    except Exception:
        return False


def set_password(username: str, password: str) -> None:
    h = hash_password(password)
    if db.query_one("SELECT username FROM users WHERE username=?", (username,)):
        db.execute("UPDATE users SET pw_hash=? WHERE username=?", (h, username))
        db.execute("DELETE FROM sessions WHERE username=?", (username,))
    else:
        db.execute("INSERT INTO users (username, pw_hash, created) VALUES (?,?,?)",
                   (username, h, time.time()))


def user_count() -> int:
    row = db.query_one("SELECT COUNT(*) AS n FROM users")
    return int(row["n"]) if row else 0


# ---------------------------------------------------------------- sessions

def _session_user(token: str | None) -> str | None:
    if not token:
        return None
    row = db.query_one("SELECT username, expires FROM sessions WHERE token=?", (token,))
    if not row:
        return None
    if row["expires"] < time.time():
        db.execute("DELETE FROM sessions WHERE token=?", (token,))
        return None
    return row["username"]


def link_token_hash(token: str) -> str:
    """Tokens of linked servers are long random strings; only their hash is stored."""
    return hashlib.sha256(token.encode()).hexdigest()


def linked_server(authorization: str | None) -> str | None:
    """Id of the linked MyVirt server that sent this Authorization header."""
    kind, _, token = (authorization or "").partition(" ")
    if kind != "Bearer" or not token:
        return None
    return db.get("link:" + link_token_hash(token))


# A linked server may manage everything except logins and this server's own links.
_NOT_FOR_SERVERS = ("/api/auth", "/api/nodes", "/api/update")


def _server_path_ok(path: str) -> bool:
    return path.startswith("/api/nodes/peer/") or not path.startswith(_NOT_FOR_SERVERS)


def require_user(request: Request) -> str:
    if request.headers.get("authorization"):
        peer = linked_server(request.headers["authorization"])
        if not peer:
            raise HTTPException(401, "This server is not linked any more")
        if not _server_path_ok(request.url.path):
            raise HTTPException(403, "Not allowed for linked servers")
        return f"server:{peer}"
    user = _session_user(request.cookies.get(COOKIE))
    if not user:
        raise HTTPException(401, "Not authenticated")
    # CSRF: state-changing requests must carry a custom header, which a
    # cross-site form/image cannot set without a CORS preflight we never allow.
    if request.method not in ("GET", "HEAD", "OPTIONS") and request.headers.get(CSRF_HEADER) != "1":
        raise HTTPException(403, "Missing CSRF header")
    return user


def websocket_user(ws: WebSocket) -> str | None:
    if ws.headers.get("authorization"):
        peer = linked_server(ws.headers["authorization"])
        return f"server:{peer}" if peer and _server_path_ok(ws.url.path) else None
    origin = ws.headers.get("origin")
    host = ws.headers.get("host")
    if origin and host and origin.split("://", 1)[-1] != host:
        return None
    return _session_user(ws.cookies.get(COOKIE))


# ---------------------------------------------------------------- brute-force guard

_failures: dict[str, list[float]] = {}
_failures_lock = threading.Lock()
_WINDOW, _MAX_FAIL, _MAX_TRACKED = 300, 10, 10000


def _check_rate(ip: str) -> None:
    now = time.time()
    with _failures_lock:
        recent = [t for t in _failures.get(ip, ()) if now - t < _WINDOW]
        if recent:
            _failures[ip] = recent
        else:
            _failures.pop(ip, None)
        if len(recent) >= _MAX_FAIL:
            raise HTTPException(429, "Too many failed logins, try again in a few minutes")


def _record_failure(ip: str) -> None:
    now = time.time()
    with _failures_lock:
        if len(_failures) >= _MAX_TRACKED:  # drop IPs whose failures have expired
            for k in [k for k, v in _failures.items() if not v or now - v[-1] >= _WINDOW]:
                del _failures[k]
        _failures.setdefault(ip, []).append(now)


def _clear_failures(ip: str) -> None:
    with _failures_lock:
        _failures.pop(ip, None)


# Unknown users are checked against this hash so they take as long as known ones
# (otherwise the response time reveals which user names exist).
_dummy_hash: str | None = None


def _verify_user(username: str, password: str) -> bool:
    global _dummy_hash
    row = db.query_one("SELECT pw_hash FROM users WHERE username=?", (username,))
    if row:
        return verify_password(password, row["pw_hash"])
    if _dummy_hash is None:
        _dummy_hash = hash_password(secrets.token_urlsafe(16))
    verify_password(password, _dummy_hash)
    return False


# ---------------------------------------------------------------- routes

router = APIRouter(prefix="/api/auth", tags=["auth"])


class LoginBody(BaseModel):
    username: str = Field(max_length=256)
    password: str = Field(max_length=1024)  # scrypt on huge inputs would be a cheap DoS


class PasswordBody(BaseModel):
    old_password: str = Field(max_length=1024)
    new_password: str = Field(min_length=8, max_length=1024)


@router.post("/login")
def login(body: LoginBody, request: Request, response: Response):
    ip = request.client.host if request.client else "?"
    _check_rate(ip)
    if not _verify_user(body.username, body.password):
        _record_failure(ip)
        db.log_event("login_failed", detail=f"user={body.username[:64]!r} ip={ip}")
        raise HTTPException(401, "Invalid username or password")
    _clear_failures(ip)
    token = secrets.token_urlsafe(32)
    expires = time.time() + config.SESSION_HOURS * 3600
    db.execute("DELETE FROM sessions WHERE expires < ?", (time.time(),))
    db.execute("INSERT INTO sessions (token, username, expires) VALUES (?,?,?)",
               (token, body.username, expires))
    response.set_cookie(COOKIE, token, max_age=config.SESSION_HOURS * 3600,
                        httponly=True, secure=True, samesite="strict", path="/")
    db.log_event("login", detail=f"user={body.username} ip={ip}")
    return {"username": body.username}


@router.post("/logout")
def logout(request: Request, response: Response):
    token = request.cookies.get(COOKIE)
    if token:
        db.execute("DELETE FROM sessions WHERE token=?", (token,))
    response.delete_cookie(COOKIE, path="/")
    return {"ok": True}


@router.get("/me")
def me(user: str = Depends(require_user)):
    return {"username": user}


@router.post("/password")
def change_password(body: PasswordBody, user: str = Depends(require_user)):
    row = db.query_one("SELECT pw_hash FROM users WHERE username=?", (user,))
    if not row or not verify_password(body.old_password, row["pw_hash"]):
        raise HTTPException(400, "Current password is wrong")
    set_password(user, body.new_password)
    db.log_event("password_changed", detail=f"user={user}")
    return {"ok": True, "relogin": True}
