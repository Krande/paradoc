"""What a build writes itself, which is no source of the document even when it lies in the source directory."""

from __future__ import annotations

import json
import os
import pathlib
from typing import Iterable

MARKER = ".paradoc-work.json"
PLOT_CACHE = ".paradoc_cache"
PLOT_PICTURES = "rendered_plots"  # in it
# What paradoc writes in a work directory beside data.db, the marker and the list of documents.
OUTPUTS = ("_build", "_dist", PLOT_CACHE)
SQLITE_FILES = ("", "-journal", "-wal", "-shm")
#: In the work directory: the finished documents copied from it into the source directory.
DOCUMENTS = ".paradoc-documents.json"


def default_work_dir(source_dir: pathlib.Path) -> pathlib.Path:
    """``temp/<folder name>``, also for a source directory given as "." or ".."."""
    name = source_dir.name if source_dir.name not in ("", "..") else source_dir.resolve().name
    return pathlib.Path("temp") / name


class OwnOutput:
    """Tells the output of paradoc from the files of the document in ``source_dir``.

    Output is, wherever a link or a relative path leads to it:

    - the work directory inside the source directory. One that holds the source or a part of it (``parts``) has
      files of the document too: there only what paradoc writes in it.
    - ``folders``: others the build writes, such as the target of a static export.
    - the finished documents copied into the source directory; not the folder they are in.
    - what an earlier build with other settings left: ``_build`` and ``_dist`` in a folder that shows it was a work
      directory, and a static export of this document.
    """

    def __init__(
        self,
        source_dir: pathlib.Path,
        work_dir: pathlib.Path | None = None,
        folders: Iterable[pathlib.Path | str] = (),
        parts: Iterable[str] = ("00-main", "01-app"),
    ):
        source_dir = pathlib.Path(source_dir)
        self._source_dir = source_dir
        self._roots = [source_dir.resolve(), *((source_dir / part).resolve() for part in parts)]
        # The folders that hold a part of the document are never output as a whole.
        self._kept = {folder for root in self._roots for folder in (root, *root.parents)}
        self._doc_ids = {source_dir.name or "doc", self._roots[0].name}
        self._folders: set[pathlib.Path] = set()
        self._files: set[pathlib.Path] = set()
        self._list = None
        self._documents: set[pathlib.Path] = set()
        for folder in folders:
            self.add_folder(folder)
        if work_dir is not None:
            work = pathlib.Path(work_dir).resolve()
            if self._in_source(work):
                self.add_folder(work)
            self._folders.update(work / name for name in OUTPUTS)
            self._files.update(work / f"data.db{suffix}" for suffix in SQLITE_FILES)
            self._files.update((work / MARKER, work / DOCUMENTS))
            self._list = work / DOCUMENTS
            self._documents.update(self._read_documents())

    def add_folder(self, folder: pathlib.Path | str) -> None:
        folder = pathlib.Path(folder).resolve()
        if folder not in self._kept:
            self._folders.add(folder)

    def add_document(self, path: pathlib.Path) -> None:
        """Note a finished document that is about to be written, for this build and later ones."""
        path = _place(path)
        if path in self._documents or not self._in_source(path):
            return
        self._documents.add(path)
        if self._list is not None:
            # Read again: another document may use the work directory too.
            self._documents.update(self._read_documents())
            self._list.parent.mkdir(parents=True, exist_ok=True)
            self._list.write_text(json.dumps(sorted(map(str, self._documents)), indent=1), encoding="utf-8")

    def covers(self, path: pathlib.Path | str) -> bool:
        """Whether the file or folder is output, or lies in a folder that is."""
        path = pathlib.Path(path)
        # A link to a file is judged by where it is: it can be a file of the document that shows a result.
        # Asked of os.path, not of Path: on Windows a folder that is just being deleted refuses every look, and
        # Path.is_dir() raises that. It counts as not there.
        place = path.resolve() if os.path.isdir(path) else _place(path)
        if self._is_file(place):
            return True
        for folder in (place, *place.parents):
            if folder in self._kept:
                return False
            if folder in self._folders or _is_left_build(folder) or self._is_static_export(folder):
                return True
        return False

    def source_files(self) -> list[pathlib.Path]:
        """Every file in the source directory that is not output. Folders that are output are not entered."""
        found = []
        for folder, folders, names in os.walk(self._source_dir):
            folders[:] = [name for name in folders if not self.covers(os.path.join(folder, name))]
            found += [pathlib.Path(folder, name) for name in self.not_written(folder, names)]
        return [path for path in found if path.is_file()]

    def not_written(self, folder: pathlib.Path | str, names: Iterable[str]) -> list[str]:
        """The names of files in a folder that is not output, without those that are output themselves."""
        real = pathlib.Path(folder).resolve()
        return [name for name in names if not self._is_file(real / name)]

    def _in_source(self, path: pathlib.Path) -> bool:
        return any(root in path.parents for root in self._roots)

    def _is_file(self, place: pathlib.Path) -> bool:
        return place in self._files or place in self._documents

    def _read_documents(self) -> set[pathlib.Path]:
        try:
            listed = json.loads(self._list.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return set()
        return {pathlib.Path(path) for path in listed if isinstance(path, str)} if isinstance(listed, list) else set()

    def _is_static_export(self, folder: pathlib.Path) -> bool:
        """The list of files a static export ends with names the document. The export of another one is a source."""
        try:
            listed = json.loads((folder / "manifest_files.json").read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return False
        return isinstance(listed, dict) and "files" in listed and listed.get("doc_id") in self._doc_ids


def _place(path: pathlib.Path) -> pathlib.Path:
    """The real path of a file, without following the file itself when it is a link."""
    return path.parent.resolve() / path.name


def _is_left_build(folder: pathlib.Path) -> bool:
    if folder.name not in ("_build", "_dist"):
        return False
    return os.path.isfile(folder.parent / MARKER) or os.path.isdir(folder.parent / PLOT_CACHE)
