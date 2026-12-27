"""Request bodies of ``paradoc serve``: read up to a limit, and never hold more than that limit."""

from __future__ import annotations

import io
from contextlib import aclosing
from typing import TYPE_CHECKING, AsyncGenerator

if TYPE_CHECKING:
    from fastapi import Request

MB = 1024 * 1024

# One file of a bundle.
MAX_FILE_SIZE = 8 * MB
# The JSON of an API call, which has a few short fields.
MAX_JSON_SIZE = 64 * 1024
# How much of a refused body is read and dropped, so that the client gets the answer: a connection closed
# on a client that is still sending loses it. Whoever sends more may see a reset connection instead.
MAX_DROPPED = 1024 * MB


async def read_body(request: Request, limit: int, too_large: str) -> bytes:
    """The body of ``request``, or a 413 with the text ``too_large`` if it has more than ``limit`` bytes."""
    from fastapi import HTTPException

    stated = _stated_length(request)
    async with aclosing(request.stream()) as stream:
        received = 0
        if stated <= limit:
            # BytesIO gives its content away without a second copy, unlike a join of the pieces.
            body = io.BytesIO()
            async for chunk in stream:
                received += len(chunk)
                if received > limit:
                    break
                body.write(chunk)
            else:
                return body.getvalue()
            del body
        await _drop(stream, stated, received)
    raise HTTPException(status_code=413, detail=too_large)


async def drop_body(request: Request) -> None:
    """Read and drop the body of a request that is refused for another reason than its size."""
    async with aclosing(request.stream()) as stream:
        await _drop(stream, _stated_length(request), 0)


async def _drop(stream: AsyncGenerator[bytes, None], stated: int, received: int) -> None:
    from starlette.requests import ClientDisconnect

    # Reading a part would not save the answer.
    if stated > MAX_DROPPED:
        return
    try:
        async for chunk in stream:
            received += len(chunk)
            if received > MAX_DROPPED:
                return
    except ClientDisconnect:
        pass


def _stated_length(request: Request) -> int:
    """The Content-Length; 0 without a usable one, as the body is counted in any case."""
    try:
        return int(request.headers.get("content-length", "0"))
    except ValueError:
        return 0
