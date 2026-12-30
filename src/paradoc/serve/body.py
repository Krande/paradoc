"""Request bodies of ``paradoc serve``: read a piece at a time, up to a limit, and ended when the client stalls."""

from __future__ import annotations

import asyncio
import io
import os
from typing import TYPE_CHECKING, Optional

if TYPE_CHECKING:
    from fastapi import Request

MB = 1024 * 1024

# The setting for the largest file of a bundle, in MB.
MAX_UPLOAD_SETTING = "PARADOC_MAX_UPLOAD_MB"
DEFAULT_MAX_UPLOAD_MB = 200
# 10 GB in 5 MB parts stay well below the 10,000 parts that S3 allows an upload.
_HIGHEST_MAX_UPLOAD_MB = 10 * 1024
# The JSON of an API call, which has a few short fields.
MAX_JSON_SIZE = 64 * 1024
# The JSON that lists the files of a version: room for some 100,000.
MAX_FILE_LIST_SIZE = 8 * MB
# How much of a refused body is read and dropped, so that the client gets the answer: a connection closed
# on a client that is still sending loses it. Whoever sends more may see a reset connection instead.
MAX_DROPPED = 1024 * MB
# After this long without any data the request is ended. After an outage a sender's TCP tries again at intervals
# that double, so a connection that comes back within half a minute is in use again before this is over. It is
# also what common proxies wait for a body.
STALLED_AFTER_S = 60.0


class BodyTooLargeError(Exception):
    """A request has more in its body than it may."""


class StalledError(Exception):
    """A client sent nothing for ``STALLED_AFTER_S``, in the middle of a body."""


def max_upload_mb() -> int:
    """The limit for a file, from the environment; ``ValueError`` says what is wrong with the setting."""
    text = os.environ.get(MAX_UPLOAD_SETTING, "").strip()
    if not text:
        return DEFAULT_MAX_UPLOAD_MB
    if not (text.isascii() and text.isdigit() and 1 <= int(text) <= _HIGHEST_MAX_UPLOAD_MB):
        raise ValueError(
            f"{MAX_UPLOAD_SETTING} must be a whole number of MB from 1 to {_HIGHEST_MAX_UPLOAD_MB}, not {text!r}"
        )
    return int(text)


class Body:
    """The body of a request, read once: ``received`` bytes so far, of the ``stated`` ones (0 when unknown)."""

    def __init__(self, request: Request) -> None:
        try:
            self.stated = int(request.headers.get("content-length", "0"))
        except ValueError:
            self.stated = 0  # the body is counted in any case
        self.received = 0
        self._stream = request.stream()

    async def next(self) -> Optional[bytes]:
        """The next piece, or None after the last one."""
        try:
            piece = await asyncio.wait_for(anext(self._stream), STALLED_AFTER_S)
        except StopAsyncIteration:
            return None
        except asyncio.TimeoutError:  # its own class in Python 3.10
            raise StalledError from None
        self.received += len(piece)
        return piece

    async def drop(self) -> None:
        """Read and drop what is left, so that the client gets the answer."""
        from starlette.requests import ClientDisconnect

        # Reading a part would not save the answer.
        if self.stated > MAX_DROPPED:
            return
        try:
            while self.received <= MAX_DROPPED and await self.next() is not None:
                pass
        except (ClientDisconnect, StalledError):
            pass


async def read_body(request: Request, limit: int, too_large: str) -> bytes:
    """The body of ``request``, or a 413 with the text ``too_large`` if it has more than ``limit`` bytes."""
    from fastapi import HTTPException

    body = Body(request)
    if body.stated <= limit:
        # BytesIO gives its content away without a second copy, unlike a join of the pieces.
        content = io.BytesIO()
        try:
            while (piece := await body.next()) is not None:
                if body.received > limit:
                    break
                content.write(piece)
            else:
                return content.getvalue()
        except StalledError:
            raise stalled()
        del content
    await body.drop()
    raise HTTPException(status_code=413, detail=too_large)


def stalled():
    """The answer to a client that sent nothing for too long."""
    from fastapi import HTTPException

    return HTTPException(
        status_code=408,
        detail=f"no data came for {STALLED_AFTER_S:.0f} seconds, so the server ended the request",
        headers={"Connection": "close"},
    )
