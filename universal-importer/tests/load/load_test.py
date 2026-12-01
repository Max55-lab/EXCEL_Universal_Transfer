#!/usr/bin/env python3
"""Small stdlib-only load probe for the Universal Importer HTTP API.

It generates a large CSV in memory, uploads it through /api/upload/stream,
polls /api/jobs/<id> and reads /api/queue from several threads, then prints
latency percentiles and error rates. No third-party packages (and no pytest)
are needed:

    python tests/load/load_test.py --help
    python tests/load/load_test.py --ui-url http://127.0.0.1:5000 --rows 100000 --concurrency 4
"""

from __future__ import annotations

import argparse
import json
import math
import os
import sys
import threading
import time
import uuid
from typing import Dict, List, Tuple
from urllib import error, request

Sample = Tuple[float, int]  # (latency in ms, HTTP status; 0 = network error)


def build_csv(row_count: int, chunk_size: int = 1000) -> bytes:
    """Build a sizeable CSV without writing any file or holding a huge str."""
    buf = bytearray(b"Ime,Kolicina,Cijena,Status\n")
    chunk: List[str] = []
    for index in range(1, row_count + 1):
        chunk.append(f"artikl-{index},{index % 100 + 1},{index % 500}.{index % 100:02d},aktivan\n")
        if len(chunk) >= chunk_size:
            buf.extend("".join(chunk).encode("utf-8"))
            chunk.clear()
    if chunk:
        buf.extend("".join(chunk).encode("utf-8"))
    return bytes(buf)


def multipart_body(csv_data: bytes, batch_size: int) -> Tuple[bytes, str]:
    """Encode the multipart/form-data payload expected by /api/upload/stream."""
    boundary = "----universal-importer-load-" + uuid.uuid4().hex
    body = bytearray()

    def add_field(name: str, value: str) -> None:
        body.extend(f"--{boundary}\r\n".encode("ascii"))
        body.extend(f'Content-Disposition: form-data; name="{name}"\r\n\r\n'.encode("ascii"))
        body.extend(value.encode("utf-8"))
        body.extend(b"\r\n")

    add_field("batch_size", str(batch_size))
    add_field("dedupe_key", "[]")
    body.extend(f"--{boundary}\r\n".encode("ascii"))
    body.extend(b'Content-Disposition: form-data; name="file"; filename="load.csv"\r\n')
    body.extend(b"Content-Type: text/csv\r\n\r\n")
    body.extend(csv_data)
    body.extend(b"\r\n")
    body.extend(f"--{boundary}--\r\n".encode("ascii"))
    return bytes(body), boundary


def call(url: str, data: bytes | None = None, headers: Dict[str, str] | None = None,
         timeout: float = 120.0) -> Tuple[int, float, bytes]:
    """Perform one request and return (status, elapsed_ms, response_body)."""
    method = "POST" if data is not None else "GET"
    req = request.Request(url, data=data, headers=headers or {}, method=method)
    started = time.perf_counter()
    status = 0
    payload = b""
    try:
        with request.urlopen(req, timeout=timeout) as resp:
            status = int(resp.status)
            payload = resp.read()
    except error.HTTPError as exc:
        status = int(exc.code)
        try:
            exc.read()
        except OSError:
            pass
    except Exception as exc:  # URLError, socket timeouts, bad URLs, ...
        print(f"  request failed ({type(exc).__name__}): {exc}", file=sys.stderr)
        status = 0
    elapsed_ms = (time.perf_counter() - started) * 1000.0
    return status, elapsed_ms, payload


class Recorder:
    """Thread-safe collection of (latency, status) samples per endpoint."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self.samples: Dict[str, List[Sample]] = {}

    def add(self, endpoint: str, latency_ms: float, status: int) -> None:
        with self._lock:
            self.samples.setdefault(endpoint, []).append((latency_ms, status))

    def snapshot(self) -> Dict[str, List[Sample]]:
        with self._lock:
            return {key: list(values) for key, values in self.samples.items()}


def percentile(values: List[float], pct: float) -> float:
    """Nearest-rank percentile; values must be non-empty."""
    ordered = sorted(values)
    rank = max(0, math.ceil(pct / 100.0 * len(ordered)) - 1)
    return ordered[min(rank, len(ordered) - 1)]


def report(recorder: Recorder) -> None:
    snapshots = recorder.snapshot()
    all_samples = [sample for values in snapshots.values() for sample in values]
    if all_samples:
        snapshots = {"ALL": all_samples, **snapshots}

    print("\n=== Load test results ===")
    print(f"{'endpoint':26} {'n':>6} {'errors':>7} {'err%':>7} {'429':>5} "
          f"{'p50':>10} {'p95':>10} {'avg':>10} {'min':>9} {'max':>9}")
    print("-" * 106)
    for endpoint, samples in snapshots.items():
        latencies = [latency for latency, _ in samples]
        errors = sum(1 for _, status in samples if status < 200 or status >= 400)
        limited = sum(1 for _, status in samples if status == 429)
        print(f"{endpoint:26} {len(samples):6d} {errors:7d} "
              f"{100.0 * errors / len(samples):6.1f}% {limited:5d} "
              f"{percentile(latencies, 50):9.1f}ms {percentile(latencies, 95):9.1f}ms "
              f"{sum(latencies) / len(latencies):9.1f}ms {min(latencies):8.1f}ms "
              f"{max(latencies):8.1f}ms")
    if not all_samples:
        print("No requests completed. Check UI_URL and that the app is running.")


def worker(index: int, args: argparse.Namespace, upload_body: bytes,
           boundary: str, recorder: Recorder, barrier: threading.Barrier) -> None:
    try:
        barrier.wait()  # release all workers together for a realistic burst
    except threading.BrokenBarrierError:
        pass

    base = args.ui_url.rstrip("/")
    upload_headers = {
        "Content-Type": f"multipart/form-data; boundary={boundary}",
        "Content-Length": str(len(upload_body)),
    }
    json_headers = {"Content-Type": "application/json"}
    queue_url = f"{base}/api/queue?limit={args.queue_limit}"

    for _ in range(args.iterations):
        status, elapsed, payload = call(
            f"{base}/api/upload/stream", upload_body, upload_headers, args.timeout,
        )
        recorder.add("POST /api/upload/stream", elapsed, status)
        if status != 201:
            continue

        try:
            job_id = json.loads(payload.decode("utf-8"))["job_id"]
        except (ValueError, KeyError, UnicodeError) as exc:
            print(f"  worker {index}: cannot read job_id from upload response: {exc}", file=sys.stderr)
            continue

        for _ in range(args.polls):
            status, elapsed, _ = call(
                f"{base}/api/jobs/{job_id}", None, None, args.timeout,
            )
            recorder.add("GET /api/jobs/{id}", elapsed, status)

        status, elapsed, _ = call(queue_url, None, None, args.timeout)
        recorder.add("GET /api/queue", elapsed, status)

        if args.enqueue:
            body = json.dumps({"kind": "noop", "message": f"load-{index}"}).encode("utf-8")
            status, elapsed, _ = call(
                f"{base}/api/queue", body, json_headers, args.timeout,
            )
            recorder.add("POST /api/queue", elapsed, status)


def positive_int(value: str) -> int:
    parsed = int(value)
    if parsed < 1:
        raise argparse.ArgumentTypeError("must be >= 1")
    return parsed


def parse_args(argv: List[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Stdlib-only load probe for /api/upload/stream, /api/jobs/<id> and /api/queue.",
        formatter_class=argparse.ArgumentDefaultsHelpFormatter,
    )
    parser.add_argument(
        "--ui-url", default=os.environ.get("UI_URL", "http://127.0.0.1:5000"),
        help="Base URL of the running app (env: UI_URL).",
    )
    parser.add_argument("--rows", type=positive_int, default=100000,
                        help="CSV data rows generated in memory per upload.")
    parser.add_argument("--concurrency", type=positive_int, default=4,
                        help="Number of worker threads started together.")
    parser.add_argument("--iterations", type=positive_int, default=1,
                        help="Uploads performed by each worker.")
    parser.add_argument("--polls", type=positive_int, default=3,
                        help="GET /api/jobs/<id> calls after each successful upload.")
    parser.add_argument("--batch-size", type=positive_int, default=1000,
                        help="batch_size form field sent to /api/upload/stream.")
    parser.add_argument("--queue-limit", type=positive_int, default=50,
                        help="limit query parameter for GET /api/queue.")
    parser.add_argument("--timeout", type=float, default=120.0,
                        help="Per-request socket timeout in seconds.")
    parser.add_argument("--enqueue", action="store_true",
                        help="Also POST a noop item to /api/queue (rate limited).")
    return parser.parse_args(argv)


def main(argv: List[str] | None = None) -> int:
    args = parse_args(argv)
    if args.timeout <= 0:
        print("--timeout must be > 0", file=sys.stderr)
        return 2

    print(f"Generating {args.rows} CSV rows in memory ...")
    started = time.perf_counter()
    csv_data = build_csv(args.rows)
    upload_body, boundary = multipart_body(csv_data, args.batch_size)
    print(f"CSV: {len(csv_data) / 1024 / 1024:.1f} MiB, "
          f"multipart: {len(upload_body) / 1024 / 1024:.1f} MiB, "
          f"built in {time.perf_counter() - started:.1f}s")
    print(f"Hitting {args.ui_url.rstrip('/')} with {args.concurrency} threads, "
          f"{args.iterations} iteration(s) each")

    recorder = Recorder()
    barrier = threading.Barrier(args.concurrency)
    threads = [
        threading.Thread(
            target=worker,
            args=(index + 1, args, upload_body, boundary, recorder, barrier),
            name=f"load-worker-{index + 1}",
            daemon=True,
        )
        for index in range(args.concurrency)
    ]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()

    report(recorder)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
