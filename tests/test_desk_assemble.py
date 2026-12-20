"""Тести desk_assemble.py v3 без мережі: симулятор лінійних угод, pop, оцінка сетапів на штучних
котируваннях, picks і проходження validate_desk на результаті.

    python3 -m unittest discover -s tests -v
"""
import copy
import json
import os
import sys
import unittest
from datetime import datetime, timezone

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "scripts"))

import desk_assemble as da  # noqa: E402
import validate_desk as vd  # noqa: E402

EXAMPLE = os.path.join(ROOT, "docs", "schemas", "examples", "desk_day.v3.example.json")
PRICED = {"expiry", "expiry_far", "dte", "net", "fees_usd", "max_profit", "unlimited_profit", "max_loss", "breakevens",
          "payoff", "estimated", "evaluated_at", "greeks", "pop", "rr", "em_usd", "iv_ref", "priced_at",
          "price_source", "pick_score", "agree_with"}
M = 300000


def routine_day():
    """Приклад v3 так, як його лишає рутина до 5.7: ноги без цін, без чисел структур."""
    with open(EXAMPLE, encoding="utf-8") as f:
        d = json.load(f)
    for s in d["setups"]:
        for k in PRICED:
            s.pop(k, None)
        for lg in s.get("legs") or []:
            for k in ("price_usd", "iv", "delta"):
                lg.pop(k, None)
    d["picks"] = []
    return d


class SimLinear(unittest.TestCase):
    plan = {"entry": {"lo": 100, "hi": 101}, "stop": 98, "targets": [104, 106]}

    def run_sim(self, cs, valid=10 * M):
        return da.sim_linear(self.plan, "long", cs, valid, lambda f: f + 100 * M, 0.05, 0.02)

    def test_fill_from_above_at_zone_top_then_breakeven(self):
        cs = [(0, 103, 103.5, 102, 102.5), (M, 102.5, 102.6, 100.5, 101), (2 * M, 101, 104.2, 100.9, 104),
              (3 * M, 104, 104.1, 100.0, 100.5)]
        r = self.run_sim(cs)
        self.assertEqual(r["state"], "closed")
        self.assertAlmostEqual(r["fill"], 101 * 1.0002, places=4)
        self.assertEqual(r["reason"], "breakeven")
        self.assertGreater(r["r"], 0)

    def test_open_beyond_stop_cancels(self):
        self.assertEqual(self.run_sim([(0, 97, 101, 96, 100)])["state"], "cancelled")

    def test_no_touch_expires(self):
        cs = [(0, 103, 103, 102, 102), (M, 102, 102, 101.5, 101.7)]
        self.assertEqual(self.run_sim(cs)["state"], "planned")
        self.assertEqual(self.run_sim(cs, valid=0)["state"], "expired")

    def test_stop_first_in_same_candle(self):
        r = self.run_sim([(0, 100.5, 104.5, 97.5, 101)])
        self.assertEqual((r["state"], r["reason"]), ("closed", "stop"))
        self.assertLess(r["r"], -1)        # −1R мінус комісії і прослизання


class Pop(unittest.TestCase):
    def test_step_payoff_is_below_half_for_otm_side(self):
        pay = [{"price": 90, "pnl": -1}, {"price": 100, "pnl": 0}, {"price": 110, "pnl": 1}]
        p = da.pop_of(pay, 100, 50, 0.05)
        self.assertTrue(0.45 < p < 0.5)

    def test_no_iv_gives_none(self):
        self.assertIsNone(da.pop_of([{"price": 1, "pnl": 1}, {"price": 2, "pnl": 1}], 1, None, 0.1))


class PriceAndPicks(unittest.TestCase):
    def setUp(self):
        self.d = routine_day()
        self.now = datetime(2026, 12, 2, 12, 25, tzinfo=timezone.utc)

    def test_sample_pricing_fills_schema_fields_and_validates(self):
        log = da.price_all(self.d, self.now, sample=True)
        self.assertTrue(all("✓" in x for x in log), log)
        da.score_picks(self.d, {m: 1.0 for m in da.METHODS}, self.now)
        for s in self.d["setups"]:
            if s["type"] == "options":
                self.assertEqual(s["price_source"], "sample")
                self.assertGreater(s["max_loss"], 0)
                self.assertTrue(11 <= len(s["payoff"]) <= 81)
        errs = vd.schema_errors(self.d, "desk_day.v3.json")
        sem, _ = vd.semantic_errors_v3(self.d)
        self.assertEqual(errs + sem, [])

    def test_sample_prices_rejected_in_live_file(self):
        da.price_all(self.d, self.now, sample=True)
        da.score_picks(self.d, {m: 1.0 for m in da.METHODS}, self.now)
        path = os.path.join(da.DESK, "_test_live_tmp", "2026-12-02.json")
        os.makedirs(os.path.dirname(path), exist_ok=True)
        try:
            with open(path, "w", encoding="utf-8") as f:
                json.dump(self.d, f, ensure_ascii=False)
            errs, _ = vd.check_file(path, None)
            self.assertTrue(any("price_source" in e for e in errs), errs)
        finally:
            os.remove(path)
            os.rmdir(os.path.dirname(path))

    def test_unlimited_loss_structure_is_dropped(self):
        d = self.d
        bad = copy.deepcopy(next(s for s in d["setups"] if s["id"] == "dt-o2-btc"))
        bad["id"], bad["legs"] = "dt-o9-btc", [{"side": "sell", "type": "call", "strike": 64000, "expiry": "18DEC26",
                                                 "qty": 0.1}]
        d["setups"].append(bad)
        d["methodologies"]["doubletop"]["setup_ids"].append("dt-o9-btc")
        log = da.price_all(d, self.now, sample=True)
        self.assertTrue(any("dt-o9-btc" in x and "знято" in x for x in log), log)
        self.assertNotIn("dt-o9-btc", [s["id"] for s in d["setups"]])
        self.assertNotIn("dt-o9-btc", d["methodologies"]["doubletop"]["setup_ids"])

    def test_picks_sorted_and_only_abc(self):
        da.price_all(self.d, self.now, sample=True)
        da.score_picks(self.d, {m: 1.0 for m in da.METHODS}, self.now)
        by_id = {s["id"]: s for s in self.d["setups"]}
        scores = [p["pick_score"] for p in self.d["picks"]]
        self.assertEqual(scores, sorted(scores, reverse=True))
        for p in self.d["picks"]:
            s = by_id[p["setup_id"]]
            self.assertIn(s["status"], ("active", "watch"))
            self.assertTrue(s["method"] == "s13" or s["grade"] in ("A", "B", "C"))  # C з 20.12.2026

    def test_linear_rr_recomputed(self):
        s = {"type": "linear", "side": "long", "entry": {"lo": 100, "hi": 102}, "stop": 99, "tp": [105]}
        da.linear_rr(s)
        self.assertEqual(s["rr"], 2.0)


class PlanRerun(unittest.TestCase):
    """Вада: повторний --plan того ж дня дублював опціонні угоди (вони отримують fill одразу)."""

    def test_second_plan_run_does_not_duplicate(self):
        import tempfile
        d = routine_day()
        now = datetime(2026, 12, 2, 12, 25, tzinfo=timezone.utc)
        da.price_all(d, now, sample=True)
        da.score_picks(d, {m: 1.0 for m in da.METHODS}, now)
        old = da.DESK
        with tempfile.TemporaryDirectory() as tmp:
            da.DESK = tmp
            try:
                p, path = da.load_portfolio(d["date"])
                p["start_equity"] = 1000000          # щоб опціонні угоди пройшли в рахунок (status open)
                da.wj(path, p)
                p1, _, _ = da.run_plan(d["date"], now, copy.deepcopy(d))
                da.wj(path, p1)
                p2, _, _ = da.run_plan(d["date"], now, copy.deepcopy(d))
            finally:
                da.DESK = old
        def ids(pp):
            return sorted(t["setup_id"] for t in pp["open"] + pp["ledger"] if t.get("opened") == d["date"])
        self.assertTrue(any(t.get("instrument") != "perp" for t in p1["open"]), "немає відкритої опціонної угоди")
        self.assertEqual(ids(p1), ids(p2))
        self.assertEqual(len(ids(p2)), len(set(ids(p2))))


class SimTrigger4H(unittest.TestCase):
    """20.12.2026: вхід лише після закриття 4H за рівнем; стоп до тригера — скасування."""
    H = 4 * 3600 * 1000
    plan = {"entry": {"lo": 100, "hi": 101}, "stop": 98, "targets": [104, 106],
            "trigger_4h": {"close": "above", "level": 102}}

    def run_sim(self, cs):
        return da.sim_linear(self.plan, "long", cs, 100 * self.H, lambda f: f + 100 * self.H, 0.05, 0.02)

    def test_touch_before_trigger_does_not_fill(self):
        cs = [(0, 101, 101.5, 100.2, 101.2), (self.H, 101.2, 101.4, 100.5, 101)]   # 4H закрилась 101.2 < 102
        self.assertEqual(self.run_sim(cs), {"state": "planned", "armed": False})

    def test_fill_after_4h_close_above(self):
        cs = [(0, 101, 102.6, 100.9, 102.5), (self.H, 102.5, 102.6, 100.8, 101), (self.H + M, 101, 101.1, 100.6, 100.9)]
        r = self.run_sim(cs)
        self.assertEqual(r["state"], "open")

    def test_stop_before_trigger_cancels(self):
        cs = [(0, 101, 101.2, 97.5, 99)]
        r = self.run_sim(cs)
        self.assertEqual((r["state"], r.get("why")), ("cancelled", "invalidated"))


class PlanRules20Dec(unittest.TestCase):
    """20.12.2026: клас C іде в рахунок (0.25%), лінійний watch — лімітна заявка, опціони лотом 0.01 BTC."""

    def test_c_watch_linear_goes_to_account_as_limit(self):
        import tempfile
        spot = 47000.0
        d = {"date": "2026-12-19", "generated_at": "2026-12-19T12:00:00Z", "spot": {"btc": spot},
             "setups": [{"id": "dt-t1-btc", "method": "doubletop", "type": "linear", "grade": "C", "status": "watch",
                         "asset": "BTC", "side": "long", "entry": {"lo": spot * 0.97, "hi": spot * 0.975},
                         "stop": spot * 0.955, "tp": [spot, spot * 1.02], "score": 4,
                         "trigger_4h": {"close": "above", "level": spot * 0.98}}],
             "picks": [{"rank": 1, "setup_id": "dt-t1-btc", "pick_score": 30}]}
        now = datetime(2026, 12, 19, 13, tzinfo=timezone.utc)
        old = da.DESK
        with tempfile.TemporaryDirectory() as tmp:
            da.DESK = tmp
            try:
                p, _, new = da.run_plan(d["date"], now, d)
            finally:
                da.DESK = old
        self.assertEqual(len(new), 1)
        self.assertEqual(new[0]["status"], "planned")
        self.assertAlmostEqual(new[0]["plan"]["risk_usd"], 1.25)
        self.assertEqual(new[0]["plan"]["trigger_4h"]["close"], "above")
        self.assertEqual(p["rules"]["max_trades_per_day"], 3)
        self.assertEqual(da.ACCOUNT_MIN_LOT["BTC"], 0.01)


class Journal(unittest.TestCase):
    def test_types(self):
        self.assertEqual(da.ftype("BTC-PERPETUAL коснётся ≤ $57,500"), "touch")
        self.assertEqual(da.ftype("Свеча BTC-PERP закроется выше $58,000"), "close")


if __name__ == "__main__":
    unittest.main()
