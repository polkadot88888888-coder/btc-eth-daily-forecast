"""Тести scripts/ta_levels.py на штучних свічках, без мережі.

    python3 -m unittest discover -s tests -v
"""
import os
import sys
import unittest
from datetime import datetime, timezone

sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "scripts"))
import ta_levels as ta  # noqa: E402


def bars(closes, t0=1_764_633_600, step=3600, v=10.0):
    out = []
    for i, c in enumerate(closes):
        out.append({"t": t0 + i * step, "o": c, "h": c + 1, "l": c - 1, "c": c, "v": v})
    return out


class TA(unittest.TestCase):
    def test_ema_constant_series(self):
        self.assertAlmostEqual(ta.ema([5.0] * 30, 20), 5.0)
        self.assertIsNone(ta.ema([1.0] * 5, 20))

    def test_fractals_find_peak_and_trough(self):
        b = bars([1, 2, 5, 2, 1, 0, -3, 0, 1, 2, 3])
        hi, lo = ta.fractals(b)
        self.assertEqual(hi[0]["price"], 6)     # h = c + 1
        self.assertEqual(lo[0]["price"], -4)

    def test_volume_profile_poc_at_heavy_level(self):
        b = bars([100] * 20 + [110] * 2 + [90] * 2)
        vp = ta.volume_profile(b)
        self.assertLess(abs(vp["poc"] - 100), 2)
        self.assertLessEqual(vp["val"], vp["poc"])
        self.assertGreaterEqual(vp["vah"], vp["poc"])

    def test_range72_premium(self):
        r = ta.range72(bars(list(range(100, 172))), 168)
        self.assertEqual(r["zone"], "premium")

    def test_resample_4h(self):
        b = ta.resample(bars([1, 2, 3, 4, 5, 6, 7, 8]), 4 * 3600)
        self.assertEqual(len(b), 2)
        self.assertEqual(b[0]["c"], 4)
        self.assertEqual(b[0]["v"], 40.0)

    def test_suggest_levels_merge_and_sides(self):
        lv = ta.suggest_levels(60000, [(59900, "poc"), (59910, "vwap"), (61000, "pdh"), (58000, "pwl")])
        self.assertEqual(lv["support"][0]["src"], ["poc", "vwap"])
        self.assertEqual(lv["support"][0]["strength"], 2)
        self.assertEqual(lv["resistance"][0]["price"], 61000)

    def test_analyze_shapes(self):
        now = datetime(2026, 12, 2, 12, tzinfo=timezone.utc)
        h1 = bars([60000 + (i % 24) * 10 for i in range(24 * 40)], t0=int(now.timestamp()) - 24 * 40 * 3600)
        d1 = bars([60000 + i for i in range(260)], t0=int(now.timestamp()) - 260 * 86400, step=86400)
        x = ta.analyze("BTC", d1, ta.resample(h1, 14400), h1, now)
        self.assertIn(x["range72"]["zone"], ("premium", "discount", "eq"))
        self.assertTrue(x["suggest"]["support"] or x["suggest"]["resistance"])
