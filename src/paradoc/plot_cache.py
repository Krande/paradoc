"""The cached pictures of plots: what decides a picture beside its figure, which can be used, which go.

A picture is named by a hash of all that decides it, so it can be kept for as long as there is room. Where the
name can't tell all (``drawn_by`` is None, or ``loads_from_outside``), only the pictures of the last build are
used, and none after a change of the source database.
"""

from __future__ import annotations

import contextlib
import importlib.metadata
import json
import os
import pathlib
import platform
import re
import shutil
import subprocess
import sys
import time
import zlib
from typing import Any, Iterable, Iterator

from .config import logger

#: Unused pictures are kept for this long. Long enough for a document that is built once a month.
MAX_AGE = 30 * 24 * 3600
#: The oldest unused pictures go when all pictures together are larger: some thousands of 30 to 100 kB each.
MAX_BYTES = 256 * 1024**2
#: A picture used this short a time ago is never deleted: another build may be about to copy it.
IN_USE = 3600
#: The time of the last use, which is the file's, is only noted anew when it is older than this.
_NOTED_FOR = IN_USE / 6

_PNG_START = b"\x89PNG\r\n\x1a\n"
_FONT_VARIABLES = (
    "LANG", "LANGUAGE", "LC_ALL", "LC_CTYPE", "TZ", "FONTCONFIG_FILE", "FONTCONFIG_PATH", "FONTCONFIG_SYSROOT",
)  # fmt: skip
_MAP_TRACE = re.compile(r"choropleth|(scatter|density)map|scattergeo")
_LINKED_IMAGE = re.compile(r'"source":\s*"(?!data:)')


def drawn_by() -> str | None:
    """The versions of the libraries and the browser that draw, and the fonts. None if they can't be told."""
    try:
        import kaleido
        import plotly.io as pio

        if kaleido._global_server.is_running():
            return None  # started by the caller, with options of their own
        if pio.defaults.plotlyjs or pio.defaults.mathjax or pio.defaults.topojson:
            return None  # a script from an address or a file, whose content can change
        versions = [importlib.metadata.version(name) for name in ("kaleido", "choreographer")]
        environment = [os.environ.get(name) for name in _FONT_VARIABLES]
        return json.dumps([versions, sys.platform, platform.machine(), _browser(), environment, _fonts()])
    except Exception as e:
        logger.debug(f"Can't tell what draws the plots: {type(e).__name__}: {e}")
        return None


def _browser() -> list:
    from choreographer.browsers.chromium import Chromium

    path = Chromium.find_browser(skip_local=False)
    stat = os.stat(path)
    version = None
    if sys.platform != "win32":  # there it opens a window instead; an update replaces the file
        # The file can be a script that starts the browser, and the same for all versions.
        done = subprocess.run(
            [path, "--version"], stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=10, check=True
        )
        version = done.stdout.strip()
        if not version:
            raise ValueError(f'"{path}" tells no version')
    return [os.path.realpath(path), stat.st_size, stat.st_mtime_ns, version]


def _fonts() -> list:
    """Path, size and time of every font file and font setting, where the system looks for them."""
    home = pathlib.Path.home()

    def folder(variable: str, otherwise: str | pathlib.Path) -> pathlib.Path:
        return pathlib.Path(os.environ.get(variable) or otherwise)

    if sys.platform == "win32":
        local = folder("LOCALAPPDATA", home / "AppData/Local")
        return sorted(_files([folder("WINDIR", "C:/Windows") / "Fonts", local / "Microsoft/Windows/Fonts"]))
    if sys.platform == "darwin":
        return sorted(_files(["/System/Library/Fonts", "/Library/Fonts", home / "Library/Fonts"]))

    settings = [folder("FONTCONFIG_PATH", "/etc/fonts"), folder("XDG_CONFIG_HOME", home / ".config") / "fontconfig"]
    settings += [home / ".fonts.conf", folder("FONTCONFIG_FILE", home / ".fonts.conf")]
    found = list(_files(settings))
    data = [folder("XDG_DATA_HOME", home / ".local/share"), "/usr/share", "/usr/local/share"]
    data += filter(None, os.environ.get("XDG_DATA_DIRS", "").split(":"))
    folders = [home / ".fonts", *(pathlib.Path(path, "fonts") for path in data)]
    for path, *_ in found:
        with contextlib.suppress(OSError):
            named = re.findall(r"<dir[^>]*>\s*([^<]*?)\s*</dir>", pathlib.Path(path).read_text(errors="replace"))
            folders += [os.path.expanduser(name) for name in named if name.startswith(("/", "~"))]
    return sorted(found + list(_files(folders)))


def _files(places: Iterable[str | pathlib.Path]) -> Iterator[tuple[str, int, int]]:
    seen = set()
    for place in places:
        walk = [("", [], [str(place)])] if os.path.isfile(place) else os.walk(place, followlinks=True)
        for folder, folders, names in walk:
            real = os.path.realpath(folder or place)
            if real in seen:  # named twice, or a link in a circle
                folders.clear()
                continue
            seen.add(real)
            for path in (os.path.join(folder, name) for name in names):
                with contextlib.suppress(OSError):
                    stat = os.stat(path)
                    yield path, stat.st_size, stat.st_mtime_ns


def loads_from_outside(fig: Any, text: str) -> bool:
    """Whether the browser gets a part of the picture from elsewhere. ``text`` is the figure's JSON.

    Those are the tiles and borders of maps, images given by their address, and MathJax for text in ``$``.
    """
    return (
        text.count("$") > 1
        or _LINKED_IMAGE.search(text) is not None
        or any(_MAP_TRACE.match(trace.type) for trace in fig.data)
        or any(name.startswith(("geo", "map")) for name in fig.layout.to_plotly_json())
    )


def note_use(png: pathlib.Path) -> None:
    with contextlib.suppress(OSError):
        if time.time() - png.stat().st_mtime > _NOTED_FOR:
            os.utime(png)


def remove_unused(folder: pathlib.Path, used: Iterable[pathlib.Path]) -> None:
    """Delete the pictures in ``folder`` that are too old, or too many, and what interrupted builds left."""
    used = set(used)
    now, total, unused = time.time(), 0, []
    for path in list(folder.iterdir()):
        try:
            stat = path.stat()
        except OSError:  # deleted by another build
            continue
        if path.suffix == ".timestamp":  # of earlier versions
            _delete(path)
        elif path.suffix == ".png":
            total += stat.st_size
            if path not in used:
                unused.append((stat.st_mtime, stat.st_size, path))
        elif path.name.startswith("tmp") and path.is_dir() and now - stat.st_mtime > MAX_AGE:
            shutil.rmtree(path, ignore_errors=True)
    for last_use, size, path in sorted(unused):
        age = now - last_use
        if age > MAX_AGE or (total > MAX_BYTES and age > IN_USE):
            _delete(path)
            total -= size


def _delete(path: pathlib.Path) -> None:
    try:
        path.unlink(missing_ok=True)
    except OSError as e:  # e.g. open in a viewer on Windows
        logger.debug(f'Could not remove "{path}": {e}')


def is_whole_png(path: pathlib.Path | str) -> bool:
    """Whether the file is a PNG from its first to its last chunk, with every checksum right."""
    try:
        content = memoryview(pathlib.Path(path).read_bytes())
    except OSError:
        return False
    if content[:8] != _PNG_START:
        return False
    # A chunk: 4 bytes length of its data, 4 bytes type, the data, 4 bytes checksum of type and data.
    pos = 8
    while pos + 12 <= len(content):
        end = pos + 8 + int.from_bytes(content[pos : pos + 4], "big")
        if zlib.crc32(content[pos + 4 : end]) != int.from_bytes(content[end : end + 4], "big"):
            return False
        if content[pos + 4 : pos + 8] == b"IEND":
            return end + 4 == len(content)
        pos = end + 4
    return False
