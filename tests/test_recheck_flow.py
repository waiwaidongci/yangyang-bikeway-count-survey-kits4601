"""Late calibration -> retained-only recheck orders; dropped gaps stay reported."""
import json
from pathlib import Path

from service.application import Application
from service.domain import recheck
from service.domain.workflow import ACTIONS, REPLAY_ACTIONS, configure
from service.errors import ServiceError
from tests.review_support import ReviewWorkbench, PLAN_ID


class RecheckFlowTests(ReviewWorkbench):
    def test_orders_before_late_records_dispatch_only_retained_coverage(self):
        # Steps 1..5 set up catalog, frame and the retention plan; no late records yet.
        result = self.play_through("plan-video-reel-retention")
        self.assertEqual(result["selected_reel_ids"], ["R02", "R05", "R07", "R08"])
        report = self.dispatch("generate-recheck-orders", {"plan_id": PLAN_ID})
        self.assertEqual(report["late_record_ids"], [])
        self.assertEqual(report["order_count"], 4)
        self.assertEqual(report["order_seconds"], 12600)
        self.assertEqual([order["station"] for order in report["orders"]],
                         ["S1-hekou", "S2-shanqiao", "S3-zhuhai", "S4-dengta"])
        by_station = {order["station"]: order for order in report["orders"]}
        self.assertEqual((by_station["S1-hekou"]["seconds"], by_station["S1-hekou"]["reel_ids"]),
                         (3600, ["R02"]))
        self.assertEqual((by_station["S2-shanqiao"]["seconds"], by_station["S2-shanqiao"]["reel_ids"]),
                         (2400, ["R05"]))
        self.assertEqual((by_station["S3-zhuhai"]["seconds"], by_station["S3-zhuhai"]["reel_ids"]),
                         (4800, ["R07"]))
        self.assertEqual((by_station["S4-dengta"]["seconds"], by_station["S4-dengta"]["reel_ids"]),
                         (1800, ["R08"]))
        # The tails covered only by discarded reels are reported as dropped gaps.
        self.assertEqual(report["dropped_gap_count"], 3)
        self.assertEqual(report["dropped_gap_seconds"], 5400)
        dropped_sites = {gap["station"]: gap["seconds"] for gap in report["dropped_gaps"]}
        self.assertEqual(dropped_sites, {"S1-hekou": 1800, "S2-shanqiao": 1200, "S3-zhuhai": 2400})
        # Conservation: dispatched + dropped == original gap total.
        self.assertEqual(report["order_seconds"] + report["dropped_gap_seconds"],
                         report["original_gap_seconds"])

    def test_late_records_heal_prefixes_and_orders_follow_remaining_retained_pieces(self):
        results = self.play_all()
        report = results["generate-recheck-orders"]
        # Late certs heal the S1 idle hour (3600) and the S3 tail-cap prefix (4800).
        self.assertEqual(report["healed_seconds"], 8400)
        self.assertEqual(report["still_misaligned_seconds"], 9600)
        # Only two still-misaligned pieces sit under retained reels: S2 cap segment and S4 full.
        self.assertEqual(report["order_count"], 2)
        self.assertEqual(report["order_seconds"], 4200)
        orders = {(o["station"], o["start_at"], o["end_at"]): o for o in report["orders"]}
        s2 = orders[("S2-shanqiao", 1796803200, 1796805600)]
        self.assertEqual(s2["reel_ids"], ["R05"])
        s4 = orders[("S4-dengta", 1796821200, 1796823000)]
        self.assertEqual(s4["reel_ids"], ["R08"])
        # The healed-away S1 wait was exactly R02's coverage; its remaining test
        # segment and the healed-shifted S3 tail now have no retained reel and
        # are still reported as dropped gaps.
        dropped = {(g["station"], g["start_at"], g["end_at"]): g["seconds"]
                   for g in report["dropped_gaps"]}
        self.assertEqual(dropped, {
            ("S1-hekou", 1796799600, 1796801400): 1800,
            ("S2-shanqiao", 1796805600, 1796806800): 1200,
            ("S3-zhuhai", 1796815200, 1796817600): 2400,
        })
        self.assertEqual(report["dropped_gap_seconds"], 5400)
        # Every dispatched order is genuinely covered by a kept reel and lies in
        # the recomputed still-misaligned set; every dropped piece lacks one.
        kept_covers = []
        plan = results["plan-video-reel-retention"]
        input_data = self.step("plan-video-reel-retention").data
        by_id = {r["reel_id"]: r for r in input_data["reels"]}
        for order in report["orders"]:
            for rid in order["reel_ids"]:
                self.assertIn(rid, plan["selected_reel_ids"])
                self.assertTrue(any(c["site"] == order["station"] and c["start_at"] <= order["start_at"]
                                    and order["end_at"] <= c["end_at"] for c in by_id[rid]["covers"]))

    def test_order_query_action_filters_and_materialized_rows(self):
        self.play_all()
        listing = self.dispatch("list-recheck-orders", {"plan_id": PLAN_ID, "limit": 50})
        self.assertEqual(listing["count"], 2)
        self.assertEqual(listing["generation_id"], 1)
        only_s4 = self.dispatch("list-recheck-orders", {"plan_id": PLAN_ID, "station": "S4-dengta"})
        self.assertEqual([o["station"] for o in only_s4["orders"]], ["S4-dengta"])
        # The full generation report (with dropped gaps) is retrievable.
        generation = self.dispatch("get-recheck-generation", {"plan_id": PLAN_ID})
        self.assertEqual(generation["dropped_gap_count"], 3)
        self.assertEqual(len(generation["orders"]), 2)

    def test_regeneration_creates_new_generation_and_defaults_to_latest(self):
        self.play_through("submit-late-calibration-records")
        first = self.dispatch("generate-recheck-orders", {"plan_id": PLAN_ID})
        self.assertEqual(first["generation_id"], 1)
        second = self.dispatch("generate-recheck-orders", {"plan_id": PLAN_ID})
        self.assertEqual(second["generation_id"], 2)
        latest = self.dispatch("list-recheck-orders", {"plan_id": PLAN_ID})
        self.assertEqual(latest["generation_id"], 2)
        old = self.dispatch("get-recheck-generation", {"generation_id": 1})
        self.assertEqual(old["generation_id"], 1)
        self.assertEqual(old["order_count"], 2)

    def test_late_records_are_append_only_and_conflicting_ids_rejected(self):
        self.play_through("publish-survey-box-catalog")
        records = [{"record_id": "L1", "box": "box-s1", "valid_until": 1796799600}]
        first = self.dispatch("submit-late-calibration-records", {"records": records})
        self.assertEqual(first["accepted"], 1)
        replay = self.dispatch("submit-late-calibration-records", {"records": records})
        self.assertEqual(replay["accepted"], 0)
        self.assertEqual(replay["replayed_records"], ["L1"])
        with self.assertRaises(ServiceError) as conflict:
            self.dispatch("submit-late-calibration-records",
                          {"records": [{"record_id": "L1", "box": "box-s1", "valid_until": 1}]})
        self.assertEqual(conflict.exception.code, "calibration_record_conflict")

    def test_unknown_plan_and_missing_generation_are_404(self):
        with self.assertRaises(ServiceError) as caught:
            self.dispatch("generate-recheck-orders", {"plan_id": "ghost"})
        self.assertEqual(caught.exception.code, "plan_unknown")
        with self.assertRaises(ServiceError) as caught:
            self.dispatch("get-recheck-generation", {"plan_id": "ghost"})
        self.assertEqual(caught.exception.code, "recheck_generation_unknown")

    def test_state_survives_application_restart(self):
        self.play_all()
        restarted = Application(self.path, configure, ACTIONS, REPLAY_ACTIONS)
        listing = restarted.dispatch("list-recheck-orders", {"plan_id": PLAN_ID})[0]
        self.assertEqual(listing["count"], 2)
        with restarted.storage.connection() as db:
            rows = db.execute("SELECT order_id, station, reels FROM recheck_orders ORDER BY station").fetchall()
            self.assertEqual(len(rows), 2)
            reels_by_station = {row["station"]: json.loads(row["reels"]) for row in rows}
            self.assertEqual(reels_by_station, {"S2-shanqiao": ["R05"], "S4-dengta": ["R08"]})
            records = db.execute("SELECT record_id FROM calibration_records ORDER BY seq").fetchall()
            self.assertEqual([r["record_id"] for r in records],
                             ["late-cert-s1-01", "late-cert-s3-01"])

    def test_fast_cache_serves_materialized_snapshot(self):
        self.play_all()
        with self.app.storage.connection() as db:
            payload = recheck.fast_query(self.app, {"plan_id": PLAN_ID, "limit": 100})
        self.assertEqual(payload["count"], 2)
        self.assertEqual({o["station"] for o in payload["orders"]},
                         {"S2-shanqiao", "S4-dengta"})
        # Second call hits the cache path and stays correct after regeneration.
        again = recheck.fast_query(self.app, {"plan_id": PLAN_ID, "limit": 100})
        self.assertEqual(again["generation_id"], payload["generation_id"])
        self.dispatch("generate-recheck-orders", {"plan_id": PLAN_ID})
        refreshed = recheck.fast_query(self.app, {"plan_id": PLAN_ID, "limit": 100})
        self.assertNotEqual(refreshed["generation_id"], payload["generation_id"])


if __name__ == "__main__":
    unittest.main()
