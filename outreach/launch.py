"""One-click launcher: start the dashboard in the background if it is not running, then open it in the browser.
Desktop shortcut target: pythonw.exe -m outreach.launch   (no console window)"""
from __future__ import annotations

import socket
import subprocess
import sys
import time
import webbrowser
from pathlib import Path

from .settings import DASHBOARD_PORT, LOG_DIR, ROOT_DIR

URL = f"http://127.0.0.1:{DASHBOARD_PORT}/guide"


def _up() -> bool:
    with socket.socket() as s:
        s.settimeout(0.5)
        return s.connect_ex(("127.0.0.1", DASHBOARD_PORT)) == 0


def main() -> None:
    if not _up():
        exe = Path(sys.executable)
        pyw = exe.with_name("pythonw.exe")
        logf = open(LOG_DIR / "dashboard.log", "a", encoding="utf-8")
        flags = getattr(subprocess, "DETACHED_PROCESS", 0) | getattr(subprocess, "CREATE_NO_WINDOW", 0)
        subprocess.Popen([str(pyw if pyw.exists() else exe), "-X", "utf8", "-m", "outreach.dashboard"], cwd=str(ROOT_DIR),
                         stdout=logf, stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL, creationflags=flags)
        for _ in range(60):
            if _up():
                break
            time.sleep(0.25)
    webbrowser.open(URL)


if __name__ == "__main__":
    main()
