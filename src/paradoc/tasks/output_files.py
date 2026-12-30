"""What is in the files and folders a task declares with `outputs`."""

from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
from typing import Iterable, Optional

Content = dict[str, str]
"""Path in the declared folder -> hash; one entry with the name "" for a file."""

FOLDER = "folder"


def read_content(path: Path) -> Optional[Content]:
    """The hash of the file, or of every file in the folder. None when something cannot be read.

    Never by size and time: a file can change without them."""
    try:
        return _folder(path, "", ()) if path.is_dir() else {"": _file(path)}
    except OSError:
        return None


def _folder(folder: Path, prefix: str, above: tuple[str, ...]) -> Content:
    real = os.path.realpath(folder)
    content = {prefix: FOLDER}
    if real in above:  # a link to a folder it is in
        return content
    for entry in sorted(folder.iterdir()):
        name = f"{prefix}{entry.name}"
        if entry.is_dir():
            content.update(_folder(entry, f"{name}/", (*above, real)))
        else:
            content[name] = _file(entry)
    return content


def _file(path: Path) -> str:
    if path.exists() and not path.is_file():
        raise OSError(f"{path} is not a file")  # reading a pipe would wait for ever
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        while chunk := stream.read(1 << 20):
            digest.update(chunk)
    return digest.hexdigest()


def content_hash(content: Content) -> str:
    return hashlib.sha256(json.dumps(sorted(content.items())).encode("utf-8", "surrogatepass")).hexdigest()


def is_kept(before: Content, now: Optional[Content]) -> bool:
    """Whether everything is still there and the same. More may have come."""
    return now is not None and all(now.get(name) == item for name, item in before.items())


def overlapping(paths: Iterable[Path]) -> set[Path]:
    """Those named more than once, or that are in or around another one."""
    count: dict[Path, int] = {}
    for path in paths:
        count[path] = count.get(path, 0) + 1
    found = {path for path, times in count.items() if times > 1}
    for path in count:
        around = [parent for parent in path.parents if parent in count]
        if around:
            found.update((path, *around))
    return found
