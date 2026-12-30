# wred-multipart

Stream `multipart/form-data` into Wred handlers. Small uploads stay in memory.
When a file outgrows the remaining request budget, its contents move to a
temporary file. Each disk write finishes before the next receive. Repeated
names, binary contents, zero-byte files and wire order survive parsing.

Python 3.11–3.14, asyncio, Wred 0.14–0.16. The package uses
[python-multipart](https://github.com/Kludex/python-multipart) for incremental
framing. Install with `python -m pip install wred-multipart`.

## Deployment note

Use Wred 0.16 with `meteorjson` for new deployments. Wred 0.14 and 0.15
still depend on `orjson`. A 2026-12-29 audit flagged four advisories for
`orjson` 3.13.0. See the
[decoder key handling](https://osv.dev/vulnerability/PYSEC-2026-4403),
[memoryview handling](https://osv.dev/vulnerability/PYSEC-2026-4405),
[number serialization](https://osv.dev/vulnerability/PYSEC-2026-4404) and
[nested arrays](https://osv.dev/vulnerability/PYSEC-2026-4406) reports.
This extension uses no JSON codec. The routes below use standard-library
JSON and Wred's bytes response path. Review all other JSON paths in the
application and recheck the resolved dependencies before deployment.

## A route

```python
import json
from hashlib import sha256

from wred import App
from wred_multipart import FormData, Limits, multipart

app = App()
MiB = 1024 * 1024
limits = Limits(max_body_bytes=513 * MiB, max_file_bytes=512 * MiB, max_files=1)


@app.route("/documents/{folder}", methods=["POST"])
@multipart(limits=limits)
async def upload(request, folder, form: FormData):
    files = form.getfiles("document")
    if len(files) != 1:
        return b"", [], 400

    document = files[0]
    digest = sha256()
    async for block in document.chunks():
        digest.update(block)
    result = {"folder": folder, "size": document.size, "sha256": digest.hexdigest()}
    return json.dumps(result).encode(), [("content-type", "application/json")], 200
```

Save as `server.py` and run `weft --port 8000 --max-body 537919488 server:app` with Weft installed. Set the
server and proxy body limits to allow the entire multipart envelope.
Send a document with `curl -F document=@README.md http://127.0.0.1:8000/documents/manuals`
on the local server.

Put `@app.route` outermost. Put authentication and admission controls above
`@multipart()` to reject requests before reading the body. Use
`@multipart(argument="uploads")` to change the injected keyword. A collision
with an incoming keyword raises `TypeError`. The decorator preserves route
kwargs, existing metadata, handler exceptions and native Wred responses.

## Reading a form

- `form.items` is an ordered tuple of `(name, value)` pairs. Values are strings
  or `UploadFile` objects. `get(name, default=None)` returns the last value,
  `getall(name)` returns all values and `getfiles(name)` returns only files.
  Check cardinality explicitly for fields that must be unique.
- `file.filename` and `file.content_type` are untrusted metadata. The latter
  is `None` when omitted. `file.size` counts the actual bytes. `file.on_disk`
  indicates rollover and `file.closed` reports the stream state.
- Files start at offset zero. Use `async for block in file.chunks(size)`
  for bounded reads (256 KiB by default). `await file.read(size)` and
  `await file.seek(offset, whence=0)` share the same cursor. An unbounded
  `await file.read()` allocates the entire remainder. Give each file one
  reader at a time.
- All uploads close when the handler returns or raises, including cancellation.
  Wred invokes returned ASGI callables **after** that point. Copy any data
  needed by a later response or background job into application-owned storage
  before returning.

For explicit lifetime and error handling, use the context manager instead of
the decorator. The same `limits` and `temp_dir` arguments work with both.

```python
from wred_multipart import MultipartError, parse_multipart


@app.route("/count", methods=["POST"])
async def count(request):
    try:
        async with parse_multipart(request, limits=limits) as form:
            result = {"documents": len(form.getfiles("document"))}
            return (
                json.dumps(result).encode(),
                [("content-type", "application/json")],
                200,
            )
    except MultipartError as exc:
        return b"", [], exc.status_code
```

The parser owns the body once. A temporary receive wrapper feeds the parser
inside Wred's `request.body()` and restores the original receive in `finally`.
After streaming, Wred caches the empty remainder. Use the form throughout the
handler. If an outer layer has already cached the raw body, the extension
checks its size and reuses it. Such buffering defeats streaming's memory benefit.

## Limits and storage

All `Limits` values are nonnegative integers. Byte counts use binary units.

| Option | Default | Scope |
|---|---:|---|
| `max_body_bytes` | 128 MiB | Entire request including framing, checked on every receive |
| `max_file_bytes` | 128 MiB | Each file, including an unselected input |
| `max_field_bytes` | 64 KiB | Each text field before decoding |
| `max_files` | 16 | All file parts, including unselected ones |
| `max_fields` | 64 | All text parts |
| `memory_limit` | 1 MiB | File data shared across the request |
| `max_headers` | 16 | Header lines per part |
| `max_header_bytes` | 8192 | Each part header line and the request Content-Type value |

Set `memory_limit=0` to spill every nonempty file. The budget excludes ASGI
messages, short fragment batches, text fields, decoded values, Python objects
and buffers held by the handler. Set both file and body limits for larger
uploads and allow space for form overhead.

`temp_dir` accepts a directory path and defaults to Python's temporary
directory. Configure a private, disk-backed directory with adequate space
and quotas. A tmpfs consumes RAM even after rollover. Client filenames never
select paths. Generate your own permanent storage keys and validate actual
contents before serving or processing files.

Disk operations use the asyncio default executor. Each request waits for its
own outstanding operation before cleanup, even during cancellation. A blocked
filesystem can delay cancellation. Bound concurrency, header sizes, timeouts
and request size at ingress. Budget disk space, file descriptors, executor
capacity and memory across all workers. This API delivers complete, validated
forms to handlers. File data may occupy temporary storage until the handler
finishes.

## Input and errors

The HTTP form profile follows [RFC 7578](https://www.rfc-editor.org/rfc/rfc7578)
and [multipart boundary syntax](https://www.rfc-editor.org/rfc/rfc2046#section-5.1.1).
Use a 1–70 character boundary, quoting non-token characters. Each part requires
`Content-Disposition: form-data` with a `name`. Submit multiple files as
separate parts with the same name. A missing filename denotes a field.
`filename=""` means no selection. A nonempty filename with zero bytes is a file.

Names and filenames use UTF-8. Fields default to UTF-8 with support for
`_charset_` and explicit part charsets (UTF-8, ASCII, ISO-8859-1 and
Windows-1252). File contents remain binary. Nested multipart, `filename*`,
ambiguous duplicate parameters and encoded transfers such as base64 are
rejected. No automatic extraction, decompression or MIME sniffing occurs.

| Decorator result | Cause |
|---|---|
| 415 | Missing or unsupported request media type, checked before reading |
| 413 | Body, field, file, part count or outer Content-Type limit exceeded |
| 400 | Invalid framing, missing closing delimiter, invalid part headers including parser header limits, bad encoding or mismatched length |

The decorator returns an empty body for these errors. Storage failures,
disconnects and application exceptions propagate. Cleanup attempts every file.
Cleanup failures propagate as an exception group on a successful path and are
logged when an earlier failure is already propagating.

## Verification

```sh
python -m pip install -e '.[test]'
python -m pytest -W error
python -m benchmarks.upload --large-mib 100
```

[The v2 route](https://github.com/wred-asgi/wred-multipart/blob/main/examples/benchmark.py) hashes every byte of exactly one selected
file named `file`. Run it with `weft examples.benchmark:app`.
The benchmark retains Wred's native JSON serialization for its fixed response.
The
[measurement script](https://github.com/wred-asgi/wred-multipart/blob/main/benchmarks/upload.py) checks response digests, times
in-process ASGI calls in 64 KiB fragments and traces Python allocations for a
larger upload. Use `--baseline server` with an alternative importable
`server.app` on `PYTHONPATH` to compare handlers. Set `TMPDIR` to exercise
your deployment's storage. In-process timings exclude sockets and server
framing. Measure production traffic and concurrency on the target hardware.
