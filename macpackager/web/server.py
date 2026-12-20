"""`macpackager ui`: run the web UI on localhost and open it in the browser."""
from __future__ import annotations

import secrets
import socket
import threading
import webbrowser
from pathlib import Path

from ..util import PackagingError

HOST = "127.0.0.1"  # never bind to other interfaces: see app.py for the security model


def _port_free(port: int) -> bool:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        try:
            s.bind((HOST, port))
            return True
        except OSError:
            return False


def serve(projects_dir: Path, port: int = 8765, open_browser: bool = True, projects_source: str = "flag") -> None:
    import uvicorn

    from .app import create_app

    if not _port_free(port):
        raise PackagingError(f"port {port} is in use (another 'macpackager ui'?); use --port")
    token = secrets.token_urlsafe(32)
    app = create_app(projects_dir, token, projects_source=projects_source)
    url = f"http://{HOST}:{port}/?token={token}"
    print(f"macpackager UI:  {url}")
    print(f"projects:        {projects_dir}{'' if projects_dir.is_dir() else '  (not found)'}")
    print("Press Ctrl+C to stop.", flush=True)
    if open_browser:
        threading.Timer(0.8, webbrowser.open, [url]).start()
    uvicorn.run(app, host=HOST, port=port, log_level="warning")
