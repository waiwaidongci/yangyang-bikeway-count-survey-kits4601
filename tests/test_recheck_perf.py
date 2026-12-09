"""Five concurrent readers must see p95 recheck-order latency under 130 ms."""
from concurrent.futures import ThreadPoolExecutor
from http.client import HTTPConnection
import json
import math
from pathlib import Path
from tempfile import TemporaryDirectory
import threading
import time
import unittest

from service.application import Application
from service.domain.workflow import ACTIONS, REPLAY_ACTIONS, configure
from service.http_api import ApiServer
from service.scenario import play
from tests.review_support import REVIEW_SCENARIO, PLAN_ID


def percentile(values, fraction):
    ordered = sorted(values)
    index = max(0, math.ceil(fraction * len(ordered)) - 1)
    return ordered[index] * 1000.0  # seconds -> milliseconds


class RecheckConcurrencyTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.directory = TemporaryDirectory()
        cls.addClassCleanup(cls.directory.cleanup)
        cls.path = Path(cls.directory.name) / "perf.sqlite3"
        cls.app = Application(cls.path, configure, ACTIONS, REPLAY_ACTIONS)
        played = play(cls.app, REVIEW_SCENARIO)
        assert played["passed"] == len(REVIEW_SCENARIO)
        cls.api = ApiServer(("127.0.0.1", 0), cls.app)
        cls.addClassCleanup(cls.api.server_close)
        cls.worker = threading.Thread(target=cls.api.serve_forever,
                                      kwargs={"poll_interval": 0.02}, daemon=True)
        cls.worker.start()
        cls.addClassCleanup(cls.worker.join, 2)
        cls.addClassCleanup(cls.api.shutdown)
        cls.port = cls.api.server_address[1]

    def http_get(self, path):
        conn = HTTPConnection("127.0.0.1", self.port, timeout=5)
        start = time.perf_counter()
        try:
            conn.request("GET", path)
            response = conn.getresponse()
            body = response.read()
            elapsed = time.perf_counter() - start
            self.assertEqual(response.status, 200, body.decode())
            return elapsed
        finally:
            conn.close()

    def http_json(self, path):
        conn = HTTPConnection("127.0.0.1", self.port, timeout=5)
        try:
            conn.request("GET", path)
            response = conn.getresponse()
            body = response.read()
            return response.status, json.loads(body)
        finally:
            conn.close()

    def test_recheck_route_contract_and_validation(self):
        status, payload = self.http_json(f"/v1/recheck-orders?plan_id={PLAN_ID}")
        self.assertEqual(status, 200)
        self.assertEqual(payload["count"], 2)
        self.assertEqual({order["station"] for order in payload["orders"]},
                         {"S2-shanqiao", "S4-dengta"})
        status, error = self.http_json("/v1/recheck-orders?limit=9999")
        self.assertEqual((status, error["error"]["code"]), (400, "invalid_limit"))
        status, error = self.http_json("/v1/recheck-orders?station=bad%20station")
        self.assertEqual((status, error["error"]["code"]), (400, "invalid_query"))
        status, payload = self.http_json("/v1/recheck-orders?plan_id=does-not-exist")
        self.assertEqual(status, 200)
        self.assertEqual(payload["orders"], [])

    def load_http(self, path, workers=5, per_worker=50, warmup=20):
        for _ in range(warmup):
            self.http_get(path)
        with ThreadPoolExecutor(max_workers=workers) as pool:
            latencies = list(pool.map(lambda _: self.http_get(path), range(workers * per_worker)))
        return latencies

    def test_five_concurrent_http_reads_p95_within_130ms(self):
        path = f"/v1/recheck-orders?plan_id={PLAN_ID}"
        latencies = self.load_http(path)
        p95 = percentile(latencies, 0.95)
        p50 = percentile(latencies, 0.50)
        print(f"\n[perf-http canonical] n={len(latencies)} workers=5 p50={p50:.2f}ms p95={p95:.2f}ms "
              f"max={max(latencies) * 1000:.2f}ms")
        self.assertLess(p95, 130.0, f"p95 {p95:.2f}ms exceeds 130ms")

    def test_five_concurrent_action_dispatch_p95_within_130ms(self):
        def one(_):
            start = time.perf_counter()
            result, _ = self.app.dispatch("list-recheck-orders", {"plan_id": PLAN_ID, "limit": 100})
            elapsed = time.perf_counter() - start
            self.assertEqual(result["count"], 2)
            return elapsed

        for _ in range(10):
            one(0)
        with ThreadPoolExecutor(max_workers=5) as pool:
            latencies = list(pool.map(one, range(200)))
        p95 = percentile(latencies, 0.95)
        print(f"\n[perf-action canonical] n={len(latencies)} workers=5 p95={p95:.2f}ms "
              f"max={max(latencies) * 1000:.2f}ms")
        self.assertLess(p95, 130.0, f"p95 {p95:.2f}ms exceeds 130ms")

    def test_large_snapshot_240_orders_still_meets_sla_under_five_users(self):
        gaps, reels = [], []
        for i in range(240):
            site = f"S{i % 12:02d}"
            gaps.append({"site": site, "start_at": i * 100, "end_at": i * 100 + 60})
        for reel_index in range(10):
            covers = []
            for offset in range(24):
                i = reel_index * 24 + offset
                covers.append({"site": f"S{i % 12:02d}", "start_at": i * 100, "end_at": i * 100 + 60})
            reels.append({"reel_id": f"ST{reel_index:02d}", "size_mb": 1, "covers": covers})
        plan = self.app.dispatch("plan-video-reel-retention",
                                 {"plan_id": "stress-plan", "capacity_mb": 1000,
                                  "gaps": gaps, "reels": reels})[0]
        self.assertEqual(plan["max_recovered_seconds"], 14400)
        generated = self.app.dispatch("generate-recheck-orders", {"plan_id": "stress-plan"})[0]
        self.assertEqual(generated["order_count"], 240)
        latencies = self.load_http("/v1/recheck-orders?plan_id=stress-plan",
                                    workers=5, per_worker=40, warmup=10)
        p95 = percentile(latencies, 0.95)
        print(f"\n[perf-http 240 orders] n={len(latencies)} workers=5 p95={p95:.2f}ms "
              f"max={max(latencies) * 1000:.2f}ms")
        self.assertLess(p95, 130.0, f"p95 {p95:.2f}ms exceeds 130ms")


if __name__ == "__main__":
    unittest.main()
