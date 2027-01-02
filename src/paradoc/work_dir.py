"""The work directory of a document: which source it belongs to, and its copy of the source's database.

The default work directory is named after the source folder alone, so two documents can get the same one,
and it outlives the build. A marker file in it notes the source directory and the content of the source's
``data.db`` its database was made from; whatever belongs to something else is not read.

A database paradoc makes there carries the id noted in the marker (SQLite's ``application_id``), and is
deleted when it is of no use any more. Any other is the caller's: it is used, but set aside, never deleted.
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import os
import pathlib
import secrets
import shutil
import sqlite3

from .config import logger
from .db import DbManager
from .own_output import MARKER, OUTPUTS, PLOT_CACHE, PLOT_PICTURES, SQLITE_FILES


class WorkDir:
    """Beside OUTPUTS and the database, nothing in it is ever deleted: the caller may have files of their own there."""

    def __init__(self, path: pathlib.Path, source_dir: pathlib.Path):
        self.path = path
        self.source = pathlib.Path(source_dir).resolve()
        self.marker = path / MARKER
        self.db = path / "data.db"
        self.source_db = self.source / "data.db"

    def prepare(self) -> None:
        """Make the directory ready for this source: clear what is another's, copy a changed source database."""
        self.path.mkdir(parents=True, exist_ok=True)
        if self.path == self.source:
            return  # data.db is the source's own

        noted = self._noted()
        digest = _sha256(self.source_db) if self.source_db.is_file() else None
        own_id = noted["database"] if noted else None
        present = _application_id(self.db) if self.db.is_file() else None
        fresh = present is None
        if noted is None:
            # Beside the output of a version without the marker, the database can be another document's.
            fresh = fresh or self.marker.exists() or any((self.path / name).exists() for name in OUTPUTS)
        elif not self._is_source(noted):
            logger.warning(
                f'Work directory "{self.path}" was used for "{noted["source"]}": clearing its build, output, '
                f'plot cache and database for "{self.source}"'
            )
            self._remove("_build", "_dist")
            fresh = True
        elif noted["source_db"] != digest:
            logger.info(f'"{self.source_db}" has changed: replacing its copy in "{self.path}"')
            fresh = True

        if fresh:
            if present is not None and present != own_id:
                self._set_db_aside()
            self._remove_db()
            own_id = None
            if digest is not None:
                shutil.copyfile(self.source_db, self.db)
        # A database of the caller's that is used for the first time.
        placed = not fresh and present not in (own_id, _placed(own_id))
        if fresh or placed:
            self._clear_cache(keep_pictures=noted is not None and self._is_source(noted))
            own_id = own_id or 2 * (1 + secrets.randbelow(2**30 - 1))
            if self.db.is_file():
                with DbManager(self.db) as db:
                    db.forget_registered()
                _set_application_id(self.db, _placed(own_id) if placed else own_id)

        note = {"source": str(self.source), "source_db": digest, "database": own_id}
        if note != noted:
            self.marker.write_text(json.dumps(note, indent=1), encoding="utf-8")

    def mark_created(self, connection: sqlite3.Connection) -> None:
        """Mark the database paradoc has just created here as its own."""
        noted = self._noted()
        if noted is not None and self._is_source(noted):
            connection.execute(f"PRAGMA application_id = {noted['database']}")

    def taken_over(self) -> bool:
        """Whether another document has prepared the directory for itself since."""
        noted = self._noted()
        return noted is not None and not self._is_source(noted)

    def _noted(self) -> dict | None:
        try:
            noted = json.loads(self.marker.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None
        if not isinstance(noted, dict) or "source_db" not in noted:
            return None
        return noted if isinstance(noted.get("source"), str) and isinstance(noted.get("database"), int) else None

    def _is_source(self, noted: dict) -> bool:
        return os.path.normcase(noted["source"]) == os.path.normcase(self.source)

    def _remove(self, *names: str) -> None:
        for path in (self.path / name for name in names):
            if path == self.source or path in self.source.parents:
                continue
            if path.is_dir() and not path.is_symlink():
                shutil.rmtree(path)
            else:
                path.unlink(missing_ok=True)

    def _clear_cache(self, keep_pictures: bool) -> None:
        """Clear what was made from the database. This document's plot pictures are named by all they show."""
        cache = self.path / PLOT_CACHE
        if keep_pictures and cache.is_dir() and not cache.is_symlink():
            self._remove(*(f"{PLOT_CACHE}/{path.name}" for path in cache.iterdir() if path.name != PLOT_PICTURES))
        else:
            self._remove(PLOT_CACHE)

    def _set_db_aside(self) -> None:
        kept = self.db.with_name("data.db.old")
        number = 0
        while os.path.lexists(kept):
            number += 1
            kept = self.db.with_name(f"data.db.old.{number}")
        for suffix in SQLITE_FILES:
            path = self.db.with_name(self.db.name + suffix)
            if path.is_file():
                # Not renamed: Windows refuses that while the file is open.
                shutil.copyfile(path, kept.with_name(kept.name + suffix))
        logger.warning(
            f'"{self.db}" was not made by paradoc for this document and is not used; it is kept as "{kept}". '
            "If its data belongs to a document that has no data.db in its source directory, copy it there as data.db."
        )

    def _remove_db(self) -> None:
        try:
            for suffix in SQLITE_FILES:
                self.db.with_name(self.db.name + suffix).unlink(missing_ok=True)
        except PermissionError:
            # Windows does not delete a file another OneDoc has open, but its rows can be.
            with contextlib.closing(sqlite3.connect(self.db)) as connection, connection:
                tables = connection.execute("SELECT name FROM sqlite_master WHERE type = 'table'").fetchall()
                for (name,) in tables:
                    connection.execute(f'DELETE FROM "{name}"')


def _placed(own_id: int | None) -> int | None:
    """The id of a database of the caller's that is in use beside the marker with ``own_id`` (an even number)."""
    return own_id + 1 if own_id else None


def _application_id(db: pathlib.Path) -> int:
    try:
        with contextlib.closing(sqlite3.connect(db)) as connection:
            return connection.execute("PRAGMA application_id").fetchone()[0]
    except sqlite3.DatabaseError:
        return 0  # not one paradoc can have made


def _set_application_id(db: pathlib.Path, value: int) -> None:
    with contextlib.closing(sqlite3.connect(db)) as connection:
        connection.execute(f"PRAGMA application_id = {value}")


def _sha256(path: pathlib.Path) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as f:
        while chunk := f.read(1 << 20):
            digest.update(chunk)
    return digest.hexdigest()
