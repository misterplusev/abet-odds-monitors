import sys
import tempfile
import unittest
from datetime import datetime
from pathlib import Path

import pytz


ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))

from mlb_daily_leaders_monitor_v1 import target_date
from mlb_daily_leaders_v1 import build_group_leaders, render_group_graphic


class DailyLeaderTests(unittest.TestCase):
    def test_dynamic_stat_and_ties_are_preserved(self):
        splits = [
            {"player": {"id": 1, "fullName": "One"}, "team": {"id": 147, "abbreviation": "NYY"},
             "stat": {"plateAppearances": 4, "homeRuns": 2, "newMetric": 7}},
            {"player": {"id": 2, "fullName": "Two"}, "team": {"id": 111, "abbreviation": "BOS"},
             "stat": {"plateAppearances": 4, "homeRuns": 2, "newMetric": 9}},
        ]
        manifest = build_group_leaders("hitting", splits)
        by_stat = {row["stat"]: row for row in manifest["stats"]}
        self.assertEqual(len(by_stat["homeRuns"]["leaders"]), 2)
        self.assertEqual(by_stat["newMetric"]["leaders"][0]["player"], "Two")
        self.assertIn("newMetric", manifest["unclassified_stats"])

    def test_pitching_era_uses_low_direction(self):
        splits = [
            {"player": {"fullName": "A"}, "team": {"abbreviation": "A"},
             "stat": {"gamesPitched": 1, "outsPitched": 3, "era": "0.00"}},
            {"player": {"fullName": "B"}, "team": {"abbreviation": "B"},
             "stat": {"gamesPitched": 1, "outsPitched": 6, "era": "4.50"}},
        ]
        manifest = build_group_leaders("pitching", splits, leader_limit=1)
        era = next(row for row in manifest["stats"] if row["stat"] == "era")
        self.assertEqual(era["direction"], "min")
        self.assertEqual(era["leaders"][0]["player"], "A")

    def test_nonnumeric_field_is_accounted_for(self):
        splits = [
            {"player": {"fullName": "A"}, "team": {"abbreviation": "A"},
             "stat": {"plateAppearances": 4, "atBatsPerHomeRun": "-.--"}}
        ]
        manifest = build_group_leaders("hitting", splits)
        row = next(item for item in manifest["stats"] if item["stat"] == "atBatsPerHomeRun")
        self.assertEqual(row["status"], "no_numeric_values")
        self.assertEqual(row["leaders"], [])

    def test_graphic_renders(self):
        manifest = build_group_leaders("hitting", [
            {"player": {"fullName": "Test Player"}, "team": {"abbreviation": "SEA"},
             "stat": {"plateAppearances": 4, "hits": 3, "homeRuns": 1}}
        ])
        with tempfile.TemporaryDirectory() as tmp:
            output = render_group_graphic(manifest, "2026-07-12", Path(tmp) / "leaders.png")
            self.assertTrue(output.exists())
            self.assertGreater(output.stat().st_size, 1000)

    def test_monitor_targets_previous_day_after_post_hour(self):
        et = pytz.timezone("America/New_York")
        self.assertEqual(target_date(et.localize(datetime(2026, 7, 16, 9, 0))), "2026-07-15")
        self.assertIsNone(target_date(et.localize(datetime(2026, 7, 16, 7, 59))))


if __name__ == "__main__":
    unittest.main()
