"""Тести перевірки desk_day/v3 (docs/board-v3-spec.md §7.3–7.4) на прикладі docs/schemas/examples.

Запуск:  python3 -m unittest discover -s tests -v
"""
import copy
import json
import os
import sys
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "scripts"))

import validate_desk as vd  # noqa: E402

EXAMPLE = os.path.join(ROOT, "docs", "schemas", "examples", "desk_day.v3.example.json")


def errors(d):
    sem, _ = vd.semantic_errors_v3(d)
    return vd.schema_errors(d, "desk_day.v3.json") + sem


def setup(d, sid):
    return next(s for s in d["setups"] if s["id"] == sid)


class TestExample(unittest.TestCase):
    def setUp(self):
        with open(EXAMPLE, encoding="utf-8") as f:
            self.d = json.load(f)

    def bad(self, needle):
        e = errors(self.d)
        self.assertTrue(any(needle in x for x in e), f"очікувалась помилка з «{needle}», а є: {e[:5]}")

    def test_example_is_valid(self):
        self.assertEqual(errors(self.d), [])

    def test_anyof_reports_real_errors_not_null_branch(self):
        """Вада: при 2+ помилках у методі валідатор радив «очікувалось null»."""
        for z in self.d["methodologies"]["savage"]["zones"]:
            z.pop("weight", None)
            z.pop("factors", None)
        e = vd.schema_errors(self.d, "desk_day.v3.json")
        self.assertTrue(any("weight" in x for x in e), e[:5])
        self.assertTrue(any("factors" in x for x in e), e[:5])
        self.assertFalse(any("очікувалось null" in x for x in e), e[:5])

    def test_anyof_uses_type_discriminator(self):
        s = next(x for x in self.d["setups"] if x["type"] == "options")
        s.pop("legs")
        e = vd.schema_errors(self.d, "desk_day.v3.json")
        self.assertTrue(any("«legs»" in x for x in e), e[:5])

    def test_skeleton_placeholders_rejected(self):
        self.d["methodologies"]["savage"]["headline"] = "<заповни: ≤160>"
        self.bad("незаповнене місце")
        self.setUp()
        self.d["summary"]["mood"] = "<up|down|flat>"
        self.bad("незаповнене місце")

    def test_describe_only_is_error_in_live_file(self):
        s = setup(self.d, "dt-o3-btc")
        s["code"] = "dt-10"     # календар: board_use = describe_only
        sem, warns = vd.semantic_errors_v3(self.d, live=False)
        self.assertTrue(any("describe_only" in w for w in warns))
        sem, _ = vd.semantic_errors_v3(self.d, live=True)
        self.assertTrue(any("describe_only" in e for e in sem), sem)

    def test_active_setup_with_closed_trade_same_day(self):
        sid = next(s["id"] for s in self.d["setups"] if s["status"] in ("active", "watch"))
        pf = {"ledger": [{"id": "PT-x", "setup_id": sid, "opened": self.d["date"], "status": "closed"}], "open": []}
        sem, _ = vd.semantic_errors_v3(self.d, pf)
        self.assertTrue(any("закрита" in e for e in sem), sem)

    def test_trade_closed_after_file_was_built_keeps_file_valid(self):
        sid = next(s["id"] for s in self.d["setups"] if s["status"] in ("active", "watch"))
        t = {"id": "PT-x", "setup_id": sid, "opened": self.d["date"], "status": "closed", "exit": {"at": "2099-01-01T00:00:00Z"}}
        sem, _ = vd.semantic_errors_v3(self.d, {"ledger": [t], "open": []})
        self.assertFalse(any("закрита" in e for e in sem), sem)
        t["exit"]["at"] = "2000-01-01T00:00:00Z"
        sem, _ = vd.semantic_errors_v3(self.d, {"ledger": [t], "open": []})
        self.assertTrue(any("закрита" in e for e in sem), sem)

    def test_cancelled_accepts_full_setup_id(self):
        self.d["methodologies"]["doubletop"]["cancelled"] = [{"id": "dt-t2-btc", "why": "закриття дня нижче зони"}]
        self.assertEqual(errors(self.d), [])

    def test_denylist_from_env_text(self):
        old = os.environ.get("DESK_DENYLIST_TEXT")
        os.environ["DESK_DENYLIST_TEXT"] = "Іванко Тестовий, Петро # коментар, з комою\nЩе Одне"
        try:
            self.assertEqual(vd.load_denylist(), ["Іванко Тестовий", "Петро", "Ще Одне"])
        finally:
            if old is None:
                os.environ.pop("DESK_DENYLIST_TEXT")
            else:
                os.environ["DESK_DENYLIST_TEXT"] = old

    def test_schema_tag_dispatch(self):
        errs, _ = vd.check_file(EXAMPLE, deny=[])
        self.assertEqual(errs, [])

    def test_pick_must_reference_setup(self):
        self.d["picks"][0]["setup_id"] = "sav-z-btc"
        self.bad("немає в setups[]")

    def test_picks_sorted(self):
        self.d["picks"][0]["pick_score"], self.d["picks"][1]["pick_score"] = 50, 58
        setup(self.d, "sav-a-btc")["pick_score"] = 50
        self.bad("не відсортовано")

    def test_vertical_strikes_order(self):
        s = setup(self.d, "dt-o2-btc")
        s["legs"][0]["strike"], s["legs"][1]["strike"] = 64000, 60000
        self.bad("страйки купленої/проданої ноги")

    def test_breakeven_must_match_payoff(self):
        setup(self.d, "dt-o2-btc")["breakevens"] = [70000]
        self.bad("беззбиток")

    def test_max_loss_covers_payoff(self):
        setup(self.d, "cl-debit-vertical-eth")["max_loss"] = 10
        self.bad("більший за max_loss")

    def test_rr_formula(self):
        setup(self.d, "dt-o2-btc")["rr"] = 3.0
        self.bad("rr 3.0")

    def test_dte_matches_generated_at(self):
        setup(self.d, "dt-o2-btc")["dte"] = 9.0
        self.bad("dte 9.0")

    def test_expiry_is_nearest_leg(self):
        setup(self.d, "dt-o3-btc")["expiry"] = "18DEC26"
        self.bad("expiry має бути найближчою")

    def test_unlimited_loss_not_publishable(self):
        s = setup(self.d, "dt-o2-btc")
        s["max_loss"] = None
        self.bad("max_loss")

    def test_savage_is_linear_only(self):
        setup(self.d, "dt-o2-btc")["method"] = "savage"
        self.d["methodologies"]["savage"]["setup_ids"].append("dt-o2-btc")
        self.d["methodologies"]["doubletop"]["setup_ids"].remove("dt-o2-btc")
        self.bad("Savage публікує лише лінійні")

    def test_s13_has_no_grades(self):
        s = copy.deepcopy(setup(self.d, "cl-debit-vertical-eth"))
        s.update(id="s13-5-eth", method="s13", code="s13-5", grade="B")
        self.d["setups"].append(s)
        self.d["methodologies"]["s13"]["setup_ids"].append("s13-5-eth")
        self.bad("S13 оцінок A/B/C не має")

    def test_method_without_setups_needs_reason(self):
        self.d["methodologies"]["s13"]["none_reason"] = None
        self.bad("none_reason обов'язковий")

    def test_claude_regime_must_allow_structure(self):
        self.d["methodologies"]["claude"]["eth"]["regime"] = "rich"
        self.bad("не дозволяє cl-debit-vertical")

    def test_linear_order(self):
        setup(self.d, "sav-a-btc")["stop"] = 59100
        self.bad("порядок стоп / вхід / цілі")

    def test_ladder_sorted(self):
        rows = self.d["ladder"]["btc"]["expiries"]
        rows[0], rows[1] = rows[1], rows[0]
        self.bad("за зростанням dte")

    def test_s13_gate_ids(self):
        self.d["methodologies"]["s13"]["evaluated"][4]["gates_failed"] = ["не-ворота"]
        self.bad("не є воротами")


if __name__ == "__main__":
    unittest.main()
