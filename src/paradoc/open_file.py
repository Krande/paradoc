"""Open a compiled document in the platform's default application."""

from __future__ import annotations

import os
import platform
import shutil
import subprocess
import webbrowser
from pathlib import Path

from .config import logger


def open_command(path: str | os.PathLike, system: str | None = None) -> list[str] | None:
    """The command that opens ``path`` on ``system`` (default: this platform), or None for Windows.

    Windows has no command: ``os.startfile`` is used there. macOS uses ``open``; Linux and the other
    Unixes use ``xdg-open``.
    """
    system = system or platform.system()
    if system == "Windows":
        return None
    if system == "Darwin":
        return ["open", str(path)]
    return ["xdg-open", str(path)]


def open_file(path: str | os.PathLike, system: str | None = None) -> bool:
    """Open ``path`` with the default application; return whether something was launched.

    Never raises for a missing opener (a headless machine has none): it logs a warning instead, so a
    finished build is not reported as failed just because nothing could display it. An HTML file falls
    back to the ``webbrowser`` module when the platform opener is not installed.
    """
    path = Path(path)
    system = system or platform.system()
    cmd = open_command(path, system)
    if cmd is None:
        os.startfile(path)  # type: ignore[attr-defined]  # Windows only
        return True

    if shutil.which(cmd[0]) is not None:
        try:
            subprocess.Popen(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            return True
        except OSError as exc:
            logger.warning(f"could not open {path} with {cmd[0]}: {exc}")
    if path.suffix.lower() in (".html", ".htm") and webbrowser.open(path.resolve().as_uri()):
        return True
    logger.warning(f"auto_open: no way to open {path} on this machine ({cmd[0]} not found)")
    return False
