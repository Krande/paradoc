"""Open sqlite databases of the doc stores, each valid for one version of the stored database.

A store finds out which version is stored when a request comes in, and asks `OpenDatabases` for the
database under that version. A connection to another version is not used again: it is closed at
once, or when the thread that reads from it is done.
"""

from __future__ import annotations

import os
import sqlite3
import threading
import time
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Hashable, Iterator, Optional
from urllib.parse import quote

from paradoc.db import DbManager

# Connections kept open while nobody reads from them. Those in use come on top, one a thread.
MAX_IDLE = 32

# Two writes this close together can leave a file with the same times: the clock behind them ticks
# every few milliseconds on most file systems, and every two seconds on FAT.
_TIME_RESOLUTION_S = 2.0

# How often an existing file that sqlite can't open is tried.
_OPEN_ATTEMPTS = 5

# A read that others disturb is repeated until it had this many attempts and took this long. Uploads
# in quick succession can use up a few attempts at once, above all on a slow machine.
READ_ATTEMPTS = 5
READ_ATTEMPTS_S = 10.0

# How long a change of a database file waits for the reads under way.
CHANGE_WAIT_S = 10.0


def read_attempts() -> Iterator[None]:
    """One item for each attempt that a read may make."""
    started = time.monotonic()
    done = 0
    while done < READ_ATTEMPTS or time.monotonic() - started < READ_ATTEMPTS_S:
        yield
        done += 1


@dataclass(frozen=True)
class FileVersion:
    """What tells one content of a file from the next without reading it."""

    device: int
    inode: int
    size: int
    modified_ns: int
    changed_ns: int

    @classmethod
    def of(cls, path: Path) -> Optional["FileVersion"]:
        """The version of the file, or None when there is no such file."""
        try:
            st = os.stat(path)
        except (FileNotFoundError, NotADirectoryError):
            return None
        return cls.from_stat(st)

    @classmethod
    def from_stat(cls, st: os.stat_result) -> "FileVersion":
        return cls(st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns, st.st_ctime_ns)

    def is_settled(self) -> bool:
        """False while the file is so new that another write could leave it with the same times."""
        return time.time() - max(self.modified_ns, self.changed_ns) / 1e9 > _TIME_RESOLUTION_S


def _open_existing(path: Path) -> DbManager:
    """A connected DbManager, for reads from any thread, one at a time.

    Raises FileNotFoundError when there is no such file. Unlike a plain connect, which creates an
    empty database then, this never creates one.
    """
    quoted = quote(os.fsencode(path.absolute().as_posix()), safe="/:")
    uri = f"file://{quoted if quoted.startswith('/') else '/' + quoted}?mode=rw"
    for attempt in range(1, _OPEN_ATTEMPTS + 1):
        try:
            connection = sqlite3.connect(uri, uri=True, check_same_thread=False)
            break
        except sqlite3.OperationalError:
            if not path.exists():
                raise FileNotFoundError(f"no such database: {path}") from None
            # It may have been missing a moment ago: another thread removes and downloads copies. Or
            # it is just being deleted, which Windows shows as a file that can't be opened.
            if attempt == _OPEN_ATTEMPTS:
                raise
            time.sleep(0.02)
    connection.row_factory = sqlite3.Row
    manager = DbManager(path)
    manager.connection = connection
    manager._initialized = True
    return manager


@dataclass(eq=False)
class _Open:
    key: str
    version: Hashable
    path: Path
    manager: DbManager
    replaced: bool = False  # another version is stored now, or none: not to be used again


class OpenDatabases:
    """Open databases by key, each lent to one thread at a time.

    Two threads must not read through one connection at once, whatever `sqlite3.threadsafety` says:
    they get each other's prepared statements from its statement cache, and with them errors and
    wrong rows. Threads that read the same database at the same time get a connection each.

    ``on_replaced`` is called with the path of a database after a connection to it was closed because
    its version is no longer the stored one. Other threads may still read from it then.
    """

    def __init__(self, on_replaced: Optional[Callable[[Path], None]] = None) -> None:
        self._on_replaced = on_replaced
        self._lock = threading.Lock()
        self._idle: list[_Open] = []  # least recently used first
        self._lent: set[_Open] = set()
        self._changed = threading.Condition(self._lock)  # one of the next two lost an item
        self._users: list[tuple[str, int]] = []  # key and thread of each use, from before it opens
        self._changing: set[str] = set()  # keys that are not lent now, see `alone`

    @contextmanager
    def use(self, key: str, version: Hashable, path: Path, *, keep: bool = True) -> Iterator[DbManager]:
        """Lend the database of ``key`` in this version, opened from ``path`` if none is idle.

        With ``keep=False`` it is opened for this use alone. Raises FileNotFoundError when it has to
        be opened and there is no such file.
        """
        user = (key, threading.get_ident())
        with self._changed:
            self._changed.wait_for(lambda: key not in self._changing)
            self._users.append(user)
        try:
            entry = self._borrow(key, version, path, keep)
            try:
                yield entry.manager
            finally:
                self._give_back(entry)
        finally:
            with self._changed:
                self._users.remove(user)
                self._changed.notify_all()

    @contextmanager
    def alone(self, key: str) -> Iterator[None]:
        """Keep the database of ``key`` closed: new uses of it wait until the end of this block.

        Those under way are waited for, without holding the lock, so other keys are not held up.
        Raises TimeoutError when they, or another such block, take longer than CHANGE_WAIT_S.
        """
        ends = time.monotonic() + CHANGE_WAIT_S
        with self._changed:
            if (key, threading.get_ident()) in self._users:
                raise RuntimeError(f"{key} can't be changed by the same thread that reads from it")
            if not self._changed.wait_for(lambda: key not in self._changing, CHANGE_WAIT_S):
                raise TimeoutError(f"{key} is still being changed after {CHANGE_WAIT_S} s")
            self._changing.add(key)
        try:
            self.forget(key)
            with self._changed:
                if not self._changed.wait_for(lambda: all(k != key for k, _ in self._users), ends - time.monotonic()):
                    raise TimeoutError(f"{key} is still being read after {CHANGE_WAIT_S} s")
            yield
        finally:
            with self._changed:
                self._changing.remove(key)
                self._changed.notify_all()

    def forget(self, key: str) -> None:
        """Close the connections to the database of ``key``; those in use after their use."""
        with self._lock:
            unused = self._retire(key)
        self._close(unused)

    def _borrow(self, key: str, version: Hashable, path: Path, keep: bool) -> _Open:
        entry = None
        with self._lock:
            unused = self._retire(key, but=version if keep else None)
            if keep:
                entry = next((e for e in reversed(self._idle) if e.key == key), None)
            if entry is not None:
                self._idle.remove(entry)
                self._lent.add(entry)
        self._close(unused)
        if entry is None:
            entry = _Open(key, version, path, _open_existing(path), replaced=not keep)
            with self._lock:
                self._lent.add(entry)
        return entry

    def _give_back(self, entry: _Open) -> None:
        with self._lock:
            self._lent.remove(entry)
            if entry.replaced:
                unused = [entry]
            else:
                self._idle.append(entry)
                unused = self._idle[:-MAX_IDLE]
                del self._idle[:-MAX_IDLE]
        self._close(unused)

    def _retire(self, key: str, but: Optional[Hashable] = None) -> list[_Open]:
        """Take the connections to other versions out of use; returns the idle ones, to be closed.

        The caller holds the lock.
        """
        for entry in self._lent:
            if entry.key == key and entry.version != but:
                entry.replaced = True
        unused = [e for e in self._idle if e.key == key and e.version != but]
        for entry in unused:
            entry.replaced = True
            self._idle.remove(entry)
        return unused

    def _close(self, entries: list[_Open]) -> None:
        for entry in entries:
            entry.manager.close()
            if entry.replaced and self._on_replaced is not None:
                self._on_replaced(entry.path)
