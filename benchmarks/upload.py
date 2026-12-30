"""In-process v2 upload timing and a bounded-memory large file check."""

import argparse
import asyncio
import importlib
import json
import statistics
import time
import tracemalloc
from hashlib import sha256

from examples.benchmark import app

PREFIX = (
    b'--benchmark-boundary\r\nContent-Disposition: form-data; name="file"; '
    b'filename="payload.bin"\r\nContent-Type: application/octet-stream\r\n\r\n'
)
SUFFIX = b"\r\n--benchmark-boundary--\r\n"
TYPE = b"multipart/form-data; boundary=benchmark-boundary"
BLOCK = 64 * 1024


def sample(kib, token):
    file = b"abcd" * (kib * 256)
    if kib != 4:
        file = f"{token:06d}".encode() * 5 + file[30:]
    body = PREFIX + file + SUFFIX
    chunks = tuple(body[i : i + BLOCK] for i in range(0, len(body), BLOCK))
    return chunks, {
        "first_byte": file[0],
        "last_byte": file[-1],
        "checksum": sha256(file).hexdigest(),
    }


async def call(application, chunks):
    scope = {
        "type": "http",
        "method": "POST",
        "path": "/upload",
        "headers": [(b"content-type", TYPE)],
    }
    messages = iter(chunks)
    remaining = len(chunks)
    response = []

    async def receive():
        nonlocal remaining
        remaining -= 1
        return {
            "type": "http.request",
            "body": next(messages),
            "more_body": bool(remaining),
        }

    async def send(message):
        response.append(message)

    await application(scope, receive, send)
    assert response[0]["status"] == 200 and remaining == 0
    return response[1]["body"]


async def measure(application, kib, rounds):
    samples = [sample(kib, 100000 + i) for i in range(8)]
    for chunks, expected in samples:
        assert json.loads(await call(application, chunks)) == expected
    times = []
    for _ in range(rounds):
        start = time.perf_counter_ns()
        for _ in range(5):
            for chunks, _ in samples:
                await call(application, chunks)
        times.append((time.perf_counter_ns() - start) / (5 * len(samples) * 1000))
    return statistics.median(times)


async def large(mib):
    # Repeat references to a single transport block. No file-sized test fixture.
    block = bytes(range(256)) * (BLOCK // 256)
    chunks = [PREFIX, *([block] * (mib * 16)), SUFFIX]
    digest = sha256()
    for chunk in chunks[1:-1]:
        digest.update(chunk)
    tracemalloc.start()
    start = time.perf_counter()
    result = await call(app, chunks)
    seconds = time.perf_counter() - start
    peak = tracemalloc.get_traced_memory()[1]
    tracemalloc.stop()
    assert json.loads(result) == {
        "first_byte": 0,
        "last_byte": 255,
        "checksum": digest.hexdigest(),
    }
    print(
        f"{mib} MiB upload, {seconds:.3f} s, peak traced Python allocations {peak / 1024**2:.2f} MiB"
    )


async def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--baseline", help="Importable module containing a v2 ASGI app named app"
    )
    parser.add_argument("--rounds", type=int, default=7)
    parser.add_argument(
        "--large-mib", type=int, choices=range(1, 128), metavar="1-127", default=64
    )
    options = parser.parse_args()
    baseline = (
        importlib.import_module(options.baseline).app if options.baseline else None
    )
    for kib in (4, 256):
        current = await measure(app, kib, options.rounds)
        result = f"{kib} KiB median {current:.1f} us/request"
        if baseline:
            previous = await measure(baseline, kib, options.rounds)
            result += f", baseline {previous:.1f} us/request, {previous / current:.2f}x"
        print(result)
    await large(options.large_mib)


if __name__ == "__main__":
    asyncio.run(main())
