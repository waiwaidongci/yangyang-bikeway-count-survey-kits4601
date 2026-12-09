#!/usr/bin/env python3
"""Load-test the recheck-order query path with five concurrent readers.

Seeds the canonical review scenario (and an optional 240-order snapshot),
starts the real ThreadingHTTPServer on an ephemeral port, and reports
p50/p95/p99 latency plus the 130 ms p95 acceptance criterion.

Usage:
    python3 tools/bench_recheck.py [--users 5] [--requests 300] [--stress]
"""
import argparse
import math
import statistics
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from http.client import HTTPConnection
from pathlib import Path
from tempfile import TemporaryDirectory

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from service.application import Application  # noqa: E402
from service.domain.workflow import ACTIONS, REPLAY_ACTIONS, configure  # noqa: E402
from service.http_api import ApiServer  # noqa: E402
from service.scenario import load_steps, play  # noqa: E402

SCENARIO = ROOT / "fixtures" / "review_scenario.json"


def percentile_ms(values_seconds, fraction):
    ordered = sorted(values_seconds)
    index = max(0, math.ceil(fraction * len(ordered)) - 1)
    return ordered[index] * 1000.0


def run_load(port, path, users, total, warmup):
    def one(_):
        conn = HTTPConnection("127.0.0.1", port, timeout=5)
        start = time.perf_counter()
        try:
            conn.request("GET", path)
            response = conn.getresponse()
            body = response.read()
            if response.status != 200:
                raise RuntimeError(f"HTTP {response.status}: {body[:200]!r}")
            return time.perf_counter() - start
        finally:
            conn.close()

    for _ in range(warmup):
        one(0)
    with ThreadPoolExecutor(max_workers=users) as pool:
        latencies = list(pool.map(one, range(total)))
    return latencies


def seed_stress(app):
    gaps, reels = [], []
    for i in range(240):
        site = f"S{i % 12:02d}"
        gaps.append({"site": site, "start_at": i * 100, "end_at": i * 100 + 60})
    for reel_index in range(10):
        covers = [{"site": f"S{(reel_index * 24 + k) % 12:02d}",
                   "start_at": (reel_index * 24 + k) * 100,
                   "end_at": (reel_index * 24 + k) * 100 + 60} for k in range(24)]
        reels.append({"reel_id": f"ST{reel_index:02d}", "size_mb": 1, "covers": covers})
    plan = app.dispatch("plan-video-reel-retention",
                       {"plan_id": "stress-plan", "capacity_mb": 1000,
                        "gaps": gaps, "reels": reels})[0]
    generated = app.dispatch("generate-recheck-orders", {"plan_id": "stress-plan"})[0]
    assert plan["max_recovered_seconds"] == 14400
    assert generated["order_count"] == 240
    return generated["order_count"]


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--users", type=int, default=5)
    parser.add_argument("--requests", type=int, default=300)
    parser.add_argument("--stress", action="store_true", help="also benchmark a 240-order snapshot")
    args = parser.parse_args(argv)

    with TemporaryDirectory(prefix="recheck-bench-") as directory:
        db_path = Path(directory) / "bench.sqlite3"
        app = Application(db_path, configure, ACTIONS, REPLAY_ACTIONS)
        played = play(app, load_steps(SCENARIO))
        assert played["passed"] == len(load_steps(SCENARIO))
        stress_orders = seed_stress(app) if args.stress else None

        server = ApiServer(("127.0.0.1", 0), app)
        thread = threading.Thread(target=server.serve_forever,
                                  kwargs={"poll_interval": 0.02}, daemon=True)
        thread.start()
        try:
            port = server.server_address[1]
            scenarios = [("canonical-2-orders",
                         "/v1/recheck-orders?plan_id=retention-20261209")]
            if stress_orders:
                scenarios.append((f"stress-{stress_orders}-orders",
                                  "/v1/recheck-orders?plan_id=stress-plan"))
            ok = True
            for name, path in scenarios:
                latencies = run_load(port, path, args.users, args.requests, warmup=20)
                p50 = statistics.median(latencies) * 1000
                p95 = percentile_ms(latencies, 0.95)
                p99 = percentile_ms(latencies, 0.99)
                maximum = max(latencies) * 1000
                passed = p95 < 130.0
                ok &= passed
                print(f"[{name}] users={args.users} n={len(latencies)} "
                      f"p50={p50:6.2f}ms p95={p95:6.2f}ms p99={p99:6.2f}ms max={maximum:7.2f}ms "
                      f"SLA(p95<130ms)={'PASS' if passed else 'FAIL'}")
            return 0 if ok else 1
        finally:
            server.shutdown()
            thread.join(timeout=2)
            server.server_close()


if __name__ == "__main__":
    raise SystemExit(main())
