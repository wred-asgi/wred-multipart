"""Streaming multipart forms for Wred."""

import asyncio
import logging
from collections.abc import AsyncGenerator
from contextlib import AsyncExitStack, asynccontextmanager
from functools import wraps
from os import PathLike

from wred import Request

from ._files import FormData, Limits, MiB, UploadFile, _worker, close_files
from ._parser import Decoder, MultipartError, Parts, boundary_for

__version__ = "0.1.0"
__all__ = [
    "FormData",
    "Limits",
    "MultipartError",
    "UploadFile",
    "multipart",
    "parse_multipart",
]

_ROUTE_KWARGS = "wred.extensions.route_kwargs"
_DEFAULTS = Limits()
_BATCH = 64 * 1024
_logger = logging.getLogger(__name__)


def _validate(limits, temp_dir):
    if not isinstance(limits, Limits):
        raise TypeError("limits must be a Limits instance")
    if temp_dir is not None and not isinstance(temp_dir, (str, PathLike)):
        raise TypeError("temp_dir must be a directory path")


def _content_length(request: Request, limit: int) -> int | None:
    value = request.headers.get("content-length")
    if value is None:
        return None
    value = value.strip(" \t")
    if not value.isascii() or not value.isdecimal():
        raise MultipartError("Invalid Content-Length")
    value = value.lstrip("0") or "0"
    if len(value) > 20 or int(value) > limit:
        raise MultipartError("Request too large", 413)
    return int(value)


async def _read_form(request: Request, parts: Parts) -> FormData:
    limits = parts.limits
    boundary = boundary_for(request.headers.get("content-type", ""), limits)
    length = _content_length(request, limits.max_body_bytes)
    parser = Decoder(parts, boundary)
    receive = request.receive
    total = 0
    # Below this byte count no file could possibly need disk I/O.
    inline = min(limits.memory_limit, MiB)

    async def consume():
        nonlocal total
        pending = bytearray()
        while True:
            message = await receive()
            if message["type"] != "http.request":
                raise ConnectionError("Client disconnected")
            chunk = message.get("body", b"")
            more = message.get("more_body", False)
            total += len(chunk)
            if total > limits.max_body_bytes:
                raise MultipartError("Request too large", 413)
            if length is not None and total > length:
                raise MultipartError("Content-Length mismatch")

            if total <= inline:
                if chunk:
                    parser.write(chunk)
            else:
                # Coalesce tiny fragments before scheduling disk work. Never
                # queue a second write or fetch more input during a write.
                if pending and len(chunk) >= _BATCH:
                    await _worker(parser.write, bytes(pending))
                    pending.clear()
                if pending or (more and len(chunk) < _BATCH):
                    pending.extend(chunk)
                    if more and len(pending) < _BATCH:
                        continue
                    chunk = bytes(pending)
                    pending.clear()
                if chunk:
                    await _worker(parser.write, chunk)
            if not more:
                # Wred caches the empty remainder, not a second copy of the upload.
                return {"type": "http.request"}

    request.receive = consume
    try:
        cached = await request.body()
    finally:
        request.receive = receive
    # An outer decorator may have populated Wred's cache before this one.
    if cached:
        total = len(cached)
        if total > limits.max_body_bytes:
            raise MultipartError("Request too large", 413)
        if total > inline:
            await _worker(parser.write, cached)
        else:
            parser.write(cached)
    if length is not None and total != length:
        raise MultipartError("Content-Length mismatch")
    return parser.finish()


@asynccontextmanager
async def parse_multipart(
    request: Request,
    *,
    limits: Limits = _DEFAULTS,
    temp_dir: str | PathLike[str] | None = None,
) -> AsyncGenerator[FormData, None]:
    """Own the request stream and close all files when the context exits."""
    _validate(limits, temp_dir)
    parts = Parts(limits, temp_dir)
    files = parts.files
    try:
        form = await _read_form(request, parts)
        del parts  # Release field buffers before handing control to the route.
        yield form
    except BaseException:
        try:
            await close_files(files)
        except (Exception, asyncio.CancelledError):
            _logger.exception("Failed to close uploads during error handling")
        raise
    else:
        await close_files(files)


def multipart(
    *,
    argument: str = "form",
    limits: Limits = _DEFAULTS,
    temp_dir: str | PathLike[str] | None = None,
):
    """Inject a FormData keyword and map invalid input to 400, 413 or 415."""
    _validate(limits, temp_dir)
    if (
        not isinstance(argument, str)
        or not argument.isidentifier()
        or argument == "request"
    ):
        raise ValueError("Use a named argument other than request")

    def decorate(handler):
        @wraps(handler)
        async def wrapped(request, *args, **kwargs):
            if argument in kwargs:
                raise TypeError(
                    f"Multipart argument conflicts with route argument: {argument}"
                )
            async with AsyncExitStack() as stack:
                try:
                    form = await stack.enter_async_context(
                        parse_multipart(request, limits=limits, temp_dir=temp_dir)
                    )
                except MultipartError as exc:
                    return b"", [], exc.status_code
                owns_context = _ROUTE_KWARGS not in request.scope
                if owns_context:
                    request.scope[_ROUTE_KWARGS] = dict(kwargs)
                try:
                    return await handler(request, *args, **kwargs, **{argument: form})
                finally:
                    if owns_context:
                        del request.scope[_ROUTE_KWARGS]

        return wrapped

    return decorate
