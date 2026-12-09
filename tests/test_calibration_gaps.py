"""Actual per-station misalignment seconds, including the expired-before-start wait."""
import unittest

from service.domain import calibration_gaps as cg
from service.domain import counter_kits as ck


def box(expiry, fid="b1", channel="ch-1"):
    return {"id": fid, "channels": [channel], "firmware": "stable", "tested_until": expiry,
            "battery": 90, "frames_per_minute": 120, "hub": "hub-a"}


def count_row(event, site, start, end, bid="b1", channel="ch-1", frames=100):
    return {"event": event, "box": bid, "channel": channel, "activity": "count",
            "site": site, "start_at": start, "end_at": end, "frames": frames}


class IntervalMathTests(unittest.TestCase):
    def test_idle_hour_between_expiry_and_test_start_is_inside_gap(self):
        # Calibration expired at 600; the team idled 3600s until 4200; test ran 1800s.
        gap, wait = cg.row_misalignment(count_row("e1", "S1", 4200, 6000), 600)
        self.assertEqual(gap, (600, 6000))
        self.assertEqual(wait, (600, 4200))
        self.assertEqual(gap[1] - gap[0], 5400)
        self.assertEqual(wait[1] - wait[0], 3600)

    def test_expiry_during_run_counts_only_tail(self):
        gap, wait = cg.row_misalignment(count_row("e1", "S1", 1000, 5000), 3000)
        self.assertEqual(gap, (3000, 5000))
        self.assertIsNone(wait)

    def test_valid_calibration_yields_no_gap(self):
        self.assertEqual(cg.row_misalignment(count_row("e1", "S1", 100, 200), 300), (None, None))

    def test_merge_unions_overlapping_and_touches(self):
        self.assertEqual(cg.merge_intervals([(0, 10), (5, 15), (15, 20)]), [(0, 20)])
        self.assertEqual(cg.merge_intervals([(0, 5), (6, 10)]), [(0, 5), (6, 10)])
        self.assertEqual(cg.interval_seconds([(0, 10), (5, 15)]), 15)

    def test_subtract_and_intersect(self):
        self.assertEqual(cg.subtract_intervals((0, 100), [(20, 40), (60, 80)]),
                         [(0, 20), (40, 60), (80, 100)])
        self.assertEqual(cg.intersect_length((10, 90), cg.merge_intervals([(0, 30), (50, 100)])), 60)


class StationRollupTests(unittest.TestCase):
    def test_station_seconds_merge_rows_without_double_count(self):
        rows = [
            count_row("e1", "S1", 4200, 6000),
            count_row("e2", "S1", 5000, 7000),
        ]
        report = cg.station_misalignment(rows, {"b1": 600})
        info = report["S1"]
        # Union of [600,6000) and [600,7000) = [600,7000) = 6400s.
        self.assertEqual(info["seconds"], 6400)
        self.assertEqual(info["idle_wait_seconds"], 3600)
        self.assertEqual([seg["seconds"] for seg in info["segments"]], [6400])
        self.assertEqual(info["segments"][0]["idle_seconds"], 3600)
        self.assertEqual(info["event_ids"], ["e1", "e2"])

    def test_distinct_stations_are_separate(self):
        rows = [count_row("e1", "S1", 4200, 6000),
                count_row("e2", "S2", 1000, 2000, bid="b2", channel="ch-2")]
        report = cg.station_misalignment(rows, {"b1": 600, "b2": 0})
        self.assertEqual({site: info["seconds"] for site, info in report.items()},
                         {"S1": 5400, "S2": 2000})

    def test_late_records_extend_expiry_and_heal_prefix(self):
        catalog = {"b1": box(600)}
        late = [{"box": "b1", "valid_until": 4200}]  # cert arrives covering the idle hour
        expiry = cg.effective_expiry(catalog, late)
        report = cg.station_misalignment([count_row("e1", "S1", 4200, 6000)], expiry)
        self.assertEqual(report["S1"]["seconds"], 1800)
        self.assertEqual(report["S1"]["idle_wait_seconds"], 0)

    def test_late_record_never_shrinks_validity(self):
        expiry = cg.effective_expiry({"b1": box(5000)},
                                     [{"box": "b1", "valid_until": 100}])
        self.assertEqual(expiry["b1"], 5000)


class DiagnosticInterfaceFixTests(unittest.TestCase):
    def test_analyze_emits_per_station_actual_seconds_with_wait_evidence(self):
        catalog = {"b1": box(600)}
        rows = [count_row("m-s1", "S1-hekou", 4200, 6000)]
        findings = ck.analyze(catalog, rows)
        by_rule_subject = {(item["rule"], item["subject"]): item for item in findings}
        event_finding = by_rule_subject[("calibration_expired", "m-s1")]
        self.assertEqual(event_finding["residual"], 5400)
        station = by_rule_subject[("station_calibration_gap", "S1-hekou")]
        self.assertEqual(station["residual"], 5400)
        self.assertEqual(station["evidence"]["seconds"], 5400)
        self.assertEqual(station["evidence"]["idle_wait_seconds"], 3600)
        self.assertEqual(station["evidence"]["segments"][0],
                         {"start_at": 600, "end_at": 6000, "seconds": 5400, "idle_seconds": 3600})

    def test_analyze_is_clean_for_current_calibration(self):
        catalog = {"b1": box(10000)}
        rows = [count_row("m-s1", "S1", 100, 200)]
        self.assertEqual(ck.analyze(catalog, rows), [])


if __name__ == "__main__":
    unittest.main()
