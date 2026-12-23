"""Тести логіки OI × фандинг (scripts/oi_funding.py) без мережі."""
import os
import sys
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "scripts"))
import oi_funding as M  # noqa: E402

H = 3600


def market(n=600, last=None):
    """Рівна ціна 100 у діапазоні 90–110; last — закриття останніх годин."""
    p = {i * H: (100, 101, 99, 100) for i in range(n)}
    p[200 * H], p[210 * H] = (100, 110, 99, 100), (100, 101, 90, 100)
    for k, c in enumerate(last or []):
        p[(n - len(last) + k) * H] = (c, c + .2, c - .2, c)
    return p


def snap(last, oi, fund, regime="range"):
    p = market(last=last)
    hs = sorted(p)
    return M.snapshot(p, {0: oi[0], hs[-1]: oi[1]}, {0: fund[0], hs[-1]: fund[1]}, regime, hs, len(hs) - 1)


class TestStates(unittest.TestCase):
    def test_four_combinations(self):
        f = lambda oi, fr: M.WHO.get((M.oi_state(oi), M.fund_state(*fr)), M.CALM)[0]
        self.assertEqual(f(5, (0.01, -0.006)), "shorts_open")
        self.assertEqual(f(5, (0.02, 0.006)), "longs_open")
        self.assertEqual(f(-5, (0.0, None)), "longs_close")
        self.assertEqual(f(-5, (0.02, 0.006)), "shorts_close")
        self.assertEqual(f(1, (0.01, 0)), "calm")

    def test_missing_data_gives_no_rule(self):
        self.assertIsNone(M.oi_state(None))
        self.assertIsNone(M.fund_state(None, None))
        self.assertIsNone(M.match_rule("trend_up", "resistance", "up", None, None, None))


class TestRules(unittest.TestCase):
    def test_stream_setup_and_checklist(self):
        s = snap([95, 93, 91.5, 91.2] + [91.6] * 5, (100, 106), (0.01, -0.002))
        self.assertEqual((s["place"], s["move"], s["rule"]), ("support", "down", "squeeze_setup"))
        self.assertTrue(all(c["ok"] for c in M.checklist(s)))

    def test_still_falling_fails_checklist(self):
        s = snap([95, 94, 93, 92, 91.5, 91], (100, 106), (0.01, -0.002))
        self.assertFalse(M.checklist(s)[3]["ok"])

    def test_knife_flush_breakout(self):
        down, up = [95, 93, 91.5, 91.5], [105, 107, 108.5, 109]
        self.assertEqual(snap(down, (100, 106), (0.01, 0.011))["rule"], "catching_knife")
        self.assertEqual(snap(down, (100, 94), (0.01, -0.001))["rule"], "flushed_longs")
        self.assertEqual(snap(up, (100, 106), (0.01, 0.002))["rule"], "breakout_fuel")

    def test_middle_of_range_is_silent(self):
        self.assertIsNone(snap([100, 98.5], (100, 106), (0.01, -0.002))["rule"])

    def test_no_lookahead(self):
        p = market(last=[95, 91.5, 91.5])
        hs = sorted(p)
        i = len(hs) - 3
        oi, fu = {0: 100, hs[-1]: 200}, {0: 0.01, hs[-1]: -0.05}
        self.assertEqual(M.snapshot(p, oi, fu, "range", hs, i)["oi_chg24_pct"], 0)

    def test_only_proven_rules_change_grade(self):
        for k, r in M.RULES.items():
            if r["weight"]:
                self.assertTrue(r["lo"] > 0 and r["p1"] > 0 and r["p2"] > 0, k)
        self.assertEqual(set(M.ORDER), set(M.RULES))


class TestLog(unittest.TestCase):
    def test_dedupe_and_backcheck(self):
        s = {"t": 10 * H, "price": 100.0, "rule": "catching_knife"}
        rows = M.update_log([], "BTC", [s, {**s, "t": 12 * H}], {}, 12 * H)
        self.assertEqual(len(rows), 1)
        M.update_log(rows, "BTC", [], {34 * H: (0, 0, 0, 98.0)}, 40 * H)
        self.assertEqual(rows[0]["result_pct"], 2.0)   # ціна впала, «обережно з лонгом» справдилось
        self.assertEqual(M.live_stats(rows)["catching_knife"]["n"], 1)


if __name__ == "__main__":
    unittest.main()
