"""Request-owned upload storage."""

import asyncio
from collections.abc import AsyncIterator
from dataclasses import dataclass, fields
from os import PathLike, fspath
from tempfile import SpooledTemporaryFile

MiB = 1024 * 1024


@dataclass(frozen=True, slots=True)
class Limits:
    """Byte counts for the whole request, individual parts and shared file RAM."""

    max_body_bytes: int = 128 * MiB
    max_file_bytes: int = 128 * MiB
    max_field_bytes: int = 64 * 1024
    max_files: int = 16
    max_fields: int = 64
    memory_limit: int = MiB
    max_headers: int = 16
    max_header_bytes: int = 8192

    def __post_init__(self):
        for field in fields(self):
            value = getattr(self, field.name)
            if type(value) is not int or value < 0:
                raise ValueError(f"{field.name} must be a nonnegative integer")


async def _worker(func, /, *args):
    # Cancellation of an executor future cannot stop a running file operation.
    # Wait for it before closing files, including under repeated cancellation.
    future = asyncio.get_running_loop().run_in_executor(None, func, *args)
    try:
        return await asyncio.shield(future)
    except asyncio.CancelledError:
        while not future.done():
            try:
                await asyncio.shield(future)
            except asyncio.CancelledError:
                continue
            except Exception:  # noqa: BLE001 - preserve cancellation after worker failure
                break
        if not future.cancelled():
            future.exception()
        raise


class UploadFile:
    """A seekable binary upload, open only inside its form's lifetime."""

    __slots__ = ("_on_disk", "_size", "_stream", "content_type", "filename")

    def __init__(
        self,
        filename: str,
        content_type: str | None,
        directory: str | PathLike[str] | None,
    ):
        self.filename = filename
        self.content_type = content_type
        # Rollover is explicit so the RAM budget can be shared across files.
        path = fspath(directory) if directory is not None else None
        self._stream = SpooledTemporaryFile(mode="w+b", dir=path)  # noqa: SIM115 - form owns the stream
        self._on_disk = False
        self._size = 0

    @property
    def size(self) -> int:
        return self._size

    @property
    def on_disk(self) -> bool:
        return self._on_disk

    @property
    def closed(self) -> bool:
        return self._stream.closed

    def _write(self, data: memoryview, available: int) -> None:
        self._size += len(data)
        if not self._on_disk and self._size > available:
            self._on_disk = True
            self._stream.rollover()
        self._stream.write(data)

    async def read(self, size: int = -1) -> bytes:
        """Read up to size bytes. The default reads all remaining data."""
        if self._on_disk:
            return await _worker(self._stream.read, size)
        return self._stream.read(size)

    async def seek(self, offset: int, whence: int = 0) -> int:
        if self._on_disk:
            return await _worker(self._stream.seek, offset, whence)
        return self._stream.seek(offset, whence)

    async def chunks(self, size: int = 256 * 1024) -> AsyncIterator[bytes]:
        """Iterate from the current position, with one read in flight at a time."""
        if type(size) is not int or size <= 0:
            raise ValueError("size must be a positive integer")
        while chunk := await self.read(size):
            yield chunk


def _close_all(files: list[UploadFile]) -> None:
    failures = []
    for file in files:
        try:
            file._stream.close()
        except Exception as exc:  # noqa: BLE001 - close every file before propagating
            failures.append(exc)
    if failures:
        raise ExceptionGroup("Failed to close uploads", failures)


async def close_files(files: list[UploadFile]) -> None:
    if any(file.on_disk for file in files):
        await _worker(_close_all, files)
    else:
        _close_all(files)


@dataclass(frozen=True, slots=True, repr=False)
class FormData:
    """An ordered collection. Repeated keys and mixed field/file names survive."""

    items: tuple[tuple[str, str | UploadFile], ...]

    def get(
        self, name: str, default: str | UploadFile | None = None
    ) -> str | UploadFile | None:
        """Return the last value with this name."""
        for key, value in reversed(self.items):
            if key == name:
                return value
        return default

    def getall(self, name: str) -> list[str | UploadFile]:
        return [v for k, v in self.items if k == name]

    def getfiles(self, name: str) -> list[UploadFile]:
        return [v for k, v in self.items if k == name and isinstance(v, UploadFile)]
