"""Exact whole-reel optimization: overlap union, per-station caps, tier frontier."""
import itertools
import random
import unittest

from service.domain import reel_retention as rr
from service.errors import ServiceError
from tests.review_support import ReviewWorkbench, PLAN_ID


def brute_force(reels, atoms, caps, budget):
    best_key = None
    best = None
    for size in range(len(reels) + 1):
        for combo in itertools.combinations(range(len(reels)), size):
            cost = sum(reels[i]["size_mb"] for i in combo)
            if cost > budget:
                continue
            mask = 0
            for i in combo:
                mask |= reels[i]["mask"]
            value, _ = rr.mask_value(mask, atoms, caps)
            ids = tuple(sorted(reels[i]["reel_id"] for i in combo))
            key = (-value, cost, ids)
            if best_key is None or key < best_key:
                best_key, best = key, (value, cost, ids)
    return best


class OptimizerGeometryTests(unittest.TestCase):
    def test_overlapping_reels_count_union_once(self):
        gaps = [{"site": "S1", "start_at": 0, "end_at": 100}]
        reels = [
            {"reel_id": "A", "size_mb": 10, "covers": [{"site": "S1", "start_at": 0, "end_at": 100}]},
            {"reel_id": "B", "size_mb": 10, "covers": [{"site": "S1", "start_at": 0, "end_at": 100}]},
        ]
        atoms = rr.build_atoms(gaps, reels)
        caps = {"S1": 1000}
        self.assertEqual(rr.mask_value(reels[0]["mask"], atoms, caps)[0], 100)
        self.assertEqual(rr.mask_value(reels[0]["mask"] | reels[1]["mask"], atoms, caps)[0], 100)
        choice = rr.optimize_budget(reels, atoms, caps, 100)
        # Duplicate coverage adds no credited seconds; the min-cost tie-break
        # keeps one reel (lexicographic id decides the equal-cost tie).
        self.assertEqual(choice["ids"], ("A",))
        self.assertEqual((choice["value"], choice["cost"]), (100, 10))
        cheap = rr.optimize_budget(reels, atoms, caps, 10)
        self.assertEqual(cheap["value"], 100)
        self.assertEqual(cheap["cost"], 10)
        self.assertIn(cheap["ids"], (("A",), ("B",)))

    def test_station_cap_limits_credited_seconds(self):
        gaps = [{"site": "S1", "start_at": 0, "end_at": 1000}]
        reels = [{"reel_id": "A", "size_mb": 10, "covers": [{"site": "S1", "start_at": 0, "end_at": 1000}]}]
        atoms = rr.build_atoms(gaps, reels)
        choice = rr.optimize_budget(reels, atoms, {"S1": 400}, 100)
        self.assertEqual(choice["value"], 400)

    def test_solver_matches_brute_force_on_random_instances(self):
        rng = random.Random(20261209)
        for trial in range(60):
            sites = [f"S{i}" for i in range(rng.randint(1, 4))]
            timeline = 200
            gaps = []
            for site in sites:
                for _ in range(rng.randint(1, 3)):
                    start = rng.randrange(0, timeline - 20, 10)
                    end = min(timeline, start + rng.choice([20, 40, 60, 100]))
                    gaps.append({"site": site, "start_at": start, "end_at": end})
            reels = []
            for i in range(rng.randint(1, 10)):
                site = rng.choice(sites)
                start = rng.randrange(0, timeline - 10, 10)
                end = min(timeline, start + rng.choice([10, 20, 40, 80, 160]))
                reels.append({"reel_id": f"R{i:02d}", "size_mb": rng.choice([1, 5, 10, 20, 50]),
                              "covers": [{"site": site, "start_at": start, "end_at": end}]})
            caps = {site: rng.choice([0, 10, 30, 60, 100, 1000]) for site in sites}
            atoms = rr.build_atoms(gaps, reels)
            for budget in (0, 5, 15, 30, 100):
                got = rr.optimize_budget(reels, atoms, caps, budget)
                expected = brute_force(reels, atoms, caps, budget)
                self.assertEqual((got["value"], got["cost"], got["ids"]), expected,
                                 msg=f"trial {trial} budget {budget}: {got} vs {expected}")


class CanonicalPlanTests(ReviewWorkbench):
    def test_tier_frontier_and_recommended_selection(self):
        result = self.play_through("plan-video-reel-retention")
        self.assertEqual(result["plan_id"], PLAN_ID)
        self.assertEqual(result["total_gap_seconds"], 18000)
        self.assertEqual(result["cap_total_seconds"], 12600)
        self.assertEqual(result["max_recovered_seconds"], 12600)
        self.assertEqual(result["selected_reel_ids"], ["R02", "R05", "R07", "R08"])
        self.assertEqual((result["used_mb"], result["free_mb"]), (264, 216))
        self.assertEqual([row["budget_mb"] for row in result["tier_table"]], [128, 192, 256, 384, 480])
        self.assertEqual([row["max_recovered_seconds"] for row in result["tier_table"]],
                         [6000, 8400, 12000, 12600, 12600])
        self.assertEqual([row["selected_reel_ids"] for row in result["tier_table"]],
                         [["R02", "R05"], ["R02", "R07"], ["R02", "R05", "R07", "R10"],
                          ["R02", "R05", "R07", "R08"], ["R02", "R05", "R07", "R08"]])
        stations = {row["site"]: row for row in result["recommended"]["per_station"]}
        self.assertEqual([stations[s]["credited_seconds"] for s in
                          ("S1-hekou", "S2-shanqiao", "S3-zhuhai", "S4-dengta")],
                         [3600, 2400, 4800, 1800])
        # Every dropped reel is accounted with a marginal contribution.
        account = {entry["reel_id"]: entry for entry in result["cost_account"]}
        self.assertEqual(len(account), 10)
        self.assertTrue(all(entry["kept"] for entry in account.values() if entry["reel_id"] in
                            {"R02", "R05", "R07", "R08"}))
        # Attributed contributions of the kept reels telescope to the plan total.
        self.assertEqual(sum(entry["contribution_seconds"] for entry in account.values()), 12600)
        self.assertEqual({account[rid]["contribution_seconds"] for rid in ("R02", "R05", "R07", "R08")},
                         {3600, 2400, 4800, 1800})
        # R01 is fully redundant once R02 (plus the station cap) is kept.
        self.assertEqual(account["R01"]["redundancy_marginal_seconds"], 0)
        self.assertTrue(result["cost_notes"])
        self.assertTrue(result["tier_deltas"])

    def test_plan_is_persisted_and_replayable_and_conflicts(self):
        self.play_through("plan-video-reel-retention")
        fetched = self.dispatch("get-video-reel-plan", {"plan_id": PLAN_ID})
        self.assertEqual(fetched["max_recovered_seconds"], 12600)
        listing = self.dispatch("list-video-reel-plans", {"limit": 10})
        self.assertEqual([p["plan_id"] for p in listing["plans"]], [PLAN_ID])
        # Same input returns the stored decision.
        again = self.dispatch("plan-video-reel-retention")
        self.assertEqual(again["tier_table"], fetched["tier_table"])
        # Same plan id, different payload -> 409.
        data = self.step("plan-video-reel-retention").data
        with self.assertRaises(ServiceError) as caught:
            self.app.dispatch("plan-video-reel-retention",
                              {**data, "capacity_mb": 100})[0]
        self.assertEqual(caught.exception.code, "plan_conflict")
        with self.assertRaises(ServiceError) as missing:
            self.dispatch("get-video-reel-plan", {"plan_id": "nope"})
        self.assertEqual(missing.exception.code, "plan_unknown")

    def test_standalone_explicit_gaps_plan(self):
        data = {
            "plan_id": "standalone",
            "capacity_mb": 10,
            "stations": [{"site": "S9", "gap_cap_seconds": 50}],
            "gaps": [{"site": "S9", "start_at": 0, "end_at": 100}],
            "reels": [{"reel_id": "V1", "size_mb": 10,
                       "covers": [{"site": "S9", "start_at": 0, "end_at": 100}]}],
        }
        result = self.app.dispatch("plan-video-reel-retention", data)[0]
        self.assertEqual(result["max_recovered_seconds"], 50)
        self.assertEqual(result["selected_reel_ids"], ["V1"])

    def test_input_contract_rejects_ambiguous_or_bad_data(self):
        base = {"capacity_mb": 10,
                "reels": [{"reel_id": "V1", "size_mb": 1,
                           "covers": [{"site": "S9", "start_at": 0, "end_at": 10}]}]}
        with self.assertRaises(ServiceError):
            self.app.dispatch("plan-video-reel-retention", {**base})[0]  # no demand
        with self.assertRaises(ServiceError):
            self.app.dispatch("plan-video-reel-retention",
                              {**base, "gaps": [{"site": "S9", "start_at": 0, "end_at": 10}],
                               "stream": "x"})[0]
        with self.assertRaises(ServiceError):
            self.app.dispatch("plan-video-reel-retention",
                              {**base, "gaps": [{"site": "S9", "start_at": 0, "end_at": 10}],
                               "reels": [{"reel_id": "V1", "size_mb": 1,
                                          "covers": [{"site": "S9", "start_at": 0, "end_at": 10}]},
                                         {"reel_id": "V1", "size_mb": 2,
                                          "covers": [{"site": "S9", "start_at": 0, "end_at": 10}]}]})[0]


if __name__ == "__main__":
    unittest.main()
