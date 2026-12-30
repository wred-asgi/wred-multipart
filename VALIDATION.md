# Local validation of wred-multipart 0.1.0

Run on December 29, 2026, using Linux and python-multipart 0.0.37.

## Correctness

- Built a source archive and wheel with `uv build`. Installed the wheel away
  from the source tree. Ran `pytest -W error` on the tests from the archive.
  All 75 tests passed in each combination of Python 3.11.11, 3.12.9, 3.13.2
  and 3.14.4 with Wred 0.14 and 0.15. Each environment passed `uv pip check`.
- Checked both orders of multipart and wred-pydantic path validation with
  wred-middleware cleanup in a separate app on Python 3.14 and Wred 0.15.
- Substituted [the example route](examples/benchmark.py) for the email-based
  upload handler in a temporary copy of the Wred benchmark. Kept all other
  routes unchanged. All 366 Cucumber v2 scenarios and 1,561 steps passed
  against Weft 0.3.0 on Python 3.14.4 with the Wred 0.15 and extension wheels.

## HTTP performance

The local client used the benchmark repository's 256 KiB upload workload,
one client thread and eight connections against one Weft worker. Each run
lasted five seconds. The order was original, extension, extension, original,
original, extension. The client reported no socket or HTTP errors.

| Handler | Requests/s by run | Median requests/s | Median of run p99 latencies |
|---|---|---:|---:|
| Email parser | 211.74, 209.17, 206.19 | 209.17 | 48.30 ms |
| wred-multipart | 828.79, 815.33, 846.16 | 828.79 | 10.48 ms |

For each handler, start the app with
`weft --protocol asgi --host 127.0.0.1 --port 31681 --workers 1 --log-level critical server:app`.
Run the client from the web-frameworks repository root.

```sh
wrk -t1 -c8 -d5s --latency -s .load_scripts/upload.lua http://127.0.0.1:31681/upload -- "$PWD"
```

## Large uploads

A separate worker received two 100 MiB files generated in 64 KiB blocks.
The first used chunked transfer and the second supplied Content-Length.
Both returned 200 with the expected SHA-256 and byte samples. The worker's
Linux VmHWM rose from 30,484 KiB at startup to 33,892 KiB after both requests.
The extension used its default 1 MiB shared file budget, a disk-backed
`TMPDIR=/var/tmp` and Weft's `--max-body 136314880`. Resident memory excludes
filesystem cache and does not measure total host memory usage.

These short loopback runs measure one machine. Sustained load, slow clients,
disk capacity and production concurrency require deployment-specific checks.
The [dependency warning](README.md#deployment-note) also applies to this build.
