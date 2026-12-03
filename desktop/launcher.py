"""Lightweight Windows WebView2 shell for the existing local Vibe Calling UI.

The API server and worker are separate processes and intentionally outlive the
desktop window so an already handed-off background task can keep using the
workspace API after the window closes.
"""
from __future__ import annotations

import os
import socket
import subprocess
import sys
import time
import urllib.error
import urllib.request
import webbrowser
from pathlib import Path
from typing import Optional, Tuple


APP_ROOT = Path(__file__).resolve().parents[1]
DEFAULT_PORT = 8765
WINDOW_TITLE = "Vibe Calling"


def _state_dir() -> Path:
    root = os.environ.get("LOCALAPPDATA") or str(Path.home() / ".local" / "share")
    path = Path(root) / "Vibe Calling"
    path.mkdir(parents=True, exist_ok=True)
    return path


def _is_vibe_server(port: int) -> bool:
    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/", timeout=1.5) as response:
            if response.status != 200:
                return False
            content = response.read(1024 * 1024)
            return b"Vibe Calling" in content
    except (OSError, urllib.error.URLError, TimeoutError):
        return False


def _free_loopback_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def _start_server(port: int) -> subprocess.Popen:
    env = os.environ.copy()
    env["VIBE_CALLING_PORT"] = str(port)
    env["VIBE_CALLING_NO_BROWSER"] = "1"
    log_path = _state_dir() / "logs"
    log_path.mkdir(parents=True, exist_ok=True)
    log_file = (log_path / "desktop-server.log").open("a", encoding="utf-8")
    flags = getattr(subprocess, "DETACHED_PROCESS", 0) | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
    try:
        return subprocess.Popen(
            [sys.executable, str(APP_ROOT / "server.py")],
            cwd=str(APP_ROOT),
            env=env,
            stdin=subprocess.DEVNULL,
            stdout=log_file,
            stderr=subprocess.STDOUT,
            creationflags=flags,
            close_fds=True,
        )
    finally:
        # Popen duplicates the handle on Windows; the parent can close its copy.
        log_file.close()


def _ensure_server() -> Tuple[int, Optional[subprocess.Popen]]:
    if _is_vibe_server(DEFAULT_PORT):
        return DEFAULT_PORT, None
    port = _free_loopback_port()
    process = _start_server(port)
    deadline = time.monotonic() + 30
    while time.monotonic() < deadline:
        if process.poll() is not None:
            raise RuntimeError("The local Vibe Calling server exited. Check %LOCALAPPDATA%\\Vibe Calling\\logs\\desktop-server.log.")
        if _is_vibe_server(port):
            return port, process
        time.sleep(0.25)
    raise RuntimeError("The local Vibe Calling server did not become ready within 30 seconds.")


def _start_background_worker() -> None:
    script = APP_ROOT / "install" / "start-worker.ps1"
    if not script.is_file():
        return
    command = [
        "powershell.exe", "-NoLogo", "-NoProfile", "-ExecutionPolicy", "Bypass",
        "-File", str(script), "-AppDir", str(APP_ROOT), "-Quiet",
    ]
    flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    try:
        subprocess.Popen(command, cwd=str(APP_ROOT), stdin=subprocess.DEVNULL,
                         stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                         creationflags=flags, close_fds=True)
    except OSError:
        # The UI remains usable; background task creation reports if the worker
        # is unavailable.
        return


def main() -> int:
    if os.name != "nt":
        print("The Vibe Calling desktop shell is currently Windows-only.")
        return 2
    try:
        port, _server_process = _ensure_server()
        _start_background_worker()
    except Exception as exc:
        print(f"Could not start Vibe Calling: {exc}")
        return 1

    url = f"http://127.0.0.1:{port}/"
    try:
        import webview
    except ImportError:
        print("pywebview is not installed. Opening the local UI in your default browser.")
        webbrowser.open(url)
        return 0

    webview.create_window(
        WINDOW_TITLE,
        url,
        width=1360,
        height=900,
        min_size=(900, 620),
        background_color="#10131b",
    )
    # The local server and worker intentionally remain running after the
    # desktop window closes so background tasks can continue.
    try:
        webview.start(debug=False)
    except Exception as exc:
        print(f"WebView2 could not start ({exc}). Opening the local UI in your default browser.")
        webbrowser.open(url)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
