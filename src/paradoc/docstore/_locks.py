"""One change of a document at a time: among the threads of this process, and with a folder among all processes."""

from __future__ import annotations

import hashlib
import logging
import os
import threading
import time
from contextlib import contextmanager, suppress
from pathlib import Path
from typing import Iterator, Optional

from .transfer import FileBusyError

_logger = logging.getLogger(__name__)

# How long a change waits for one in another process.
LOCK_WAIT_S = 60.0
_LOOK_EVERY_S = 0.01

# What a folder or file that was just removed gives: `mkdir` looks at the folder twice.
_JUST_REMOVED: tuple[type[OSError], ...] = (FileNotFoundError, FileExistsError)

if os.name == "nt":
    import msvcrt

    # Refused while the file is being removed.
    _JUST_REMOVED += (PermissionError,)

    def _try_lock(fd: int) -> bool:
        try:
            msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
        except PermissionError:
            return False
        return True

else:
    import fcntl

    def _try_lock(fd: int) -> bool:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except (BlockingIOError, PermissionError):
            return False
        return True


class DocLocks:
    """A lock for each name. The thread that holds one may take it again.

    With ``folder`` a file there is locked too, which the system frees when the process ends in any way. The files,
    and the folder, exist only while there is a change.
    """

    def __init__(self, folder: Optional[Path] = None) -> None:
        self._folder = folder
        self._threads = tuple(threading.RLock() for _ in range(64))
        self._held: set[str] = set()
        self._warned = False

    @contextmanager
    def alone(self, name: str) -> Iterator[None]:
        """Raises :class:`FileBusyError` when another process keeps the lock for ``LOCK_WAIT_S``."""
        digest = hashlib.sha256(name.casefold().encode("utf-8", "surrogatepass")).hexdigest()[:32]
        with self._threads[int(digest[:8], 16) % len(self._threads)]:
            if self._folder is None or digest in self._held:
                yield
                return
            path = self._folder / f"{digest}.lock"
            # Whoever waits has the place in front of the lock, so a process that changes one file after another does
            # not take the lock again and again before a waiting one looks.
            queue = path.with_suffix(".next")
            place = self._lock_file(queue)
            try:
                fd = self._lock_file(path)
            finally:
                self._free(place, queue)
            self._held.add(digest)
            try:
                yield
            finally:
                self._held.discard(digest)
                self._free(fd, path)

    def _lock_file(self, path: Path) -> int:
        ends = time.monotonic() + LOCK_WAIT_S
        while True:
            fd = None
            try:
                path.parent.mkdir(parents=True, exist_ok=True)
                fd = os.open(path, os.O_RDWR | os.O_CREAT, 0o666)
                # Whoever had the lock before may have removed the file since it was opened here.
                if self._is_locked(fd) and os.path.samestat(os.fstat(fd), os.stat(path)):
                    return fd
            except _JUST_REMOVED:
                if time.monotonic() > ends:
                    if fd is not None:
                        os.close(fd)
                    raise
            except BaseException:
                if fd is not None:
                    os.close(fd)
                raise
            if fd is not None:
                os.close(fd)
            if time.monotonic() > ends:
                raise FileBusyError("another server process has been changing this document for too long")
            time.sleep(_LOOK_EVERY_S)

    def _is_locked(self, fd: int) -> bool:
        try:
            return _try_lock(fd)
        except OSError as exc:  # a file system without locks
            if not self._warned:
                self._warned = True
                _logger.warning(
                    "%s has no file locks (%s): let only one server process change its documents", self._folder, exc
                )
            return True

    @staticmethod
    def _free(fd: int, path: Path) -> None:
        # Windows removes no open file. Elsewhere the file goes while it is locked, so that nobody locks it afterwards.
        if os.name == "nt":
            os.close(fd)
        with suppress(OSError):
            path.unlink()
        if os.name != "nt":
            os.close(fd)
        with suppress(OSError):
            path.parent.rmdir()  # fails while it has other files
