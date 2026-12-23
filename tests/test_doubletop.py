"""Тести scripts/doubletop.py без мережі."""
import os
import sys
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "scripts"))
import doubletop as M  # noqa: E402

S = {"binance": "A", "bybit": "B", "okx": "O"}


def raw():
    oi = lambda a, b: [{"o": a, "c": a}, {"o": a, "c": b}]
    return {"oi": {"A": oi(100, 110), "B": oi(50, 50), "O": oi(50, 60)},
            "funding": {"A": [{"c": 0.01}], "B": [{"c": 0.02}]},
            "ls": {"A": [{"r": 2.0, "l": 66.7}, {"r": 1.5, "l": 60.0}]},
            "liq": {"A": [{"l": 10, "s": 1}, {"l": 5, "s": None}]}}


class TestCoin(unittest.TestCase):
    def test_totals(self):
        c = M.coin(raw(), S)
        self.assertEqual((c["oi_total_coins"], c["oi_chg_24h_pct"], c["missing"]), (220, 10.0, []))
        self.assertEqual(c["funding_avg_8h_pct"], 0.015)
        self.assertEqual(c["long_short"]["binance"], {"ratio": 1.5, "long_pct": 60.0, "ratio_24h_ago": 2.0})
        self.assertEqual((c["liq_coins"], c["liq_side"]), ({"long": 15.0, "short": 1.0}, "лонги"))

    def test_missing_exchange_does_not_fake_a_drop(self):
        r = raw()
        del r["oi"]["O"]
        c = M.coin(r, S)
        self.assertEqual((c["oi_total_coins"], c["oi_chg_24h_pct"], c["missing"]), (160, 6.67, ["okx"]))

    def test_no_liquidation_data_is_null_not_zero(self):
        r = raw()
        r["liq"] = {}
        c = M.coin(r, S)
        self.assertIsNone(c["liq_coins"])
        self.assertIsNone(c["liq_side"])

    def test_no_oi_at_all(self):
        self.assertIsNone(M.coin({"oi": {}, "funding": {}, "ls": {}, "liq": {}}, S))


if __name__ == "__main__":
    unittest.main()
