"""Answers with a stored file: sent a piece at a time, from the one version of the file that was opened."""

from __future__ import annotations

import hashlib
import re
from contextlib import aclosing
from typing import Callable, Mapping, Optional

from fastapi import HTTPException, Request
from fastapi.responses import Response, StreamingResponse

from paradoc.docstore.base import ThreadedChunks
from paradoc.docstore.transfer import PIECE_SIZE, FileReplacedError, StoredFile

# How often a file that is replaced between two requests to its storage is opened again.
_ATTEMPTS = 5


class _ClosingStreamingResponse(StreamingResponse):
    """Closes its source when the answer ends, also when the client left or nothing was sent."""

    async def __call__(self, scope, receive, send) -> None:
        async with aclosing(self.body_iterator):
            await super().__call__(scope, receive, send)


def send_file(
    stored: StoredFile, media_type: str, headers: Optional[Mapping[str, str]] = None, status_code: int = 200
) -> Response:
    """The answer with what ``stored`` gives, which it closes. Call it in a worker thread."""
    length = stored.left
    if length <= PIECE_SIZE:
        return Response(stored.read_all(), status_code, headers, media_type)
    return _ClosingStreamingResponse(
        ThreadedChunks(stored.piece, stored.close),
        status_code=status_code,
        headers={**(headers or {}), "Content-Length": str(length)},
        media_type=media_type,
    )


def etag_of(stored: StoredFile) -> Optional[str]:
    """An ETag that changes with every replacement of the file; None when the store can't tell one."""
    if stored.tag is None:
        return None
    # Hashed, as the tag of a file on disk has numbers of the server's file system.
    return hashlib.sha256(stored.tag.encode()).hexdigest()[:32]


def is_unchanged(request: Request, etag: Optional[str]) -> bool:
    """Whether If-None-Match names this content; a proxy that compresses makes the ETag weak (``W/``)."""
    sent = request.headers.get("if-none-match", "").split(",")
    return bool(etag) and etag in [tag.strip().removeprefix("W/").strip('"') for tag in sent]


def send_conditionally(
    open_file: Callable[[], Optional[StoredFile]],
    request: Request,
    media_type: str,
    describe: Callable[[StoredFile], tuple[Optional[str], Mapping[str, str]]],
) -> Optional[Response]:
    """The answer with the file, the part of it or the 304 that ``request`` asks for; None when there is no file.

    ``describe`` gives the ETag, without quotes, and the other headers of the opened file. Call it in a worker
    thread.
    """
    for _ in range(_ATTEMPTS):
        stored = open_file()
        if stored is None:
            return None
        try:
            etag, headers = describe(stored)
            if etag is not None:
                headers = {**headers, "ETag": f'"{etag}"'}
            if is_unchanged(request, etag):
                stored.close()
                return Response(status_code=304, headers=headers)
            # Without an ETag the client can't tell whether two parts belong together.
            if not etag:
                return send_file(stored, media_type, headers)
            headers["Accept-Ranges"] = "bytes"
            part = _asked_part(request, stored.size, etag)
            if part is None:
                return send_file(stored, media_type, headers)
            start, end = part
            if start >= end:
                stored.close()
                return Response(status_code=416, headers={"Content-Range": f"bytes */{stored.size}"})
            stored.only(start, end)
            headers["Content-Range"] = f"bytes {start}-{end - 1}/{stored.size}"
            return send_file(stored, media_type, headers, 206)
        except FileReplacedError:
            stored.close()
        except BaseException:
            stored.close()
            raise
    raise HTTPException(status_code=503, detail="the file is being replaced; try again")


def _asked_part(request: Request, size: int, etag: str) -> Optional[tuple[int, int]]:
    """The one range of bytes that is asked for, up to before its second number; empty when there is no such part.

    None stands for the whole file, which HTTP allows as the answer to any Range: here for several ranges, for one
    that is malformed, and for one of another version of the file.
    """
    asked = re.fullmatch(r"bytes=\s*([0-9]{0,18})-([0-9]{0,18})\s*", request.headers.get("range", ""), re.ASCII)
    if asked is None or request.headers.get("if-range", f'"{etag}"') != f'"{etag}"':
        return None
    first, last = asked.groups()
    if first:
        if last and int(last) < int(first):
            return None
        return int(first), min(size, int(last) + 1 if last else size)
    if not last:
        return None
    return (max(0, size - int(last)), size) if int(last) else (size, size)
