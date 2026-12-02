#!/usr/bin/env python3
"""Оцінка опціонної структури на Deribit (BTC, ETH): ціна входу, ризик, payoff, греки.

Usage (будь-який із двох форматів ніг):
    python3 scripts/structure_pricer.py BTC "buy call 60000 11DEC26 1" "sell call 64000 11DEC26 1"
    python3 scripts/structure_pricer.py ETH --legs '[{"side":"sell","type":"put","strike":1600,
        "expiry":"2026-12-11","qty":1},{"side":"buy","type":"put","strike":1500,"expiry":"11DEC26","qty":1}]'
    ... --out /шлях/result.json   # записати у файл (інакше JSON у stdout)
    ... --points 41               # кількість точок payoff (CLI за замовчуванням 25, як у desk_assemble)

Нога: side buy|sell, type call|put, strike (число), expiry (2026-12-11 або 11DEC26), qty (>0,
у монетах: 1 = опціон на 1 BTC/ETH). Страйки й дати бери з data/options_ladder.json.

Що рахує (усе в USD; ціни Deribit у монеті × індекс):
  - net.exec_usd: чистий дебет (>0) / кредит (<0) при виконанні: купівля по ask, продаж по bid;
    net.mark_usd — те саме по mark; net.spread_cost_usd = різниця (плата за спред).
  - fees_usd: комісія Deribit за вхід, по кожній нозі min(0.03% базового, 12.5% ціни опціону) × qty.
    Розрахункова комісія на експірацію (0.015%) і знижки на комбо не враховані.
  - P&L на дату НАЙБЛИЖЧОЇ експірації серед ніг, після комісій входу:
      усі ноги з однією датою → точна внутрішня вартість (estimated=false);
      календар/діагональ → дальні ноги оцінено за Блеком–Шоулзом (IV = mark_iv цієї ноги,
      r = 0, S = ціна на сітці) → estimated=true.
  - max_profit_usd / max_loss_usd (null, якщо unlimited_*), breakevens, сумарні греки
    (Deribit: delta у монеті, gamma на $1, vega $ на 1 п. IV, theta $ на день),
    payoff [{price, pnl}] на сітці spot ± 3σ (σ = spot × IV × √(дні до найближчої експ./365)).

Модуль: price_structure(currency, legs, quotes, index_price, now) — без мережі (для тестів);
fetch_quotes(currency, legs) — живі ціни з public/ticker. Навчальна аналітика, не фінпорада.
"""
import argparse
import json
import math
import os
import sys
from datetime import datetime, timezone

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from desk_common import clean, get_json, iso  # noqa: E402
from options_ladder import API, code_to_dt, norm_expiry  # noqa: E402

FEE_PCT_UNDERLYING = 0.0003   # 0.03% базового за опціон
FEE_CAP_PREMIUM = 0.125       # не більше 12.5% ціни опціону
YEAR_S = 365 * 86400


# ─── ноги ────────────────────────────────────────────────────────────────
def _num(x):
    return int(x) if float(x).is_integer() else float(x)


def normalize_leg(leg, currency):
    if isinstance(leg, str):
        p = leg.split()
        if len(p) not in (4, 5):
            raise ValueError(f"нога {leg!r}: треба 'buy|sell call|put СТРАЙК ЕКСПІРАЦІЯ [qty]'")
        leg = {"side": p[0], "type": p[1], "strike": p[2], "expiry": p[3],
               "qty": p[4] if len(p) == 5 else 1}
    side = str(leg.get("side", "")).lower()
    typ = str(leg.get("type", "")).lower()
    typ = {"c": "call", "p": "put"}.get(typ, typ)
    if side not in ("buy", "sell"):
        raise ValueError(f"side має бути buy|sell, а не {leg.get('side')!r}")
    if typ not in ("call", "put"):
        raise ValueError(f"type має бути call|put, а не {leg.get('type')!r}")
    strike = float(leg["strike"])
    qty = float(leg.get("qty", 1))
    if strike <= 0 or qty <= 0:
        raise ValueError("strike і qty мають бути > 0")
    code = norm_expiry(leg["expiry"])
    name = f"{currency}-{code}-{_num(strike)}-{'C' if typ == 'call' else 'P'}"
    return {"instrument": name, "side": side, "type": typ, "strike": strike,
            "expiry": code, "qty": qty}


# ─── Блек–Шоулз (r = 0) ──────────────────────────────────────────────────
def _ncdf(x):
    return 0.5 * (1 + math.erf(x / math.sqrt(2)))


def bs_price(S, K, t_years, iv, typ):
    """Ціна європейського опціону в USD, r = 0. t ≤ 0 або iv ≤ 0 → внутрішня вартість."""
    if S <= 0:
        return max(0.0, K - S) if typ == "put" else 0.0
    if t_years <= 0 or iv <= 0:
        return max(0.0, S - K) if typ == "call" else max(0.0, K - S)
    v = iv * math.sqrt(t_years)
    d1 = (math.log(S / K) + 0.5 * v * v) / v
    d2 = d1 - v
    if typ == "call":
        return S * _ncdf(d1) - K * _ncdf(d2)
    return K * _ncdf(-d2) - S * _ncdf(-d1)


# ─── основний розрахунок ─────────────────────────────────────────────────
def leg_fee_usd(price_usd, index_price, qty):
    return min(FEE_PCT_UNDERLYING * index_price, FEE_CAP_PREMIUM * price_usd) * qty


def _roots(xs, ys):
    out = []
    for i in range(len(xs) - 1):
        y1, y2 = ys[i], ys[i + 1]
        if y1 == 0 and (i == 0 or ys[i - 1] != 0):
            out.append(xs[i])
        elif y1 * y2 < 0:
            out.append(xs[i] + (xs[i + 1] - xs[i]) * (-y1) / (y2 - y1))
    if ys and ys[-1] == 0 and (len(ys) < 2 or ys[-2] != 0):
        out.append(xs[-1])
    return out


def price_structure(currency, legs, quotes, index_price, now=None, points=61, iv_fallback=None):
    """legs — нормалізовані або сирі ноги; quotes — {instrument: {bid, ask, mark (у монеті),
    mark_iv (%), greeks {delta, gamma, vega, theta}}}. Повертає dict (JSON-сумісний)."""
    now = now or datetime.now(timezone.utc)
    legs = [lg if "instrument" in lg else normalize_leg(lg, currency) for lg in legs]
    if not legs:
        raise ValueError("немає ніг")
    S0 = float(index_price)
    out_legs, flags_all = [], []
    net_exec = net_mark = fees = 0.0
    greeks = {"delta": 0.0, "gamma": 0.0, "vega": 0.0, "theta": 0.0}
    for lg in legs:
        q = quotes.get(lg["instrument"])
        if not q:
            raise ValueError(f"немає котирувань для {lg['instrument']} — перевір страйк і дату")
        sign = 1 if lg["side"] == "buy" else -1
        mark = q.get("mark") or 0.0
        exec_coin = q.get("ask") if sign > 0 else q.get("bid")
        flags = []
        if not exec_coin:
            flags.append("no_ask_used_mark" if sign > 0 else "no_bid_used_mark")
            exec_coin = mark
        exec_usd, mark_usd = exec_coin * S0, mark * S0
        fee = leg_fee_usd(exec_usd, S0, lg["qty"])
        net_exec += sign * lg["qty"] * exec_usd
        net_mark += sign * lg["qty"] * mark_usd
        fees += fee
        g = q.get("greeks") or {}
        for k in greeks:
            # грека, якої біржа не дала, — невідомо (None), а не 0: «тета 0» новачок прочитає як «час не з'їдає позицію»
            if greeks[k] is None or not isinstance(g.get(k), (int, float)):
                greeks[k] = None
            else:
                greeks[k] += sign * lg["qty"] * g[k]
        flags_all += [f"{lg['instrument']}:{f}" for f in flags]
        out_legs.append({
            **lg,
            "bid_usd": round((q.get("bid") or 0) * S0, 2) if q.get("bid") else None,
            "ask_usd": round((q.get("ask") or 0) * S0, 2) if q.get("ask") else None,
            "mark_usd": round(mark_usd, 2),
            "exec_usd": round(exec_usd, 2),
            "mark_iv": q.get("mark_iv"),
            "greeks": g or None,
            "fee_usd": round(fee, 2),
            "flags": flags,
        })

    # дата оцінки = найближча експірація серед ніг
    exp_dt = {lg["expiry"]: code_to_dt(lg["expiry"]) for lg in legs}
    near_code = min(exp_dt, key=lambda c: exp_dt[c])
    t_near = exp_dt[near_code]
    multi = len(set(exp_dt.values())) > 1
    iv_of = {lg["instrument"]: (quotes[lg["instrument"]].get("mark_iv") or 0) / 100 for lg in legs}
    # Дальня нога без IV: БШ дав би внутрішню вартість, payoff став би плоским і «без прибутку» — оманливо.
    # Беремо ATM IV серії з драбини (iv_fallback {код: IV%}) з позначкою, інакше — помилка.
    iv_fallback = iv_fallback or {}
    for lg in legs:
        if lg["expiry"] != near_code and iv_of[lg["instrument"]] <= 0:
            fb = iv_fallback.get(lg["expiry"])
            if fb and fb > 0:
                iv_of[lg["instrument"]] = fb / 100
                flags_all.append(f"{lg['instrument']}:no_iv_far_leg_used_ladder_atm_iv")
            else:
                raise ValueError(f"немає IV для дальньої ноги {lg['instrument']} — оцінити структуру неможливо "
                                 "(no_iv_far_leg)")

    def value(lg, S):
        if lg["expiry"] == near_code:
            return max(0.0, S - lg["strike"]) if lg["type"] == "call" else max(0.0, lg["strike"] - S)
        tau = (exp_dt[lg["expiry"]] - t_near).total_seconds() / YEAR_S
        return bs_price(S, lg["strike"], tau, iv_of[lg["instrument"]], lg["type"])

    def pnl(S):
        return sum((1 if lg["side"] == "buy" else -1) * lg["qty"] * value(lg, S)
                   for lg in legs) - net_exec - fees

    # нахил при S → ∞: усі колли прямують до (S − K) і в БШ, тож нахил = Σ знак × qty коллів
    slope_up = sum((1 if lg["side"] == "buy" else -1) * lg["qty"] for lg in legs if lg["type"] == "call")
    strikes = sorted({lg["strike"] for lg in legs})
    if not multi:
        xs = [0.0] + strikes                       # кусково-лінійна: злами лише в страйках
    else:
        hi = max(strikes[-1], S0) * 4
        xs = sorted(set([0.0] + strikes + [hi * i / 4000 for i in range(1, 4001)]))
    ys = [pnl(x) for x in xs]
    if slope_up:
        # хвіст праворуч: додаємо точку, щоб знайти беззбитковість за останнім страйком
        x_end = xs[-1]
        y_end = ys[-1]
        if y_end * slope_up < 0:
            xs.append(x_end - y_end / slope_up + 1.0)
            ys.append(pnl(xs[-1]))
    breakevens = sorted(round(b, 2) for b in _roots(xs, ys) if b > 0)
    max_p, max_l = max(ys), min(ys)
    unl_profit, unl_loss = slope_up > 0, slope_up < 0

    # сітка payoff ±3σ
    t_years = max((t_near - now).total_seconds(), 0) / YEAR_S
    near_ivs = [iv_of[lg["instrument"]] for lg in legs if lg["expiry"] == near_code and iv_of[lg["instrument"]]]
    iv_ref = sum(near_ivs) / len(near_ivs) if near_ivs else 0.5
    sigma = max(S0 * iv_ref * math.sqrt(t_years), S0 * 0.01)
    lo, hi = max(S0 - 3 * sigma, S0 * 0.05), S0 + 3 * sigma
    n = max(points, 3)
    grid = sorted(set([lo + (hi - lo) * i / (n - 1) for i in range(n)]
                      + [k for k in strikes if lo <= k <= hi]
                      + [b for b in breakevens if lo <= b <= hi]))
    payoff = [{"price": round(x, 2), "pnl": round(pnl(x), 2)} for x in grid]

    notes = []
    if multi:
        notes.append("estimated: дальні ноги оцінено за Блеком–Шоулзом (IV = mark_iv ноги, r = 0) "
                     f"на {iso(t_near.timestamp())}; реальна ціна залежить від IV на той момент")
    if unl_loss:
        notes.append("необмежений збиток вгору: продано більше коллів, ніж куплено")
    notes.append("P&L після комісії входу; розрахункова комісія 0.015% і податки не враховані; "
                 "опціони Deribit розраховуються в монеті, USD — за індексом")

    return clean({
        "asset": currency,
        "generated_at": iso(now.timestamp()),
        "source": "deribit public/ticker",
        "index_price": round(S0, 2),
        "legs": out_legs,
        "net": {
            "type": "debit" if net_exec > 0 else "credit",
            "exec_usd": round(net_exec, 2),
            "mark_usd": round(net_mark, 2),
            "spread_cost_usd": round(net_exec - net_mark, 2),
        },
        "fees_usd": round(fees, 2),
        "evaluated_at": iso(t_near.timestamp()),
        "estimated": multi,
        "max_profit_usd": None if unl_profit else round(max_p, 2),
        "max_loss_usd": None if unl_loss else round(max_l, 2),
        "unlimited_profit": unl_profit,
        "unlimited_loss": unl_loss,
        "risk_reward": (round(max_p / -max_l, 2)
                        if (not unl_profit and not unl_loss and max_l < 0 and max_p > 0) else None),
        "breakevens": breakevens,
        "greeks": {k: (round(v, 6 if k == "gamma" else 4) if v is not None else None) for k, v in greeks.items()},
        "delta_usd": round(greeks["delta"] * S0, 2) if greeks["delta"] is not None else None,
        "sigma_usd": round(sigma, 2),
        "iv_ref": round(iv_ref * 100, 2),
        "payoff": payoff,
        "flags": flags_all,
        "notes": notes,
    })


# ─── мережа ──────────────────────────────────────────────────────────────
def fetch_quotes(currency, legs):
    quotes, index = {}, None
    for lg in legs:
        name = lg["instrument"]
        if name in quotes:
            continue
        try:
            t = get_json(API + f"ticker?instrument_name={name}", tries=2)["result"]
        except Exception as e:  # noqa: BLE001
            raise ValueError(f"Deribit не знає {name} (страйк/дата?): {e}") from e
        quotes[name] = {"bid": t.get("best_bid_price"), "ask": t.get("best_ask_price"),
                        "mark": t.get("mark_price"), "mark_iv": t.get("mark_iv"),
                        "greeks": t.get("greeks")}
        index = t.get("index_price") or index
    return quotes, index


def ladder_iv(cur, path=None):
    """{код серії: ATM IV %} з data/options_ladder.json; порожньо, якщо файлу немає."""
    path = path or os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "data", "options_ladder.json")
    try:
        with open(path, encoding="utf-8") as f:
            rows = (((json.load(f).get("assets") or {}).get(cur) or {}).get("expiries")) or []
    except (OSError, ValueError, AttributeError):
        return {}
    return {r["code"]: r["atm_iv"] for r in rows if isinstance(r, dict) and r.get("code")
            and isinstance(r.get("atm_iv"), (int, float)) and r["atm_iv"] > 0}


def main(argv=None):
    ap = argparse.ArgumentParser(description="Ціна, ризик і payoff опціонної структури Deribit")
    ap.add_argument("currency", choices=["BTC", "ETH", "btc", "eth"])
    ap.add_argument("legs", nargs="*", help='"buy call 60000 11DEC26 1"')
    ap.add_argument("--legs", dest="legs_json", help="JSON-масив ніг")
    ap.add_argument("--out", help="файл для JSON")
    ap.add_argument("--points", type=int, default=25)
    a = ap.parse_args(argv)
    cur = a.currency.upper()
    raw = list(a.legs) + (json.loads(a.legs_json) if a.legs_json else [])
    try:
        legs = [normalize_leg(x, cur) for x in raw]
        if not legs:
            raise ValueError("немає ніг: дай хоча б одну")
        quotes, index = fetch_quotes(cur, legs)
        # як desk_assemble --price: дальня нога без mark_iv бере ATM IV серії з драбини (data/options_ladder.json)
        res = price_structure(cur, legs, quotes, index, points=a.points, iv_fallback=ladder_iv(cur))
    except ValueError as e:
        print(json.dumps({"error": str(e)}, ensure_ascii=False))
        sys.exit(2)
    text = json.dumps(res, ensure_ascii=False, indent=2, allow_nan=False)
    if a.out:
        with open(a.out, "w", encoding="utf-8") as f:
            f.write(text + "\n")
        print(f"→ {a.out}: {res['net']['type']} {res['net']['exec_usd']} $, "
              f"max +{res['max_profit_usd']} / {res['max_loss_usd']}, BE {res['breakevens']}")
    else:
        print(text)


if __name__ == "__main__":
    main()
