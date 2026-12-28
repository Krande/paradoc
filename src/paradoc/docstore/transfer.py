"""Files on their way into and out of a doc store, a piece at a time.

Neither direction holds a file in memory: a :class:`StagedFile` takes an upload piece by piece, where nobody can
read it until it is complete, and a :class:`StoredFile` gives one version of a stored file piece by piece.
"""

from __future__ import annotations

import hashlib
import io
import os
import threading
from typing import BinaryIO, Callable, Optional, Union

from ._databases import FileVersion

# What is read and sent at once: large enough that a thread switch per piece costs little, small beside the
# memory of the server when many files are sent at the same time.
PIECE_SIZE = 256 * 1024


class UploadEndedError(Exception):
    """A staged file was written or stored after its upload was ended, as when the server stops."""


class FileReplacedError(Exception):
    """The stored file is no longer the one that was opened."""


class FileBusyError(Exception):
    """A stored file can't be replaced now, as on Windows while somebody reads it."""


class StoredFile:
    """One version of a stored file, open for reading: a file that replaces it does not change what this gives.

    ``size`` is that of the whole file, ``left`` what is still to come. ``tag`` changes whenever the file is
    replaced; None when the store can't tell. The methods block, and are for one thread at a time. Whoever opens it must close it.
    """

    def __init__(self, size: int, tag: Optional[str]) -> None:
        self.size = size
        self.tag = tag
        self.left = size

    def only(self, start: int, end: int) -> None:
        """Give the bytes from ``start`` to before ``end`` alone; call it before the first piece.

        Raises :class:`FileReplacedError` when they can't be had from this version any more.
        """
        if (start, end) != (0, self.size):
            self._go_to(start, end)
        self.left = end - start

    def piece(self, size: int = PIECE_SIZE) -> bytes:
        """The next ``size`` bytes, fewer at the end, then ``b""``."""
        if not self.left:
            return b""
        data = self._next(min(size, self.left))
        if not data:
            raise OSError(f"the stored file ended {self.left} bytes too early")
        self.left -= len(data)
        return data

    def read_all(self) -> bytes:
        """Everything that is left, at once; closes the file."""
        try:
            content = io.BytesIO()
            while data := self.piece():
                content.write(data)
            return content.getvalue()
        finally:
            self.close()

    def close(self) -> None:
        pass

    def _go_to(self, start: int, end: int) -> None:
        raise NotImplementedError

    def _next(self, size: int) -> bytes:
        raise NotImplementedError


class OpenFile(StoredFile):
    """A file on disk, or anything else that is open for reading in binary."""

    def __init__(self, fh: BinaryIO, size: int, tag: Optional[str] = None) -> None:
        super().__init__(size, tag)
        self._fh = fh

    @classmethod
    def on_disk(cls, fh: BinaryIO) -> "OpenFile":
        try:
            status = os.fstat(fh.fileno())
        except BaseException:
            fh.close()
            raise
        return cls(fh, status.st_size, str(FileVersion.from_stat(status)))

    @classmethod
    def of_bytes(cls, data: Optional[bytes]) -> Optional["OpenFile"]:
        if data is None:
            return None
        return cls(io.BytesIO(data), len(data), hashlib.sha256(data).hexdigest())

    def close(self) -> None:
        self._fh.close()

    def _go_to(self, start: int, end: int) -> None:
        self._fh.seek(start)

    def _next(self, size: int) -> bytes:
        return self._fh.read(size)


class StagedFile:
    """A file that is being uploaded. Nobody can read it before ``DocStore.put_bundle_file`` stores it.

    :meth:`abort` leaves nothing of it, and does nothing once the file is stored. It may be called from any
    thread, and waits for a write or the storing under way.
    """

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._over = False

    def write(self, data: Union[bytes, bytearray]) -> None:
        with self._lock:
            self._check()
            self._write(data)

    def finish(self) -> Union[bytes, "StagedFile"]:
        """After the last write: what ``put_bundle_file`` takes."""
        with self._lock:
            self._check()
            return self._finish()

    def commit(self, store: Callable[[], None]) -> None:
        """Do ``store``, which makes the file readable; for the store it was staged in."""
        with self._lock:
            self._check()
            store()
            self._over = True

    def abort(self) -> None:
        with self._lock:
            if not self._over:
                self._over = True
                self._abort()

    def _check(self) -> None:
        if self._over:
            raise UploadEndedError("this upload has ended")

    def _write(self, data: Union[bytes, bytearray]) -> None:
        raise NotImplementedError

    def _finish(self) -> Union[bytes, "StagedFile"]:
        return self

    def _abort(self) -> None:
        raise NotImplementedError


class StagedInMemory(StagedFile):
    """For stores that take a file only as a whole."""

    def __init__(self) -> None:
        super().__init__()
        self._content = io.BytesIO()

    def _write(self, data: Union[bytes, bytearray]) -> None:
        self._content.write(data)

    def _finish(self) -> bytes:
        return self._content.getvalue()

    def _abort(self) -> None:
        self._content = io.BytesIO()
