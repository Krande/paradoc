"""``<model>.glb.sha256``: which source a ready-made ``<model>.glb`` was made from.

The record lies beside the ``.glb`` and holds the SHA-256 of the STEP/IFC source, of the ``.glb`` and of
the ``.png`` when they were recorded, one file a line, as ``sha256sum`` writes them. File times can't tell
this: a git checkout, a copy or an unpacked archive sets them anew, in any order.

STEP and IFC files are text. Git can change their line ends (``core.autocrlf``), so they are hashed as if
every line ended in LF.
"""

from __future__ import annotations

import hashlib
from pathlib import Path


def _sha256(path: Path) -> str:
    text = path.suffix.lower() not in (".glb", ".png")
    digest = hashlib.sha256()
    # latin-1 maps every byte to itself, so only the line ends change.
    with path.open("r", encoding="latin-1") if text else path.open("rb") as file:
        while chunk := file.read(1 << 20):
            digest.update(chunk.encode("latin-1") if text else chunk)
    return digest.hexdigest()


def record_path(source: Path) -> Path:
    return source.with_suffix(".glb.sha256")


def write_model_record(source: Path | str) -> Path:
    """Record that the ``.glb`` beside ``source``, and the ``.png`` if there is one, show ``source`` as it is
    now. Call it after making the ``.glb``. Returns the record's path."""
    source = Path(source)
    glb, png = source.with_suffix(".glb"), source.with_suffix(".png")
    if source.suffix.lower() in (".glb", ".png"):
        raise ValueError(f"{source.name} is not a source: give the STEP or IFC file that {glb.name} was made from")
    files = [source, glb, *([png] if png.is_file() else [])]
    text = "".join(f"{_sha256(path)}  {path.name}\n" for path in files)
    record = record_path(source)
    record.write_text(text, encoding="utf-8", newline="\n")
    return record


def record_mismatches(source: Path) -> dict[Path, str] | None:
    """What is wrong with ``source``, the ``.glb`` and the ``.png`` beside it, for each that isn't as recorded.

    ``None`` if there is no record.
    """
    record = record_path(source)
    if not record.is_file():
        return None
    recorded = _read_record(record)
    mismatches = {}
    for path in filter(Path.is_file, (source, source.with_suffix(".glb"), source.with_suffix(".png"))):
        digest = recorded.get(path.suffix.lower())
        if digest is None:
            mismatches[path] = "is not in it"
        elif digest != _sha256(path):
            mismatches[path] = "has changed"
    return mismatches


def _read_record(record: Path) -> dict[str, str]:
    """The hashes by the files' endings: the rest of the name can differ in case, or since the files were renamed."""
    entries = (line.split(maxsplit=1) for line in record.read_text(encoding="utf-8").splitlines())
    return {Path(entry[1]).suffix.lower(): entry[0].lower() for entry in entries if len(entry) == 2}
