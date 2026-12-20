#!/usr/bin/env python3
"""Табло v3: денний файл data/desk/<дата>.json, ціни опціонних сетапів, picks, паперовий рахунок, статистика.

Принцип «числа пише скрипт, слова пише рутина» (docs/board-v3-spec.md §7, §9). Кожен режим — з --date <DATE>
(дата рутини; обов'язкова, вада №29в):

  (без прапорців)  чернетка: spot і ladder (data/options_ladder.json), options (options_BTC/ETH.json),
                   night_monitor і skew_index (night.json / skew.json), cme_gap (data/desk/cme_gaps.json → current),
                   polymarket (polymarket.json → markets), forecasts (journal.md), sources[]. Блок, старший за
                   20 год, стає null, а в sources — ok:false «застаріло: <час>» (вада №20). Службові поля, яких
                   немає в схемі, відкидаються. Тексти рутини (summary, levels, methodologies, setups, picks,
                   paper_trades, mail_lines, ladder.comment, options.meaning, назви Polymarket) зберігаються.
  --merge FILE     влити тексти рутини з JSON: summary, levels, mail_lines (замінюються); methodologies
                   (по методу); setups (по id, + remove_setups: [id]); ladder_comment; ladder_notes
                   {btc|eth: {код: текст}}; why_top {setup_id: текст}; options_meaning, eth_meaning;
                   polymarket {slug: {title, note}}.
  --price          опціонні сетапи → scripts/structure_pricer.py на живих котируваннях Deribit: ціни ніг, net,
                   комісії, max_profit/max_loss, беззбитки, payoff (25 точок + страйки й беззбитки), греки, pop, rr, em, dte; rr лінійних;
                   ladder.used_by; pick_score (§7.6), picks (≤5), agree_with. Структура, яку не вдалося оцінити
                   (немає інструмента в книзі, необмежений збиток, жодної ціни з прибутком), знімається з setups[]
                   з причиною в none_reason методу. Нога без bid/ask → status "infeasible".
                   --sample-quotes: штучні котирування (Блек–Шоулз з ATM IV драбини) ЛИШЕ для превʼю;
                   у живому файлі validate_desk.py таке відхиляє.
  --paper          паперовий рахунок і модельна доріжка: лінійні угоди — 5-хв свічки Deribit (v2 §10.4),
                   опціонні — переоцінка за котируваннями (structure_pricer), на експірації — ціна поставки Deribit;
                   правила виходу: Claude — claude_playbook (50% / 2× премії, 2× / 50% дебету), інші — +50% від
                   макс. прибутку; остання перевірка перед експірацією (< 24 год) → закрити. Капітал, крива,
                   пороги, темп, реалістичність — з нуля з ledger.
                   --close-trade PT-…:reason — закрити опціонну угоду за котируваннями зараз (правило методу, яке
                   скрипт не бачить: дельта-стоп, злам тренду…). reason: tp1|stop|invalidated|time.
  --plan           нові паперові угоди з picks (правила рахунку §8.2) + модельна доріжка: кожен active-сетап, який
                   рахунок $500 не потягне, іде в ledger зі статусом "infeasible" (у R рахується, у капітал ні).
  --stats          data/desk/stats.json v3 з нуля: методи side-by-side (Savage / DOUBLETOP / S13 / Claude),
                   прогнози з journal.md, сигнали з data/signals.jsonl. Уроки й ваги зберігаються (ваги — лише
                   неділя і ≥20 закритих за 60 днів).

Порядок у рутині (PROMPT.md ШАГ 5): --paper → чернетка → (тексти й ноги рутини) → --merge … --price →
validate_desk.py --latest → --plan --stats → validate_desk.py --latest → push.
Мережа: лише публічні GET Deribit без ключів. Навчальна аналітика, не фінпорада; угод скрипт не відкриває.
"""
import argparse
import json
import math
import os
import random
import re
import sys
import urllib.parse
from datetime import datetime, timedelta, timezone

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from desk_common import get_json  # noqa: E402
from options_ladder import code_to_dt  # noqa: E402
from structure_pricer import (YEAR_S, _ncdf, bs_price, fetch_quotes, leg_fee_usd,  # noqa: E402
                              normalize_leg, price_structure)

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DATA = os.path.join(ROOT, "data")
DESK = os.path.join(DATA, "desk")
SCHEMA_FILE = os.path.join(ROOT, "docs", "schemas", "desk_day.v3.json")
with open(SCHEMA_FILE, encoding="utf-8") as _f:
    SCHEMA = json.load(_f)

API = "https://www.deribit.com/api/v2/public/"
MAX_AGE_H = 20
METHODS = ("savage", "doubletop", "s13", "claude")
PREFIX = {"savage": "sav", "doubletop": "dt", "s13": "s13", "claude": "cl"}
MIN_CONTRACT = {"BTC": 0.1, "ETH": 1.0}
# Паперовий рахунок $500 рахує опціони найменшим лотом OKX/Bybit (0.01 BTC, 0.1 ETH); ціни лишаються Deribit.
# Лот Deribit (0.1 BTC) дає збиток $50–200 на одну структуру — у рахунок $500 вона не влазить ніколи (20.12.2026).
ACCOUNT_MIN_LOT = {"BTC": 0.01, "ETH": 0.1}
GRADE_ORDER = {"A": 0, "B": 1, "C": 2, None: 3}
LADDER_ROWS = 10
EVENTS_PER_ROW = 8   # desk_day.v3.json: ladder_row.events_inside maxItems
PAYOFF_POINTS = 25   # + страйки й беззбитки; ≈1,2 КБ на структуру (ліміт денного файлу 80 КБ, v3 п.12)
HOLD_H = 72                      # лінійна угода (крім Savage) закривається за часом через 72 год після входу (виведено)
MILESTONES = [5000, 50000, 500000, 5000000]
DAY_RE = re.compile(r"^(\d{4}-\d{2}-\d{2})\.json$")
MODEL_NOTE_EXPIRED = "модель: входу не було до valid_until"
MODEL_NOTE_CANCELLED = "модель: скасовано, свічка відкрилась за стопом"


# ─────────────────────────────────────────────────────────────── дрібниці
def rj(path, default=None):
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return default


DAY_SOFT_LIMIT = 74_000   # запас до MAX_DAY_BYTES_V3 = 80 000 у validate_desk


def day_bytes(d):
    return len(json.dumps(d, ensure_ascii=False, separators=(",", ":")).encode("utf-8"))


def _thin_payoff(s):
    """Проріджує payoff удвічі, лишаючи краї, страйки ніг і беззбитки (злами ламаної)."""
    pts = s.get("payoff") or []
    if len(pts) <= 13:
        return False
    keep = {lg.get("strike") for lg in s.get("legs") or []} | set(s.get("breakevens") or [])
    out = [p for i, p in enumerate(pts) if i % 2 == 0 or i == len(pts) - 1 or p.get("price") in keep]
    if len(out) >= len(pts):
        return False
    s["payoff"] = out
    return True


def fit_day_size(d):
    """Друкує розмір денного файлу; якщо він близько до ліміту — проріджує payoff опціонних сетапів."""
    n = day_bytes(d)
    for _ in range(3):
        if n <= DAY_SOFT_LIMIT:
            break
        if not any([_thin_payoff(s) for s in d.get("setups") or [] if isinstance(s, dict)]):
            break
        n2 = day_bytes(d)
        print(f"⚠ денний файл {n} байт > {DAY_SOFT_LIMIT}: payoff проріджено → {n2} байт")
        n = n2
    print(f"денний файл: {n} байт (ліміт validate_desk 80 000)" + ("" if n <= 80_000 else " — ЗАВЕЛИКИЙ: скороти тексти why/why_more"))
    return n


def wj(path, obj, compact=False):
    """compact=True — денний файл: без відступів і пробілів, бо validate_desk міряє розмір (ліміт 80 КБ)."""
    text = (json.dumps(obj, ensure_ascii=False, separators=(",", ":"), allow_nan=False) if compact
            else json.dumps(obj, ensure_ascii=False, indent=1, allow_nan=False)) + "\n"
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        f.write(text)
    os.replace(tmp, path)


def isnum(v):
    return isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(v)


def iso(dt):
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def parse_ts(v):
    """ISO / '2026-12-02 06:55:21' / epoch (с або мс) → aware datetime UTC або None."""
    if isnum(v):
        v = v / 1000 if v > 1e11 else v
        return datetime.fromtimestamp(v, timezone.utc)
    if not isinstance(v, str) or len(v) < 10:
        return None
    s = v.strip().replace(" ", "T", 1).replace("Z", "+00:00")
    try:
        dt = datetime.fromisoformat(s)
    except ValueError:
        try:
            dt = datetime.strptime(s[:10], "%Y-%m-%d")
        except ValueError:
            return None
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def r2(v, n=2):
    return None if not isnum(v) else round(float(v), n)


def mean(xs):
    xs = [x for x in xs if isnum(x)]
    return sum(xs) / len(xs) if xs else None


def wilson(k, n, z=1.96):
    if n <= 0:
        return None
    p = k / n
    den = 1 + z * z / n
    c = (p + z * z / (2 * n)) / den
    h = z * math.sqrt(p * (1 - p) / n + z * z / (4 * n * n)) / den
    return [round(max(0.0, c - h), 3), round(min(1.0, c + h), 3)]


def dget(method, **params):
    return get_json(API + method + "?" + urllib.parse.urlencode(params), tries=2)["result"]


def day_path(date):
    return os.path.join(DESK, f"{date}.json")


def day_files(upto=None):
    try:
        names = sorted(f for f in os.listdir(DESK) if DAY_RE.match(f))
    except OSError:
        return []
    out = [(DAY_RE.match(f).group(1), os.path.join(DESK, f)) for f in names]
    return [x for x in out if upto is None or x[0] <= upto]


# ─────────────────────────────────────────────────── обрізання за схемою (білий список полів)
def resolve(node):
    while isinstance(node, dict) and "$ref" in node:
        cur = SCHEMA
        for part in node["$ref"].split("#", 1)[1].lstrip("/").split("/"):
            cur = cur[part]
        node = {**cur, **{k: v for k, v in node.items() if k != "$ref"}}
    return node


def props_of(node):
    node = resolve(node)
    props = dict(node.get("properties", {}))
    for sub in node.get("allOf", []):
        props.update({k: v for k, v in props_of(sub).items() if k not in props or props[k] is True})
    return props


def closed(node):
    node = resolve(node)
    return node.get("additionalProperties") is False or node.get("unevaluatedProperties") is False \
        or any(closed(s) for s in node.get("allOf", []))


def prune(v, node):
    node = resolve(node)
    if "anyOf" in node:
        for sub in node["anyOf"]:
            sub_r = resolve(sub)
            t = sub_r.get("type")
            if (v is None and t == "null") or (isinstance(v, dict) and (t == "object" or "properties" in sub_r
                                                                       or "allOf" in sub_r)) \
                    or (isinstance(v, list) and t == "array"):
                return prune(v, sub)
        return v
    if isinstance(v, dict):
        props = props_of(node)
        out = {}
        for k, x in v.items():
            if k in props:
                out[k] = prune(x, props[k]) if props[k] is not True else x
            elif not closed(node):
                out[k] = x
        return out
    if isinstance(v, list) and isinstance(node.get("items"), dict):
        mx = node.get("maxItems")
        v = [prune(x, node["items"]) for x in v]
        return v[:mx] if mx else v
    return v


def defs(name):
    return SCHEMA["$defs"][name]


# ─────────────────────────────────────────────────────────────── чернетка
def fresh(ts, now):
    """(ok, note): файл свіжий, якщо час є і він не старший за MAX_AGE_H."""
    t = parse_ts(ts)
    if not t:
        return False, "у файлі немає часу"
    age = (now - t).total_seconds() / 3600
    if age > MAX_AGE_H:
        return False, f"застаріло: {iso(t)}"
    return True, None


def fmt(v):
    if not isnum(v):
        return "—"
    return f"${v / 1000:.1f}k".replace(".0k", "k") if v >= 10000 else f"${v:,.0f}".replace(",", " ")


def options_block(raw, asset, prev, now, dvol=None):
    if not isinstance(raw, dict) or not raw.get("code") or not isnum(raw.get("max_pain")):
        return None
    o = {"asset": asset, "expiry": raw.get("expiry"), "code": raw.get("code"), "spot": raw.get("spot"),
         "max_pain": raw.get("max_pain"),
         "pc_ratio": raw.get("pc_ratio") if isnum(raw.get("pc_ratio")) else raw.get("pc"),
         "call_oi": raw.get("call_oi"), "put_oi": raw.get("put_oi"), "wall_call": raw.get("wall_call"),
         "wall_put": raw.get("wall_put"), "em_1sigma_usd": raw.get("em_1sigma_usd"),
         "max_pain_sigma": raw.get("max_pain_sigma")}
    try:
        ex = datetime.strptime(str(raw["expiry"])[:10], "%Y-%m-%d").replace(hour=8, tzinfo=timezone.utc)
        o["dte"] = round(max(0.0, (ex - now).total_seconds() / 86400), 2)
    except (KeyError, ValueError):
        o["dte"] = raw.get("dte") if isnum(raw.get("dte")) else 0
    st = [s for s in raw.get("strikes") or [] if isinstance(s, dict) and isnum(s.get("k"))]
    o["top_calls"] = (raw.get("top_calls") or [{"strike": s["k"], "oi": s.get("c", 0)}
                                               for s in sorted(st, key=lambda s: -(s.get("c") or 0))[:5]
                                               if s.get("c")])[:5]
    o["top_puts"] = (raw.get("top_puts") or [{"strike": s["k"], "oi": s.get("p", 0)}
                                             for s in sorted(st, key=lambda s: -(s.get("p") or 0))[:5]
                                             if s.get("p")])[:5]
    o["put_payout_at"] = (raw.get("put_payout_at") or [])[:4]
    if not isnum(o["em_1sigma_usd"]) and isnum(o["spot"]) and isnum(dvol):
        o["em_1sigma_usd"] = round(o["spot"] * dvol / 100 * math.sqrt(max(o["dte"], 0.01) / 365))
    if isnum(o["em_1sigma_usd"]) and o["em_1sigma_usd"] and isnum(o["spot"]):
        o["max_pain_sigma"] = round((o["max_pain"] - o["spot"]) / o["em_1sigma_usd"], 2)
    keep = prev.get("meaning") if isinstance(prev, dict) and prev.get("code") == o["code"] else None
    if keep:
        o["meaning"] = keep
    else:
        side = "вище" if o["max_pain"] > (o["spot"] or 0) else "нижче"
        sig = f" ({o['max_pain_sigma']:+.2f}σ)" if isnum(o.get("max_pain_sigma")) else ""
        o["meaning"] = [f"Max pain {side} ціни{sig}; стіна путів {fmt(o['wall_put'])}, стіна коллів "
                        f"{fmt(o['wall_call'])}. Тлумачення дня допише рутина."]
    return {k: v for k, v in o.items() if v is not None or k in ("call_oi", "put_oi", "wall_call", "wall_put",
                                                                 "em_1sigma_usd", "max_pain_sigma")}


def ladder_block(lad, prev, now):
    """data/options_ladder.json → ladder (§5.2): без експірованих, dte від «зараз», ≤10 рядків на монету."""
    prev = prev if isinstance(prev, dict) else {}
    out = {"generated_at": None, "btc": None, "eth": None, "events_next": [], "comment": prev.get("comment")}
    if not isinstance(lad, dict):
        return out, False, "файлу немає"
    ok, note = fresh(lad.get("generated_at"), now)
    out["generated_at"] = iso(parse_ts(lad["generated_at"])) if parse_ts(lad.get("generated_at")) else None
    if not ok:
        return out, False, note
    events = {}
    for cur in ("BTC", "ETH"):
        a = (lad.get("assets") or {}).get(cur)
        if not isinstance(a, dict) or not isnum(a.get("spot")):
            continue
        old_notes = {r.get("code"): r.get("note") for r in ((prev.get(cur.lower()) or {}).get("expiries") or [])
                     if isinstance(r, dict)}
        rows = []
        for r in a.get("expiries") or []:
            if not isinstance(r, dict) or not r.get("code"):
                continue
            try:
                ex = code_to_dt(r["code"])
            except (ValueError, KeyError):
                continue
            dte = (ex - now).total_seconds() / 86400
            if dte <= 0:
                continue
            for e in r.get("events_inside") or []:
                if isinstance(e, dict) and parse_ts(e.get("utc")) and parse_ts(e["utc"]) > now:
                    events[(e["utc"], e.get("name"))] = e
            x = dict(r, dte=round(dte, 2), used_by=[], note=old_notes.get(r["code"]))
            evs = [e for e in r.get("events_inside") or []
                   if isinstance(e, dict) and parse_ts(e.get("utc")) and parse_ts(e["utc"]) > now]
            if len(evs) > EVENTS_PER_ROW:   # схема: ≤8 подій на серію; дальні місячні мають більше — спершу прибираємо medium
                hi_ = [e for e in evs if e.get("tier") == "high"]
                evs = (hi_ if len(hi_) >= EVENTS_PER_ROW else
                       sorted(hi_ + [e for e in evs if e.get("tier") != "high"][:EVENTS_PER_ROW - len(hi_)],
                              key=lambda e: e["utc"]))[:EVENTS_PER_ROW]
            x["events_inside"] = evs
            # серія пізніша за кінець календаря подій: вважаємо, що подія Є (продаж премії заборонено)
            x["has_high_event"] = (any(e.get("tier") == "high" for e in x["events_inside"])
                                   or r.get("events_complete") is False)
            rows.append(prune(x, defs("ladder_row")))
        rows.sort(key=lambda r: r["dte"])
        if len(rows) > LADDER_ROWS:   # дальні місячні (far) лишаємо завжди: на них правила «від 30 днів» і дальні ноги
            far = [r for r in rows if r.get("far")][:LADDER_ROWS // 2]
            rows = sorted([r for r in rows if not r.get("far")][:LADDER_ROWS - len(far)] + far, key=lambda r: r["dte"])
        out[cur.lower()] = {"spot": a["spot"], "expiries": rows}
    out["events_next"] = [prune(e, defs("event")) for _, e in sorted(events.items())][:8]
    return out, bool(out["btc"] or out["eth"]), None


JOURNAL_ROW = re.compile(r"^\|\s*(\d+)\s*\|(.+)\|\s*$")


def parse_journal(path):
    """journal.md → (open[], closed[]) рядків таблиць «Открытые» / «Закрытые»."""
    try:
        with open(path, encoding="utf-8") as f:
            lines = f.read().splitlines()
    except OSError:
        return None, None
    section, opened, closed_ = None, [], []
    for ln in lines:
        if ln.startswith("## "):
            low = ln.lower()
            section = "open" if "открыт" in low else "closed" if "закрыт" in low else None
            continue
        m = JOURNAL_ROW.match(ln.strip())
        if not m or not section:
            continue
        cells = [c.strip() for c in ln.strip().strip("|").split("|")]
        try:
            n = int(cells[0])
            p = float(cells[4].replace(",", "."))
        except (ValueError, IndexError):
            continue
        row = {"n": n, "text": cells[1][:280], "put": cells[2], "deadline": cells[3][:40], "p": p}
        if section == "closed" and len(cells) >= 8:
            row["outcome"] = cells[5]
            try:
                row["brier"] = float(cells[6].replace(",", "."))
            except ValueError:
                row["brier"] = None
            row["where"] = cells[7][:280] or None
            closed_.append(row)
        elif section == "open":
            opened.append(row)
    return opened, closed_


def ftype(text):
    t = text.lower()
    if "косн" in t or "touch" in t or "торкн" in t:
        return "touch"
    if "закро" in t or "close" in t or "закри" in t:
        return "close"
    if "диапазон" in t or "коридор" in t or "діапазон" in t:
        return "range"
    if "гэп" in t or "геп" in t or "gap" in t:
        return "gap"
    return "other"


def forecasts_block(date):
    opened, closed_ = parse_journal(os.path.join(ROOT, "journal.md"))
    if opened is None:
        return None
    prev = None
    for d, p in reversed(day_files()):
        if d < date:
            prev = rj(p, {}) or {}
            break
    was_open = {x.get("n") for x in ((prev or {}).get("forecasts") or {}).get("open") or [] if isinstance(x, dict)}
    out = {"open": [], "closed_today": []}
    for r in opened:
        if 0 <= r["p"] <= 1:
            out["open"].append({"n": r["n"], "text": r["text"], "deadline": r["deadline"], "p": r["p"],
                                "type": ftype(r["text"])})
    for r in closed_:
        if r["n"] in was_open and r.get("outcome") in ("0", "1") and isnum(r.get("brier")) and 0 <= r["p"] <= 1:
            out["closed_today"].append({"n": r["n"], "text": r["text"], "p": r["p"], "outcome": int(r["outcome"]),
                                        "brier": round(min(max(r["brier"], 0), 1), 4), "where": r.get("where")})
    return out


def refresh_dte(d):
    gen = parse_ts(d.get("generated_at"))
    for s in d.get("setups") or []:
        if isinstance(s, dict) and s.get("type") == "options" and s.get("expiry") and gen:
            try:
                s["dte"] = round(max(0.0, (code_to_dt(s["expiry"]) - gen).total_seconds() / 86400), 2)
            except (ValueError, KeyError):
                pass


def draft(date, out_path, now):
    prev = rj(out_path, {}) or {}
    night = rj(os.path.join(DATA, "night.json"), {}) or {}
    skew = rj(os.path.join(DATA, "skew.json"), {}) or {}
    cg = rj(os.path.join(DESK, "cme_gaps.json"), {}) or {}
    pm = rj(os.path.join(DATA, "polymarket.json"), {}) or {}
    ob = rj(os.path.join(DATA, "options_BTC.json"), {}) or {}
    oe = rj(os.path.join(DATA, "options_ETH.json"), {}) or {}
    lad = rj(os.path.join(DATA, "options_ladder.json"))

    d = {k: v for k, v in prev.items() if k not in ("sample", "sample_note")}
    d["schema"] = "desk_day/v3"
    d["date"] = date
    d["generated_at"] = iso(now)
    src = []

    def source(key, f, ts, ok_extra=True, note=None):
        ok, n2 = fresh(ts, now) if os.path.exists(os.path.join(ROOT, f)) else (False, "файлу немає")
        ok = ok and ok_extra
        src.append({"key": key, "ok": ok, "fetched_at": iso(parse_ts(ts)) if parse_ts(ts) else None,
                    "note": None if ok else (note or n2 or "даних немає")})
        return ok

    # нічний монітор і перекіс
    n_ok = source("night", "data/night.json", night.get("generated_at"), isinstance(night.get("night_monitor"), dict))
    d["night_monitor"] = prune(night["night_monitor"], defs("night_monitor")) if n_ok else None
    s_ok = source("skew", "data/skew.json", skew.get("generated_at"))
    sk = night.get("skew_index") if n_ok and isinstance(night.get("skew_index"), dict) else \
        (skew.get("skew_index") if s_ok else None)
    d["skew_index"] = prune(sk, defs("skew_index")) if isinstance(sk, dict) else None
    # CME
    c_ok = source("cme_gap", "data/desk/cme_gaps.json", cg.get("updated"), isinstance(cg.get("current"), dict))
    d["cme_gap"] = prune(cg["current"], defs("cme_gap")) if c_ok else None
    # опціони (найближча значима експірація)
    dvol = None
    for m in (night.get("night_monitor") or {}).get("metrics") or []:
        if isinstance(m, dict) and m.get("key") == "dvol" and isnum(m.get("value")):
            dvol = m["value"]
    ob_ok = source("options_btc", "data/options_BTC.json", ob.get("generated_at") or ob.get("updated"))
    oe_ok = source("options_eth", "data/options_ETH.json", oe.get("generated_at") or oe.get("updated"))
    obtc = options_block(ob, "BTC", prev.get("options"), now, dvol) if ob_ok else None
    if obtc:
        oeth = options_block(oe, "ETH", (prev.get("options") or {}).get("eth"), now) if oe_ok else None
        obtc["eth"] = prune(oeth, defs("options_eth")) if oeth else None
        d["options"] = prune(obtc, defs("options"))
    else:
        d["options"] = None
    # Polymarket
    p_ok = source("polymarket", "data/polymarket.json", pm.get("generated_at"))
    old_pm = {m.get("slug"): m for m in prev.get("polymarket") or [] if isinstance(m, dict)}
    mk = []
    for m in ((pm.get("markets") or []) if p_ok else [])[:8]:
        if not isinstance(m, dict):
            continue
        x = prune(m, defs("pm_market"))
        o = old_pm.get(m.get("slug")) or {}
        for k in ("title", "note"):
            if o.get(k):
                x[k] = o[k]
        x["title"] = str(x.get("title") or "")[:90]
        mk.append(x)
    d["polymarket"] = mk
    # драбина експірацій і spot
    d["ladder"], l_ok, l_note = ladder_block(lad, prev.get("ladder"), now)
    src.append({"key": "options_ladder", "ok": l_ok,
                "fetched_at": d["ladder"]["generated_at"], "note": None if l_ok else (l_note or "даних немає")})
    d["spot"] = {"btc": (d["ladder"].get("btc") or {}).get("spot"), "eth": (d["ladder"].get("eth") or {}).get("spot"),
                 "at": d["ladder"]["generated_at"] if l_ok else None}
    # технічні рівні (scripts/ta_levels.py): EMA, VWAP, POC/VAH/VAL, фрактали, 72 год, opens.
    # Рутина бере рівні Savage / DOUBLETOP лише звідси; levels заповнюємо, якщо рутина їх ще не писала.
    ta = rj(os.path.join(DATA, "ta_levels.json"), {}) or {}
    t_ok = source("ta_levels", "data/ta_levels.json", ta.get("generated_at"), bool(ta.get("assets")))
    if t_ok and not d.get("levels"):
        lv = {}
        for cur in ("btc", "eth"):
            sg = ((ta.get("assets") or {}).get(cur.upper()) or {}).get("suggest")
            lv[cur] = prune(sg, defs("coin_levels")) if isinstance(sg, dict) else {"support": [], "resistance": []}
        d["levels"] = lv
    # прогнози з журналу
    fc = forecasts_block(date)
    if fc is not None:
        d["forecasts"] = fc
    src.append({"key": "journal", "ok": fc is not None, "fetched_at": None,
                "note": None if fc is not None else "journal.md не прочитано"})
    d["sources"] = [prune(s, defs("source")) for s in src]

    for k in ("setups", "picks", "paper_trades"):
        d.setdefault(k, [])
    refresh_dte(d)
    return d


def print_ta_summary():
    """Коротко: рівні з data/ta_levels.json — рутина бере рівні Savage / DOUBLETOP лише звідси."""
    ta = rj(os.path.join(DATA, "ta_levels.json"), {}) or {}
    for cur, x in (ta.get("assets") or {}).items():
        if not isinstance(x, dict):
            continue
        r, e, vp = x.get("range72") or {}, x.get("ema") or {}, (x.get("vp") or {}).get("h72") or {}
        vw = (x.get("vwap") or {}).get("day") or {}
        print(f"  рівні {cur} (ta_levels): 72h {r.get('low')}–{r.get('high')} · {r.get('zone')} {r.get('pos_pct')}% · "
              f"EMA20/50/200 1D {e.get('ema20_1d')}/{e.get('ema50_1d')}/{e.get('ema200_1d')} · "
              f"POC/VAH/VAL {vp.get('poc')}/{vp.get('vah')}/{vp.get('val')} · VWAP доби {vw.get('vwap')}")


ORDER = ["schema", "date", "generated_at", "summary", "spot", "ladder", "setups", "picks", "methodologies",
         "night_monitor", "cme_gap", "options", "polymarket", "levels", "skew_index", "paper_trades", "forecasts",
         "mail_lines", "sources"]


def ordered(d):
    return {**{k: d[k] for k in ORDER if k in d}, **{k: v for k, v in d.items() if k not in ORDER}}


# ─────────────────────────────────────────────────────────────── злиття текстів рутини
def merge(d, inp):
    for k in ("summary", "levels", "mail_lines"):
        if k in inp:
            d[k] = inp[k]
    if isinstance(inp.get("methodologies"), dict):
        meth = d.get("methodologies") if isinstance(d.get("methodologies"), dict) else {}
        for m in METHODS:
            meth.setdefault(m, None)
        meth.update({k: v for k, v in inp["methodologies"].items() if k in METHODS})
        d["methodologies"] = meth
    setups = [s for s in d.get("setups") or [] if isinstance(s, dict)]
    drop = set(inp.get("remove_setups") or [])
    setups = [s for s in setups if s.get("id") not in drop]
    for s in inp.get("setups") or []:
        if not isinstance(s, dict) or not s.get("id"):
            continue
        setups = [x for x in setups if x.get("id") != s["id"]] + [s]
    d["setups"] = setups
    if drop:
        d["picks"] = [p for p in d.get("picks") or [] if p.get("setup_id") not in drop]
    lad = d.get("ladder") if isinstance(d.get("ladder"), dict) else None
    if lad is not None:
        if "ladder_comment" in inp:
            lad["comment"] = inp["ladder_comment"]
        for a, notes in (inp.get("ladder_notes") or {}).items():
            for r in ((lad.get(a) or {}).get("expiries") or []):
                if r.get("code") in (notes or {}):
                    r["note"] = notes[r["code"]]
    if isinstance(d.get("options"), dict):
        if inp.get("options_meaning"):
            d["options"]["meaning"] = inp["options_meaning"]
        if inp.get("eth_meaning") and isinstance(d["options"].get("eth"), dict):
            d["options"]["eth"]["meaning"] = inp["eth_meaning"]
    for m in d.get("polymarket") or []:
        x = (inp.get("polymarket") or {}).get(m.get("slug"))
        if isinstance(x, dict):
            if x.get("title"):
                m["title"] = str(x["title"])[:90]
            if "note" in x:
                m["note"] = x["note"]
    if isinstance(inp.get("why_top"), dict):
        d["_why_top"] = inp["why_top"]
    return d


# ─────────────────────────────────────────────────────────────── ціни опціонних сетапів
def sample_quotes(cur, legs, d, now):
    """Штучні котирування для превʼю: Блек–Шоулз з ATM IV драбини, bid/ask = mark ∓ 2%."""
    lad = (d.get("ladder") or {}).get(cur.lower()) or {}
    S = lad.get("spot") or (d.get("spot") or {}).get(cur.lower())
    if not isnum(S):
        raise ValueError("немає spot для штучних котирувань")
    ivs = {r.get("code"): r.get("atm_iv") for r in lad.get("expiries") or []}
    q = {}
    for lg in legs:
        iv = ivs.get(lg["expiry"]) or 50.0
        t = max((code_to_dt(lg["expiry"]) - now).total_seconds(), 3600) / YEAR_S
        px = bs_price(S, lg["strike"], t, iv / 100, lg["type"]) / S
        v = iv / 100 * math.sqrt(t)
        d1 = (math.log(S / lg["strike"]) + 0.5 * v * v) / v
        delta = _ncdf(d1) if lg["type"] == "call" else _ncdf(d1) - 1
        # Блек–Шоулз (r = 0) в одиницях Deribit на 1 монету: вега — $ на 1 пункт IV, тета — $ за добу, гамма — на $1
        pdf = math.exp(-0.5 * d1 * d1) / math.sqrt(2 * math.pi)
        sig = iv / 100
        gamma = pdf / (S * v)
        vega = S * pdf * math.sqrt(t) / 100
        theta = -S * pdf * sig / (2 * math.sqrt(t)) / 365
        q[lg["instrument"]] = {"bid": px * 0.98 if px > 1e-6 else None, "ask": px * 1.02 if px > 1e-6 else 0.0001,
                               "mark": px, "mark_iv": iv,
                               "greeks": {"delta": round(delta, 4), "gamma": round(gamma, 8), "vega": round(vega, 4),
                                          "theta": round(theta, 4)}}
    return q, S


def pop_of(payoff, S0, iv_pct, t_years):
    """P(pnl > 0 на evaluated_at): лог-нормальний розподіл ціни з IV iv_ref, r = 0."""
    pts = [(p["price"], p["pnl"]) for p in payoff or [] if isnum(p.get("price")) and isnum(p.get("pnl"))]
    if len(pts) < 2 or not isnum(iv_pct) or iv_pct <= 0 or t_years <= 0 or not isnum(S0):
        return None
    s = iv_pct / 100 * math.sqrt(t_years)
    mu = math.log(S0) - s * s / 2

    def cdf(x):
        return 0.0 if x <= 0 else _ncdf((math.log(x) - mu) / s)
    p = 0.0
    if pts[0][1] > 0:
        p += cdf(pts[0][0])
    if pts[-1][1] > 0:
        p += 1 - cdf(pts[-1][0])
    for (a, ya), (b, yb) in zip(pts, pts[1:]):
        if ya > 0 and yb > 0:
            p += cdf(b) - cdf(a)
        elif ya > 0 or yb > 0:
            r = a + (b - a) * (-ya) / (yb - ya) if yb != ya else a
            p += (cdf(r) - cdf(a)) if ya > 0 else (cdf(b) - cdf(r))
    return round(min(max(p, 0.0), 1.0), 3)


def price_one(s, d, now, sample):
    cur = s.get("asset")
    if cur not in MIN_CONTRACT:
        raise ValueError("asset має бути BTC або ETH")
    contracts = s.get("contracts") if isnum(s.get("contracts")) and s["contracts"] > 0 else MIN_CONTRACT[cur]
    raw = [{"side": lg.get("side"), "type": lg.get("type"), "strike": lg.get("strike"), "expiry": lg.get("expiry"),
            "qty": lg.get("qty") if isnum(lg.get("qty")) and lg["qty"] > 0 else contracts}
           for lg in s.get("legs") or [] if isinstance(lg, dict)]
    if not raw:
        raise ValueError("немає ніг")
    legs = [normalize_leg(x, cur) for x in raw]
    quotes, index = sample_quotes(cur, legs, d, now) if sample else fetch_quotes(cur, legs)
    if not isnum(index):
        raise ValueError("Deribit не дав індекс")
    lad_rows = ((d.get("ladder") or {}).get(cur.lower()) or {}).get("expiries") or []
    iv_fb = {r.get("code"): r.get("atm_iv") for r in lad_rows if isinstance(r, dict) and isnum(r.get("atm_iv"))}
    res = price_structure(cur, legs, quotes, index, now=now, points=PAYOFF_POINTS, iv_fallback=iv_fb)
    if res.get("unlimited_loss"):
        raise ValueError("необмежений збиток (продано більше коллів, ніж куплено)")
    from validate_desk import uncovered_short_puts
    naked = uncovered_short_puts(legs)
    if naked:
        raise ValueError("проданий пут " + ", ".join(f"{k:g}" for k, _ in naked)
                         + " без купленого пута нижче — голий продаж (збиток до нуля ціни); додай куплений пут-крило")
    ml, mp = res.get("max_loss_usd"), res.get("max_profit_usd")
    if not isnum(ml) or ml >= 0:
        raise ValueError("структура не має збитку за жодної ціни — перевір ноги")
    if not res.get("unlimited_profit") and (not isnum(mp) or mp <= 0):
        raise ValueError("структура не дає прибутку за жодної ціни на дату оцінки")
    gen = parse_ts(d.get("generated_at")) or now
    exps = {lg["expiry"]: code_to_dt(lg["expiry"]) for lg in legs}
    near, far = min(exps, key=exps.get), max(exps, key=exps.get)
    by_inst = {x["instrument"]: x for x in res["legs"]}
    s["legs"] = []
    for lg in legs:
        x = by_inst[lg["instrument"]]
        dl = (x.get("greeks") or {}).get("delta")
        s["legs"].append({"side": lg["side"], "type": lg["type"],
                          "strike": int(lg["strike"]) if float(lg["strike"]).is_integer() else lg["strike"],
                          "expiry": lg["expiry"], "qty": lg["qty"], "price_usd": x.get("exec_usd"),
                          "iv": x.get("mark_iv"), "delta": r2(max(-1.0, min(1.0, dl)), 4) if isnum(dl) else None})
    s["contracts"] = contracts
    s["expiry"], s["expiry_far"] = near, (far if far != near else None)
    s["dte"] = round(max(0.0, (exps[near] - gen).total_seconds() / 86400), 2)
    s["net"] = {"type": res["net"]["type"], "usd": round(abs(res["net"]["exec_usd"]), 2),
                "mark_usd": round(abs(res["net"]["mark_usd"]), 2)}
    s["fees_usd"] = res.get("fees_usd")
    s["unlimited_profit"] = bool(res.get("unlimited_profit"))
    s["max_profit"] = None if s["unlimited_profit"] else round(mp, 2)
    s["max_loss"] = round(-ml, 2)
    s["breakevens"] = [b for b in res.get("breakevens") or [] if b > 0][:4]
    s["payoff"] = res["payoff"][:81]
    s["estimated"] = bool(res.get("estimated"))
    s["evaluated_at"] = res["evaluated_at"]
    s["greeks"] = res["greeks"]
    s["rr"] = res.get("risk_reward")
    s["em_usd"] = r2(res.get("sigma_usd"), 0)
    s["iv_ref"] = res.get("iv_ref")
    t_years = max((exps[near] - now).total_seconds(), 0) / YEAR_S
    s["pop"] = res.get("pop") if isnum(res.get("pop")) else pop_of(s["payoff"], index, res.get("iv_ref"), t_years)
    s["priced_at"] = iso(now)
    s["price_source"] = "sample" if sample else "deribit_ticker"
    # недосяжна лише структура без котирування (немає bid для продажу / ask для купівлі);
    # дальня нога, оцінена за ATM IV драбини, — це позначка «оцінка», а не причина відкинути сетап
    if any(str(f).endswith((":no_bid_used_mark", ":no_ask_used_mark")) for f in res.get("flags") or []):
        s["status"] = "infeasible"
    if not s.get("valid_until"):
        # «діє до» опціонного сетапу — вікно входу (до наступного ранкового запуску), а не день експірації
        s["valid_until"] = iso(min(exps[near], gen + timedelta(hours=24)))
    return s


def linear_rr(s):
    e, stop, tp = s.get("entry") or {}, s.get("stop"), s.get("tp") or []
    if not (isnum(e.get("lo")) and isnum(e.get("hi")) and isnum(stop) and tp and isnum(tp[0])):
        return
    m = (e["lo"] + e["hi"]) / 2
    den = (m - stop) if s.get("side") == "long" else (stop - m)
    num = (tp[0] - m) if s.get("side") == "long" else (m - tp[0])
    if den > 0 and num > 0:
        s["rr"] = round(num / den, 2)


def drop_setup(d, s, why):
    sid, m = s.get("id"), s.get("method")
    d["setups"] = [x for x in d.get("setups") or [] if x is not s]
    mo = (d.get("methodologies") or {}).get(m)
    if isinstance(mo, dict):
        mo["setup_ids"] = [x for x in mo.get("setup_ids") or [] if x != sid]
        if not mo["setup_ids"] and not mo.get("none_reason"):
            mo["none_reason"] = f"Структуру не вдалося оцінити: {why}"[:280]
        for ev in mo.get("evaluated") or []:
            if isinstance(ev, dict) and ev.get("setup_id") == sid:
                ev["setup_id"] = None
    d["picks"] = [p for p in d.get("picks") or [] if p.get("setup_id") != sid]
    for a in ("btc", "eth"):
        for r in (((d.get("ladder") or {}).get(a) or {}).get("expiries") or []):
            r["used_by"] = [x for x in r.get("used_by") or [] if x != sid]


def price_all(d, now, sample=False):
    log = []
    for s in list(d.get("setups") or []):
        if not isinstance(s, dict):
            continue
        if s.get("type") == "linear":
            linear_rr(s)
            continue
        if s.get("type") != "options":
            continue
        try:
            price_one(s, d, now, sample)
            log.append(f"  ✓ {s['id']}: {s['net']['type']} {s['net']['usd']} $, макс. +{s['max_profit']} / "
                       f"−{s['max_loss']}, BE {s['breakevens']}, pop {s.get('pop')}"
                       + (" · infeasible (немає bid/ask)" if s.get("status") == "infeasible" else ""))
        except (ValueError, KeyError, TypeError) as e:
            drop_setup(d, s, str(e))
            log.append(f"  ✗ {s.get('id')}: знято — {e}")
    # ladder.used_by
    for a in ("btc", "eth"):
        for r in (((d.get("ladder") or {}).get(a) or {}).get("expiries") or []):
            r["used_by"] = [s["id"] for s in d.get("setups") or []
                            if s.get("type") == "options" and (s.get("asset") or "").lower() == a
                            and any(lg.get("expiry") == r.get("code") for lg in s.get("legs") or [])][:12]
    return log


# ─────────────────────────────────────────────────────────────── pick_score і picks (§7.6)
def direction(s):
    if s.get("type") == "linear":
        return s.get("side")
    return {"bull": "long", "bear": "short"}.get(s.get("view"))


def price_range(s):
    if s.get("type") == "linear":
        e = s.get("entry") or {}
        xs = [x for x in (e.get("lo"), e.get("hi"), s.get("stop"), *(s.get("tp") or [])) if isnum(x)]
    else:
        xs = [lg.get("strike") for lg in s.get("legs") or [] if isnum(lg.get("strike"))]
    return (min(xs), max(xs)) if xs else None


def high_events(d):
    ev = list((d.get("ladder") or {}).get("events_next") or [])
    for a in ("btc", "eth"):
        for r in (((d.get("ladder") or {}).get(a) or {}).get("expiries") or []):
            ev += r.get("events_inside") or []
    return sorted({parse_ts(e.get("utc")) for e in ev if isinstance(e, dict) and e.get("tier") == "high"
                   and parse_ts(e.get("utc"))})


def s13_fit(d, sid):
    for ev in ((d.get("methodologies") or {}).get("s13") or {}).get("evaluated") or []:
        if isinstance(ev, dict) and ev.get("setup_id") == sid:
            return ev.get("fit")
    return None


def poor_credit(s):
    """Кредитна структура, що ризикує >5× прибутку при P(прибутку) < 90%: після комісій очікування ≈ 0 або < 0.
    У picks не йде; табло позначає її «лише для навчання механіки»."""
    mp, ml, pop = s.get("max_profit"), s.get("max_loss"), s.get("pop")
    return ((s.get("net") or {}).get("type") == "credit" and isnum(mp) and isnum(ml) and mp > 0
            and ml / mp > 5 and (not isnum(pop) or pop < 0.9))


def score_picks(d, weights, now):
    setups = [s for s in d.get("setups") or [] if isinstance(s, dict)]
    meth = d.get("methodologies") or {}
    gen = parse_ts(d.get("generated_at")) or now
    evs = high_events(d)
    skew = (d.get("skew_index") or {}).get("value")
    for s in setups:
        m, dirn, rng = s.get("method"), direction(s), price_range(s)
        agree = []
        for o in setups:
            if o is s or o.get("method") == m or o.get("asset") != s.get("asset") or o.get("status") == "infeasible":
                continue
            r2_ = price_range(o)
            if dirn and direction(o) == dirn and rng and r2_ and rng[0] <= r2_[1] and r2_[0] <= rng[1]:
                if o.get("method") not in agree:
                    agree.append(o["method"])
        s["agree_with"] = agree[:3]
        if s.get("status") not in ("active", "watch"):
            s["pick_score"] = None
            continue
        sc = s.get("score")
        if m == "s13":
            base = 40 + (sc if isnum(sc) else 5)
        else:
            base = (sc if isnum(sc) else {"A": 8, "B": 6, "C": 4}.get(s.get("grade"), 4)) * 6
        pts = base + (15 if agree else 0)
        net = s.get("net") or {}
        credit = s.get("type") == "options" and net.get("type") == "credit"
        if credit:
            pop = s.get("pop")
            pts += 10 if isnum(pop) and pop >= 0.70 else 5 if isnum(pop) and pop >= 0.60 else 0
        else:
            rr = s.get("rr")
            pts += 10 if isnum(rr) and rr >= 2 else 5 if isnum(rr) and rr >= 1.5 else 0
        if dirn and isnum(skew):
            pts += 5 if (dirn == "long" and skew <= -1) or (dirn == "short" and skew >= 1) else \
                -5 if (dirn == "long" and skew >= 1) or (dirn == "short" and skew <= -1) else 0
        if s.get("type") == "linear":
            end = parse_ts(s.get("valid_until")) or gen + timedelta(hours=24)
            if any(gen <= e <= end for e in evs):
                pts -= 15
        else:
            sold = [code_to_dt(lg["expiry"]) for lg in s.get("legs") or [] if lg.get("side") == "sell"]
            if sold and any(gen <= e <= max(sold) for e in evs):
                pts -= 15
            if isnum(net.get("usd")) and isnum(net.get("mark_usd")) and net["mark_usd"] > 0 \
                    and abs(net["usd"] - net["mark_usd"]) / net["mark_usd"] > 0.10:
                pts -= 10
        mo = meth.get(m) or {}
        if mo.get("data_quality") == "approx" or mo.get("state_approx"):
            pts -= 10
        w = weights.get(m) if isnum(weights.get(m)) else 1.0
        s["pick_score"] = int(min(100, round(min(max(pts, 0), 100) * w)))
    elig = [s for s in setups if s.get("status") in ("active", "watch") and isnum(s.get("pick_score"))
            and not poor_credit(s)
            and ((s.get("method") == "s13" and s13_fit(d, s.get("id")) == "ok")
                 or (s.get("method") != "s13" and s.get("grade") in ("A", "B", "C")))]
    elig.sort(key=lambda s: (-s["pick_score"], GRADE_ORDER.get(s.get("grade"), 3), s.get("type") != "linear"))
    old = {p.get("setup_id"): p.get("why_top") for p in d.get("picks") or [] if isinstance(p, dict)}
    why = d.pop("_why_top", None) or {}
    d["picks"] = [{"rank": i + 1, "setup_id": s["id"], "pick_score": s["pick_score"],
                   "why_top": why.get(s["id"]) or old.get(s["id"])} for i, s in enumerate(elig[:5])]


def stats_weights():
    st = rj(os.path.join(DESK, "stats.json"), {}) or {}
    w = st.get("weights") if str(st.get("schema", "")).startswith("desk_stats/") else None
    return {m: (w or {}).get(m, 1.0) for m in METHODS}


# ─────────────────────────────────────────────────────────────── паперовий рахунок
def fresh_rules():
    return {"risk_per_trade_pct": {"A": 1.0, "B": 0.5, "C": 0.25},
            "option_risk_per_trade_pct": {"A": 1.5, "B": 1.0, "C": 0.5}, "risk_per_trade_max_pct": 2.0,
            "daily_loss_stop_pct": 3.0, "max_open_risk_pct": 3.0, "max_leverage": 5, "max_trades_per_day": 3,
            "allowed_grades": ["A", "B", "C"], "watch_linear_as_limit": True,
            "instruments": ["perp", "option_long", "option_spread", "option_multi"], "naked_short_options": False,
            "partials": [{"at": "tp1", "close_pct": 75}], "breakeven": "після TP1 стоп переходить у вхід + комісії",
            "fees": {"perp_taker_pct": 0.05, "option_pct_of_underlying": 0.03, "option_cap_pct_of_premium": 12.5},
            "slippage_pct": 0.02, "fill_model": "touch_5m", "same_candle": "stop_first",
            "pause_rule": {"drawdown_pct": 20, "days": 7}}


def load_portfolio(date):
    path = os.path.join(DESK, "portfolio.json")
    p = rj(path)
    if not isinstance(p, dict) or not str(p.get("schema", "")).startswith("desk_portfolio/"):
        p = {"schema": "desk_portfolio/v3", "updated": None, "mode": "paper", "currency": "USD", "start_date": date,
             "start_equity": 500, "target_equity": 5000000, "rules": fresh_rules(), "rules_changes": [],
             "equity": {}, "progress": {}, "milestones": [{"equity": m, "reached": None} for m in MILESTONES],
             "pace": {}, "realism": {}, "open": [], "ledger": [], "equity_curve": [], "halts": []}
    if p.get("schema") == "desk_portfolio/v1":          # міграція v1 → v3
        p["schema"] = "desk_portfolio/v3"
        ins = p.setdefault("rules", fresh_rules()).setdefault("instruments", [])
        if "option_multi" not in ins:
            ins.append("option_multi")
        for t in (p.get("open") or []) + (p.get("ledger") or []):
            sid = str(t.get("setup_id") or "")
            if not re.match(r"^[a-z0-9][a-z0-9-]{1,39}$", sid):
                t["setup_id"] = f"{PREFIX.get(t.get('method'), 'x')}-{sid.lower() or 'x'}-{str(t.get('asset')).lower()}"
    return p, path


def plan_start(t):
    day = rj(day_path(t.get("opened", "")), {}) or {}
    return parse_ts(day.get("generated_at")) or parse_ts(f"{t.get('opened')}T12:00:00Z")


def setup_of(t):
    day = rj(day_path(t.get("opened", "")), {}) or {}
    for s in day.get("setups") or []:
        if isinstance(s, dict) and s.get("id") == t.get("setup_id"):
            return s
    return None


def candles_5m(asset, start, end):
    out, t0, t1 = {}, int(start.timestamp() * 1000), int(end.timestamp() * 1000)
    step = 4000 * 300 * 1000
    while t0 < t1:
        r = dget("get_tradingview_chart_data", instrument_name=f"{asset}-PERPETUAL", resolution="5",
                 start_timestamp=t0, end_timestamp=min(t1, t0 + step))
        if r.get("status") == "ok":
            for i, t in enumerate(r["ticks"]):
                out[t] = (t, r["open"][i], r["high"][i], r["low"][i], r["close"][i])
        t0 += step
    return [out[k] for k in sorted(out)]


def sim_linear(plan, side, cs, valid_ms, exit_deadline, fee_pct, slip_pct, partial=0.75):
    """v2 §10.4 на 5-хв свічках. exit_deadline(fill_ms) → мс часового виходу. Повертає dict зі станом."""
    lo, hi, stop0 = plan["entry"]["lo"], plan["entry"]["hi"], plan["stop"]
    tps = [x for x in plan.get("targets") or [] if isnum(x)]
    dr = 1 if side == "long" else -1
    fill = fill_t = None
    stop, k, left, realized, fees, deadline = stop0, 0, 1.0, 0.0, 0.0, None
    # тригер «закриття 4H вище/нижче рівня» (20.12.2026): до нього входу немає; стоп до тригера = скасування
    trig = plan.get("trigger_4h") if isinstance(plan.get("trigger_4h"), dict) else None
    armed, bucket, last_c = trig is None, None, None
    H4 = 4 * 3600 * 1000

    def done(px, t, reason):
        nonlocal realized, fees
        realized += left * dr * (px - fill)
        fees += left * px * fee_pct / 100
        risk = abs(fill - stop0)
        return {"state": "closed", "fill": fill, "fill_t": fill_t, "exit": px, "exit_t": t, "reason": reason,
                "pnl_unit": realized - fees, "fees_unit": fees, "r": (realized - fees) / risk if risk else None}
    for (t, o, h, l, c) in cs:
        if fill is None:
            if t > valid_ms:
                return {"state": "expired"}
            if not armed:
                b = t // H4
                if bucket is not None and b != bucket and isnum(last_c):     # попередня 4H-свічка закрилась
                    lvl = trig.get("level")
                    if isnum(lvl) and ((trig.get("close") == "above" and last_c > lvl)
                                       or (trig.get("close") == "below" and last_c < lvl)):
                        armed = True
                bucket, last_c = b, c
                if not armed:
                    if (dr > 0 and l <= stop0) or (dr < 0 and h >= stop0):
                        return {"state": "cancelled", "at": t, "why": "invalidated"}
                    continue
            if not (l <= hi and h >= lo):
                continue
            if (dr > 0 and o <= stop0) or (dr < 0 and o >= stop0):
                return {"state": "cancelled", "at": t}
            px = min(max(o, lo), hi)
            fill, fill_t = px * (1 + dr * slip_pct / 100), t
            fees += fill * fee_pct / 100
            if abs(fill - stop0) <= 0:
                return {"state": "cancelled", "at": t}
            deadline = exit_deadline(fill_t)
        if (dr > 0 and l <= stop) or (dr < 0 and h >= stop):
            return done(stop, t, "stop" if k == 0 else "breakeven")
        while k < len(tps) and ((dr > 0 and h >= tps[k]) or (dr < 0 and l <= tps[k])):
            if k == 0 and len(tps) > 1:
                realized += partial * dr * (tps[0] - fill)
                fees += partial * tps[0] * fee_pct / 100
                left -= partial
                stop = fill * (1 + dr * 2 * fee_pct / 100)
                k = len(tps) - 1
                continue
            return done(tps[k], t, ("tp1", "tp2", "tp3")[min(k, 2)])
        if deadline and t + 300000 >= deadline:
            return done(c, t + 300000, "time")
    if fill is None:
        return {"state": "planned", "armed": armed}
    return {"state": "open", "fill": fill, "fill_t": fill_t}


def ms_iso(ms):
    return iso(datetime.fromtimestamp(ms / 1000, timezone.utc))


def update_linear(t, now, rules):
    plan = t["plan"]
    start = plan_start(t)
    valid = parse_ts(plan.get("valid_until")) or start + timedelta(hours=24)
    valid_ms = int(valid.timestamp() * 1000)
    if t.get("method") == "savage":
        def deadline(_f):
            return valid_ms
    else:
        def deadline(f):
            return f + HOLD_H * 3600 * 1000
    cs = candles_5m(t["asset"], start, now)
    res = sim_linear(plan, t["side"], cs, valid_ms, deadline, (rules.get("fees") or {}).get("perp_taker_pct", 0.05),
                     rules.get("slippage_pct", 0.02))
    model = t["status"] == "infeasible"
    if res["state"] == "planned" and now > valid:
        res = {"state": "expired"}
    if res["state"] == "expired":
        if model:
            t["note"] = MODEL_NOTE_EXPIRED
        else:
            t["status"] = "expired"
        return "без входу до valid_until"
    if res["state"] == "cancelled":
        if model:
            t["note"] = MODEL_NOTE_CANCELLED
        else:
            t["status"] = "cancelled"
        return ("ціна дійшла до стопа раніше, ніж закрилась 4H-свічка-тригер" if res.get("why") == "invalidated"
                else "свічка входу відкрилась за стопом")
    if res["state"] == "planned":
        return "чекає входу" if res.get("armed", True) else "чекає закриття 4H за рівнем"
    t["fill"] = {"price": round(res["fill"], 2), "at": ms_iso(res["fill_t"])}
    if res["state"] == "open":
        if not model:
            t["status"] = "open"
        return "у позиції"
    qty = plan.get("qty") or 0
    t["exit"] = {"price": round(res["exit"], 2), "at": ms_iso(res["exit_t"]), "reason": res["reason"]}
    t["r_multiple"] = r2(res["r"])
    t["pnl_usd"] = round(qty * res["pnl_unit"], 2)
    t["fees_usd"] = round(qty * res["fees_unit"], 2)
    if not model:
        t["status"] = "closed"
    return f"закрито: {res['reason']}, R {t['r_multiple']}"


def settlement(cur, day):
    rows = dget("get_delivery_prices", index_name=f"{cur.lower()}_usd", count=30).get("data") or []
    for r in rows:
        if r.get("date") == day:
            return r.get("delivery_price")
    return None


def update_option(t, now, forced=None):
    plan, cur = t["plan"], t["asset"]
    legs = [normalize_leg(lg, cur) for lg in plan.get("legs") or []]
    if not legs:
        return "немає ніг"
    px_in = {normalize_leg(lg, cur)["instrument"]: lg.get("price_usd") or 0 for lg in plan["legs"]}
    sgn = {lg["instrument"]: (1 if lg["side"] == "buy" else -1) for lg in legs}
    entry = sum(sgn[lg["instrument"]] * lg["qty"] * px_in[lg["instrument"]] for lg in legs)
    fees_in = t.get("fees_usd") or 0.0
    exps = {lg["expiry"]: code_to_dt(lg["expiry"]) for lg in legs}
    near_code = min(exps, key=exps.get)
    near = exps[near_code]
    value = fees_out = 0.0
    reason, exit_px = None, None
    if now >= near:
        stl = settlement(cur, near.strftime("%Y-%m-%d"))
        if not isnum(stl):
            return "ціни поставки ще немає — перевірка завтра"
        rest = [lg for lg in legs if lg["expiry"] != near_code]
        q, idx = fetch_quotes(cur, rest) if rest else ({}, stl)
        for lg in legs:
            s = sgn[lg["instrument"]]
            if lg["expiry"] == near_code:
                iv = max(0.0, stl - lg["strike"]) if lg["type"] == "call" else max(0.0, lg["strike"] - stl)
            else:
                qq = q[lg["instrument"]]
                iv = ((qq.get("bid") if s > 0 else qq.get("ask")) or qq.get("mark") or 0) * idx
                fees_out += leg_fee_usd(iv, idx, lg["qty"])
            value += s * lg["qty"] * iv
        reason, exit_px = "expiry", stl
    else:
        q, idx = fetch_quotes(cur, legs)
        for lg in legs:
            s, qq = sgn[lg["instrument"]], q[lg["instrument"]]
            px = ((qq.get("bid") if s > 0 else qq.get("ask")) or qq.get("mark") or 0) * idx
            value += s * lg["qty"] * px
            fees_out += leg_fee_usd(px, idx, lg["qty"])
        exit_px = idx
        pnl_now = value - entry - fees_in - fees_out
        if forced:
            reason = forced
        elif t.get("method") == "claude":
            if entry < 0:                                   # кредит
                cost = -value
                reason = "tp1" if cost <= 0.5 * -entry else "stop" if cost >= 2 * -entry else None
            else:                                           # дебет
                ks = sorted({lg["strike"] for lg in legs})
                width = (ks[-1] - ks[0]) * legs[0]["qty"] if len(ks) == 2 else None
                if value >= 2 * entry or (width and value >= 0.8 * width):
                    reason = "tp1"
                elif value <= 0.5 * entry:
                    reason = "stop"
        else:
            s0 = setup_of(t) or {}
            mp = s0.get("max_profit")
            scale = (legs[0]["qty"] / s0["contracts"]) if isnum(s0.get("contracts")) and s0["contracts"] else 1
            if isnum(mp) and pnl_now >= 0.5 * mp * scale:
                reason = "tp1"
        if not reason and (near - now).total_seconds() < 24 * 3600:
            reason = "time"
        if not reason:
            return f"відкрита: P&L зараз {pnl_now:+.2f} $ ({pnl_now / (plan.get('risk_usd') or 1):+.2f}R)"
    pnl = value - entry - fees_in - fees_out
    t["exit"] = {"price": round(exit_px, 2), "at": iso(now), "reason": reason}
    t["pnl_usd"] = round(pnl, 2)
    t["fees_usd"] = round(fees_in + fees_out, 2)
    t["r_multiple"] = r2(pnl / plan["risk_usd"]) if plan.get("risk_usd") else None
    if t["status"] != "infeasible":
        t["status"] = "closed"
    return f"закрито: {reason}, P&L {pnl:+.2f} $, R {t['r_multiple']}"


def model_done(t):
    return t.get("exit") is not None or t.get("note") in (MODEL_NOTE_EXPIRED, MODEL_NOTE_CANCELLED)


def recompute(p, date, now):
    start, target = float(p["start_equity"]), float(p["target_equity"])
    closed_ = sorted([t for t in p["ledger"] if t.get("status") == "closed" and isnum(t.get("pnl_usd"))],
                     key=lambda t: (t.get("exit") or {}).get("at") or "")
    d0 = datetime.strptime(p["start_date"], "%Y-%m-%d").date()
    d1 = datetime.strptime(date, "%Y-%m-%d").date()
    curve, peak, maxdd, eq = [], start, 0.0, start
    reached = {m["equity"]: m.get("reached") for m in p.get("milestones") or []}
    day = d0
    while day <= d1:
        ds = day.isoformat()
        eq = start + sum(t["pnl_usd"] for t in closed_ if ((t.get("exit") or {}).get("at") or "")[:10] <= ds)
        peak = max(peak, eq)
        dd = (peak - eq) / peak * 100 if peak > 0 else 0
        maxdd = max(maxdd, dd)
        curve.append({"date": ds, "equity": round(eq, 2), "drawdown_pct": round(dd, 2)})
        for m in MILESTONES:
            if eq >= m and not reached.get(m):
                reached[m] = ds
        day += timedelta(days=1)
    p["equity_curve"] = curve[-400:]
    open_risk = sum((t.get("plan") or {}).get("risk_usd") or 0 for t in p["open"])
    dd_now = curve[-1]["drawdown_pct"] if curve else 0
    p["equity"] = {"now": round(eq, 2), "peak": round(peak, 2), "open_risk_usd": round(open_risk, 2),
                   "return_total_pct": round((eq / start - 1) * 100, 2), "multiple": round(eq / start, 4),
                   "max_drawdown_pct": round(maxdd, 2), "drawdown_now_pct": round(dd_now, 2)}
    logp = 100 * math.log(eq / start) / math.log(target / start) if eq > 0 else -100
    nxt = next((m for m in MILESTONES if m > eq), None)
    p["progress"] = {"log_pct": round(max(-100, min(100, logp)), 3), "next_milestone": nxt}
    p["milestones"] = [{"equity": m, "reached": reached.get(m)} for m in MILESTONES]
    days = (d1 - d0).days
    rs = [t["r_multiple"] for t in closed_ if isnum(t.get("r_multiple"))]
    E = mean(rs)
    mult = target / start
    risk = (p["rules"].get("risk_per_trade_pct") or {}).get("A", 1.0) / 100
    need = math.ceil(math.log(mult) / math.log(1 + risk * E)) if isnum(E) and E > 0 else None
    per_year = len(closed_) / days * 365 if days > 0 and closed_ else None
    p["pace"] = {"days_elapsed": days,
                 "actual_daily_pct": round(((eq / start) ** (1 / days) - 1) * 100, 4) if days > 0 and eq > 0 else None,
                 "required": [{"years": y, "daily_pct": round((mult ** (1 / (365 * y)) - 1) * 100, 3),
                               "monthly_pct": round((mult ** (1 / (12 * y)) - 1) * 100, 1)} for y in (1, 2, 3, 5, 10)],
                 "expectancy_r": r2(E, 3), "trades_needed": need,
                 "eta_years": round(need / per_year, 1) if need and per_year else None}
    p["realism"] = realism(rs, eq, start, target, per_year, risk, date)
    halts = p.setdefault("halts", [])
    pr = p["rules"].get("pause_rule") or {}
    if isnum(pr.get("drawdown_pct")) and dd_now >= pr["drawdown_pct"] and not any(h["to"] >= date for h in halts):
        halts.append({"from": date, "to": (d1 + timedelta(days=pr.get("days", 7))).isoformat(),
                      "reason": f"просадка {dd_now:.1f}% від піку ≥ {pr['drawdown_pct']}%: пауза нових угод"})
    p["updated"] = iso(now)


def realism(rs, eq, start, target, per_year, risk, date):
    n = len(rs)
    note = ("Опціони рахунок $500 бере найменшим лотом (0.01 BTC, 0.1 ETH) і лише вузькими спредами: широкий спред "
            "і на такому лоті дає ризик понад 1,5%. Такі угоди йдуть у модельну доріжку методу в R.")
    if n < 30 or not per_year:
        return {"verdict": "unrealistic",
                "text": (f"×{target / start:,.0f} — це {math.log2(target / start):.1f} подвоєння. Закритих угод "
                         f"{n}; навіть при ризику 2% і очікуванні +0.3R треба ≈1 540 угод (≈6 років щоденної "
                         f"торгівлі). Поки немає ≥30 закритих, оцінка — нереалістично.").replace(",", " "),
                "mc": {"runs": 0, "trades": 0, "p_ruin": None, "p_reach": [], "median_multiple": None,
                       "basis": f"{n} закритих угод, потрібно ≥ 30"},
                "min_size_note": note}
    rnd = random.Random(date)
    runs, horizon = 10000, int(min(1500, per_year * 3))
    goals = MILESTONES
    hit = {g: 0 for g in goals}
    ruin, mults = 0, []
    for _ in range(runs):
        e = eq
        top = e
        for _ in range(horizon):
            e *= 1 + risk * rnd.choice(rs)
            top = max(top, e)
            if e < start * 0.5:
                ruin += 1
                break
        for g in goals:
            if top >= g:
                hit[g] += 1
        mults.append(e / start)
    mults.sort()
    p5m = hit[goals[-1]] / runs
    verdict = "possible" if p5m >= 0.10 else "unlikely" if p5m >= 0.01 else "very_unlikely" if p5m >= 0.001 \
        else "unrealistic"
    return {"verdict": verdict,
            "text": (f"Монте-Карло: {runs} прогонів по {horizon} угод (≈3 роки за фактичною частотою), bootstrap "
                     f"з {n} фактичних R. Шанс дійти до $5M: {p5m * 100:.2f}%; шанс злити половину: "
                     f"{ruin / runs * 100:.1f}%.")[:420],
            "mc": {"runs": runs, "trades": horizon, "p_ruin": round(ruin / runs, 4),
                   "p_reach": [{"equity": g, "p": round(hit[g] / runs, 4)} for g in goals],
                   "median_multiple": round(mults[len(mults) // 2], 3),
                   "basis": f"{n} закритих угод, ризик {risk * 100:.1f}% на угоду"},
            "min_size_note": note}


def portfolio_errors(p):
    from validate_desk import schema_errors
    return schema_errors(p, "desk_portfolio.v3.json")


def run_paper(date, now, forced):
    p, path = load_portfolio(date)
    rules = p["rules"]
    log = []
    keep_open = []
    for t in p["open"]:
        try:
            if t.get("instrument") == "perp":
                msg = update_linear(t, now, rules)
            else:
                msg = update_option(t, now, forced.get(t.get("id")))
        except Exception as e:  # noqa: BLE001 — мережа / дані: угоду не чіпаємо
            msg = f"не перевірено: {e}"
        log.append(f"  {t.get('id')} {t.get('method')} {t.get('asset')}: {msg}")
        (keep_open if t.get("status") in ("planned", "open") else p["ledger"]).append(t)
    p["open"] = keep_open
    for t in p["ledger"]:
        if t.get("status") != "infeasible" or model_done(t):
            continue
        try:
            msg = update_linear(t, now, rules) if t.get("instrument") == "perp" else \
                update_option(t, now, forced.get(t.get("id")))
        except Exception as e:  # noqa: BLE001
            msg = f"не перевірено: {e}"
        log.append(f"  {t.get('id')} {t.get('method')} {t.get('asset')} (модель): {msg}")
    recompute(p, date, now)
    return p, path, log


# ─────────────────────────────────────────────────────────────── нові паперові угоди
def instrument_of(s):
    legs = s.get("legs") or []
    if len(legs) == 1 and legs[0].get("side") == "buy":
        return "option_long"
    return "option_spread" if len(legs) == 2 else "option_multi"


def run_plan(date, now, d):
    p, path = load_portfolio(date)
    recompute(p, date, now)
    rules = p["rules"]
    eq = p["equity"]["now"]
    gen = parse_ts(d.get("generated_at")) or now
    # повторний запуск того ж дня: прибрати сьогоднішні плани без входу
    p["open"] = [t for t in p["open"] if not (t.get("opened") == date and t.get("fill") is None)]
    p["ledger"] = [t for t in p["ledger"] if not (t.get("opened") == date and t.get("status") == "infeasible"
                                                  and t.get("exit") is None)]
    for s in d.get("setups") or []:
        s["paper_id"] = None
    used_ids = {t["id"] for t in p["open"] + p["ledger"]}
    day_pnl = sum(t.get("pnl_usd") or 0 for t in p["ledger"]
                  if t.get("status") == "closed" and ((t.get("exit") or {}).get("at") or "")[:10] == date)
    stopped = day_pnl <= -rules["daily_loss_stop_pct"] / 100 * eq
    halted = any(h["from"] <= date <= h["to"] for h in p.get("halts") or [])
    open_risk = sum((t.get("plan") or {}).get("risk_usd") or 0 for t in p["open"])
    taken, taken_dirs = 0, {}
    # угоди, які вже відкрито сьогодні тим самим сетапом (опціонні отримують fill одразу) — не дублювати;
    # вони рахуються в ліміт угод на день і у відкритий ризик (open_risk уже містить p["open"])
    kept = {}
    for t in p["open"] + p["ledger"]:
        if t.get("opened") == date and t.get("setup_id"):
            kept.setdefault(t["setup_id"], t)
    for t in p["open"]:
        if t.get("opened") == date and t.get("setup_id") in kept:
            taken += 1
            dk = t.get("side") if t.get("side") in ("long", "short") else None
            if dk:
                taken_dirs.setdefault(dk, set()).add(t.get("asset"))
    pick_rank = {pk["setup_id"]: pk["rank"] for pk in d.get("picks") or []}
    by_id = {s["id"]: s for s in d.get("setups") or [] if isinstance(s, dict)}
    order = [by_id[x] for x in sorted(pick_rank, key=pick_rank.get) if x in by_id] + \
        [s for s in d.get("setups") or [] if s.get("id") not in pick_rank]
    new, n = [], 0
    for s in order:
        # watch-лінійний сетап іде в рахунок як лімітна заявка: входить, лише якщо ціна торкнеться зони до valid_until
        watch_lim = (s.get("status") == "watch" and s.get("type") == "linear" and rules.get("watch_linear_as_limit")
                     and isinstance(s.get("entry"), dict) and isnum(s.get("stop")))
        if s.get("status") != "active" and not watch_lim:
            continue
        if s.get("id") in kept:
            s["paper_id"] = kept[s["id"]]["id"]
            new.append(kept[s["id"]])
            continue
        n += 1
        while f"PT-{date}-{n}" in used_ids:
            n += 1
        if n > 99:
            break
        grade = s.get("grade") if s.get("grade") in ("A", "B", "C") else "B"
        table = rules.get("option_risk_per_trade_pct") if s.get("type") != "linear" else None
        table = table or rules["risk_per_trade_pct"] or {}
        risk_pct = min(table.get(grade) or {"A": 1.0, "B": 0.5, "C": 0.25}[grade], rules["risk_per_trade_max_pct"])
        risk_usd = eq * risk_pct / 100
        dirn = direction(s)
        why_not = None
        if s["id"] not in pick_rank:
            why_not = "поза picks"
        elif stopped:
            why_not = "денний стоп рахунку"
        elif halted:
            why_not = "пауза після просадки"
        elif taken >= rules["max_trades_per_day"]:
            why_not = "ліміт угод на день"
        elif grade not in rules.get("allowed_grades", ["A", "B"]):
            why_not = "оцінка поза правилами"
        elif open_risk + risk_usd > rules["max_open_risk_pct"] / 100 * eq:
            why_not = "відкритий ризик > 3%"
        elif dirn and taken_dirs.get(dirn) and s.get("asset") not in taken_dirs[dirn]:
            why_not = "BTC і ETH в один бік = одна угода"
        t = {"id": f"PT-{date}-{n}", "opened": date, "method": s["method"], "setup_id": s["id"],
             "pick_rank": pick_rank.get(s["id"]), "asset": s["asset"], "side": dirn or "long",
             "status": "planned", "fill": None, "exit": None, "r_multiple": None, "pnl_usd": None,
             "fees_usd": None, "note": None}
        if s.get("type") == "linear":
            e = s["entry"]
            m = (e["lo"] + e["hi"]) / 2
            unit = abs(m - s["stop"])
            qty = risk_usd / unit if unit else 0
            lev = qty * m / eq if eq else 99
            if not why_not and lev > rules["max_leverage"]:
                why_not = "плече > 5"
            valid = s.get("valid_until") or (f"{date}T19:00:00Z" if s["method"] == "savage"
                                             else iso(gen + timedelta(hours=48)))
            t["instrument"] = "perp"
            t["side"] = s.get("side")
            t["plan"] = {"entry": {"lo": e["lo"], "hi": e["hi"]}, "stop": s["stop"], "targets": (s.get("tp") or [])[:3],
                         "risk_pct": round(risk_pct, 3), "risk_usd": round(risk_usd, 2), "size_usd": round(qty * m, 2),
                         "qty": round(qty, 6), "leverage": round(lev, 2), "legs": [], "valid_until": valid}
            tr = s.get("trigger_4h")
            if s.get("status") == "watch" and isinstance(tr, dict) and tr.get("close") in ("above", "below") \
                    and isnum(tr.get("level")):
                t["plan"]["trigger_4h"] = {"close": tr["close"], "level": tr["level"]}
        else:
            if not (isnum(s.get("max_loss")) and isnum(s.get("contracts"))):
                continue
            mn = ACCOUNT_MIN_LOT[s["asset"]]
            loss_min = s["max_loss"] * mn / s["contracts"]
            k = int(risk_usd // loss_min) if loss_min > 0 else 0
            inst = instrument_of(s)
            if not why_not and k < 1:
                why_not = f"найменший лот: ризик ${loss_min:.0f} > ${risk_usd:.2f}"
            if not why_not and inst not in rules.get("instruments", []):
                why_not = "інструмент поза правилами"
            qty = mn * (k if not why_not else 1)
            scale = qty / s["contracts"]
            t["instrument"] = inst
            t["side"] = dirn or ("short" if (s.get("net") or {}).get("type") == "credit" else "long")
            t["plan"] = {"entry": None, "stop": None, "targets": [], "risk_pct": round(risk_pct, 3),
                         "risk_usd": round(s["max_loss"] * scale, 2), "size_usd": None, "qty": qty, "leverage": None,
                         "legs": [{**lg, "qty": round(lg["qty"] * scale, 4)} for lg in s["legs"]],
                         "valid_until": s.get("valid_until") or s.get("evaluated_at")}
            t["fees_usd"] = round((s.get("fees_usd") or 0) * scale, 2)
            t["fill"] = {"price": (d.get("spot") or {}).get(s["asset"].lower()) or s["legs"][0]["strike"],
                         "at": s.get("priced_at") or iso(now)}
            t["status"] = "open"
        if why_not:
            t["status"] = "infeasible"
            t["note"] = f"модельна доріжка: {why_not}"[:280]
            if t["instrument"] == "perp":
                t["plan"]["risk_pct"] = round(risk_pct, 3)
            p["ledger"].append(t)
        else:
            p["open"].append(t)
            taken += 1
            open_risk += t["plan"]["risk_usd"]
            if dirn:
                taken_dirs.setdefault(dirn, set()).add(s["asset"])
        s["paper_id"] = t["id"]
        used_ids.add(t["id"])
        new.append(t)
    d["paper_trades"] = new
    recompute(p, date, now)
    return p, path, new


# ─────────────────────────────────────────────────────────────── статистика v3
def gstat(rs, min_n):
    w = sum(1 for r in rs if r > 0.05)
    lo = sum(1 for r in rs if r < -0.05)
    return {"n": len(rs), "win_rate": round(w / (w + lo), 3) if w + lo >= min_n else None,
            "avg_r": r2(mean(rs), 3)}


def max_dd_r(rs):
    cum = peak = dd = 0.0
    for r in rs:
        cum += r
        peak = max(peak, cum)
        dd = max(dd, peak - cum)
    return round(-dd, 2) if rs else None


def run_stats(date, now):
    min_n = 10
    old = rj(os.path.join(DESK, "stats.json"), {}) or {}
    p, _ = load_portfolio(date)
    trades = (p.get("open") or []) + (p.get("ledger") or [])
    days = [(dd, rj(fp, {}) or {}) for dd, fp in day_files(date)]
    v3days = [(dd, x) for dd, x in days if x.get("schema") == "desk_day/v3"]
    setup_idx = {(dd, s.get("id")): s for dd, x in v3days for s in x.get("setups") or [] if isinstance(s, dict)}

    def sref(t):
        return setup_idx.get((t.get("opened"), t.get("setup_id"))) or {}

    closed_all = sorted([t for t in trades if isnum(t.get("r_multiple"))],
                        key=lambda t: (t.get("exit") or {}).get("at") or "")
    since30 = (datetime.strptime(date, "%Y-%m-%d") - timedelta(days=30)).strftime("%Y-%m-%d")
    meth = {}
    for m in METHODS:
        pub = [s for _, x in v3days for s in x.get("setups") or [] if isinstance(s, dict) and s.get("method") == m
               and s.get("status") in ("active", "watch")]
        tm = [t for t in trades if t.get("method") == m]
        cl = [t for t in closed_all if t.get("method") == m]
        rs = [t["r_multiple"] for t in cl]
        w = sum(1 for r in rs if r > 0.05)
        lo = sum(1 for r in rs if r < -0.05)
        bp = []
        for t in cl:
            s = sref(t)
            if s.get("type") == "options" and isnum(s.get("pop")) and (t.get("exit") or {}).get("reason") == "expiry":
                bp.append((s["pop"] - (1 if t["pnl_usd"] > 0 else 0)) ** 2)
        ms = {"published": len(pub), "triggered": sum(1 for t in tm if t.get("fill")), "closed": len(cl),
              "wins": w, "losses": lo, "breakeven": len(cl) - w - lo,
              "win_rate": round(w / (w + lo), 3) if w + lo >= min_n else None,
              "win_rate_ci": wilson(w, w + lo) if w + lo >= min_n else None,
              "avg_r": r2(mean(rs), 3), "expectancy_r": r2(mean(rs), 3),
              "by_grade": {g: gstat([t["r_multiple"] for t in cl if sref(t).get("grade") == g], min_n)
                           for g in ("A", "B", "C")},
              "last_30d": gstat([t["r_multiple"] for t in cl if ((t.get("exit") or {}).get("at") or "")[:10] >= since30],
                                min_n),
              "by_type": {k: gstat([t["r_multiple"] for t in cl
                                    if (t.get("instrument") == "perp") == (k == "linear")], min_n)
                          for k in ("linear", "options")},
              "brier_pop": {"n": len(bp), "brier": round(sum(bp) / len(bp), 4) if bp else None},
              "max_dd_r": max_dd_r(rs)}
        if m == "s13":
            fc = {"ok": 0, "wait": 0, "no": 0, "no_data": 0}
            ed = 0
            for _, x in v3days:
                ev = ((x.get("methodologies") or {}).get("s13") or {}).get("evaluated") or []
                if ev:
                    ed += 1
                for e in ev:
                    if not isinstance(e, dict):
                        continue
                    k = "no_data" if e.get("no_data") else e.get("fit")
                    if k in fc:
                        fc[k] += 1
            ms["fit_counts"], ms["evaluated_days"] = fc, ed
        meth[m] = ms
    # сетапи (метод + код плейбуку)
    groups = {}
    for dd, x in v3days:
        for s in x.get("setups") or []:
            if isinstance(s, dict) and s.get("status") in ("active", "watch"):
                g = groups.setdefault((s["method"], s.get("code")), {"rs": [], "last": dd, "type": s.get("type")})
                g["last"] = max(g["last"], dd)
    for t in closed_all:
        s = sref(t)
        g = groups.get((t.get("method"), s.get("code")))
        if g is not None:
            g["rs"].append(t["r_multiple"])
    setups = [{"method": m, "id": str(c)[:40], "n": len(g["rs"]), "win_rate": gstat(g["rs"], min_n)["win_rate"],
               "avg_r": r2(mean(g["rs"]), 3), "last_seen": g["last"], "type": g["type"]}
              for (m, c), g in sorted(groups.items(), key=lambda kv: (kv[0][0], str(kv[0][1]))) if c]
    # прогнози
    _, jc = parse_journal(os.path.join(ROOT, "journal.md"))
    jc = [r for r in jc or [] if r.get("outcome") in ("0", "1") and isnum(r.get("brier"))]
    year = int(date[:4])

    def jdate(r):
        m = re.search(r"(\d{1,2})\.(\d{1,2})", r.get("deadline") or "") or re.search(r"(\d{1,2})\.(\d{1,2})",
                                                                                      r.get("put") or "")
        if not m:
            return None
        dd, mm = int(m.group(1)), int(m.group(2))
        y = year - 1 if mm > int(date[5:7]) + 1 else year
        try:
            return datetime(y, mm, dd).strftime("%Y-%m-%d")
        except ValueError:
            return None
    for r in jc:
        r["date"] = jdate(r)
    bs = [r["brier"] for r in jc]
    b30 = [r["brier"] for r in jc if r.get("date") and r["date"] >= since30]
    brier = sum(bs) / len(bs) if bs else None
    by_type = {}
    for r in jc:
        by_type.setdefault(ftype(r["text"]), []).append(r["brier"])
    calib = []
    for i in range(10):
        lo_, hi_ = i / 10, (i + 1) / 10
        rows = [r for r in jc if lo_ <= r["p"] < hi_ or (i == 9 and r["p"] == 1.0)]
        if rows:
            calib.append({"bin": f"{lo_:.1f}-{hi_:.1f}", "p_mean": round(mean([r["p"] for r in rows]), 3),
                          "hit_rate": round(sum(int(r["outcome"]) for r in rows) / len(rows), 3), "n": len(rows)})
    curve = []
    dates = sorted({r["date"] for r in jc if r.get("date")})
    for ds in dates[-90:]:
        lo30 = (datetime.strptime(ds, "%Y-%m-%d") - timedelta(days=30)).strftime("%Y-%m-%d")
        win = [r["brier"] for r in jc if r.get("date") and lo30 < r["date"] <= ds]
        if win:
            curve.append({"date": ds, "brier_roll30": round(sum(win) / len(win), 4)})
    # одне джерело «30 днів»: останнє значення ковзної лінії (так само показує табло), інакше — середнє за 30 днів
    b30v = curve[-1]["brier_roll30"] if curve else r2(mean(b30), 4)
    forecasts = {"n": len(bs), "brier": r2(brier, 4), "brier_30d": b30v, "coin": 0.25,
                 "skill_pct": r2((1 - brier / 0.25) * 100, 1) if brier is not None else None,
                 "by_type": [{"type": k, "n": len(v), "brier": round(sum(v) / len(v), 4)} for k, v in by_type.items()],
                 "calibration": calib, "curve": curve}
    # сигнали
    sig = {}
    try:
        with open(os.path.join(DATA, "signals.jsonl"), encoding="utf-8") as f:
            for ln in f:
                try:
                    x = json.loads(ln)
                except ValueError:
                    continue
                if x.get("result") is None or x.get("code") not in ("9a", "9b", "9c", "9d", "alarm"):
                    continue
                c = sig.setdefault(x["code"], [0, 0])
                c[0] += 1
                c[1] += 1 if x.get("result") == "confirmed" else 0
    except OSError:
        pass
    old_sig = old.get("signals") or {}
    signals = {"window_hours": old_sig.get("window_hours") or 24,
               "criterion": old_sig.get("criterion") or "сквіз = рух ≥1.5% у бік палива протягом 24 год після сигналу",
               "by_code": [{"code": c, "n": n, "confirmed": k, "rate": round(k / n, 3) if n >= min_n else None,
                            "ci": wilson(k, n) if n >= min_n else None} for c, (n, k) in sorted(sig.items())]}
    # picks проти всіх сетапів
    pk = [t["r_multiple"] for t in closed_all if t.get("pick_rank")]
    allr = [t["r_multiple"] for t in closed_all]
    acc = [t for t in (p.get("ledger") or []) if t.get("status") == "closed" and isnum(t.get("r_multiple"))]
    ars = [t["r_multiple"] for t in acc]
    ow = old.get("weights") if old.get("schema") == "desk_stats/v3" else None
    weights = {m: (ow or {}).get(m, 1.0) for m in METHODS}
    weights["updated"] = (ow or {}).get("updated") or date
    weights["rule"] = "вага = clamp(1 + очікування R за 60 днів, 0.5, 1.5); лише в неділю і при ≥20 закритих за 60 днів"
    if datetime.strptime(date, "%Y-%m-%d").weekday() == 6:
        since60 = (datetime.strptime(date, "%Y-%m-%d") - timedelta(days=60)).strftime("%Y-%m-%d")
        for m in METHODS:
            rs60 = [t["r_multiple"] for t in closed_all if t.get("method") == m
                    and ((t.get("exit") or {}).get("at") or "")[:10] >= since60]
            weights[m] = round(min(1.5, max(0.5, 1 + mean(rs60))), 2) if len(rs60) >= 20 else 1.0
        weights["updated"] = date
    since = min([dd for dd, _ in v3days] + [p.get("start_date") or date])
    stats = {"schema": "desk_stats/v3", "updated": iso(now), "since": since, "min_n": min_n,
             "forecasts": forecasts, "methodologies": meth, "setups": setups,
             "picks": {"n": len(pk), "win_rate": gstat(pk, min_n)["win_rate"], "avg_r": r2(mean(pk), 3),
                       "baseline": {"name": "усі active-сетапи методів (модельна доріжка)",
                                    "win_rate": gstat(allr, min_n)["win_rate"], "avg_r": r2(mean(allr), 3)}},
             "signals": signals,
             "paper": {"trades": len(acc), "win_rate": gstat(ars, min_n)["win_rate"], "avg_r": r2(mean(ars), 3),
                       "max_dd_pct": (p.get("equity") or {}).get("max_drawdown_pct") or 0,
                       "equity": (p.get("equity") or {}).get("now") or p.get("start_equity")},
             "weights": weights,
             "lessons": [x for x in old.get("lessons") or [] if isinstance(x, dict)]}
    cand = [f"  {s['method']}/{s['id']}: n {s['n']}, сер. R {s['avg_r']}" for s in setups
            if s["n"] >= 10 and isnum(s["avg_r"]) and s["avg_r"] < 0]
    return stats, cand


# ─────────────────────────────────────────────────────────────── запуск
def main():
    ap = argparse.ArgumentParser(description="Табло v3: денний файл, ціни сетапів, picks, рахунок, статистика")
    ap.add_argument("--date", required=True, help="дата рутини YYYY-MM-DD")
    ap.add_argument("--out", help="інший шлях денного файлу")
    ap.add_argument("--merge", help="JSON з текстами рутини")
    ap.add_argument("--price", action="store_true", help="оцінити опціонні сетапи + picks")
    ap.add_argument("--sample-quotes", action="store_true", help="штучні котирування (лише превʼю)")
    ap.add_argument("--paper", action="store_true", help="закрити/переоцінити паперові угоди")
    ap.add_argument("--close-trade", action="append", default=[], help="PT-…:reason (tp1|stop|invalidated|time)")
    ap.add_argument("--plan", action="store_true", help="нові паперові угоди + модельна доріжка")
    ap.add_argument("--stats", action="store_true", help="перерахувати data/desk/stats.json")
    ap.add_argument("--dry-run", action="store_true", help="нічого не записувати")
    a = ap.parse_args()
    if not re.match(r"^\d{4}-\d{2}-\d{2}$", a.date):
        ap.error("--date у форматі YYYY-MM-DD")
    now = datetime.now(timezone.utc)
    out_path = a.out or day_path(a.date)
    rc = 0

    if a.paper:
        forced = {}
        for x in a.close_trade:
            tid, _, why = x.partition(":")
            forced[tid] = why if why in ("tp1", "stop", "invalidated", "time") else "time"
        p, path, log = run_paper(a.date, now, forced)
        print(f"desk_assemble --paper: відкритих {len(p['open'])}, у ledger {len(p['ledger'])}, "
              f"капітал ${p['equity']['now']}")
        print("\n".join(log) or "  відкритих угод немає")
        errs = portfolio_errors(p)
        if errs:
            print("✗ portfolio.json не пройшов схему — не записано:\n   - " + "\n   - ".join(errs[:20]))
            return 1
        if not a.dry_run:
            wj(path, p)

    need_day = bool(a.merge or a.price or a.plan or not (a.stats or a.paper))
    d = None
    if need_day and (not (a.price or a.plan or a.merge) or (a.merge and not os.path.exists(out_path))):
        d = draft(a.date, out_path, now)
        miss = [k for k in ("summary", "levels", "methodologies") if not d.get(k)]
        print(f"desk_assemble: {os.path.relpath(out_path, ROOT)} · ladder="
              f"{'так' if (d['ladder'].get('btc') or d['ladder'].get('eth')) else 'ні'} night="
              f"{'так' if d.get('night_monitor') else 'ні'} options={'так' if d.get('options') else 'ні'} "
              f"cme={'так' if d.get('cme_gap') else 'ні'} polymarket={len(d.get('polymarket') or [])} "
              f"forecasts={'так' if d.get('forecasts') else 'ні'}"
              + (f" · рутина ще має дописати: {', '.join(miss)}" if miss else ""))
        for s in d["sources"]:
            if not s["ok"]:
                print(f"  ! {s['key']}: {s.get('note')}")
        print_ta_summary()
        lad_raw = rj(os.path.join(DATA, "options_ladder.json"), {}) or {}
        if lad_raw.get("events_warning"):
            print("  ! події не відомі: " + lad_raw["events_warning"])
    elif need_day:
        d = rj(out_path)
        if not isinstance(d, dict):
            print(f"✗ {os.path.relpath(out_path, ROOT)} немає — спершу чернетка: desk_assemble.py --date {a.date}")
            return 1
    if a.merge:
        inp = rj(a.merge)
        if not isinstance(inp, dict):
            print(f"✗ {a.merge}: не JSON-об'єкт")
            return 1
        merge(d, inp)
        print(f"desk_assemble --merge: setups {len(d.get('setups') or [])}, методи "
              f"{', '.join(m for m in METHODS if (d.get('methodologies') or {}).get(m)) or '—'}")
    if a.price:
        refresh_dte(d)
        print("desk_assemble --price:" + (" (ШТУЧНІ котирування — лише превʼю)" if a.sample_quotes else ""))
        print("\n".join(price_all(d, now, a.sample_quotes)) or "  опціонних сетапів немає")
        score_picks(d, stats_weights(), now)
        print("  picks: " + (", ".join(f"{p['rank']}. {p['setup_id']} ({p['pick_score']})" for p in d["picks"])
                             or "немає"))
    if d is not None:
        d.pop("_why_top", None)
    if a.plan:
        p, path, new = run_plan(a.date, now, d)
        acc = [t for t in new if t["status"] != "infeasible"]
        print(f"desk_assemble --plan: нових угод у рахунок {len(acc)}, у модельну доріжку {len(new) - len(acc)}")
        for t in new:
            print(f"  {t['id']} {t['setup_id']}: {t['status']}" + (f" ({t['note']})" if t.get("note") else ""))
        errs = portfolio_errors(p)
        if errs:
            print("✗ portfolio.json не пройшов схему — не записано:\n   - " + "\n   - ".join(errs[:20]))
            rc = 1
        elif not a.dry_run:
            wj(path, p)
    if need_day:
        if a.dry_run:
            print(json.dumps(ordered(d), ensure_ascii=False, indent=1)[:3000])
        else:
            fit_day_size(d)
            wj(out_path, ordered(d), compact=True)
    if a.stats:
        from validate_desk import schema_errors
        st, cand = run_stats(a.date, now)
        errs = schema_errors(st, "desk_stats.v3.json")
        if errs:
            print("✗ stats.json не пройшов схему — не записано:\n   - " + "\n   - ".join(errs[:20]))
            rc = 1
        else:
            if not a.dry_run:
                wj(os.path.join(DESK, "stats.json"), st)
            print("desk_assemble --stats: " + " · ".join(
                f"{m} закрито {st['methodologies'][m]['closed']}, сер. R {st['methodologies'][m]['avg_r']}"
                for m in METHODS))
            if cand:
                print("  кандидати в уроки (n ≥ 10, сер. R < 0 → оцінка −1 літера, PROMPT 5.9):\n" + "\n".join(cand))
    return rc


if __name__ == "__main__":
    sys.exit(main())
