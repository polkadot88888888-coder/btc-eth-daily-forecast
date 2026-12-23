#!/usr/bin/env python3
"""Перевірка файлів табло перед публікацією (v2: docs/board-v2-spec.md §7.3–7.4, §12;
v3: docs/board-v3-spec.md §7.3–7.4). Версію файлу визначає поле `schema`:
desk_day/v1 | desk_day/v3, desk_portfolio/v1 | v3, desk_stats/v1 | v3.

Що перевіряє:
  1. JSON-схема (docs/schemas/desk_day.v{1,3}.json, desk_portfolio.v{1,3}.json, desk_stats.v{1,3}.json).
     Зовнішніх залежностей немає: тут вбудований валідатор тієї частини draft 2020-12, яку
     використовують наші схеми ($ref/$defs, type, enum, const, required, properties,
     additionalProperties, unevaluatedProperties, allOf, anyOf, items, min/max, minLength/maxLength,
     minItems/maxItems, pattern, exclusiveMinimum, посилання між файлами схем).
  2. Смислові правила §7.4: зони, порядок стоп/вхід/цілі, rr за формулою (±0.1), стелі оцінок,
     порожні поля неактивних сетапів, picks, сетапи S13 і їх ворота, ризик паперових планів.
  3. Публічність: поле ≤ 280 символів, лапки «…» / “…” не довші за 12 слів, без t.me, без
     локальних і приватних шляхів; локально ще й приватний список заборонених імен.
     Список читається з файлу, шлях до якого задає змінна DESK_DENYLIST (або типовий
     ~/.config/btc-desk/denylist.txt) або сам вміст — змінна DESK_DENYLIST_TEXT (у GitHub Actions її дає
     секрет DESK_DENYLIST). У репозиторії списку немає; без списку перевірку імен пропущено з попередженням.
  4. Звірка чисел із файлами скриптів (§7.4 п.8) — як попередження: скрипти можуть
     перезапуститись після рутини, і різниця в часі ще не вада.
  5. Лише v3 (docs/board-v3-spec.md §7.4): єдиний список setups[] (linear | options), посилання
     picks / methodologies.*.setup_ids / ladder.used_by / paper_trades на setups[].id, форма ніг
     під структуру, expiry/dte/expiry_far, payoff ↔ max_profit / max_loss / breakevens / rr,
     стелі оцінок чотирьох методів, коди сетапів із doubletop_options.json і claude_playbook.json,
     ворота S13, порядок драбини експірацій, розмір файлу ≤ 80 КБ. У живому денному файлі (не _sample і не
     docs/schemas/examples) опціонні ціни мають price_source = "deribit_ticker": штучні котирування
     (desk_assemble.py --sample-quotes) — помилка.
  6. --all-public (вада №33): відстежувані й нові (не ігноровані) .md/.json у research/, docs/, data/desk/ і
     PROMPT.md, ROUTINE_PROMPT.md — рядок за рядком на Telegram, локальні/приватні шляхи, імена зі списку і
     фразові правила PHRASE_RULES (внутрішня кухня) + приватні правила «re:…» зі списку (їх зміст у коді не пишемо).

Запуск:
  python3 scripts/validate_desk.py                 # усі денні файли data/desk/*.json + portfolio/stats
  python3 scripts/validate_desk.py data/desk/2026-12-02.json
  python3 scripts/validate_desk.py --sample        # прикладові дані data/desk/_sample (поля sample дозволені)
  python3 scripts/validate_desk.py --latest        # лише останній денний файл
  python3 scripts/validate_desk.py --quarantine    # невалідні денні файли → data/desk/_rejected/ (для CI)
  python3 scripts/validate_desk.py --all-public    # плейбуки, доки, PROMPT — на приватні подробиці
Код виходу: 0 — усе гаразд, 1 — є помилки.
"""
import argparse
import glob
import json
import os
import re
import shutil
import subprocess
import sys
from datetime import datetime

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DESK = os.path.join(ROOT, "data", "desk")
SCHEMAS = os.path.join(ROOT, "docs", "schemas")
DAY_RE = re.compile(r"^\d{4}-\d{2}-\d{2}\.json$")
SAMPLE_FIELDS = {"sample", "sample_note"}
MAX_TEXT = 280
MAX_QUOTE_WORDS = 12
GRADE_RANK = {"A": 0, "B": 1, "C": 2}


# ─────────────────────────────────────────── мінімальний валідатор JSON-схеми
class MiniSchema:
    def __init__(self, root):
        self.root = root

    _files = {}

    def resolve(self, ref):
        """Повертає (вузол, валідатор того файлу). Підтримує і «#/…», і «desk_day.v1.json#/…»."""
        fn, _, frag = ref.partition("#")
        owner = self
        if fn:
            if fn not in MiniSchema._files:
                with open(os.path.join(SCHEMAS, os.path.basename(fn)), encoding="utf-8") as f:
                    MiniSchema._files[fn] = MiniSchema(json.load(f))
            owner = MiniSchema._files[fn]
        node = owner.root
        for part in [x for x in frag.lstrip("/").split("/") if x]:
            node = node[part.replace("~1", "/").replace("~0", "~")]
        return node, owner

    @staticmethod
    def _type_ok(v, t):
        if t == "null":
            return v is None
        if t == "boolean":
            return isinstance(v, bool)
        if t == "integer":
            return isinstance(v, int) and not isinstance(v, bool) or (isinstance(v, float) and v.is_integer())
        if t == "number":
            return isinstance(v, (int, float)) and not isinstance(v, bool)
        if t == "string":
            return isinstance(v, str)
        if t == "array":
            return isinstance(v, list)
        if t == "object":
            return isinstance(v, dict)
        return True

    def _shallow_mismatch(self, v, sch, depth=0):
        """True, якщо гілка явно «не та»: не збігся type/const самого значення
        або const поля-дискримінатора (наприклад type: linear|options)."""
        if not isinstance(sch, dict) or depth > 8:
            return False
        if "$ref" in sch:
            node, owner = self.resolve(sch["$ref"])
            if owner._shallow_mismatch(v, node, depth + 1):
                return True
        if "type" in sch:
            ts = sch["type"] if isinstance(sch["type"], list) else [sch["type"]]
            if not any(self._type_ok(v, t) for t in ts):
                return True
        if "const" in sch and v != sch["const"]:
            return True
        if isinstance(v, dict):
            for k, p in (sch.get("properties") or {}).items():
                if isinstance(p, dict) and "const" in p and k in v and v[k] != p["const"]:
                    return True
        for sub in sch.get("allOf", []):
            if self._shallow_mismatch(v, sub, depth + 1):
                return True
        return False

    def errors(self, v, sch, path="$"):
        """Повертає (список помилок, множина оцінених ключів об'єкта — для unevaluatedProperties)."""
        if sch is True or sch == {}:
            return [], set()
        if sch is False:
            return [f"{path}: поле не дозволене"], set()
        errs, evaluated = [], set()
        if "$ref" in sch:
            node, owner = self.resolve(sch["$ref"])
            e, ev = owner.errors(v, node, path)
            errs += e
            evaluated |= ev
        if "type" in sch:
            ts = sch["type"] if isinstance(sch["type"], list) else [sch["type"]]
            if not any(self._type_ok(v, t) for t in ts):
                return errs + [f"{path}: тип {type(v).__name__}, очікувалось {'/'.join(ts)}"], evaluated
        if "const" in sch and v != sch["const"]:
            errs.append(f"{path}: має бути {sch['const']!r}")
        if "enum" in sch and v not in sch["enum"]:
            errs.append(f"{path}: {v!r} не з переліку {sch['enum']}")
        if isinstance(v, str):
            if "minLength" in sch and len(v) < sch["minLength"]:
                errs.append(f"{path}: коротше {sch['minLength']} симв.")
            if "maxLength" in sch and len(v) > sch["maxLength"]:
                errs.append(f"{path}: довше {sch['maxLength']} симв. ({len(v)})")
            if "pattern" in sch and not re.search(sch["pattern"], v):
                errs.append(f"{path}: {v[:40]!r} не відповідає шаблону {sch['pattern']}")
        if isinstance(v, (int, float)) and not isinstance(v, bool):
            if "minimum" in sch and v < sch["minimum"]:
                errs.append(f"{path}: {v} < мінімуму {sch['minimum']}")
            if "maximum" in sch and v > sch["maximum"]:
                errs.append(f"{path}: {v} > максимуму {sch['maximum']}")
            if "exclusiveMinimum" in sch and v <= sch["exclusiveMinimum"]:
                errs.append(f"{path}: {v} ≤ {sch['exclusiveMinimum']}")
        if isinstance(v, list):
            if "minItems" in sch and len(v) < sch["minItems"]:
                errs.append(f"{path}: елементів менше {sch['minItems']}")
            if "maxItems" in sch and len(v) > sch["maxItems"]:
                errs.append(f"{path}: елементів більше {sch['maxItems']} ({len(v)})")
            if isinstance(sch.get("items"), (dict, bool)):
                for i, x in enumerate(v):
                    errs += self.errors(x, sch["items"], f"{path}[{i}]")[0]
        for sub in sch.get("allOf", []):
            e, ev = self.errors(v, sub, path)
            errs += e
            evaluated |= ev
        if "anyOf" in sch:
            # Гілки, що не збігаються за типом/const (null проти об'єкта, linear проти options),
            # відкидаємо: інакше «перемагає» гілка null з однією помилкою, і справжні причини
            # (бракує weight, factors…) губляться. Друкуємо до 5 помилок найближчої гілки.
            tried = []
            ok = None
            for sub in sch["anyOf"]:
                e, ev = self.errors(v, sub, path)
                if not e:
                    ok = ev
                    break
                tried.append((self._shallow_mismatch(v, sub), len(e), e, ev))
            if ok is not None:
                evaluated |= ok
            elif tried:
                close = [t for t in tried if not t[0]] or tried
                close.sort(key=lambda t: t[1])
                e = close[0][2]
                if len(close) == 1 and len(tried) > 1:
                    errs += e[:5] + ([f"{path}: … ще {len(e) - 5} помилок"] if len(e) > 5 else [])
                else:
                    shown = "; ".join(e[:5]) + (f"; … ще {len(e) - 5}" if len(e) > 5 else "")
                    errs.append(f"{path}: не підходить жоден варіант anyOf ({shown})")
        if isinstance(v, dict):
            props = sch.get("properties", {})
            for k in sch.get("required", []):
                if k not in v:
                    errs.append(f"{path}: бракує поля «{k}»")
            for k, x in v.items():
                if k in props:
                    errs += self.errors(x, props[k], f"{path}.{k}")[0]
                    evaluated.add(k)
                elif "additionalProperties" in sch:
                    ap = sch["additionalProperties"]
                    if ap is False:
                        errs.append(f"{path}: зайве поле «{k}»")
                    elif isinstance(ap, dict):
                        errs += self.errors(x, ap, f"{path}.{k}")[0]
                    evaluated.add(k)
            if sch.get("unevaluatedProperties") is False:
                for k in v:
                    if k not in evaluated:
                        errs.append(f"{path}: зайве поле «{k}»")
        return errs, evaluated

    def validate(self, v):
        return self.errors(v, self.root)[0]


def schema_errors(obj, schema_file):
    with open(os.path.join(SCHEMAS, schema_file), encoding="utf-8") as f:
        sch = json.load(f)
    return MiniSchema(sch).validate(obj)


# ─────────────────────────────────────────── смислові правила §7.4
def isnum(v):
    return isinstance(v, (int, float)) and not isinstance(v, bool)


def mid(z):
    return (z["lo"] + z["hi"]) / 2


def walk(o, path="$"):
    yield path, o
    if isinstance(o, dict):
        for k, v in o.items():
            yield from walk(v, f"{path}.{k}")
    elif isinstance(o, list):
        for i, v in enumerate(o):
            yield from walk(v, f"{path}[{i}]")


def check_trade(s, path, errs):
    """п.2, п.3 і п.5 для сетапу або pick."""
    st, e, stop, tg, rr = s.get("status"), s.get("entry"), s.get("stop"), s.get("target") or [], s.get("rr")
    if st in ("none", "observe"):
        if e is not None or stop is not None or rr is not None or tg:
            errs.append(f"{path}: статус {st}, а entry/stop/rr/target не порожні (п.5)")
        return
    if not (isinstance(e, dict) and isnum(e.get("lo")) and isnum(e.get("hi")) and isnum(stop) and tg):
        return
    side = s.get("side")
    if side == "long":
        ok = stop < e["lo"] <= e["hi"] < tg[0] and all(a < b for a, b in zip(tg, tg[1:]))
        f_rr = (tg[0] - mid(e)) / (mid(e) - stop) if mid(e) != stop else None
    elif side == "short":
        ok = stop > e["hi"] >= e["lo"] > tg[0] and all(a > b for a, b in zip(tg, tg[1:]))
        f_rr = (mid(e) - tg[0]) / (stop - mid(e)) if mid(e) != stop else None
    else:
        return
    if not ok:
        errs.append(f"{path}: порядок стоп / вхід / цілі не відповідає боку {side} (п.2)")
    if isnum(rr) and f_rr is not None and abs(rr - f_rr) > 0.1 + 1e-9:
        errs.append(f"{path}: rr {rr} ≠ формулі {f_rr:.2f} (±0.1, п.3)")


def lower(g, n=1):
    order = ["A", "B", "C"]
    return order[min(2, order.index(g) + n)] if g in order else g


def worse_than(g, cap):
    return g in GRADE_RANK and GRADE_RANK[g] < GRADE_RANK[cap]


def semantic_errors(d, portfolio=None):
    errs = []
    # п.1 зони
    for path, o in walk(d):
        if isinstance(o, dict) and isnum(o.get("lo")) and isnum(o.get("hi")) and o["lo"] > o["hi"]:
            errs.append(f"{path}: lo > hi (п.1)")
    meth = d.get("methodologies") or {}
    sav, dt, s13 = meth.get("savage") or {}, meth.get("doubletop") or {}, meth.get("s13") or {}
    # п.2, 3, 5 + п.4 стелі
    for name, m in (("savage", sav), ("doubletop", dt)):
        for i, s in enumerate(m.get("setups") or []):
            if not isinstance(s, dict):
                continue
            p = f"$.methodologies.{name}.setups[{i}] ({s.get('id')})"
            check_trade(s, p, errs)
            g = s.get("grade")
            if name == "savage":
                if s.get("id") == "C" and (g is not None or s.get("status") != "observe"):
                    errs.append(f"{p}: Savage C завжди grade=null і status=observe (п.4)")
                if s.get("side") == "short" and s.get("asset") == "BTC" and worse_than(g, "B"):
                    errs.append(f"{p}: шорт BTC за Savage не вище B (п.4)")
                if sav.get("state_approx") and worse_than(g, "C"):
                    errs.append(f"{p}: без даних стакану (state_approx) не вище C (п.4)")
                if s.get("asset") == "ETH" and g in GRADE_RANK:
                    btc = [x.get("grade") for x in sav.get("setups") or [] if isinstance(x, dict)
                           and x.get("asset") == "BTC" and x.get("side") == s.get("side") and x.get("grade") in GRADE_RANK]
                    if btc and GRADE_RANK[g] <= GRADE_RANK[min(btc, key=GRADE_RANK.get)]:
                        errs.append(f"{p}: ETH за Savage на літеру нижче за BTC (п.4)")
            else:
                htf = (dt.get("context") or {}).get("htf")
                if ((htf == "up" and s.get("side") == "short") or (htf == "down" and s.get("side") == "long")) \
                        and worse_than(g, "B"):
                    errs.append(f"{p}: контртренд до 1W не вище B (п.4)")
                if str(s.get("id", "")).startswith("O"):
                    if (dt.get("context") or {}).get("iv_state") == "expensive" and worse_than(g, "C"):
                        errs.append(f"{p}: опціонна купівля при дорогій IV не вище C (п.4)")
                    try:
                        dd = datetime.strptime(d.get("date", ""), "%Y-%m-%d")
                        if dd.month == 12 and 15 <= dd.day <= 31 and worse_than(g, "B"):
                            errs.append(f"{p}: з 15.12 по 31.12 опціонні купівлі не вище B (п.4)")
                    except ValueError:
                        pass
    # п.6 picks
    picks = [p for p in d.get("picks") or [] if isinstance(p, dict)]
    for i, p in enumerate(picks):
        path = f"$.picks[{i}]"
        if p.get("status") not in ("active", "watch"):
            errs.append(f"{path}: у picks лише active/watch (п.6)")
        if p.get("method") == "s13":
            # виняток для S13: оцінок A/B/C метод не має, тож grade = null (рішення 01.12, spec §7.4 п.6)
            if p.get("grade") is not None:
                errs.append(f"{path}: pick S13 має grade=null (п.6)")
        elif p.get("grade") not in ("A", "B"):
            errs.append(f"{path}: у picks лише оцінки A/B (п.6)")
        check_trade(p, path, errs)
    scores = [p.get("pick_score") for p in picks]
    if all(isnum(x) for x in scores) and scores != sorted(scores, reverse=True):
        errs.append("$.picks: не відсортовано за pick_score (п.6)")
    if [p.get("rank") for p in picks] != list(range(1, len(picks) + 1)):
        errs.append("$.picks: rank має йти 1, 2, 3 без пропусків (п.6)")
    # п.7 S13
    ref = {}
    try:
        with open(os.path.join(DESK, "s13_setups.json"), encoding="utf-8") as f:
            ref = {s["id"]: s for s in json.load(f).get("setups", []) if isinstance(s, dict) and s.get("id")}
    except (OSError, ValueError):
        pass
    for i, s in enumerate(s13.get("setups") or []):
        if not isinstance(s, dict):
            continue
        p = f"$.methodologies.s13.setups[{i}] ({s.get('id')})"
        r = ref.get(s.get("id"))
        if ref and not r:
            errs.append(f"{p}: id немає в data/desk/s13_setups.json (п.7)")
            continue
        gates = {c.get("id") for c in (r or {}).get("checklist", []) if isinstance(c, dict) and c.get("gate")}
        gf = s.get("gates_failed") or []
        for x in gf:
            if r and x not in gates:
                errs.append(f"{p}: «{x}» не є воротами (gate:true) цього сетапу (п.7)")
        is_no = bool(gf) or bool(s.get("no_data"))
        if (s.get("fit") == "no") != is_no:
            errs.append(f"{p}: fit=no тоді й лише тоді, коли gates_failed непорожній або no_data (п.7)")
        if s.get("fit") == "wait" and gf:
            errs.append(f"{p}: fit=wait має порожній gates_failed (п.7)")
    # п.10 ризик паперових планів
    rules = (portfolio or {}).get("rules") or {}
    for i, t in enumerate(d.get("paper_trades") or []):
        plan = (t or {}).get("plan") or {}
        if isnum(plan.get("risk_pct")) and isnum(rules.get("risk_per_trade_max_pct")) \
                and plan["risk_pct"] > rules["risk_per_trade_max_pct"]:
            errs.append(f"$.paper_trades[{i}]: risk_pct вище межі правил (п.10)")
        if isnum(plan.get("leverage")) and isnum(rules.get("max_leverage")) and plan["leverage"] > rules["max_leverage"]:
            errs.append(f"$.paper_trades[{i}]: плече вище межі правил (п.10)")
    return errs


# ─────────────────────────────────────────── v3: смислові правила docs/board-v3-spec.md §7.4
MAX_DAY_BYTES_V3 = 80_000
EXP_RE = re.compile(r"^(\d{1,2})([A-Z]{3})(\d{2})$")
MONTHS = {m: i for i, m in enumerate(["JAN", "FEB", "MAR", "APR", "MAY", "JUN", "JUL", "AUG", "SEP", "OCT",
                                      "NOV", "DEC"], 1)}
# структура → (к-сть ніг, к-сть різних експірацій, типи ніг) ; None = не перевіряти
STRUCT_SHAPE = {
    "long_call": (1, 1, {"call"}), "long_put": (1, 1, {"put"}),
    "bull_call_spread": (2, 1, {"call"}), "bear_call_spread": (2, 1, {"call"}),
    "bear_put_spread": (2, 1, {"put"}), "bull_put_spread": (2, 1, {"put"}),
    "iron_condor": (4, 1, {"call", "put"}), "iron_fly": (4, 1, {"call", "put"}),
    "long_straddle": (2, 1, {"call", "put"}), "long_strangle": (2, 1, {"call", "put"}),
    "call_calendar": (2, 2, {"call"}), "put_calendar": (2, 2, {"put"}),
    "call_diagonal": (2, 2, {"call"}), "put_diagonal": (2, 2, {"put"}),
    "double_diagonal": (4, 2, {"call", "put"}), "double_calendar": (4, 2, {"call", "put"}),
    "call_butterfly": (None, 1, {"call"}), "put_butterfly": (None, 1, {"put"}),
    "broken_wing_butterfly": (None, 1, None), "protective_put": (1, 1, {"put"}),
    "cash_secured_put": (1, 1, {"put"}), "risk_reversal": (2, 1, {"call", "put"}),
    "put_ratio": (None, 1, {"put"}), "custom": (None, None, None),
}
LONG_PREMIUM_VIEWS = {"bull", "bear", "long_vol"}


def exp_dt(code):
    m = EXP_RE.match(code or "")
    if not m or m.group(2) not in MONTHS:
        return None
    return datetime(2000 + int(m.group(3)), MONTHS[m.group(2)], int(m.group(1)), 8, 0)


def parse_iso(s):
    try:
        return datetime.strptime(s.replace("Z", ""), "%Y-%m-%dT%H:%M:%S" if s.count(":") == 2 else "%Y-%m-%dT%H:%M")
    except (AttributeError, ValueError):
        return None


def _ref_json(name):
    try:
        with open(os.path.join(DESK, name), encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return {}


def struct_errors(s, p, errs):
    legs = [lg for lg in s.get("legs") or [] if isinstance(lg, dict)]
    if not legs:
        return
    st = s.get("structure")
    n, ne, types = STRUCT_SHAPE.get(st, (None, None, None))
    exps = {lg.get("expiry") for lg in legs}
    if n is not None and len(legs) != n:
        errs.append(f"{p}: {st} має {n} ног(и), а не {len(legs)} (v3 п.5)")
    if ne is not None and len(exps) != ne:
        errs.append(f"{p}: {st} має {ne} різн. експірац., а не {len(exps)} (v3 п.5)")
    if types is not None and {lg.get("type") for lg in legs} != types:
        errs.append(f"{p}: типи ніг не відповідають {st} (v3 п.5)")
    by = lambda side, typ: sorted(lg["strike"] for lg in legs if lg.get("side") == side and lg.get("type") == typ
                                  and isnum(lg.get("strike")))
    if st in ("bull_call_spread", "bear_call_spread", "bear_put_spread", "bull_put_spread") and len(legs) == 2:
        typ = "call" if "call" in st else "put"
        b, sl = by("buy", typ), by("sell", typ)
        if len(b) == 1 and len(sl) == 1:
            want_buy_lower = st in ("bull_call_spread", "bull_put_spread")
            if (b[0] < sl[0]) != want_buy_lower:
                errs.append(f"{p}: страйки купленої/проданої ноги не відповідають {st} (v3 п.5)")
        else:
            errs.append(f"{p}: {st} — одна куплена й одна продана нога (v3 п.5)")
    if st in ("iron_condor", "iron_fly") and len(legs) == 4:
        bp, sp_, sc, bc = by("buy", "put"), by("sell", "put"), by("sell", "call"), by("buy", "call")
        if not (len(bp) == len(sp_) == len(sc) == len(bc) == 1 and bp[0] < sp_[0] <= sc[0] < bc[0]):
            errs.append(f"{p}: кондор = купл. пут < продан. пут ≤ продан. колл < купл. колл (v3 п.5)")
    if st in ("call_calendar", "put_calendar", "call_diagonal", "put_diagonal") and len(legs) == 2 and len(exps) == 2:
        near = min(legs, key=lambda lg: exp_dt(lg.get("expiry")) or datetime.max)
        far = max(legs, key=lambda lg: exp_dt(lg.get("expiry")) or datetime.min)
        if near.get("side") != "sell" or far.get("side") != "buy":
            errs.append(f"{p}: у {st} продається ближня нога, купується дальня (v3 п.5)")
        same_k = near.get("strike") == far.get("strike")
        if "calendar" in st and not same_k:
            errs.append(f"{p}: календар — один страйк (v3 п.5)")
    if st in ("long_call", "long_put", "long_straddle", "long_strangle", "protective_put") \
            and any(lg.get("side") != "buy" for lg in legs):
        errs.append(f"{p}: {st} складається лише з куплених ніг (v3 п.5)")


def uncovered_short_puts(legs):
    """Продані пути, яких не покриває куплений пут (будь-який страйк, експірація не раніше за продану).
    Без покриття збиток обмежений лише нулем ціни (cash-secured put, risk reversal, ratio), а на табло це
    виглядало б як закритий ризик. Повертає [(страйк, qty)]."""
    puts = [lg for lg in legs if isinstance(lg, dict) and lg.get("type") == "put" and isnum(lg.get("strike"))]

    def when(lg):
        t = exp_dt(lg.get("expiry"))
        return t or datetime.max

    bought = [[when(lg), lg.get("qty") or 1] for lg in puts if lg.get("side") == "buy"]
    out = []
    for lg in sorted((x for x in puts if x.get("side") == "sell"), key=when, reverse=True):
        need = lg.get("qty") or 1
        for b in sorted(bought, key=lambda x: x[0]):
            if b[0] >= when(lg) and b[1] > 0 and need > 0:
                take = min(b[1], need)
                b[1] -= take
                need -= take
        if need > 1e-9:
            out.append((lg["strike"], need))
    return out


def options_errors(s, p, d, errs):
    struct_errors(s, p, errs)
    for k, q in uncovered_short_puts(s.get("legs") or []):
        errs.append(f"{p}: проданий пут {k:g} ×{q:g} без купленого пута нижче — голий продаж, на табло не публікуємо (v3 п.5)")
    legs = [lg for lg in s.get("legs") or [] if isinstance(lg, dict)]
    day = datetime.strptime(d.get("date", "2000-01-01"), "%Y-%m-%d")
    gen = parse_iso(d.get("generated_at") or "")
    dts = {lg.get("expiry"): exp_dt(lg.get("expiry")) for lg in legs}
    if not dts:
        errs.append(f"{p}: опціонна структура без ніг (legs порожній)")
        return
    if any(v is None for v in dts.values()):
        errs.append(f"{p}: невідомий код експірації в ногах (v3 п.4)")
        return
    if any(v.date() <= day.date() for v in dts.values()):
        errs.append(f"{p}: нога з експірацією не пізніше дати файлу (v3 п.4)")
    near = min(dts, key=dts.get)
    far = max(dts, key=dts.get)
    if s.get("expiry") != near:
        errs.append(f"{p}: expiry має бути найближчою експірацією ніг ({near}) (v3 п.4)")
    if (s.get("expiry_far") or None) != (far if far != near else None):
        errs.append(f"{p}: expiry_far = найдальша експірація ніг або null, якщо вона одна (v3 п.4)")
    if gen and isnum(s.get("dte")):
        want = (dts[near] - gen).total_seconds() / 86400
        if abs(s["dte"] - want) > 0.5:
            errs.append(f"{p}: dte {s['dte']} ≠ {want:.2f} (від generated_at до 08:00 UTC {near}, ±0.5) (v3 п.4)")
    if s.get("unlimited_profit") and s.get("max_profit") is not None:
        errs.append(f"{p}: unlimited_profit=true, тож max_profit = null (v3 п.6)")
    if not s.get("unlimited_profit") and s.get("max_profit") is None:
        errs.append(f"{p}: max_profit null лише коли unlimited_profit (v3 п.6)")
    pts = [x for x in s.get("payoff") or [] if isinstance(x, dict) and isnum(x.get("price")) and isnum(x.get("pnl"))]
    xs, ys = [x["price"] for x in pts], [x["pnl"] for x in pts]
    if any(b <= a for a, b in zip(xs, xs[1:])):
        errs.append(f"{p}: payoff[].price має строго зростати (v3 п.6)")
        return
    ml, mp = s.get("max_loss"), s.get("max_profit")
    if ys and isnum(ml):
        tol = 0.02 * ml + 1
        if -min(ys) > ml + tol:
            errs.append(f"{p}: у payoff збиток {-min(ys):.0f} більший за max_loss {ml} (v3 п.6)")
        if not s.get("estimated") and isnum(mp) and max(ys) > mp + 0.02 * max(mp, 1) + 1:
            errs.append(f"{p}: у payoff прибуток {max(ys):.0f} більший за max_profit {mp} (v3 п.6)")
    if isnum(mp) and isnum(ml) and isnum(s.get("rr")) and mp > 0 and abs(s["rr"] - mp / ml) > 0.05:
        errs.append(f"{p}: rr {s['rr']} ≠ max_profit / max_loss = {mp / ml:.2f} (±0.05) (v3 п.6)")
    net = s.get("net") or {}
    if net.get("type") == "debit" and isnum(net.get("usd")) and isnum(ml) and not s.get("estimated") \
            and ml < 0.95 * net["usd"]:
        errs.append(f"{p}: для дебетової структури max_loss не менший за дебет (v3 п.6)")
    if net.get("type") == "credit" and isnum(net.get("usd")) and isnum(mp) and mp > net["usd"] * 1.02 + 1:
        errs.append(f"{p}: для кредитної структури max_profit не більший за кредит (v3 п.6)")
    bes = s.get("breakevens") or []
    if any(b <= a for a, b in zip(bes, bes[1:])):
        errs.append(f"{p}: breakevens мають зростати (v3 п.6)")
    if len(xs) >= 2:
        step = max(b - a for a, b in zip(xs, xs[1:]))
        flips = [xs[i] + (xs[i + 1] - xs[i]) * (-ys[i]) / (ys[i + 1] - ys[i])
                 for i in range(len(xs) - 1) if ys[i] * ys[i + 1] < 0] + [x for x, y in zip(xs, ys) if y == 0]
        for b in bes:
            if xs[0] <= b <= xs[-1] and not any(abs(b - f) <= step for f in flips):
                errs.append(f"{p}: беззбиток {b} не там, де payoff перетинає нуль (v3 п.6)")
    # продані ноги: щонайменше 3 дні для Claude (claude.md §4) — інші методи лише попередження нижче
    if s.get("method") == "claude" and gen:
        for lg in legs:
            if lg.get("side") == "sell" and (dts[lg["expiry"]] - gen).total_seconds() / 86400 < 3:
                errs.append(f"{p}: Claude не продає ноги з dte < 3 (claude.md §4) (v3 п.8)")


def semantic_errors_v3(d, portfolio=None, live=False):
    """live=True — живий денний файл (не _sample і не docs/schemas/examples): describe_only — помилка."""
    errs, warns = [], []
    for path, o in walk(d):
        if isinstance(o, dict) and isnum(o.get("lo")) and isnum(o.get("hi")) and o["lo"] > o["hi"]:
            errs.append(f"{path}: lo > hi (v3 п.1)")
        if isinstance(o, str) and ("<заповни" in o or re.fullmatch(r"<[^<>]*\|[^<>]*>", o.strip())):
            errs.append(f"{path}: незаповнене місце зі скелета desk_prep ({o[:50]!r})")
    setups = [s for s in d.get("setups") or [] if isinstance(s, dict)]
    by_id = {}
    for i, s in enumerate(setups):
        if s.get("id") in by_id:
            errs.append(f"$.setups[{i}]: id «{s.get('id')}» повторюється (v3 п.2)")
        by_id[s.get("id")] = s
    meth = d.get("methodologies") or {}
    try:
        day = datetime.strptime(d.get("date", ""), "%Y-%m-%d")
        late_dec = day.month == 12 and 15 <= day.day <= 31
        weekend = day.weekday() >= 5
    except ValueError:
        late_dec = weekend = False
    dt_ref = {x.get("id"): x for x in (_ref_json("doubletop_options.json").get("strategies") or []) if isinstance(x, dict)}
    cl_ref = {x.get("id"): x for x in (_ref_json("claude_playbook.json").get("structures") or []) if isinstance(x, dict)}
    for i, s in enumerate(setups):
        p = f"$.setups[{i}] ({s.get('id')})"
        m, g = s.get("method"), s.get("grade")
        mo = meth.get(m) or {}
        if s.get("id") not in (mo.get("setup_ids") or []):
            errs.append(f"{p}: сетап не вказано в methodologies.{m}.setup_ids (v3 п.3)")
        if s.get("type") == "linear":
            check_trade({**s, "target": s.get("tp")}, p, errs)
            if m in ("s13", "claude"):
                errs.append(f"{p}: метод {m} публікує лише опціонні структури (v3 п.3)")
        else:
            options_errors(s, p, d, errs)
            if m == "savage":
                errs.append(f"{p}: Savage публікує лише лінійні сетапи (v3 п.3)")
        # стелі оцінок
        if m == "savage":
            if s.get("side") == "short" and s.get("asset") == "BTC" and worse_than(g, "B"):
                errs.append(f"{p}: шорт BTC за Savage не вище B (v3 п.7)")
            if mo.get("state_approx") and worse_than(g, "C"):
                errs.append(f"{p}: без даних стакану (state_approx) не вище C (v3 п.7)")
        elif m == "doubletop":
            htf = (mo.get("context") or {}).get("htf")
            side = s.get("side") or {"bull": "long", "bear": "short"}.get(s.get("view"))
            if ((htf == "up" and side == "short") or (htf == "down" and side == "long")) and worse_than(g, "B"):
                errs.append(f"{p}: контртренд до 1W не вище B (v3 п.7)")
            if s.get("type") == "options":
                debit = (s.get("net") or {}).get("type") == "debit" and s.get("view") in LONG_PREMIUM_VIEWS
                if debit and (mo.get("context") or {}).get("iv_state") == "expensive" and worse_than(g, "C"):
                    errs.append(f"{p}: купівля опціонів при дорогій IV не вище C (v3 п.7)")
                if debit and late_dec and worse_than(g, "B"):
                    errs.append(f"{p}: з 15.12 по 31.12 опціонні купівлі не вище B (v3 п.7)")
                ref = dt_ref.get(s.get("code"))
                if dt_ref and not ref:
                    errs.append(f"{p}: код «{s.get('code')}» немає в doubletop_options.json (v3 п.8)")
                elif ref and ref.get("board_use") == "never":
                    errs.append(f"{p}: {s.get('code')} має board_use=never — не публікується (v3 п.8)")
                elif ref and ref.get("board_use") == "describe_only":
                    msg = (f"{p}: {s.get('code')} у doubletop_options.json має board_use=describe_only — лише в "
                           f"тексті, не сетапом, до рішення власника (PROMPT 5.4 п.3, board-v3-spec §6.2)")
                    (errs if live else warns).append(msg)
        elif m == "s13":
            if g is not None:
                errs.append(f"{p}: S13 оцінок A/B/C не має, grade = null (v3 п.7)")
            ev = [x for x in mo.get("evaluated") or [] if isinstance(x, dict) and x.get("setup_id") == s.get("id")]
            if not ev or ev[0].get("fit") not in ("ok", "wait"):
                errs.append(f"{p}: сетап S13 має відповідати evaluated[] з fit ok/wait і цим setup_id (v3 п.3)")
        elif m == "claude":
            ref = cl_ref.get(s.get("code"))
            if cl_ref and (not ref or not ref.get("enabled")):
                errs.append(f"{p}: «{s.get('code')}» не ввімкнена структура claude_playbook.json (v3 п.8)")
            ca = mo.get((s.get("asset") or "").lower()) or {}
            rg = ca.get("regime")
            allowed = {"rich": {"cl-condor", "cl-put-credit", "cl-call-credit"},
                       "cheap": {"cl-debit-vertical"}, "fair": {"cl-debit-vertical"}}.get(rg, set())
            if rg and s.get("code") not in allowed:
                errs.append(f"{p}: режим {rg} не дозволяє {s.get('code')} (claude.md §3) (v3 п.8)")
            if rg == "fair" and worse_than(g, "B"):
                errs.append(f"{p}: режим fair — не вище B (v3 п.7)")
            if s.get("asset") == "ETH" and (s.get("net") or {}).get("type") == "credit" and worse_than(g, "B"):
                errs.append(f"{p}: продаж премії в ETH — не вище B (v3 п.7)")
            if late_dec and worse_than(g, "B"):
                errs.append(f"{p}: з 15.12 по 31.12 — не вище B (v3 п.7)")
            if weekend and worse_than(g, "B"):
                errs.append(f"{p}: вихідні (сб/нд UTC) — не вище B (claude.md §3) (v3 п.7)")
    # сьогоднішній сетап (active/watch) не може вже мати закритої угоди з тим самим id і датою відкриття
    if isinstance(portfolio, dict) and d.get("date"):
        for t in (portfolio.get("ledger") or []) + (portfolio.get("open") or []):
            if not isinstance(t, dict):
                continue
            s = by_id.get(t.get("setup_id"))
            closed_at = (t.get("exit") or {}).get("at")
            # Угоду закрили вже ПІСЛЯ складання файлу (перевірка рахунку кожні 4 год) — файл лишається чинним.
            # Без цього 20.12.2026 табло відкинуло власний свіжий файл і показувало 19.12.
            if closed_at and d.get("generated_at") and closed_at > d["generated_at"]:
                continue
            if s and s.get("status") in ("active", "watch") and t.get("opened") == d["date"] \
                    and t.get("status") == "closed":
                errs.append(f"$.setups ({s.get('id')}): статус {s.get('status')}, але в portfolio.json уже є закрита "
                            f"угода {t.get('id')} цього сетапу з датою {d['date']} (v3 узгодженість)")
    # методології ↔ сетапи
    for m, mo in meth.items():
        if not isinstance(mo, dict):
            continue
        ids = mo.get("setup_ids") or []
        for sid in ids:
            s = by_id.get(sid)
            if not s:
                errs.append(f"$.methodologies.{m}.setup_ids: «{sid}» немає в setups[] (v3 п.3)")
            elif s.get("method") != m:
                errs.append(f"$.methodologies.{m}.setup_ids: «{sid}» належить методу {s.get('method')} (v3 п.3)")
        if not ids and not mo.get("none_reason"):
            errs.append(f"$.methodologies.{m}: немає сетапів — none_reason обов'язковий (v3 п.3)")
    # S13 evaluated (ворота як у v1 п.7)
    s13 = meth.get("s13") or {}
    ref13 = {x["id"]: x for x in (_ref_json("s13_setups.json").get("setups") or []) if isinstance(x, dict) and x.get("id")}
    for i, s in enumerate(s13.get("evaluated") or []):
        if not isinstance(s, dict):
            continue
        p = f"$.methodologies.s13.evaluated[{i}] ({s.get('id')})"
        r = ref13.get(s.get("id"))
        if ref13 and not r:
            errs.append(f"{p}: id немає в data/desk/s13_setups.json (v3 п.9)")
            continue
        gates = {c.get("id") for c in (r or {}).get("checklist", []) if isinstance(c, dict) and c.get("gate")}
        gf = s.get("gates_failed") or []
        for x in gf:
            if r and x not in gates:
                errs.append(f"{p}: «{x}» не є воротами (gate:true) цього сетапу (v3 п.9)")
        if (s.get("fit") == "no") != (bool(gf) or bool(s.get("no_data"))):
            errs.append(f"{p}: fit=no тоді й лише тоді, коли gates_failed непорожній або no_data (v3 п.9)")
        if s.get("fit") == "no" and s.get("setup_id"):
            errs.append(f"{p}: fit=no не має setup_id (v3 п.9)")
        if s.get("setup_id") and s["setup_id"] not in by_id:
            errs.append(f"{p}: setup_id «{s['setup_id']}» немає в setups[] (v3 п.9)")
    # picks
    picks = [x for x in d.get("picks") or [] if isinstance(x, dict)]
    for i, pk in enumerate(picks):
        p = f"$.picks[{i}]"
        s = by_id.get(pk.get("setup_id"))
        if not s:
            errs.append(f"{p}: setup_id «{pk.get('setup_id')}» немає в setups[] (v3 п.2)")
            continue
        if s.get("status") not in ("active", "watch"):
            errs.append(f"{p}: у picks лише active/watch (v3 п.2)")
        if s.get("method") == "s13":
            pass
        elif s.get("grade") not in ("A", "B", "C"):
            errs.append(f"{p}: у picks лише оцінки A/B/C (v3 п.2, з 20.12.2026 C допускається з ризиком 0.25%)")
        if s.get("pick_score") != pk.get("pick_score"):
            errs.append(f"{p}: pick_score ≠ setups[{pk.get('setup_id')}].pick_score (v3 п.2)")
    if len({x.get("setup_id") for x in picks}) != len(picks):
        errs.append("$.picks: сетап повторюється (v3 п.2)")
    scores = [x.get("pick_score") for x in picks]
    if all(isnum(x) for x in scores) and scores != sorted(scores, reverse=True):
        errs.append("$.picks: не відсортовано за pick_score (v3 п.2)")
    if [x.get("rank") for x in picks] != list(range(1, len(picks) + 1)):
        errs.append("$.picks: rank має йти 1, 2, 3 без пропусків (v3 п.2)")
    # драбина
    lad = d.get("ladder") or {}
    for a in ("btc", "eth"):
        rows = [r for r in ((lad.get(a) or {}).get("expiries") or []) if isinstance(r, dict)]
        dtes = [r.get("dte") for r in rows]
        if all(isnum(x) for x in dtes) and dtes != sorted(dtes):
            errs.append(f"$.ladder.{a}.expiries: рядки мають іти за зростанням dte (v3 п.10)")
        codes = {r.get("code") for r in rows}
        for j, r in enumerate(rows):
            for sid in r.get("used_by") or []:
                if sid not in by_id:
                    errs.append(f"$.ladder.{a}.expiries[{j}].used_by: «{sid}» немає в setups[] (v3 п.10)")
            rg = r.get("range_1s")
            if isinstance(rg, list) and len(rg) == 2 and isnum(rg[0]) and isnum(rg[1]) and rg[0] > rg[1]:
                errs.append(f"$.ladder.{a}.expiries[{j}].range_1s: нижня межа більша за верхню (v3 п.10)")
        for s in setups:
            if s.get("type") == "options" and (s.get("asset") or "").lower() == a and rows \
                    and s.get("expiry") not in codes:
                warns.append(f"setups ({s.get('id')}): експірації {s.get('expiry')} немає в ladder.{a}")
    # паперові плани
    rules = (portfolio or {}).get("rules") or {}
    for i, t in enumerate(d.get("paper_trades") or []):
        t = t or {}
        plan = t.get("plan") or {}
        if t.get("setup_id") not in by_id:
            errs.append(f"$.paper_trades[{i}]: setup_id «{t.get('setup_id')}» немає в setups[] (v3 п.11)")
        if isnum(plan.get("risk_pct")) and isnum(rules.get("risk_per_trade_max_pct")) \
                and plan["risk_pct"] > rules["risk_per_trade_max_pct"]:
            errs.append(f"$.paper_trades[{i}]: risk_pct вище межі правил (v3 п.11)")
        if isnum(plan.get("leverage")) and isnum(rules.get("max_leverage")) and plan["leverage"] > rules["max_leverage"]:
            errs.append(f"$.paper_trades[{i}]: плече вище межі правил (v3 п.11)")
    # Лист: оцінка сетапу в рядку «🧭 Сетапи дня» — словом (A «сильний», B «середній», C «слабкий»), інакше
    # читач не відрізнить рекомендацію від слабкої ідеї (C на табло поза «найкращими»).
    word = {"A": "сильн", "B": "середн", "C": "слабк"}
    best = {}
    for s in setups:
        if s.get("status") in ("active", "watch") and s.get("grade") in GRADE_RANK:
            m = str(s.get("method") or "").lower()
            if m not in best or GRADE_RANK[s["grade"]] < GRADE_RANK[best[m]]:
                best[m] = s["grade"]
    for i, line in enumerate(d.get("mail_lines") or []):
        if not isinstance(line, str):
            continue
        low = line.lower()
        head = low.split(":")[0]
        m = next((k for k in ("savage", "doubletop", "s13", "claude") if k in head), None)
        g = next((x for x in ("A", "B", "C") if f"({x.lower()})" in low or (x == "C" and "(с)" in low)), None)
        if g is None and m and "без угоди" not in low:
            g = best.get(m)
        if g and word[g] not in low:
            errs.append(f"$.mail_lines[{i}]: оцінку {g} напиши словом «{word[g]}{'ий' if g != 'B' else 'ій'}» "
                        f"(напр. «… (слабкий, лише вивчати)»)")
        if len(line) > 160:
            warns.append(f"$.mail_lines[{i}]: рядок {len(line)} симв. — у листі лише конкретика, ≤120")
    size = len(json.dumps(d, ensure_ascii=False, separators=(",", ":")).encode("utf-8"))   # як пише desk_assemble
    if size > MAX_DAY_BYTES_V3:
        errs.append(f"$: денний файл {size} байт > {MAX_DAY_BYTES_V3} (v3 п.12)")
    return errs, warns


# ─────────────────────────────────────────── публічність §7.4 п.9, §12
PRIVATE_PATTERNS = [
    (re.compile(r"t\.me/|telegram\.me/", re.I), "посилання на Telegram"),
    (re.compile(r"/Users/|/home/|~/|[A-Z]:\\\\", re.I), "локальний шлях"),
    (re.compile(r"trader-desk|/private/|inbox-\d{4}", re.I), "шлях до приватних матеріалів"),
]
QUOTE_RE = re.compile(r"«([^»]{1,2000})»|“([^”]{1,2000})”")
SKIP_LEN_KEYS = {"url", "slug"}


def _parse_names(text):
    names = []
    for line in text.splitlines():
        if line.strip().startswith("re:"):   # приватні фразові правила — див. load_private_phrases
            continue
        for part in line.split("#", 1)[0].split(","):
            part = part.strip()
            if len(part) >= 3:
                names.append(part)
    return list(dict.fromkeys(names))   # дублі в списку рахували збіги двічі


def load_denylist():
    """Список заборонених імен: 1) змінна DESK_DENYLIST_TEXT (вміст: рядки або коми — так його передає секрет
    GitHub `DESK_DENYLIST` у deploy-site і середовище рутини); 2) файл за шляхом DESK_DENYLIST або
    ~/.config/btc-desk/denylist.txt. Самих імен у репозиторії немає. None — списку немає (перевірку імен пропущено)."""
    txt = os.environ.get("DESK_DENYLIST_TEXT", "")
    if txt.strip():
        return _parse_names(txt)
    path = os.environ.get("DESK_DENYLIST") or os.path.expanduser("~/.config/btc-desk/denylist.txt")
    if not os.path.exists(path):
        return None
    with open(path, encoding="utf-8") as f:
        return _parse_names(f.read())


def _deny_text():
    txt = os.environ.get("DESK_DENYLIST_TEXT", "")
    if txt.strip():
        return txt
    path = os.environ.get("DESK_DENYLIST") or os.path.expanduser("~/.config/btc-desk/denylist.txt")
    try:
        with open(path, encoding="utf-8") as f:
            return f.read()
    except OSError:
        return None


def load_private_phrases():
    """Фразові правила, зміст яких сам приватний (місто, подробиці S13): рядки «re:<регулярка>» у тому ж
    приватному списку (файл або секрет DESK_DENYLIST, кожне правило — окремим рядком). У коді лишається тільки
    механізм, щоб публічний валідатор не переказував того, що захищає."""
    txt = _deny_text() or ""
    rules = []
    for line in dict.fromkeys(x.strip() for x in txt.splitlines()):   # дублі правил «re:…» — один раз
        if not line.startswith("re:"):
            continue
        try:
            rules.append((re.compile(line[3:].strip(), re.I), "приватна фраза зі списку"))
        except re.error:
            print("! validate_desk: у приватному списку зламана регулярка (рядок re:) — пропущено")
    return rules


def _deny_note(deny):
    if deny is not None:
        return "підключено"
    msg = "НЕМАЄ — перевірку імен пропущено"
    if os.environ.get("GITHUB_ACTIONS"):
        # анотація в інтерфейсі Actions: власник бачить, що секрет DESK_DENYLIST не задано
        print("::warning title=validate_desk::немає списку імен (секрет DESK_DENYLIST) — справжні імена не перевірено")
    return msg


def public_errors(d, deny):
    errs = []
    pats = [re.compile(rf"(?<!\w){re.escape(n)}(?!\w)", re.I) for n in deny or []]
    for path, v in walk(d):
        if not isinstance(v, str):
            continue
        key = path.rsplit(".", 1)[-1]
        if key not in SKIP_LEN_KEYS and len(v) > MAX_TEXT:
            errs.append(f"{path}: текст довший за {MAX_TEXT} символів (публічність)")
        for m in QUOTE_RE.finditer(v):
            q = m.group(1) or m.group(2) or ""
            if len(q.split()) > MAX_QUOTE_WORDS:
                errs.append(f"{path}: цитата в лапках довша за {MAX_QUOTE_WORDS} слів (публічність)")
        for rx, why in PRIVATE_PATTERNS:
            if rx.search(v):
                errs.append(f"{path}: {why} (публічність)")
        for rx in pats:
            if rx.search(v):
                errs.append(f"{path}: ім'я зі списку заборонених (публічність)")
    return errs


# ─────────────────────────────────────────── звірка з файлами скриптів §7.4 п.8 (попередження)
def source_warnings(d):
    w = []
    def rj(rel):
        try:
            with open(os.path.join(ROOT, rel), encoding="utf-8") as f:
                return json.load(f)
        except (OSError, ValueError):
            return {}
    night = rj("data/night.json")
    if isinstance(d.get("skew_index"), dict) and isinstance(night.get("skew_index"), dict):
        if d["skew_index"].get("value") != night["skew_index"].get("value"):
            w.append("skew_index.value відрізняється від data/night.json")
    if isinstance(d.get("night_monitor"), dict) and isinstance(night.get("night_monitor"), dict):
        if d["night_monitor"].get("alarms_count") != night["night_monitor"].get("alarms_count"):
            w.append("night_monitor.alarms_count відрізняється від data/night.json")
    cg = (rj("data/desk/cme_gaps.json") or {}).get("current") or {}
    if isinstance(d.get("cme_gap"), dict) and cg and d["cme_gap"].get("gap_pct") != cg.get("gap_pct"):
        w.append("cme_gap.gap_pct відрізняється від data/desk/cme_gaps.json → current")
    ob = rj("data/options_BTC.json")
    if isinstance(d.get("options"), dict) and ob.get("code") == d["options"].get("code") \
            and d["options"].get("max_pain") != ob.get("max_pain"):
        w.append("options.max_pain відрізняється від data/options_BTC.json (та сама експірація)")
    return w


# ─────────────────────────────────────────── запуск
def check_file(path, deny, sample=False, portfolio=None):
    with open(path, encoding="utf-8") as f:
        d = json.load(f)
    base = os.path.basename(path)
    if sample and isinstance(d, dict):
        d = {k: v for k, v in d.items() if k not in SAMPLE_FIELDS}
    tag = d.get("schema") if isinstance(d, dict) else None
    if base in ("portfolio.json", "stats.json"):
        kind = "desk_portfolio" if base == "portfolio.json" else "desk_stats"
        fn = SCHEMA_BY_TAG.get(tag) if str(tag).startswith(kind) else None
        if not fn:
            return [f"$.schema: {tag!r} — очікувалось {kind}/v1 або {kind}/v3"], []
        return schema_errors(d, fn) + public_errors(d, deny), []
    body = dict(d)
    if sample:
        for k in SAMPLE_FIELDS:
            body.pop(k, None)
    if tag == "desk_day/v3":
        live = not sample and "examples" not in path.replace(os.sep, "/").split("/")
        sem, warns = semantic_errors_v3(body, portfolio, live=live)
        errs = schema_errors(body, "desk_day.v3.json") + sem + public_errors(body, deny)
        if not sample and "examples" not in path.replace(os.sep, "/").split("/"):
            for i, s in enumerate(body.get("setups") or []):
                if isinstance(s, dict) and s.get("type") == "options" and s.get("price_source") != "deribit_ticker":
                    errs.append(f"$.setups[{i}] ({s.get('id')}): price_source={s.get('price_source')!r} — у живому "
                                f"файлі ціни лише з Deribit через structure_pricer (desk_assemble.py --price) (v3 п.6)")
        return errs, warns
    if tag != "desk_day/v1":
        return [f"$.schema: {tag!r} — очікувалось desk_day/v1 або desk_day/v3"], []
    errs = schema_errors(body, "desk_day.v1.json") + semantic_errors(body, portfolio) + public_errors(body, deny)
    warns = [] if sample else source_warnings(body)
    return errs, warns


PUBLIC_SCOPE = ("research", "docs", os.path.join("data", "desk"), "PROMPT.md", "ROUTINE_PROMPT.md",
                "scripts", "tests", "reports", ".github", "data", "README.md", "journal.md")
PUBLIC_EXT = (".md", ".json", ".py", ".yml", ".yaml", ".txt")
# сам валідатор містить шаблони шляхів (~/.config, trader-desk) як механізм — правила шляхів до нього не застосовуємо
SELF_PATH = os.path.join("scripts", "validate_desk.py")


# Фразові правила для плейбуків і доків (вада --all-public: список імен не ловить переказ приватного).
# Шукаємо в одному рядку; America/Vancouver (часовий пояс звітів v1) — не місто власника в тексті, не ловимо.
PHRASE_RULES = [
    # особисті подробиці S13 і місто власника — приватні правила «re:…» у списку (load_private_phrases)
    (re.compile(r"баз[аиі] «?Курси»?|«Курси»|\b[a-z]+-expert\b"), "внутрішня кухня (база курсів, скіли)"),
]


def public_files():
    """Відстежувані git .md/.json у research/, docs/, data/desk/ + PROMPT.md, ROUTINE_PROMPT.md (вада №33),
    а також нові, ще не додані в git і не ігноровані (щоб рев'ю-файли не проскочили в перший коміт)."""
    try:
        out = subprocess.run(["git", "-C", ROOT, "ls-files", "--", *PUBLIC_SCOPE], capture_output=True, text=True,
                             timeout=20, check=True).stdout.split("\n")
        out += subprocess.run(["git", "-C", ROOT, "ls-files", "--others", "--exclude-standard", "--", *PUBLIC_SCOPE],
                              capture_output=True, text=True, timeout=20, check=True).stdout.split("\n")
        files = [os.path.join(ROOT, f) for f in out if f.strip()]
    except (OSError, subprocess.SubprocessError):
        files = []
        for sc in PUBLIC_SCOPE:
            full = os.path.join(ROOT, sc)
            if os.path.isfile(full):
                files.append(full)
            for dp, _, fns in os.walk(full):
                files += [os.path.join(dp, f) for f in fns]
    return sorted(set(f for f in files if f.endswith(PUBLIC_EXT) and os.path.exists(f)
                      and "_rejected" not in f and "__pycache__" not in f))


def scan_public(files, deny):
    """Рядок за рядком: Telegram, локальні та приватні шляхи, імена зі списку заборонених."""
    pats = [(re.compile(rf"(?<!\w){re.escape(n)}(?!\w)", re.I), "ім'я зі списку заборонених") for n in deny or []]
    priv = load_private_phrases()
    found = []
    for fp in files:
        try:
            with open(fp, encoding="utf-8") as f:
                lines = f.read().splitlines()
        except (OSError, UnicodeDecodeError):
            continue
        rel = os.path.relpath(fp, ROOT)
        rules = (priv + pats) if rel == SELF_PATH else (PRIVATE_PATTERNS + PHRASE_RULES + priv + pats)
        for i, ln in enumerate(lines, 1):
            for rx, why in rules:
                if rx.search(ln):
                    found.append(f"{rel}:{i}: {why}")
    return found


SCHEMA_BY_TAG = {
    "desk_day/v1": "desk_day.v1.json", "desk_day/v3": "desk_day.v3.json",
    "desk_portfolio/v1": "desk_portfolio.v1.json", "desk_portfolio/v3": "desk_portfolio.v3.json",
    "desk_stats/v1": "desk_stats.v1.json", "desk_stats/v3": "desk_stats.v3.json",
}


def main():
    ap = argparse.ArgumentParser(description="Перевірка data/desk/*.json (схема + §7.4 + публічність)")
    ap.add_argument("files", nargs="*")
    ap.add_argument("--sample", action="store_true", help="перевірити data/desk/_sample (поля sample дозволені)")
    ap.add_argument("--latest", action="store_true", help="лише останній денний файл")
    ap.add_argument("--quarantine", action="store_true", help="невалідні денні файли перенести в data/desk/_rejected/")
    ap.add_argument("--all-public", action="store_true",
                    help="сканувати відстежувані .md/.json (research/, docs/, data/desk/, PROMPT.md) на приватне")
    a = ap.parse_args()
    if a.all_public:
        deny = load_denylist()
        files = public_files()
        found = scan_public(files, deny)
        print(f"validate_desk --all-public: файлів {len(files)}; список імен: " + _deny_note(deny))
        for x in found[:200]:
            print("   - " + x)
        print("✓ приватного не знайдено" if not found else f"✗ знахідок: {len(found)}")
        sys.exit(1 if found else 0)
    folder = os.path.join(DESK, "_sample") if a.sample else DESK
    files = a.files or sorted(p for p in glob.glob(os.path.join(folder, "*.json"))
                              if DAY_RE.match(os.path.basename(p)))
    if a.latest:
        if not files:
            print(f"✗ денного файлу немає в {os.path.relpath(folder, ROOT)} — перевіряти нічого (5.7 не записав файл?)")
            sys.exit(1)
        files = files[-1:]
    if not a.files:
        files += [p for p in (os.path.join(folder, "portfolio.json"), os.path.join(folder, "stats.json")) if os.path.exists(p)]
    deny = load_denylist()
    portfolio = None
    try:
        with open(os.path.join(folder, "portfolio.json"), encoding="utf-8") as f:
            portfolio = json.load(f)
    except (OSError, ValueError):
        pass
    print(f"validate_desk: файлів {len(files)}; список імен: " + _deny_note(deny))
    bad = 0
    for p in files:
        try:
            errs, warns = check_file(p, deny, a.sample or "_sample" in p, portfolio)
        except (OSError, ValueError) as e:
            errs, warns = [f"не читається як JSON: {e}"], []
        rel = os.path.relpath(p, ROOT)
        if errs:
            bad += 1
            print(f"✗ {rel}: помилок {len(errs)}")
            for e in errs[:40]:
                print("   - " + e)
            if a.quarantine and DAY_RE.match(os.path.basename(p)) and "_sample" not in p:
                dst = os.path.join(DESK, "_rejected")
                os.makedirs(dst, exist_ok=True)
                shutil.move(p, os.path.join(dst, os.path.basename(p)))
                print(f"   → перенесено в data/desk/_rejected/ (збірка візьме попередній валідний файл)")
        else:
            print(f"✓ {rel}")
        for w in warns:
            print("   ! " + w)
    sys.exit(1 if bad else 0)


if __name__ == "__main__":
    main()
