"""Runtime configuration. Values come from environment variables, which systemd
loads from /etc/myvirt/myvirt.env (see packaging/myvirt.env)."""
import os
from pathlib import Path

_APP_ROOT = Path(__file__).resolve().parent.parent


def _env(name: str, default: str) -> str:
    return os.environ.get(name, default)


DATA_DIR = Path(_env("MYVIRT_DATA_DIR", "/var/lib/myvirt"))
ISO_DIR = Path(_env("MYVIRT_ISO_DIR", str(DATA_DIR / "isos")))
IMAGE_DIR = Path(_env("MYVIRT_IMAGE_DIR", str(DATA_DIR / "images")))
DB_PATH = Path(_env("MYVIRT_DB", str(DATA_DIR / "myvirt.db")))

WEB_DIR = Path(_env("MYVIRT_WEB_DIR", str(_APP_ROOT / "web")))
NOVNC_DIR = Path(_env("MYVIRT_NOVNC_DIR", "/opt/myvirt/novnc"))
XTERM_DIR = Path(_env("MYVIRT_XTERM_DIR", "/opt/myvirt/xterm"))

LIBVIRT_URI = _env("MYVIRT_LIBVIRT_URI", "qemu:///system")

LISTEN_HOST = _env("MYVIRT_HOST", "0.0.0.0")
LISTEN_PORT = int(_env("MYVIRT_PORT", "8006"))
TLS_CERT = _env("MYVIRT_TLS_CERT", "/etc/myvirt/tls/cert.pem")
TLS_KEY = _env("MYVIRT_TLS_KEY", "/etc/myvirt/tls/key.pem")

SESSION_HOURS = int(_env("MYVIRT_SESSION_HOURS", "12"))
METRICS_INTERVAL = int(_env("MYVIRT_METRICS_INTERVAL", "10"))
METRICS_RETENTION_DAYS = int(_env("MYVIRT_METRICS_RETENTION_DAYS", "30"))

ISO_POOL = "myvirt-isos"
IMAGE_POOL = "myvirt-images"
PROTECTED_POOLS = {ISO_POOL, IMAGE_POOL}

XML_NS = "https://myvirt.local/xmlns/1.0"
