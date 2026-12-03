"""Bounded upload reading (Swarm R1-04, finding M3).

`await file.read()` with no size would pull any body into memory whole. `read_upload`
reads at most `max_upload_bytes + 1` bytes and answers HTTP 413 when there is more, so
the size check happens BEFORE an oversized file is held in memory.
"""
from __future__ import annotations

from fastapi import HTTPException, UploadFile

from .config import Settings


async def read_upload(file: UploadFile, settings: Settings) -> bytes:
    limit = settings.max_upload_bytes
    if file.size is not None and file.size > limit:  # known up front: don't read at all
        raise _too_large(limit)
    content = await file.read(limit + 1)
    if len(content) > limit:
        raise _too_large(limit)
    return content


def _too_large(limit: int) -> HTTPException:
    return HTTPException(
        status_code=413,
        detail=f"File is too large. The limit is {limit / (1024 * 1024):.0f} MB (MAX_UPLOAD_BYTES).",
    )
