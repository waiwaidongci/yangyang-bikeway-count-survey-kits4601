"""Test channel sweeps, firmware, and per-station counter box matching."""
from service.domain import counter_kits
from tests.test_domain_workflow import Workbench


class CounterTests(Workbench):
    def setUp(self):
        super().setUp()
        self.items = {item["id"]: counter_kits.asset(item) for item in self.inventory["rows"][:-1]}
        self.rows = [counter_kits.measurement(row) for row in self.initial["measurements"]]
        data = self.steps[3]["data"]
        self.query = counter_kits.query({key: data[key] for key in counter_kits.REQUIRED})

    def test_channel_overlap_uses_positive_duration_only(self):
        self.assertEqual(counter_kits.analyze(self.items, self.rows), [])
        mutated = self.rows[1] | {"start_at": self.rows[1]["start_at"] - 3}
        faults = counter_kits.analyze(self.items, [self.rows[0], mutated])
        self.assertEqual([(item["rule"], item["residual"]) for item in faults], [("channel_exclusive", 3)])

    def test_assignment_selects_two_distinct_boxes_in_same_time_window(self):
        match = counter_kits.rank(self.items, self.rows, self.query, self.at)[0]
        self.assertEqual(match["stations"], {"cycleway": "reader-blue", "footfall": "reader-red"})
        self.assertEqual(match["score"], 166)

    def test_calibration_occupying_other_box_same_channel_is_blocking(self):
        station = self.query["stations"]["cycleway"]
        event = self.rows[1] | {"activity": "calibration", "channel": "ch-b", "start_at": station["start_at"],
                               "end_at": station["end_at"]}
        self.assertEqual(counter_kits.rank(self.items, [*self.rows, event], self.query, self.at), [])

    def test_firmware_is_not_replaced_by_higher_battery(self):
        self.items["reader-blue"]["firmware"] = "beta"
        self.items["reader-blue"]["battery"] = 100
        self.assertFalse(counter_kits.rank(self.items, self.rows, self.query, self.at))

    def test_frame_rate_threshold_scales_with_span(self):
        row = self.rows[0] | {"end_at": self.rows[0]["start_at"] + 20, "frames": 41}
        issue = counter_kits.analyze(self.items, [row])[0]
        self.assertEqual((issue["rule"], issue["residual"], issue["evidence"]["capacity"]), ("frame_rate", 1, 40))

    def test_expiring_calibration_is_checked_at_end_not_beginning(self):
        end = self.query["stations"]["cycleway"]["end_at"]
        self.items["reader-blue"]["tested_until"] = end
        self.assertTrue(counter_kits.rank(self.items, self.rows, self.query, self.at))
        self.items["reader-blue"]["tested_until"] = end - 1
        self.assertFalse(counter_kits.rank(self.items, self.rows, self.query, self.at))
