import asyncio
import hashlib
import threading
from dataclasses import fields

import httpx
import pytest
from wred import App, Request

import wred_multipart._files as storage
from wred_multipart import (
    FormData,
    Limits,
    MultipartError,
    UploadFile,
    multipart,
    parse_multipart,
)

TYPE = b"multipart/form-data; boundary=test"
ROUTE = "wred.extensions.route_kwargs"


def part(value=b"abc", name=b"file", filename=b"demo.bin", headers=b""):
    disposition = b'Content-Disposition: form-data; name="' + name + b'"'
    if filename is not None:
        disposition += b'; filename="' + filename + b'"'
    return b"--test\r\n" + disposition + headers + b"\r\n\r\n" + value + b"\r\n"


def body(*parts):
    return b"".join(parts) + b"--test--\r\n"


def request_for(data, media=TYPE, length=None):
    headers = [(b"content-type", media)] if media is not None else []
    if length is not None:
        headers.append((b"content-length", str(length).encode()))
    scope = {"type": "http", "path": "/files", "method": "POST", "headers": headers}
    chunks = [data] if isinstance(data, bytes) else data
    iterator = iter(chunks)
    remaining = len(chunks)

    async def receive():
        nonlocal remaining
        assert remaining, "unexpected extra receive"
        remaining -= 1
        return {
            "type": "http.request",
            "body": next(iterator),
            "more_body": bool(remaining),
        }

    return Request(scope, receive, None)


async def reject(request, status=400, **options):
    original = request.receive

    @multipart(**options)
    async def handler(request, form):
        pytest.fail("invalid request reached handler")

    assert await handler(request) == (b"", [], status)
    assert request.receive is original
    assert ROUTE not in request.scope


async def test_real_app_and_client():
    app = App()

    @app.route("/files/{album}", methods=["POST"])
    @multipart(argument="data")
    async def upload(request, album, data: FormData):
        assert request.scope[ROUTE] == {"album": album}
        assert data.get("title") == "☃"
        files = data.getfiles("pictures")
        assert data.get("pictures") is files[-1]
        return [
            [f.filename, f.size, f.content_type, (await f.read()).hex()] for f in files
        ]

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app), base_url="http://test"
    ) as client:
        response = await client.post(
            "/files/7",
            data={"title": "☃"},
            files=[
                ("pictures", ("café.jpg", b"\x80\xff", "image/jpeg")),
                ("pictures", ("empty", b"", "application/octet-stream")),
            ],
        )
    assert response.status_code == 200
    assert response.json() == [
        ["café.jpg", 2, "image/jpeg", "80ff"],
        ["empty", 0, "application/octet-stream", ""],
    ]


async def test_order_mixed_values_quoting_encodings_and_unselected():
    payload = body(
        part(b"caf\xe9", filename=None),
        part(b"", filename=b""),
        part(b"", filename=b"a; %22quote%22"),
        part(
            b"\xe2\x98\x83",
            filename=None,
            headers=b'\r\nContent-Type: text/plain; charset="utf-8"',
        ),
        part(b"ISO-8859-1", name=b"_charset_", filename=None),
    )
    async with parse_multipart(request_for(payload)) as form:
        assert [key for key, _ in form.items] == ["file", "file", "file", "_charset_"]
        (file,) = form.getfiles("file")
        assert isinstance(file, UploadFile)
        assert file.filename == 'a; "quote"' and file.content_type is None
        assert await file.read() == b""
        assert form.getall("file") == ["café", file, "☃"]
        assert form.get("file") == "☃"
        assert form.get("absent") is None
        assert not form.getfiles("absent")
    assert file.closed


@pytest.mark.parametrize(
    "boundary", [b"x", b"quoted: boundary", b"Z" * 70, b"'()+_,-./:=?"]
)
async def test_boundary_grammar_preamble_padding_and_epilogue(boundary):
    media = b'Multipart/Form-Data; example="x;boundary=y"; BOUNDARY="' + boundary + b'"'
    payload = b"preamble\r\n" + body(part()).replace(b"--test", b"--" + boundary)
    payload = payload.replace(b"--" + boundary + b"\r\n", b"--" + boundary + b" \t\r\n")
    async with parse_multipart(request_for(payload + b"epilogue", media)) as form:
        assert await form.get("file").read() == b"abc"


async def test_every_split_position_and_binary_fidelity():
    contents = b"--te-\r\n--testX\r\n--tes\r\n" + bytes(range(256)) + b"\r\n"
    payload = body(part(contents), part(b"xyz", filename=None))
    for split in range(len(payload) + 1):
        chunks = [payload[:split], b"", payload[split:]]
        async with parse_multipart(request_for(chunks, length=len(payload))) as form:
            file, text = form.getall("file")
            assert await file.read() == contents, split
            assert text == "xyz"
    async with parse_multipart(request_for([bytes([b]) for b in payload])) as form:
        assert await form.getfiles("file")[0].read() == contents


@pytest.mark.parametrize(
    "media", [None, b"text/plain", b"multipart/mixed", b"application/json"]
)
async def test_wrong_type_before_reading(media):
    await reject(request_for([], media), 415)


@pytest.mark.parametrize(
    "option",
    [
        b"",
        b"; boundary=",
        b';boundary=""',
        b"; boundary=a@b",
        b';boundary="a@b"',
        b";boundary=test;boundary=test",
        b';boundary="test "',
        b";boundary=" + b"a" * 71,
        b';x=";boundary=test"',
        b";boundary=bad:token",
        b'; boundary="test"oops',
        b";boundary=t\rest",
        b";boundary=test, multipart/form-data",
    ],
)
async def test_invalid_boundary_before_reading(option):
    await reject(request_for([], b"multipart/form-data" + option))


@pytest.mark.parametrize(
    "payload",
    [
        b"",
        b"garbage",
        body(),
        part(),
        body(part())[:-3],
        b"--test\r\nContent-Disposition: form-data; name=x",
        body(part()).replace(b"form-data", b"attachment"),
        body(part()).replace(b"name=", b"other=", 1),
        body(part()).replace(b'name="file"', b'name="file"; name="x"'),
        body(part()).replace(b"filename=", b"filename*="),
        body(part(filename=b"test\x00file")),
        body(part(headers=b"\r\nContent-Disposition: form-data; name=other")),
        body(part(headers=b"\r\nContent-Type: multipart/mixed; boundary=nested")),
        body(part(headers=b"\r\nContent-Transfer-Encoding: base64")),
        body(part(b"\xff", filename=None)),
        body(
            part(filename=None, headers=b"\r\nContent-Type: text/plain; charset=zlib")
        ),
    ],
)
async def test_malformed_forms(payload):
    await reject(request_for(payload))


@pytest.mark.parametrize(
    "limits,payload",
    [
        (Limits(max_files=1), body(part(), part())),
        (Limits(max_files=0), body(part(filename=b""))),
        (Limits(max_fields=1), body(part(filename=None), part(filename=None))),
        (Limits(max_file_bytes=2), body(part())),
        (Limits(max_field_bytes=2), body(part(filename=None))),
        (Limits(max_file_bytes=2), body(part(filename=b""))),
        (Limits(max_body_bytes=2), body(part())),
    ],
)
async def test_incremental_and_cached_limits(limits, payload):
    chunks = [payload[:5], payload[5:]]
    await reject(request_for(chunks), 413, limits=limits)
    request = request_for(chunks)
    assert await request.body() == payload
    await reject(request, 413, limits=limits)


async def test_part_header_limits():
    await reject(request_for(body(part())), limits=Limits(max_header_bytes=40))
    await reject(
        request_for(body(part(headers=b"\r\nX-Test: 1"))), limits=Limits(max_headers=1)
    )


async def test_lengths_stream_ownership_and_cache():
    payload = body(part())
    await reject(
        request_for([], length=len(payload) + 1),
        413,
        limits=Limits(max_body_bytes=len(payload)),
    )
    await reject(request_for([], length="9" * 5000), 413)
    for value in ("-1", "1, 2", len(payload) + 1, len(payload) - 1):
        await reject(request_for(payload, length=value))
    for cached in [False, True]:
        request = request_for(payload, length=len(payload))
        original = request.receive
        if cached:
            await request.body()
        async with parse_multipart(
            request, limits=Limits(max_file_bytes=3, max_body_bytes=len(payload))
        ) as form:
            assert request.receive is original
            assert await request.body() == (payload if cached else b"")
            assert await form.get("file").read() == b"abc"


async def test_no_prefetch_past_limit():
    request = request_for(b"")
    calls = 0

    async def receive():
        nonlocal calls
        calls += 1
        assert calls <= 2
        return {"type": "http.request", "body": b"abc", "more_body": True}

    request.receive = receive
    await reject(request, 413, limits=Limits(max_body_bytes=5))
    assert calls == 2


def test_bad_configuration():
    for field in fields(Limits):
        for value in (-1, True, 1.5, None):
            with pytest.raises(ValueError):
                Limits(**{field.name: value})
    for argument in ("", "request", 1, "a-b"):
        with pytest.raises(ValueError):
            multipart(argument=argument)
    with pytest.raises(TypeError):
        multipart(limits={})
    with pytest.raises(TypeError):
        multipart(temp_dir=False)


async def test_contract_metadata_kwargs_responses():
    request = request_for(body(part()))

    async def inner(request, *args, **kwargs):
        """Test docs."""
        assert args == (1,)
        assert request.scope[ROUTE] == {"id": "42"}
        assert kwargs["id"] == "42"
        assert isinstance(kwargs["form"], FormData)
        return result

    inner.__wred_openapi__ = {"operationId": "foo"}
    wrapped = multipart()(inner)
    assert wrapped.__wrapped__ is inner
    assert wrapped.__name__ == inner.__name__ and wrapped.__doc__ == inner.__doc__
    assert wrapped.__wred_openapi__ == inner.__wred_openapi__
    with pytest.raises(TypeError):
        await wrapped(request, form="collision")
    for result in (b"raw", {"ok": True}, (b"", [("a", "x"), ("a", "y")], 201), inner):
        request = request_for(body(part()))
        assert await wrapped(request, 1, id="42") is result
        assert ROUTE not in request.scope
        snapshot = {"id": "42"}
        request = request_for(body(part()))
        request.scope[ROUTE] = snapshot
        assert await wrapped(request, 1, id="42") is result
        assert request.scope[ROUTE] is snapshot


@pytest.fixture
def streams(monkeypatch):
    opened = []
    original = storage.SpooledTemporaryFile

    def tracked(*args, **kwargs):
        file = original(*args, **kwargs)
        opened.append(file)
        return file

    monkeypatch.setattr(storage, "SpooledTemporaryFile", tracked)
    return opened


async def test_shared_budget_and_async_reads(tmp_path):
    payload = body(part(b"1234"), part(b"56789"), part(b"0"))
    async with parse_multipart(
        request_for(payload), limits=Limits(memory_limit=5), temp_dir=tmp_path
    ) as form:
        first, second, third = form.getfiles("file")
        assert [f.on_disk for f in (first, second, third)] == [False, True, False]
        assert await second.read(2) == b"56"
        assert await second.seek(-2, 2) == 3
        assert await second.read() == b"89"
        assert await second.seek(0) == 0
        assert [block async for block in second.chunks(2)] == [b"56", b"78", b"9"]
        with pytest.raises(ValueError):
            await anext(second.chunks(0))
        assert await third.read() == b"0"
        assert await first.read() == b"1234"
    assert all(f.closed for f in (first, second, third))
    assert not list(tmp_path.iterdir())


async def test_rollover_before_final_receive_and_worker_io(tmp_path, monkeypatch):
    owner = threading.get_ident()
    calls = []
    seen = []
    base = storage.SpooledTemporaryFile

    class Monitor(base):
        def rollover(self):
            calls.append(("rollover", threading.get_ident()))
            super().rollover()
            seen.append(self)

        def write(self, data):
            if self in seen:
                calls.append(("write", threading.get_ident()))
            return super().write(data)

        def seek(self, *args):
            calls.append(("seek", threading.get_ident()))
            return super().seek(*args)

        def read(self, *args):
            calls.append(("read", threading.get_ident()))
            return super().read(*args)

        def close(self):
            calls.append(("close", threading.get_ident()))
            return super().close()

    monkeypatch.setattr(storage, "SpooledTemporaryFile", Monitor)
    block = bytes(range(256)) * 1024
    request = request_for([])
    prefix, suffix = body(part(b"MARKER")).split(b"MARKER")
    chunks = iter([prefix, block, block, b"x", block, b"y", suffix])
    index = 0

    async def receive():
        nonlocal index
        index += 1
        if index == 4:
            assert seen and seen[0].tell() == 2 * len(block)
        return {"type": "http.request", "body": next(chunks), "more_body": index != 7}

    request.receive = receive
    async with parse_multipart(
        request, limits=Limits(memory_limit=len(block)), temp_dir=tmp_path
    ) as form:
        f = form.get("file")
        assert f.on_disk and f.size == 3 * len(block) + 2
        digest = hashlib.sha256()
        async for chunk in f.chunks(16384):
            digest.update(chunk)
        assert (
            digest.digest() == hashlib.sha256(block * 2 + b"x" + block + b"y").digest()
        )
        assert await request.body() == b""
    assert {name for name, _ in calls} == {"rollover", "write", "read", "seek", "close"}
    assert all(thread != owner for _, thread in calls)


@pytest.mark.parametrize(
    "failure", ["disconnect", "over", "incomplete", "bad_part", "handler", "cancel"]
)
async def test_close_on_error_or_cancellation(streams, tmp_path, failure):
    first = part(b"z" * 100000)
    request = request_for([])
    messages = iter(
        [
            {"type": "http.request", "body": first, "more_body": True},
            {
                "disconnect": {"type": "http.disconnect"},
                "over": {"type": "http.request", "body": b"w" * 200000},
                "incomplete": {"type": "http.request", "body": b"--test-"},
                "bad_part": {
                    "type": "http.request",
                    "body": body(part(filename=None, headers=b"\r\nContent-Type: bad")),
                },
            }.get(failure, {"type": "http.request", "body": body()}),
        ]
    )

    async def receive():
        return next(messages)

    request.receive = receive
    limits = Limits(memory_limit=1, max_body_bytes=200000)

    @multipart(limits=limits, temp_dir=tmp_path)
    async def handle(request, form):
        assert form.get("file").on_disk
        if failure == "handler":
            raise MultipartError("application error")
        if failure == "cancel":
            raise asyncio.CancelledError
        pytest.fail("bad input reached handler")

    if failure in ("disconnect", "handler", "cancel"):
        error = {
            "disconnect": ConnectionError,
            "handler": MultipartError,
            "cancel": asyncio.CancelledError,
        }[failure]
        with pytest.raises(error):
            await handle(request)
    else:
        assert (await handle(request))[2] == (413 if failure == "over" else 400)
    assert ROUTE not in request.scope
    assert request.receive is receive
    assert streams and all(f.closed for f in streams)
    assert not list(tmp_path.iterdir())


async def test_cancel_during_disk_write_waits_before_cleanup(monkeypatch, streams):
    started = asyncio.Event()
    release = threading.Event()
    loop = asyncio.get_running_loop()
    original = UploadFile._write
    closed_too_early = []

    def blocked(self, data, available):
        original(self, data, available)
        loop.call_soon_threadsafe(started.set)
        assert release.wait(5)
        closed_too_early.append(self.closed)

    monkeypatch.setattr(UploadFile, "_write", blocked)
    request = request_for(body(part()))
    original_receive = request.receive

    async def run():
        async with parse_multipart(request, limits=Limits(memory_limit=0)):
            pytest.fail("request was cancelled")

    task = asyncio.create_task(run())
    try:
        await asyncio.wait_for(started.wait(), 3)
        task.cancel()
        await asyncio.sleep(0)
        task.cancel()
        await asyncio.sleep(0)
        assert not task.done()
    finally:
        release.set()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert closed_too_early == [False]
    assert streams[0].closed and request.receive is original_receive


async def test_storage_error_propagates_and_closes(tmp_path, streams):
    with pytest.raises(FileNotFoundError):
        async with parse_multipart(
            request_for(body(part())),
            limits=Limits(memory_limit=0),
            temp_dir=tmp_path / "missing",
        ):
            pytest.fail("storage failure")
    assert streams[0].closed


@pytest.mark.parametrize("primary", [True, False])
async def test_attempts_all_closes_after_failure(primary, streams):
    with pytest.raises(RuntimeError if primary else ExceptionGroup):
        async with parse_multipart(request_for(body(part(), part()))) as form:
            assert len(form.getfiles("file")) == 2
            close = streams[0].close

            def broken():
                close()
                raise OSError("failed")

            streams[0].close = broken
            if primary:
                raise RuntimeError("original")
    streams[0].close = close
    assert all(s.closed for s in streams)


async def test_concurrent_requests_are_isolated():
    async def run(index):
        data = bytes([index]) * 1024
        payload = body(part(data))
        async with parse_multipart(
            request_for(payload), limits=Limits(memory_limit=index * 100)
        ) as form:
            await asyncio.sleep(0)
            assert await form.get("file").read() == data

    await asyncio.gather(*(run(i) for i in range(32)))


@pytest.mark.parametrize("ending", [b"", b" \t", b"\r\n", b" \t\r\nepilogue"])
async def test_valid_closing_line_across_chunks(ending):
    payload = body(part())[:-2] + ending
    async with parse_multipart(request_for([bytes([b]) for b in payload])) as form:
        assert await form.get("file").read() == b"abc"


@pytest.mark.parametrize(
    "ending", [b"junk", b"\r", b"\n", b" \tbad", b"\rx", b"junk\r\n--test--\r\n"]
)
async def test_invalid_closing_line_never_truncates(ending):
    payload = body(part())[:-2] + ending
    for split in range(len(part()) - 3, len(payload) + 1):
        await reject(request_for([payload[:split], payload[split:]]))
