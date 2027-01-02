"""The uploads of ``paradoc serve`` that are under way: a few at once, each held in memory only in part."""

from __future__ import annotations

import asyncio
import errno
import threading
from contextlib import asynccontextmanager
from typing import AsyncIterator, Callable, Union

from starlette.concurrency import run_in_threadpool

from paradoc.docstore.transfer import StagedFile, UploadEndedError

from .body import MB, Body, BodyTooLargeError

# Each needs some 13 MB with an object store, so this many leave most of a small server's memory to its readers.
MAX_UPLOADS = 8
# The storage is full, or the server's share of it. Windows has no number for the second.
_NO_ROOM = {errno.ENOSPC, getattr(errno, "EDQUOT", errno.ENOSPC)}
# What is collected of a body before it is written. A smaller file is stored without being staged.
_WRITE_SIZE = MB


class StorageFullError(Exception):
    """There is no room for a file that is being uploaded."""


class Uploads:
    """Receives files, ``MAX_UPLOADS`` at once; more wait for a place, before anything of them is read."""

    def __init__(self) -> None:
        self._places = asyncio.Semaphore(MAX_UPLOADS)
        self._lock = threading.Lock()
        self._staged: set[StagedFile] = set()
        self._stopped = False

    @asynccontextmanager
    async def receive(
        self, body: Body, limit: int, stage: Callable[[], StagedFile]
    ) -> AsyncIterator[Union[bytes, StagedFile]]:
        """The file in ``body``, for ``DocStore.put_bundle_file``; what is not stored in this block is gone after it.

        ``stage`` is called for a file that is not held in memory; one with a limit of 1 MB is. Raises :class:`BodyTooLargeError` as soon as
        the body has, or states, more than ``limit`` bytes, and :class:`StorageFullError` when there is no room for
        the file, in this block too.
        """
        if body.stated > limit:
            raise BodyTooLargeError
        async with self._places:
            staged: list[StagedFile] = []

            def begin() -> None:
                # Registered in the thread that stages it: the request may be cancelled meanwhile.
                file = stage()
                with self._lock:
                    if not self._stopped:
                        self._staged.add(file)
                        staged.append(file)
                        return
                file.abort()
                raise UploadEndedError("the server is stopping")

            try:
                yield await self._collect(body, limit, begin, staged)
            except OSError as exc:
                if exc.errno in _NO_ROOM:
                    raise StorageFullError from exc
                raise
            finally:
                for file in staged:
                    await run_in_threadpool(self._end, file)

    async def _collect(
        self, body: Body, limit: int, begin: Callable[[], None], staged: list[StagedFile]
    ) -> Union[bytes, StagedFile]:
        held = bytearray()
        while (piece := await body.next()) is not None:
            if body.received > limit:
                raise BodyTooLargeError
            held += piece
            if len(held) >= _WRITE_SIZE and limit > _WRITE_SIZE:
                if not staged:
                    await run_in_threadpool(begin)
                await run_in_threadpool(staged[0].write, held)
                held = bytearray()
        if not staged:
            return bytes(held)
        if held:
            await run_in_threadpool(staged[0].write, held)
        return await run_in_threadpool(staged[0].finish)

    def _end(self, file: StagedFile) -> None:
        file.abort()
        with self._lock:
            self._staged.discard(file)

    def abort_all(self) -> None:
        """For the end of the server: leave nothing of the uploads under way, and begin no more."""
        with self._lock:
            self._stopped = True
            staged = list(self._staged)
        for file in staged:
            self._end(file)
