#!/usr/bin/env python3
"""Deribit options summary: OI коллов/путов, put/call, топ-страйки, max pain, выплаты.

Usage:
    python3 scripts/options.py BTC 2026-10-30   # конкретная экспирация (как раньше)
    python3 scripts/options.py ETH 2026-12-26
    python3 scripts/options.py BTC              # авто: ближайшая ЗНАЧИМАЯ экспирация
    python3 scripts/options.py all              # авто для BTC и ETH (для GitHub Actions)

Берёт публичную книгу Deribit (get_book_summary_by_currency), фильтрует по дате
экспирации, считает метрики. Ключи/авторизация не нужны. Интернет обязателен.

Значимая экспирация (авто): первая по дате, до которой осталось ≥ 12 ч и на которую
приходится ≥ 3% всего открытого интереса по опционам монеты (дневные экспирации
с ~1% OI пропускаются). Если таких нет — экспирация с наибольшим OI среди ближайших 4.

Пишет data/options_<BTC|ETH>.json. Старые поля (spot, max_pain, pc, call_oi, put_oi,
wall_call, wall_put, strikes) сохранены для build_site.py; новые поля для табло v2
(docs/board-v2-spec.md, блок `options`): asset, dte, pc_ratio, atm_iv, em_1sigma_usd,
max_pain_sigma, top_calls, top_puts, put_payout_at, oi_share_pct, selection.
"""
import json
import math
import os
import re
import sys
import urllib.request
from datetime import datetime, timezone

MONTHS = ["JAN", "FEB", "MAR", "APR", "MAY", "JUN",
          "JUL", "AUG", "SEP", "OCT", "NOV", "DEC"]
MIN_HOURS_LEFT = 12
MIN_OI_SHARE = 3.0      # % от всего OI по опционам монеты
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def deribit_code(date_str):
    """2026-10-30 -> 30OCT26 (формат инструментов Deribit)."""
    d = datetime.strptime(date_str, "%Y-%m-%d")
    return f"{d.day}{MONTHS[d.month - 1]}{d.strftime('%y')}"


def code_to_dt(code):
    """30OCT26 -> datetime экспирации (пт/день 08:00 UTC)."""
    m = re.match(r"^(\d{1,2})([A-Z]{3})(\d{2})$", code)
    if not m:
        return None
    return datetime(2000 + int(m[3]), MONTHS.index(m[2]) + 1, int(m[1]), 8, 0, tzinfo=timezone.utc)


def fetch(currency):
    url = ("https://www.deribit.com/api/v2/public/"
           f"get_book_summary_by_currency?currency={currency}&kind=option")
    req = urllib.request.Request(url, headers={"User-Agent": "forecast-bot/1.0"})
    with urllib.request.urlopen(req, timeout=60) as r:
        return json.load(r)["result"]


def spot_price(currency):
    url = ("https://www.deribit.com/api/v2/public/get_index_price"
           f"?index_name={currency.lower()}_usd")
    req = urllib.request.Request(url, headers={"User-Agent": "forecast-bot/1.0"})
    try:
        with urllib.request.urlopen(req, timeout=30) as r:
            return json.load(r)["result"]["index_price"]
    except Exception:
        return None


def parse(instrument):
    # BTC-30OCT26-80000-C
    parts = instrument.split("-")
    if len(parts) != 4:
        return None
    _, expiry, strike, opt = parts
    return expiry, float(strike), opt  # opt: 'C' or 'P'


def pick_expiry(rows, now=None):
    """Ближайшая значимая экспирация. Возвращает (code, why)."""
    now = now or datetime.now(timezone.utc)
    oi = {}
    for row in rows:
        p = parse(row["instrument_name"])
        if p:
            oi[p[0]] = oi.get(p[0], 0) + (row.get("open_interest") or 0)
    total = sum(oi.values()) or 1
    future = sorted((c for c in oi if code_to_dt(c) and
                     (code_to_dt(c) - now).total_seconds() >= MIN_HOURS_LEFT * 3600),
                    key=code_to_dt)
    for c in future:
        share = oi[c] / total * 100
        if share >= MIN_OI_SHARE:
            return c, f"ближайшая с OI ≥ {MIN_OI_SHARE:.0f}% ({share:.1f}%)"
    if future:
        c = max(future[:4], key=lambda x: oi[x])
        return c, "наибольший OI среди ближайших 4"
    return None, "нет будущих экспираций"


def summarize(currency, rows, target, spot, selection):
    calls, puts, iv = {}, {}, {}   # strike -> OI; (strike, C/P) -> mark_iv
    for row in rows:
        p = parse(row["instrument_name"])
        if not p:
            continue
        expiry, strike, opt = p
        if expiry != target:
            continue
        oi = row.get("open_interest") or 0
        book = calls if opt == "C" else puts
        book[strike] = book.get(strike, 0) + oi
        if row.get("mark_iv"):
            iv[(strike, opt)] = row["mark_iv"]
    if not calls and not puts:
        return None

    total_all = sum(r.get("open_interest") or 0 for r in rows) or 1
    strikes = sorted(set(calls) | set(puts))
    call_oi = sum(calls.values())
    put_oi = sum(puts.values())
    pc = (put_oi / call_oi) if call_oi else None

    def pay(s):
        c = sum(oi * max(0, s - k) for k, oi in calls.items())
        p = sum(oi * max(0, k - s) for k, oi in puts.items())
        return c, p

    mp = min(strikes, key=lambda s: sum(pay(s)))
    top_calls = sorted(calls.items(), key=lambda x: -x[1])[:5]
    top_puts = sorted(puts.items(), key=lambda x: -x[1])[:5]

    exp_dt = code_to_dt(target)
    now = datetime.now(timezone.utc)
    dte = max(0.0, (exp_dt - now).total_seconds() / 86400) if exp_dt else None

    # ATM IV: страйк, ближайший к споту; среднее mark_iv колла и пута
    atm_iv = None
    if spot:
        k_atm = min(strikes, key=lambda k: abs(k - spot))
        vals = [iv[(k_atm, o)] for o in ("C", "P") if (k_atm, o) in iv]
        atm_iv = sum(vals) / len(vals) if vals else None
    em = (spot * atm_iv / 100 * math.sqrt(dte / 365)) if (spot and atm_iv and dte) else None
    mp_sigma = ((mp - spot) / em) if (em and spot) else None

    step = 2000 if currency == "BTC" else 100
    wall_put = top_puts[0][0] if top_puts else None
    put_payout_at = []
    if wall_put:
        for k in range(3):
            s = wall_put - k * step
            if s > 0:
                put_payout_at.append({"price": s, "usd": round(pay(s)[1])})

    exp_date = exp_dt.strftime("%Y-%m-%d") if exp_dt else None
    return {
        # старые поля (build_site.py)
        "currency": currency, "expiry": exp_date, "code": target,
        "spot": spot, "max_pain": mp, "pc": round(pc, 2) if pc is not None else None,
        "call_oi": round(call_oi, 1), "put_oi": round(put_oi, 1),
        "wall_call": (top_calls[0][0] if top_calls else None),
        "wall_put": wall_put,
        "strikes": [{"k": k, "c": round(calls.get(k, 0), 1), "p": round(puts.get(k, 0), 1)}
                    for k in strikes],
        "updated": int(now.timestamp()),
        # новые поля (табло v2)
        "asset": currency,
        "dte": round(dte, 2) if dte is not None else None,
        "pc_ratio": round(pc, 2) if pc is not None else None,
        "atm_iv": round(atm_iv, 1) if atm_iv else None,
        "em_1sigma_usd": round(em) if em else None,
        "max_pain_sigma": round(mp_sigma, 2) if mp_sigma is not None else None,
        "top_calls": [{"strike": k, "oi": round(v, 1)} for k, v in top_calls],
        "top_puts": [{"strike": k, "oi": round(v, 1)} for k, v in top_puts],
        "put_payout_at": put_payout_at,
        "oi_share_pct": round((call_oi + put_oi) / total_all * 100, 1),
        "selection": selection,
        "source": "deribit",
        "generated_at": now.strftime("%Y-%m-%dT%H:%M:%SZ"),
    }, calls, puts


def run(currency, date_str=None):
    rows = fetch(currency)
    spot = spot_price(currency)
    if date_str:
        target, selection = deribit_code(date_str), "вручную"
    else:
        target, selection = pick_expiry(rows)
        if not target:
            print(f"{currency}: {selection}")
            return False
    res = summarize(currency, rows, target, spot, selection)
    if not res:
        print(f"Нет данных по {currency} на экспирацию {date_str or target} ({target}).")
        print("Проверь дату: у Deribit экспирации обычно пт 08:00 UTC; "
              "месячные — последняя пятница месяца.")
        return False
    out, calls, puts = res

    os.makedirs(os.path.join(ROOT, "data"), exist_ok=True)
    path = os.path.join(ROOT, "data", f"options_{currency}.json")
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(out, f, ensure_ascii=False, indent=2, allow_nan=False)
    os.replace(tmp, path)

    mp = out["max_pain"]
    print(f"=== {currency} · экспирация {out['expiry']} ({target}) · {selection} ===")
    if spot:
        print(f"Индекс-цена сейчас: ${spot:,.0f}")
    print(f"OI коллов: {out['call_oi']:,.1f} | OI путов: {out['put_oi']:,.1f} | "
          f"put/call: {out['pc']}")
    print(f"MAX PAIN: ${mp:,.0f} | DTE {out['dte']} | ATM IV {out['atm_iv']} | "
          f"1σ ±${out['em_1sigma_usd'] or 0:,.0f} | max pain {out['max_pain_sigma']}σ")
    print("\nТоп-5 страйков по коллам (strike: OI):")
    for x in out["top_calls"]:
        print(f"  ${x['strike']:,.0f}: {x['oi']:,.1f}")
    print("Топ-5 страйков по путам (strike: OI):")
    for x in out["top_puts"]:
        print(f"  ${x['strike']:,.0f}: {x['oi']:,.1f}")
    print("\nСуммарная внутренняя стоимость (выплаты держателям) "
          "при цене вокруг max pain:")
    step = 2000 if currency == "BTC" else 100
    for d in range(-3, 4):
        s = mp + d * step
        if s <= 0:
            continue
        c = sum(oi * max(0, s - k) for k, oi in calls.items())
        p = sum(oi * max(0, k - s) for k, oi in puts.items())
        tag = "  <- max pain" if d == 0 else ""
        print(f"  ${s:,.0f}: коллы {c:,.0f} + путы {p:,.0f} = "
              f"{c + p:,.0f}{tag}")
    return True


def main():
    args = sys.argv[1:]
    if not args or len(args) > 2:
        print("Usage: python3 scripts/options.py <BTC|ETH|all> [YYYY-MM-DD]")
        sys.exit(1)
    if args[0].lower() == "all":
        ok = True
        for cur in ("BTC", "ETH"):
            try:
                ok = run(cur) and ok
            except Exception as e:  # один актив не валит другой
                print(f"{cur}: ошибка {e}")
                ok = False
            print()
        sys.exit(0 if ok else 2)
    ok = run(args[0].upper(), args[1] if len(args) == 2 else None)
    if not ok and len(args) == 1:   # ручной режим с датой, как и раньше, выходит с кодом 0
        sys.exit(2)


if __name__ == "__main__":
    main()
