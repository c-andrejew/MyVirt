"""Entry point used by the systemd unit: python -m myvirt"""
import os

import uvicorn

from . import config


def main() -> None:
    ssl = {}
    if os.path.exists(config.TLS_CERT) and os.path.exists(config.TLS_KEY):
        ssl = {"ssl_certfile": config.TLS_CERT, "ssl_keyfile": config.TLS_KEY}
    else:
        print("WARNING: TLS certificate not found – serving plain HTTP. "
              "Session cookies require HTTPS, so logins will not work in most browsers.")
    uvicorn.run("myvirt.main:app", host=config.LISTEN_HOST, port=config.LISTEN_PORT,
                proxy_headers=False, server_header=False, log_level="info",
                timeout_keep_alive=30,
                # Open VM consoles (WebSockets) would otherwise keep the old process
                # alive on restart until systemd kills it after TimeoutStopSec.
                timeout_graceful_shutdown=5, **ssl)


if __name__ == "__main__":
    main()
