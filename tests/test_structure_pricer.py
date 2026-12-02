"""Тести structure_pricer і options_ladder на штучних цінах, без мережі.

Запуск:  python3 -m unittest discover -s tests -v
"""
import math
import os
import sys
import unittest
from datetime import datetime, timezone

sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "scripts"))

import options_ladder as ol  # noqa: E402
import structure_pricer as sp  # noqa: E402

NOW = datetime(2026, 12, 2, 8, 0, tzinfo=timezone.utc)   # рівно 9 днів до 11DEC26
S = 60000.0


def q(bid, ask, mark=None, iv=45.0, delta=0.0):
    """Котирування в монеті, як у Deribit."""
    return {"bid": bid, "ask": ask, "mark": mark if mark is not None else (bid + ask) / 2,
            "mark_iv": iv, "greeks": {"delta": delta, "gamma": 0.0, "vega": 10.0, "theta": -5.0}}


class TestVertical(unittest.TestCase):
    def setUp(self):
        self.quotes = {"BTC-11DEC26-60000-C": q(0.049, 0.050, delta=0.5),   # ask = $3000
                       "BTC-11DEC26-65000-C": q(0.020, 0.021, delta=0.2)}   # bid = $1200
        self.legs = ["buy call 60000 11DEC26 1", "sell call 65000 2026-12-11 1"]
        self.r = sp.price_structure("BTC", self.legs, self.quotes, S, NOW)

    def test_debit_uses_ask_for_buy_and_bid_for_sell(self):
        self.assertEqual(self.r["net"]["type"], "debit")
        self.assertAlmostEqual(self.r["net"]["exec_usd"], 3000 - 1200, places=2)
        self.assertAlmostEqual(self.r["net"]["mark_usd"], 0.0495 * S - 0.0205 * S, places=2)

    def test_fees_are_003pct_of_underlying(self):
        self.assertAlmostEqual(self.r["fees_usd"], 2 * 0.0003 * S, places=2)   # 18 + 18

    def test_max_profit_is_width_minus_debit_minus_fees(self):
        self.assertAlmostEqual(self.r["max_profit_usd"], 5000 - 1800 - 36, places=2)
        self.assertAlmostEqual(self.r["max_loss_usd"], -(1800 + 36), places=2)
        self.assertFalse(self.r["unlimited_profit"] or self.r["unlimited_loss"])
        self.assertFalse(self.r["estimated"])

    def test_breakeven(self):
        self.assertEqual(self.r["breakevens"], [60000 + 1836])

    def test_greeks_sum_with_sign(self):
        self.assertAlmostEqual(self.r["greeks"]["delta"], 0.5 - 0.2, places=4)
        self.assertAlmostEqual(self.r["greeks"]["theta"], 0.0, places=4)

    def test_payoff_grid_is_3_sigma(self):
        sigma = S * 0.45 * math.sqrt(9 / 365)
        prices = [p["price"] for p in self.r["payoff"]]
        self.assertAlmostEqual(min(prices), S - 3 * sigma, delta=1)
        self.assertAlmostEqual(max(prices), S + 3 * sigma, delta=1)
        self.assertIn(61836.0, prices)   # беззбитковість потрапляє в сітку


class TestCreditAndRisk(unittest.TestCase):
    def test_put_credit_spread(self):
        quotes = {"ETH-11DEC26-1600-P": q(0.0180, 0.0190),   # bid $36 при S=2000
                  "ETH-11DEC26-1500-P": q(0.0070, 0.0075)}   # ask $15
        r = sp.price_structure("ETH", [{"side": "sell", "type": "put", "strike": 1600, "expiry": "11DEC26", "qty": 2},
                                       {"side": "buy", "type": "put", "strike": 1500, "expiry": "11DEC26", "qty": 2}],
                               quotes, 2000.0, NOW)
        credit = 2 * (36 - 15)
        fees = 2 * 0.6 + 2 * 0.6
        self.assertEqual(r["net"]["type"], "credit")
        self.assertAlmostEqual(r["net"]["exec_usd"], -credit, places=2)
        self.assertAlmostEqual(r["max_profit_usd"], credit - fees, places=2)
        self.assertAlmostEqual(r["max_loss_usd"], -(2 * 100 - credit + fees), places=2)
        self.assertAlmostEqual(r["breakevens"][0], 1600 - (credit - fees) / 2, places=2)

    def test_fee_cap_125pct_of_premium(self):
        quotes = {"BTC-11DEC26-90000-C": q(0.0001, 0.0002)}   # ask $12 → кеп 12.5% = $1.5
        r = sp.price_structure("BTC", ["buy call 90000 11DEC26 1"], quotes, S, NOW)
        self.assertAlmostEqual(r["fees_usd"], 0.125 * 0.0002 * S, places=4)

    def test_naked_short_call_unlimited_loss(self):
        r = sp.price_structure("BTC", ["sell call 65000 11DEC26"], {"BTC-11DEC26-65000-C": q(0.02, 0.021)}, S, NOW)
        self.assertTrue(r["unlimited_loss"])
        self.assertIsNone(r["max_loss_usd"])
        self.assertAlmostEqual(r["max_profit_usd"], 1200 - 18, places=2)

    def test_long_call_unlimited_profit(self):
        r = sp.price_structure("BTC", ["buy call 60000 11DEC26"], {"BTC-11DEC26-60000-C": q(0.049, 0.05)}, S, NOW)
        self.assertTrue(r["unlimited_profit"])
        self.assertIsNone(r["max_profit_usd"])
        self.assertAlmostEqual(r["max_loss_usd"], -(3000 + 18), places=2)

    def test_missing_bid_falls_back_to_mark_with_flag(self):
        r = sp.price_structure("BTC", ["sell call 65000 11DEC26"],
                               {"BTC-11DEC26-65000-C": q(0, 0.021, mark=0.0205)}, S, NOW)
        self.assertIn("no_bid_used_mark", r["legs"][0]["flags"])
        self.assertAlmostEqual(r["net"]["exec_usd"], -0.0205 * S, places=2)


class TestCalendar(unittest.TestCase):
    def test_calendar_is_estimated_and_bounded(self):
        quotes = {"BTC-11DEC26-60000-C": q(0.030, 0.031, iv=50),
                  "BTC-25DEC26-60000-C": q(0.045, 0.046, iv=45)}
        r = sp.price_structure("BTC", ["sell call 60000 11DEC26", "buy call 60000 25DEC26"], quotes, S, NOW)
        self.assertTrue(r["estimated"])
        self.assertEqual(r["evaluated_at"], "2026-12-11T08:00:00Z")
        debit = 0.046 * S - 0.030 * S
        # найгірше — далеко від страйка: дальня нога ≈ 0 (або ≈ S−K, що гаситься короткою)
        self.assertAlmostEqual(r["max_loss_usd"], -(debit + 36), delta=5)
        # найкраще — біля страйка: БШ-вартість дальньої ноги з 14 днями мінус дебет і комісії
        far = sp.bs_price(60000, 60000, 14 / 365, 0.45, "call")
        self.assertAlmostEqual(r["max_profit_usd"], far - debit - 36, delta=5)
        self.assertEqual(len(r["breakevens"]), 2)
        self.assertFalse(r["unlimited_profit"] or r["unlimited_loss"])

    def test_far_leg_without_iv_raises(self):
        quotes = {"BTC-11DEC26-60000-C": q(0.030, 0.031, iv=50),
                  "BTC-25DEC26-60000-C": q(0.045, 0.046, iv=None)}
        with self.assertRaises(ValueError) as cm:
            sp.price_structure("BTC", ["sell call 60000 11DEC26", "buy call 60000 25DEC26"], quotes, S, NOW)
        self.assertIn("no_iv_far_leg", str(cm.exception))

    def test_far_leg_without_iv_uses_ladder_iv_with_flag(self):
        quotes = {"BTC-11DEC26-60000-C": q(0.030, 0.031, iv=50),
                  "BTC-25DEC26-60000-C": q(0.045, 0.046, iv=None)}
        r = sp.price_structure("BTC", ["sell call 60000 11DEC26", "buy call 60000 25DEC26"], quotes, S, NOW,
                               iv_fallback={"25DEC26": 45.0})
        self.assertTrue(any("no_iv_far_leg" in f for f in r["flags"]))
        self.assertGreater(r["max_profit_usd"], 0)
        self.assertNotEqual(r["max_profit_usd"], r["max_loss_usd"])


class TestHelpers(unittest.TestCase):
    def test_bs_put_call_parity(self):
        c = sp.bs_price(60000, 62000, 0.1, 0.5, "call")
        p = sp.bs_price(60000, 62000, 0.1, 0.5, "put")
        self.assertAlmostEqual(c - p, 60000 - 62000, places=6)

    def test_leg_parsing(self):
        lg = sp.normalize_leg("sell p 1650.5 2026-12-04 3", "ETH")
        self.assertEqual(lg["instrument"], "ETH-4DEC26-1650.5-P")
        self.assertEqual(lg["qty"], 3)
        with self.assertRaises(ValueError):
            sp.normalize_leg("hold call 60000 11DEC26", "BTC")
        with self.assertRaises(ValueError):
            sp.normalize_leg("buy call 60000 31FOO26", "BTC")

    def test_expiry_kind(self):
        self.assertEqual(ol.expiry_kind(ol.code_to_dt("25DEC26")), "quarterly")
        self.assertEqual(ol.expiry_kind(ol.code_to_dt("29JAN27")), "monthly")
        self.assertEqual(ol.expiry_kind(ol.code_to_dt("11DEC26")), "weekly")
        self.assertEqual(ol.expiry_kind(ol.code_to_dt("3DEC26")), "daily")

    def test_ladder_math(self):
        rows = []
        for k, c_oi, p_oi in [(55000, 0, 100), (60000, 50, 50), (65000, 100, 0)]:
            for opt, oi in (("C", c_oi), ("P", p_oi)):
                rows.append({"instrument_name": f"BTC-11DEC26-{k}-{opt}", "open_interest": oi,
                             "mark_iv": 50.0, "underlying_price": 60000.0,
                             "bid_price": 0.01, "ask_price": 0.011, "mark_price": 0.0105})
        ev = [{"utc": "2026-12-09T19:00:00Z", "name": "ФРС", "tier": "high", "source": "test"},
              {"utc": "2026-12-20T13:30:00Z", "name": "пізніше", "tier": "high", "source": "test"}]
        lad = ol.build_ladder("BTC", rows, S, NOW, ev)
        e = next(x for x in lad if x["code"] == "11DEC26")
        self.assertEqual(e["dte"], 9.0)
        self.assertEqual(e["atm_iv"], 50.0)
        self.assertEqual(e["em_usd"], round(S * 0.5 * math.sqrt(9 / 365)))
        self.assertEqual(e["max_pain"], 60000)
        self.assertEqual(e["pc_ratio"], 1.0)
        self.assertEqual(e["top_calls"][0]["strike"], 65000)
        self.assertEqual([x["name"] for x in e["events_inside"]], ["ФРС"])
        self.assertTrue(e["has_high_event"])

    def test_max_pain_none_without_oi_and_strikes_list(self):
        rows = [{"instrument_name": f"BTC-11DEC26-{k}-{o}", "open_interest": 0, "mark_iv": 50.0,
                 "underlying_price": 60000.0} for k in (45000, 58000, 59000, 60000, 61000, 75000) for o in ("C", "P")]
        e = ol.build_ladder("BTC", rows, S, NOW, [])[0]
        self.assertIsNone(e["max_pain"])
        self.assertIsNone(e["max_pain_sigma"])
        self.assertIn(60000, e["strikes"])
        self.assertNotIn(45000, e["strikes"])    # > 3σ (≈$14k) від spot за 9 днів при IV 50%

    def test_far_monthlies_added(self):
        rows = [{"instrument_name": f"BTC-{c}-60000-C", "open_interest": 1, "mark_iv": 50.0}
                for c in ("4DEC26", "25DEC26", "29JAN27", "26FEB27", "26MAR27")]
        lad = ol.build_ladder("BTC", rows, S, NOW, [], max_days=10)
        self.assertEqual([x["code"] for x in lad], ["4DEC26", "25DEC26", "29JAN27", "26FEB27"])
        self.assertEqual([x["far"] for x in lad], [False, False, True, True])

    def test_nfp_december_4_is_inside_5dec(self):
        """NFP за листопад 2026 — 04.12 13:30 UTC (bls.gov), тож серія 5DEC26 має високу подію всередині."""
        nfp = [e for e in ol.BUILTIN_EVENTS if e["name"].startswith("NFP") and e["utc"].startswith("2026-12")]
        self.assertEqual([e["utc"] for e in nfp], ["2026-12-04T13:30:00Z"])
        rows = [{"instrument_name": f"BTC-5DEC26-60000-{o}", "open_interest": 1, "mark_iv": 50.0} for o in "CP"]
        e = ol.build_ladder("BTC", rows, S, NOW, ol.BUILTIN_EVENTS)[0]
        self.assertTrue(e["has_high_event"])

    def test_events_calendar_exhaustion_warning(self):
        late = datetime(2027, 3, 1, tzinfo=timezone.utc)   # вбудований календар — до 17.03.2027
        self.assertIsNotNone(ol.events_coverage_warning(ol.BUILTIN_EVENTS, late))
        self.assertIsNone(ol.events_coverage_warning(
            [{"utc": "2027-03-01T00:00:00Z", "name": "x", "tier": "high"}], NOW))

    def test_norm_expiry_strips_leading_zero(self):
        """Deribit знає лише 5DEC26, а не 05DEC26."""
        self.assertEqual(ol.norm_expiry("05DEC26"), "5DEC26")
        self.assertEqual(ol.norm_expiry("2026-12-05"), "5DEC26")
        self.assertEqual(ol.norm_expiry("25dec26"), "25DEC26")

    def test_incomplete_calendar_counts_as_event(self):
        """Серія за межами календаря (events_complete: false) — «подія є»: продаж премії заборонено."""
        import claude_desk as cd
        self.assertEqual(cd.high_events({"events_inside": [], "events_complete": True}), [])
        self.assertTrue(cd.high_events({"events_inside": [], "events_complete": False}))

    def test_events_file_overrides_tentative_builtin(self):
        import tempfile
        import json as _j
        with tempfile.TemporaryDirectory() as td:
            path = os.path.join(td, "events.json")
            with open(path, "w", encoding="utf-8") as f:
                _j.dump({"events": [{"utc": "2027-02-12T13:30:00Z", "name": "CPI (інфляція, січень)",
                                     "tier": "high", "source": "bls.gov"}]}, f)
            old = ol.EVENTS_FILE
            ol.EVENTS_FILE = path
            try:
                ev, src = ol.load_events()
            finally:
                ol.EVENTS_FILE = old
        cpi_feb = [e["utc"] for e in ev if e["name"].startswith("CPI") and e["utc"].startswith("2027-02")]
        self.assertEqual(cpi_feb, ["2027-02-12T13:30:00Z"])
        self.assertIn("events.json", src)


if __name__ == "__main__":
    unittest.main()
