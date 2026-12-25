"""Тести рушія «Смарт мані» (scripts/smc.py) без мережі."""
import os
import random
import sys
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "scripts"))
import smc as M  # noqa: E402


def bars(rows, sec=3600, t0=0):
    return [{"t": t0 + i * sec, "o": o, "h": h, "l": l, "c": c} for i, (o, h, l, c) in enumerate(rows)]


def struct(rows):
    s, ev = M.Struct(3600), []
    for b in bars(rows):
        s.push(b)
        ev.append(s.event)
    return s, ev


def walk(n, seed=1, vol=0.002, t0=1735689600):
    rnd, p, out = random.Random(seed), 100.0, []
    for i in range(n):
        o = p
        path = [o] + [o * (1 + rnd.gauss(0, vol)) for _ in range(3)]
        p = path[-1]
        out.append({"t": t0 + i * 300, "o": o, "h": max(path), "l": min(path), "c": p})
    return out


class TestStruct(unittest.TestCase):
    UP = [(10, 11, 9, 10), (10, 14, 10, 13), (13, 13, 11, 12), (12, 13, 10.5, 11), (11, 13, 11, 13)]

    def test_break_needs_close(self):
        s, ev = struct(self.UP + [(13, 15, 12, 13.5)])
        self.assertEqual(s.trend, 0)                       # тінь над максимумом — не злам
        s, ev = struct(self.UP + [(13, 15, 12, 14.5)])
        self.assertEqual((s.trend, s.stairs, ev[-1][0]), (1, 1, "BOS"))
        self.assertEqual(s.key[0], 10)                     # мінімум, з якого почався рух

    def test_choch_flips_and_resets_stairs(self):
        s, ev = struct(self.UP + [(13, 15, 12, 14.5), (14.5, 14.6, 9.5, 9.8)])
        self.assertEqual((s.trend, s.stairs, ev[-1][0]), (-1, 1, "CHoCH"))


class TestZones(unittest.TestCase):
    def test_fvg_and_order_block(self):
        s, _ = struct([(10, 11, 9, 9.5), (9.5, 12, 9.4, 12), (12, 16, 12, 16), (16, 18, 14, 17)])
        zs, _ = M.zones_from(s, 1, 0, 2)
        self.assertIn(("FVG", 12, 14), zs)
        self.assertIn(("OB", 9, 11), zs)

    def test_no_order_block_without_imbalance(self):
        s, _ = struct([(10, 11, 9, 9.5), (9.5, 11, 9.4, 10.5), (10.5, 11.5, 10, 11), (11, 12, 10.4, 11.5)])
        self.assertEqual(M.zones_from(s, 1, 0, 2)[0], [])


    def test_tested_zones_are_not_fresh(self):
        base = [(10, 11, 9, 9.5), (9.5, 12, 9.4, 12), (12, 16, 12, 16), (16, 18, 14, 17)]
        s, _ = struct(base + [(17, 17.5, 13.5, 17)])           # повернулись у FVG 12–14
        self.assertNotIn(("FVG", 12, 14), M.zones_from(s, 1, 0, 2)[0])
        s, _ = struct(base + [(17, 17.5, 10.5, 17), (17, 19, 16, 19)])   # і в order block
        self.assertNotIn("OB", [z[0] for z in M.zones_from(s, 1, 0, 2)[0]])


class TestClock(unittest.TestCase):
    def test_sessions_follow_new_york(self):
        c = M.Clock()
        self.assertEqual(c.session(1798205400), "news")    # пт 25.12.2026 13:30 UTC = 08:30 Нью-Йорк
        self.assertEqual(c.session(1798209000), "ny")      # 14:30 UTC
        self.assertEqual(c.session(1798187400), "london")  # 08:30 UTC = 10:30 Київ
        self.assertEqual(c.session(1798194600), "lunch")   # 12:30 Київ
        self.assertEqual(c.session(1798295400), "weekend")


class TestEngine(unittest.TestCase):
    CFG = {"need_week": False, "sessions": False, "weekend": True, "asia": False, "ath_pct": 0, "stairs": 1}

    def run_engine(self, m, upto=None):
        d1 = M.resample(m, 86400)
        e = M.Engine("BTC", d1, M.resample(m, 3600), self.CFG)
        for b in m[:upto]:
            e.feed(b)
        return e

    def test_trades_sane_and_no_look_ahead(self):
        n = 0
        for seed in range(4):
            m = walk(60 * 288, seed)
            full = self.run_engine(m)
            cut = len(m) * 2 // 3
            part = self.run_engine(m[:cut])                # історія обрізана: майбутнього рушій не бачить
            end = m[cut - 1]["t"]
            a = [(t["t_signal"], t["entry"], t["exit"]) for t in full.trades if t["t_out"] <= end]
            self.assertEqual(a, [(t["t_signal"], t["entry"], t["exit"]) for t in part.trades])
            for t in full.trades:
                n += 1
                d = 1 if t["side"] == "long" else -1
                self.assertGreater((t["entry"] - t["stop"]) * d, 0)
                self.assertGreaterEqual((t["tp"] - t["entry"]) * d, (t["entry"] - t["stop"]) * d * 0.999)
                self.assertGreaterEqual(t["t_in"], t["t_signal"])
                self.assertLess(t["r"], t["r_gross"])
        self.assertGreater(n, 5)

    def test_week_never_sees_unclosed_day(self):
        h8 = 8 * 3600
        for off in (0, h8, 22 * 3600):                         # крипта 00:00 і 08:00, ф'ючерси 22:00 UTC
            d1 = [dict(b, t=b["t"] + off) for b in bars([(10, 11 + i, 9, 10) for i in range(30)], 86400, 1735689600)]
            for w in M.resample(d1, M.W1, M.week_off(d1)):
                last = [b for b in d1 if w["t"] <= b["t"] < w["t"] + M.W1][-1]
                self.assertLessEqual(last["t"] + M.D1, w["t"] + M.W1)

    def test_window_gives_same_trades_as_long_history(self):
        n = 0
        for seed in (3, 5, 8):
            m = walk(150 * 288, seed)
            d1, h1 = M.resample(m, 86400), M.resample(m, 3600)
            since = m[-1]["t"] - M.LIVE_D * M.D1
            res = []
            for k in (0, len(m) - M.WARM_D * 288):
                e = M.Engine("BTC", d1, h1, self.CFG, start=since)
                for b in m[k:]:
                    e.feed(b)
                res.append([(t["t_signal"], round(t["r"], 6)) for t in e.trades])
            n += len(res[0])
            self.assertEqual(*res)
        self.assertGreater(n, 0)

    def test_order_dies_when_stop_is_hit_outside_session(self):
        e = M.Engine("BTC", [], [])
        e.order = {"d": 1, "t_signal": 0, "entry": 100, "stop": 95, "tp": 120}
        e._fill({"t": 300, "o": 101, "h": 101, "l": 90, "c": 99}, 600, "lunch")
        self.assertIsNone(e.order)

    def test_merge_is_append_only(self):
        old = [{"asset": "BTC", "t_signal": 5, "t_in": 6, "t_out": 9, "r": 1.0}]
        new = [{"asset": "BTC", "t_signal": 5, "t_in": 6, "t_out": 9, "r": -1.0},
               {"asset": "BTC", "t_signal": 7, "t_in": 7, "t_out": 8, "r": 2.0},
               {"asset": "BTC", "t_signal": 10, "t_in": 11, "t_out": 12, "r": 3.0}]
        got = M.merge(old, new)
        self.assertEqual([t["r"] for t in got], [1.0, 3.0])


if __name__ == "__main__":
    unittest.main()
