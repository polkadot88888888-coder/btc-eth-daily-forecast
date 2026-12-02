#!/usr/bin/env python3
"""Метод Claude (research/methodologies/claude.md): метрики дня, вибір експірації за §4 і ноги за §5.

Лише публічні GET Deribit, без ключів. Події й частку OI бере з data/options_ladder.json (scripts/options_ladder.py),
тож експірацію обирає за правилами §4, а не «найближча до 10/21 дня»:
  продаж премії (кредитні спреди, кондор) — вікно 7–14 днів, ціль ≈10, продана нога dte ≥ 3, без події високого
  рівня до експірації (nt-event-leg), далі найбільший oi_share;
  дебетова вертикаль — вікно 14–30, ціль ≈21; подія всередині не забороняє, а дає −1 бал (§9).
Фільтр ціни (nt-cost) рахує за повним bid/ask (продаж за bid, купівля за ask) плюс комісії — так само, як
structure_pricer і desk_assemble --price, тож «cost_ok» тут не пройде там, де не пройде на табло.

    python3 scripts/claude_desk.py BTC        # потім ETH; ≈1–2 с на валюту
    python3 scripts/claude_desk.py BTC --json # лише JSON (для desk_prep.py)

Друкує: метрики (metrics для methodologies.claude.<btc|eth>), рядки експірацій, для кожної структури —
chosen_expiry, фільтри й ноги у форматі legs для /tmp/desk_in.json. Режим (§3) і бали (§9) вирішує рутина.
"""
import argparse
import json
import math
import os
import statistics as st
import sys
import time
import urllib.request
from datetime import datetime, timezone

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
API = "https://www.deribit.com/api/v2/public/"
MIN = {"BTC": 0.1, "ETH": 1.0}
D, H = 86_400_000, 3_600_000
WIN = {"short": (7, 14, 10), "debit": (14, 30, 21)}


def get(m, **p):
    q = "&".join(f"{k}={v}" for k, v in p.items())
    with urllib.request.urlopen(f"{API}{m}?{q}", timeout=20) as r:
        return json.load(r)["result"]


def N(x):
    return 0.5 * (1 + math.erf(x / math.sqrt(2)))


def bdelta(F, K, T, iv, cp):
    """Форвардна дельта Блека, r = 0."""
    d1 = (math.log(F / K) + 0.5 * iv * iv * T) / (iv * math.sqrt(T))
    return N(d1) if cp == "C" else N(d1) - 1


def ladder_rows(cur, path=None):
    path = path or os.path.join(ROOT, "data", "options_ladder.json")
    try:
        with open(path, encoding="utf-8") as f:
            L = json.load(f)
        rows = ((L.get("assets") or {}).get(cur) or {}).get("expiries") or []
        return {r["code"]: r for r in rows if isinstance(r, dict) and r.get("code")}, L.get("generated_at")
    except (OSError, ValueError, AttributeError):
        return {}, None


UNKNOWN_EVENT = {"name": "календар не покриває: можливі NFP/CPI/ФРС", "tier": "high", "utc": ""}


def high_events(row):
    """Події високого рівня в серії. events_complete: false (серія пізніша за кінець календаря) — це теж
    «подія»: продаж премії крізь невідомі NFP/CPI/ФРС заборонено (claude.md §4)."""
    ev = [e for e in (row or {}).get("events_inside") or [] if isinstance(e, dict) and e.get("tier") == "high"]
    if (row or {}).get("events_complete") is False:
        ev.append(UNKNOWN_EVENT)
    return ev


def metrics(cur):
    now = int(time.time() * 1000)
    S = get("get_index_price", index_name=f"{cur.lower()}_usd")["index_price"]
    dv = [c[4] for c in get("get_volatility_index_data", currency=cur, start_timestamp=now - 370 * D,
                             end_timestamp=now, resolution="1D")["data"]]
    dvh = [c[4] for c in get("get_volatility_index_data", currency=cur, start_timestamp=now - D - H,
                              end_timestamp=now, resolution="3600")["data"]]
    dvol, dvol_chg24 = dvh[-1], dvh[-1] - dvh[0]
    ivp365 = 100 * sum(x < dvol for x in dv[-365:]) / len(dv[-365:])
    cd = get("get_tradingview_chart_data", instrument_name=f"{cur}-PERPETUAL", start_timestamp=now - 45 * D,
             end_timestamp=now, resolution="1D")
    c, hi, lo = cd["close"][:-1], cd["high"][:-1], cd["low"][:-1]   # лише закриті дні
    r = [math.log(c[i] / c[i - 1]) for i in range(1, len(c))]
    rv10 = st.pstdev(r[-10:]) * math.sqrt(365) * 100
    rv30 = st.pstdev(r[-30:]) * math.sqrt(365) * 100
    pk = [math.log(hi[i] / lo[i]) ** 2 for i in range(len(c))]

    def park(n):
        return math.sqrt(sum(pk[-n:]) / n / (4 * math.log(2))) * math.sqrt(365) * 100

    rv_cc, rv_pk = 0.6 * rv10 + 0.4 * rv30, 0.6 * park(10) + 0.4 * park(30)
    ema20 = c[0]
    for x in c[1:]:
        ema20 = x * 2 / 21 + ema20 * 19 / 21
    sig1 = dvol / 100 * math.sqrt(1 / 365)
    z10 = math.log(S / c[-11]) / (sig1 * math.sqrt(10))
    h = get("get_tradingview_chart_data", instrument_name=f"{cur}-PERPETUAL", start_timestamp=now - D - H,
            end_timestamp=now, resolution="60")["close"]
    move24 = abs(math.log(h[-1] / h[0])) / sig1
    trend = "up" if z10 >= 1 and S > ema20 else "down" if z10 <= -1 and S < ema20 else "range"
    return dict(now=now, S=S, dvol=dvol, dvol_chg24=dvol_chg24, ivp365=ivp365, rv10=rv10, rv30=rv30,
                rv_ref=rv_cc, rv_pk=rv_pk, ema20=ema20, z10=z10, move24=move24, trend=trend)


def chain(cur, M):
    now, S = M["now"], M["S"]
    ch = {}
    for b in get("get_book_summary_by_currency", currency=cur, kind="option"):
        _, e, K, cp = b["instrument_name"].split("-")
        ch.setdefault(e, []).append(dict(K=float(K), cp=cp, b=b))
    total_oi = sum(o["b"]["open_interest"] for L in ch.values() for o in L) or 1
    exp = {}
    for e, L in ch.items():
        T = (datetime.strptime(e, "%d%b%y").replace(hour=8, tzinfo=timezone.utc).timestamp() * 1000 - now) / D
        if T < 0.5:
            continue
        F = L[0]["b"]["underlying_price"]
        for o in L:
            iv = o["b"]["mark_iv"]
            o["d"] = bdelta(F, o["K"], T / 365, iv / 100, o["cp"]) if iv else None
        atm = min({o["K"] for o in L}, key=lambda x: abs(x - F))
        iv = st.mean(o["b"]["mark_iv"] for o in L if o["K"] == atm)

        def near(t, cp, L=L):
            cand = [o for o in L if o["cp"] == cp and o["d"] is not None]
            return min(cand, key=lambda o: abs(o["d"] - t)) if cand else None

        n25c, n25p = near(.25, "C"), near(-.25, "P")
        exp[e] = dict(e=e, dte=T, F=F, iv=iv, vrp=iv - M["rv_ref"], vrp_pk=iv - M["rv_pk"],
                      em=S * iv / 100 * math.sqrt(T / 365),
                      rr25=(n25c["b"]["mark_iv"] - n25p["b"]["mark_iv"]) if n25c and n25p else None,
                      oi_share=100 * sum(o["b"]["open_interest"] for o in L) / total_oi, near=near, legs=L)
    return exp


# ---- ціни ніг: повний bid/ask проти нас + комісія Deribit (як structure_pricer)
def px(o, side, S):
    b = o["b"]
    bid, ask = (b["bid_price"] or 0) * S, (b["ask_price"] or 0) * S
    if bid <= 0 or ask <= 0:
        return None
    return bid if side == "sell" else ask


def fee(o, S):
    return min(0.0003 * S, 0.125 * (o["b"]["mark_price"] or 0) * S)


def spread_pct(o):
    b = o["b"]
    bid, ask = b["bid_price"] or 0, b["ask_price"] or 0
    return round(100 * (ask - bid) / ((ask + bid) / 2), 1) if bid > 0 and ask > 0 else None


def leg(side, o, e, qty):
    return {"side": side, "type": "call" if o["cp"] == "C" else "put", "strike": int(o["K"]) if o["K"].is_integer() else o["K"],
            "expiry": e, "qty": qty}


def liq_ok(*os_):
    return all(spread_pct(o) is not None and spread_pct(o) <= 15 for o in os_)


def wing(x, o, width_em):
    want = o["K"] + (width_em * x["em"] if o["cp"] == "C" else -width_em * x["em"])
    side = [lg for lg in x["legs"] if lg["cp"] == o["cp"] and ((lg["K"] > o["K"]) if o["cp"] == "C" else (lg["K"] < o["K"]))]
    return min(side, key=lambda lg: abs(lg["K"] - want)) if side else None


def credit_vertical(x, cp, short_d, S, q, width_em=0.3):
    sh = x["near"](short_d, cp)
    lg = wing(x, sh, width_em) if sh else None
    if lg is None:
        return None
    s, b = px(sh, "sell", S), px(lg, "buy", S)
    if s is None or b is None:
        return {"error": "немає bid/ask", "liq_ok": False}
    w = abs(lg["K"] - sh["K"])
    cr = s - b - fee(sh, S) - fee(lg, S)
    return dict(legs=[leg("sell", sh, x["e"], q), leg("buy", lg, x["e"], q)], short_delta=round(sh["d"], 2), width=w,
                credit=round(cr, 1), credit_w=round(cr / w, 3), cost_ok=cr / w >= 0.5 * abs(sh["d"]),
                max_loss_min=round((w - cr) * q, 1), liq_ok=liq_ok(sh, lg), spread_pct=[spread_pct(sh), spread_pct(lg)])


def debit_vertical(x, cp, S, q, long_d=0.5, short_d=0.25):
    lg = x["near"](long_d if cp == "C" else -long_d, cp)
    sh = x["near"](short_d if cp == "C" else -short_d, cp)
    if lg is None or sh is None or lg["K"] == sh["K"]:
        return None
    s, b = px(sh, "sell", S), px(lg, "buy", S)
    if s is None or b is None:
        return {"error": "немає bid/ask", "liq_ok": False}
    w = abs(sh["K"] - lg["K"])
    db = b - s + fee(sh, S) + fee(lg, S)
    return dict(legs=[leg("buy", lg, x["e"], q), leg("sell", sh, x["e"], q)], width=w, debit=round(db, 1),
                debit_w=round(db / w, 3), cost_ok=db / w <= 0.5, max_loss_min=round(db * q, 1),
                liq_ok=liq_ok(lg, sh), spread_pct=[spread_pct(lg), spread_pct(sh)])


def condor(x, S, q, dp=0.16, dc=0.16):
    p, c_ = credit_vertical(x, "P", -dp, S, q), credit_vertical(x, "C", dc, S, q)
    if not p or not c_ or "error" in p or "error" in c_:
        return {"error": "немає однієї зі сторін або bid/ask", "liq_ok": False}
    cr, w = p["credit"] + c_["credit"], max(p["width"], c_["width"])
    return dict(legs=p["legs"] + c_["legs"], credit=round(cr, 1), credit_w=round(cr / w, 3),
                cost_ok=cr / w >= 0.5 * (abs(p["short_delta"]) + abs(c_["short_delta"])),
                max_loss_min=round((w - cr) * q, 1), liq_ok=p["liq_ok"] and c_["liq_ok"],
                spread_pct=p["spread_pct"] + c_["spread_pct"])


def pick_expiries(exp, lad, kind):
    """Кандидати серій за §4, від найкращої: [(x, events_high, note)]."""
    lo, hi, target = WIN[kind]
    cand = [x for x in exp.values() if lo <= x["dte"] <= hi and x["dte"] >= 3]
    out = []
    for x in cand:
        row = lad.get(x["e"])
        ev = high_events(row) if row else None   # None — драбини немає, подій не знаємо
        out.append((x, ev))
    clean = [t for t in out if t[1] == []]
    dirty = [t for t in out if t[1]]
    unknown = [t for t in out if t[1] is None]
    key = lambda t: (-round(t[0]["oi_share"], 1), abs(t[0]["dte"] - target))
    ordered_ = sorted(clean, key=key) + sorted(unknown, key=key)
    if kind == "debit":
        ordered_ += sorted(dirty, key=key)        # подія дебет не забороняє: −1 бал
    return ordered_, dirty


def ev_txt(ev):
    if ev is None:
        return "події невідомі (немає data/options_ladder.json)"
    return ", ".join("календар не покриває" if e is UNKNOWN_EVENT else
                     f'{str(e.get("name", "")).split(" (")[0].split(":")[0]} {str(e.get("utc", ""))[8:10]}.{str(e.get("utc", ""))[5:7]}'
                     for e in ev) or "без подій"


def run(cur, as_json=False):
    M = metrics(cur)
    exp = chain(cur, M)
    lad, lad_at = ladder_rows(cur)
    S, q = M["S"], MIN[cur]

    def closest(d):
        return min(exp.values(), key=lambda x: abs(x["dte"] - d))

    term = closest(30)["iv"] - closest(7)["iv"]
    out = {"asset": cur, "S": round(S), "ladder_at": lad_at,
           "metrics": {"dvol": round(M["dvol"], 1), "dvol_chg24": round(M["dvol_chg24"], 1), "ivp365": round(M["ivp365"]),
                       "rv_ref": round(M["rv_ref"], 1), "rv_pk": round(M["rv_pk"], 1), "term": round(term, 1),
                       "z10": round(M["z10"], 2), "move24_sigma": round(M["move24"], 2), "ema20": round(M["ema20"])},
           "trend": M["trend"], "weekend": datetime.now(timezone.utc).weekday() >= 5,
           "shock": M["move24"] >= 2.5 or M["dvol_chg24"] >= 5 or term <= -5, "structures": {}}

    def chosen_line(x, ev):
        return {"chosen_expiry": x["e"], "dte": round(x["dte"], 1), "vrp": round(x["vrp"], 1), "vrp_pk": round(x["vrp_pk"], 1),
                "rr25": round(x["rr25"], 1) if x["rr25"] is not None else None, "oi_share": round(x["oi_share"], 1),
                "em_usd": round(x["em"]), "events": ev_txt(ev)}

    # продаж премії: кондор, пут-кредит, колл-кредит — одна серія за §4
    short_c, dirty = pick_expiries(exp, lad, "short")
    builders = {"cl-put-credit": lambda x: credit_vertical(x, "P", -0.25, S, q),
                "cl-call-credit": lambda x: credit_vertical(x, "C", 0.25, S, q)}
    rr = None
    for name in ("cl-condor", "cl-put-credit", "cl-call-credit"):
        res = None
        for x, ev in short_c:
            if name == "cl-condor":
                rr = x["rr25"] or 0
                dp, dc = (0.20, 0.12) if rr <= -4 else (0.12, 0.20) if rr >= 4 else (0.16, 0.16)
                r_ = condor(x, S, q, dp, dc)
            else:
                r_ = builders[name](x)
            if r_ and r_.get("liq_ok"):
                res = {**chosen_line(x, ev), "nt_event_leg": "ok" if ev == [] else "невідомо", **r_}
                break
        if res is None:
            why = ("nt-event-leg: усі серії 7–14 днів містять " + "; ".join(f'{x["e"]}: {ev_txt(ev)}' for x, ev in dirty)
                   if dirty and not short_c else "немає серії 7–14 днів, що проходить ліквідність (nt-liq)")
            res = {"chosen_expiry": None, "no_trade": why}
        out["structures"][name] = res
    # дебетова вертикаль за трендом
    deb_c, _ = pick_expiries(exp, lad, "debit")
    for name, cp in (("cl-debit-vertical (call)", "C"), ("cl-debit-vertical (put)", "P")):
        res = None
        for x, ev in deb_c:
            r_ = debit_vertical(x, cp, S, q)
            if r_ and r_.get("liq_ok"):
                res = {**chosen_line(x, ev), "event_penalty": -1 if ev else 0, **r_}
                break
        out["structures"][name] = res or {"chosen_expiry": None, "no_trade": "немає ліквідної серії 14–30 днів"}
    out["expiries"] = [{"code": x["e"], "dte": round(x["dte"], 1), "iv": round(x["iv"], 1), "vrp": round(x["vrp"], 1),
                        "vrp_pk": round(x["vrp_pk"], 1), "oi_share": round(x["oi_share"], 1),
                        "events": ev_txt(high_events(lad.get(x["e"])) if lad.get(x["e"]) else None)}
                       for x in sorted(exp.values(), key=lambda x: x["dte"]) if x["dte"] <= 35]
    if as_json:
        print(json.dumps(out, ensure_ascii=False))
        return out
    m = out["metrics"]
    print(f'{cur} S={out["S"]} trend={out["trend"]} z10={m["z10"]} dvol={m["dvol"]} (Δ24 {m["dvol_chg24"]:+}) ivp365={m["ivp365"]} '
          f'rv_ref={m["rv_ref"]} rv_pk={m["rv_pk"]} term={m["term"]:+} move24σ={m["move24_sigma"]}'
          + (" · ВИХІДНИЙ" if out["weekend"] else "") + (" · ШОК" if out["shock"] else ""))
    if not lad:
        print("! немає data/options_ladder.json — події невідомі: спершу python3 scripts/options_ladder.py")
    for r in out["expiries"]:
        print(f'  {r["code"]:8} dte={r["dte"]:5.1f} iv={r["iv"]:5.1f} vrp={r["vrp"]:+5.1f} vrp_pk={r["vrp_pk"]:+5.1f} '
              f'oi%={r["oi_share"]:4.1f} · {r["events"]}')
    for name, r in out["structures"].items():
        if not r.get("chosen_expiry"):
            print(f'{name}: угоди немає — {r.get("no_trade")}')
            continue
        price = (f'credit ${r["credit"]} ({r["credit_w"]} ширини)' if "credit" in r else f'debit ${r["debit"]} ({r["debit_w"]} ширини)')
        print(f'{name}: chosen_expiry {r["chosen_expiry"]} ({r["dte"]} дн., vrp {r["vrp"]:+}, vrp_pk {r["vrp_pk"]:+}, rr25 {r["rr25"]}, '
              f'oi {r["oi_share"]}%) · події: {r["events"]}' + (" · −1 бал за подію" if r.get("event_penalty") else ""))
        print(f'   {price}, cost_ok={r["cost_ok"]}, збиток на мін. контракт ${r["max_loss_min"]}, spread% {r["spread_pct"]}')
        print("   legs: " + json.dumps(r["legs"], ensure_ascii=False))
    return out


def main(argv=None):
    ap = argparse.ArgumentParser(description="Метод Claude: метрики, експірація за §4, ноги за §5")
    ap.add_argument("currency", nargs="?", default="BTC", choices=["BTC", "ETH", "btc", "eth"])
    ap.add_argument("--json", action="store_true")
    a = ap.parse_args(argv)
    try:
        run(a.currency.upper(), a.json)
    except Exception as e:  # noqa: BLE001 — рутина має побачити причину одним рядком, а не трасу
        print(json.dumps({"asset": a.currency.upper(), "error": f"{type(e).__name__}: {e}"}, ensure_ascii=False))
        sys.exit(2)


if __name__ == "__main__":
    main()
