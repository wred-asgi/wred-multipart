"""Incremental multipart/form-data decoding over python-multipart's callbacks."""

import re
from os import PathLike

from python_multipart import MultipartParser
from python_multipart.exceptions import MultipartParseError

from ._files import FormData, Limits, UploadFile

_TOKEN = rb"[!#$%&'*+.^_`|~0-9A-Za-z-]+"
_PARAM = re.compile(
    rb";[ \t]*(" + _TOKEN + rb')[ \t]*=[ \t]*("(?:[^"\\]|\\.)*"|' + _TOKEN + rb")[ \t]*"
)
_BOUNDARY = re.compile(rb"[0-9A-Za-z'()+_,./:=? -]{1,70}")
_CONTROL = re.compile(rb"[\x00-\x08\x0a-\x1f\x7f]")
_MEDIA = re.compile(_TOKEN + rb"/" + _TOKEN)
_CHARSETS = {
    b"utf-8": "utf-8",
    b"utf8": "utf-8",
    b"us-ascii": "ascii",
    b"ascii": "ascii",
    b"iso-8859-1": "latin-1",
    b"latin-1": "latin-1",
    b"windows-1252": "cp1252",
}


class MultipartError(ValueError):
    """Invalid form input with an HTTP status suitable for the client."""

    def __init__(self, message: str, status_code: int = 400):
        super().__init__(message)
        self.status_code = status_code


def _parameters(header: bytes) -> tuple[bytes, dict[bytes, bytes]]:
    # Consume complete parameters. Splitting at ';' loses quoted filenames,
    # and a last-wins mapping alone hides duplicate boundary/name parameters.
    if _CONTROL.search(header):
        raise MultipartError("Invalid header value")
    main = header.partition(b";")[0]
    pos = len(main)
    params = {}
    while pos < len(header):
        match = _PARAM.match(header, pos)
        if not match:
            raise MultipartError("Invalid header parameter")
        key, value = match.groups()
        key = key.lower()
        if key in params:
            raise MultipartError("Duplicate header parameter")
        if value.startswith(b'"'):
            value = value[1:-1]
            if b"\\" in value:
                value = re.sub(rb"\\(.)", rb"\1", value)
        params[key] = value
        pos = match.end()
    return main.strip(b" \t").lower(), params


def boundary_for(content_type: str, limits: Limits) -> bytes:
    if content_type.partition(";")[0].strip(" \t").lower() != "multipart/form-data":
        raise MultipartError("Expected multipart/form-data", 415)
    if len(content_type) > limits.max_header_bytes:
        raise MultipartError("Content-Type too long", 413)
    _, params = _parameters(content_type.encode("latin-1"))
    boundary = params.get(b"boundary", b"")
    if not _BOUNDARY.fullmatch(boundary) or boundary.endswith(b" "):
        raise MultipartError("Invalid multipart boundary")
    return boundary


def _decode(value: bytes | bytearray, charset: bytes = b"utf-8") -> str:
    encoding = _CHARSETS.get(charset.lower())
    if not encoding:
        raise MultipartError("Unsupported form charset")
    try:
        return value.decode(encoding)
    except UnicodeDecodeError as exc:
        raise MultipartError("Invalid field encoding") from exc


class Parts:
    def __init__(self, limits: Limits, directory: str | PathLike[str] | None):
        self.limits = limits
        self.directory = directory
        self.files: list[UploadFile] = []
        self.items: list[tuple[str, UploadFile | tuple[bytearray, bytes | None]]] = []
        self.available = limits.memory_limit
        self.fields_seen = self.files_seen = 0
        self.charset = b"utf-8"
        self.complete = False

    def parser(self, boundary: bytes) -> MultipartParser:
        return MultipartParser(
            boundary,
            {
                "on_part_begin": self.begin,
                "on_header_field": self.header_field,
                "on_header_value": self.header_value,
                "on_header_end": self.header_end,
                "on_headers_finished": self.headers_finished,
                "on_part_data": self.data,
                "on_part_end": self.end_part,
                "on_end": self.end,
            },
            max_header_count=self.limits.max_headers,
            max_header_size=self.limits.max_header_bytes,
        )

    def begin(self):
        self.headers = {}
        self.key = bytearray()
        self.value = bytearray()
        self.file = None
        self.size = 0

    def header_field(self, data, start, end):
        self.key.extend(data[start:end])

    def header_value(self, data, start, end):
        self.value.extend(data[start:end])

    def header_end(self):
        key = bytes(self.key).lower()
        if key in (
            b"content-disposition",
            b"content-type",
            b"content-transfer-encoding",
        ):
            if key in self.headers:
                raise MultipartError("Duplicate part header")
            self.headers[key] = bytes(self.value).strip(b" \t")
        self.key.clear()
        self.value.clear()

    def headers_finished(self):
        kind, params = _parameters(self.headers.get(b"content-disposition", b""))
        if kind != b"form-data" or b"name" not in params:
            raise MultipartError("Expected form-data with a name")
        if b"filename*" in params:
            raise MultipartError("Invalid filename parameter")
        self.name = _decode(params[b"name"]).replace("%22", '"')
        transfer = self.headers.get(b"content-transfer-encoding", b"binary")
        if transfer.lower() not in (b"binary", b"7bit", b"8bit"):
            raise MultipartError("Unsupported transfer encoding")
        content_type = self.headers.get(b"content-type")
        self.field_charset = None
        if content_type is not None:
            media, options = _parameters(content_type)
            if not _MEDIA.fullmatch(media) or media.startswith(b"multipart/"):
                raise MultipartError("Invalid or nested part media type")
            self.field_charset = options.get(b"charset")

        self.is_file = b"filename" in params
        if self.is_file:
            self.files_seen += 1
            if self.files_seen > self.limits.max_files:
                raise MultipartError("Too many files", 413)
            if params[b"filename"]:
                filename = _decode(params[b"filename"]).replace("%22", '"')
                self.file = UploadFile(
                    filename,
                    content_type.decode("latin-1") if content_type else None,
                    self.directory,
                )
                self.files.append(self.file)
        else:
            self.fields_seen += 1
            if self.fields_seen > self.limits.max_fields:
                raise MultipartError("Too many fields", 413)

    def data(self, data, start, end):
        self.payload_end = end
        self.size += end - start
        if self.is_file:
            if self.size > self.limits.max_file_bytes:
                raise MultipartError("File too large", 413)
            if self.file is not None:
                self.file._write(memoryview(data)[start:end], self.available)
        else:
            if self.size > self.limits.max_field_bytes:
                raise MultipartError("Field too large", 413)
            self.value.extend(data[start:end])

    def end_part(self):
        if self.file is not None:
            if not self.file.on_disk:
                self.available -= self.file.size
            self.file._stream.seek(0)
            self.items.append((self.name, self.file))
        elif not self.is_file:
            # A later _charset_ field may supply the default for earlier text.
            if self.name == "_charset_":
                self.charset = bytes(self.value).strip()
            self.items.append((self.name, (self.value, self.field_charset)))

    def end(self):
        self.complete = True

    def form(self) -> FormData:
        # finalize() alone does not guarantee a closing delimiter.
        if not self.complete or not (self.fields_seen or self.files_seen):
            raise MultipartError("Incomplete or empty multipart form")
        items = []
        for key, value in self.items:
            if isinstance(value, UploadFile):
                items.append((key, value))
            else:
                data, charset = value
                items.append((key, _decode(data, charset or self.charset)))
        return FormData(tuple(items))


class Decoder:
    """Check the closing delimiter line before accepting an optional epilogue."""

    _padding = re.compile(rb"[ \t]*(\r\n|\r?\Z)")

    def __init__(self, parts: Parts, boundary: bytes):
        self.parts = parts
        self.parser = parts.parser(boundary)
        self.marker = b"\r\n--" + boundary + b"--"
        self.tail = b""
        self.ending = b""

    def write(self, chunk: bytes) -> None:
        if self.parts.complete:
            self._trailer(chunk, 0)
            return

        self.parts.payload_end = 0
        try:
            self.parser.write(chunk)
        except MultipartParseError as exc:
            raise MultipartError("Malformed multipart body") from exc

        size = len(self.marker)
        if not self.parts.complete:
            # Retain at most one partial delimiter between transport chunks.
            self.tail = (self.tail + chunk[-size:])[-size:]
            return

        # The parser fires on_end at the second dash, discarding the rest.
        # A suffix like "--boundary--junk" must not silently truncate a file.
        # Skip bytes already delivered by the last data callback on large files.
        start = max(0, self.parts.payload_end - size)
        if not start and self.tail:
            split = (self.tail + chunk[:size]).find(self.marker)
            if split >= 0:
                self._trailer(chunk, split + size - len(self.tail))
                return
        pos = chunk.find(self.marker, start)
        if pos < 0:
            raise MultipartError("Invalid closing delimiter")
        self._trailer(chunk, pos + size)

    def _trailer(self, chunk: bytes, start: int) -> None:
        if self.ending == b"\r\n":
            return
        if self.ending == b"\r":
            if not chunk.startswith(b"\n", start):
                raise MultipartError("Invalid closing line break")
            self.ending = b"\r\n"
            return
        match = self._padding.match(chunk, start)
        if not match:
            raise MultipartError("Invalid closing delimiter suffix")
        self.ending = match[1]

    def finish(self) -> FormData:
        if self.ending == b"\r":
            raise MultipartError("Incomplete closing line break")
        return self.parts.form()
