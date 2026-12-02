#!/usr/bin/env python3
"""Технічні рівні BTC/ETH зі свічок Deribit → data/ta_levels.json (для Savage і DOUBLETOP T1–T8).

Навіщо: плейбуки просять EMA, VWAP, Volume Profile (POC/VAH/VAL), фрактали, діапазон 72 год і
premium/discount. Рутина (Sonnet, ≈18 хв) не має рахувати це «на око» зі свічок — інакше рівні
вигадані. Тож усі ці числа рахує цей скрипт, а рутина лише обирає з них і пояснює словами.

Usage:
    python3 scripts/ta_levels.py            # BTC і ETH → data/ta_levels.json (≈5 с, лише Deribit)

Що рахує (по кожній монеті, лише публічний API Deribit, *-PERPETUAL):
    ema    1D: ema20/50/200; 4H: ema20/50/200
    vwap   від початку доби UTC і від початку тижня (пн 00:00 UTC) з ±1σ (зважене за обсягом відхилення)
    vp     Volume Profile за 72 год і за 7 днів (годинні свічки, обсяг рівномірно по діапазону свічки):
           poc, vah, val (Value Area 70%)
    range72  high/low/mid за 72 год, pos_pct (0 = низ, 100 = верх), zone: premium (>55%) | discount (<45%) | eq
    opens  open_do / open_wo / open_mo (відкриття доби/тижня/місяця), pdh/pdl, pwh/pwl
    fractals  останні фрактали Білла Вільямса (5 барів) на 1D і 4H: swing_hi / swing_lo
    suggest  готові рівні під схему desk_day.v3 `levels` (src з enum схеми, strength 1–3 = скільки джерел
           збіглось у межах 0.35%), ≤4 підтримки нижче ціни і ≤4 опори вище.
Якщо монета не відповіла — її блок = null, причина в errors. Числа не вигадуються.
Навчальна аналітика, не фінпорада.
"""
import math
import os
import sys
import urllib.parse
from datetime import datetime, timedelta, timezone

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from desk_common import DATA, get_json, iso, short_err, write_json  # noqa: E402

API = "https://www.deribit.com/api/v2/public/get_tradingview_chart_data?"
OUT = os.path.join(DATA, "ta_levels.json")
MERGE_PCT = 0.35      # рівні ближче за 0.35% один до одного зливаються в один (strength = к-сть джерел)
VA_SHARE = 0.70       # Value Area
VP_BINS = 120


# ─── дані ────────────────────────────────────────────────────────────────
def fetch(asset, resolution, days, now_ms=None):
    """Свічки Deribit {asset}-PERPETUAL → [{t, o, h, l, c, v}] (t — сек, початок свічки)."""
    end = now_ms or int(datetime.now(timezone.utc).timestamp() * 1000)
    q = urllib.parse.urlencode({"instrument_name": f"{asset}-PERPETUAL", "resolution": resolution,
                                "start_timestamp": end - int(days * 86400 * 1000), "end_timestamp": end})
    r = get_json(API + q, timeout=40)["result"]
    if r.get("status") != "ok":
        raise RuntimeError(f"deribit {asset} {resolution}: status {r.get('status')}")
    return [{"t": t // 1000, "o": r["open"][i], "h": r["high"][i], "l": r["low"][i], "c": r["close"][i],
             "v": (r.get("volume") or [0] * len(r["ticks"]))[i] or 0.0} for i, t in enumerate(r["ticks"])]


# ─── чисті функції (тестуються без мережі) ──────────────────────────────
def resample(bars, sec):
    """Годинні свічки → sec-свічки (4H = 14400), межі за UTC. Deribit не дає resolution 240."""
    out = {}
    for b in bars:
        k = b["t"] // sec * sec
        x = out.get(k)
        if x is None:
            out[k] = dict(b, t=k)
        else:
            x["h"], x["l"], x["c"], x["v"] = max(x["h"], b["h"]), min(x["l"], b["l"]), b["c"], x["v"] + b["v"]
    return [out[k] for k in sorted(out)]


def ema(values, n):
    if len(values) < n:
        return None
    k = 2 / (n + 1)
    e = sum(values[:n]) / n
    for x in values[n:]:
        e = x * k + e * (1 - k)
    return e


def fractals(bars, look=2, keep=3):
    """Фрактали Вільямса: high бару вищий за `look` сусідів з обох боків (і навпаки для low).
    Повертає (swing_hi[], swing_lo[]) — останні `keep` значень, найсвіжіші першими. Останні `look`
    барів не підтверджені й не враховуються."""
    hi, lo = [], []
    for i in range(look, len(bars) - look):
        win = bars[i - look:i + look + 1]
        if bars[i]["h"] == max(b["h"] for b in win) and all(b["h"] < bars[i]["h"] for b in win if b is not bars[i]):
            hi.append({"price": bars[i]["h"], "t": iso(bars[i]["t"])})
        if bars[i]["l"] == min(b["l"] for b in win) and all(b["l"] > bars[i]["l"] for b in win if b is not bars[i]):
            lo.append({"price": bars[i]["l"], "t": iso(bars[i]["t"])})
    return hi[::-1][:keep], lo[::-1][:keep]


def vwap(bars, since_ts):
    """Якірний VWAP від since_ts з ±1σ. None, якщо обсягу немає."""
    xs = [b for b in bars if b["t"] >= since_ts]
    vol = sum(b["v"] for b in xs)
    if not xs or vol <= 0:
        return None
    tp = [((b["h"] + b["l"] + b["c"]) / 3, b["v"]) for b in xs]
    vw = sum(p * v for p, v in tp) / vol
    sd = math.sqrt(max(0.0, sum(v * (p - vw) ** 2 for p, v in tp) / vol))
    return {"vwap": vw, "up1": vw + sd, "dn1": vw - sd, "from": iso(since_ts)}


def volume_profile(bars, bins=VP_BINS, share=VA_SHARE):
    """POC / VAH / VAL: обсяг кожної свічки рівномірно по її діапазону high–low."""
    if not bars:
        return None
    lo, hi = min(b["l"] for b in bars), max(b["h"] for b in bars)
    if hi <= lo or sum(b["v"] for b in bars) <= 0:
        return None
    step = (hi - lo) / bins
    hist = [0.0] * bins
    for b in bars:
        i0 = min(bins - 1, int((b["l"] - lo) / step))
        i1 = min(bins - 1, int((b["h"] - lo) / step))
        n = i1 - i0 + 1
        for i in range(i0, i1 + 1):
            hist[i] += b["v"] / n
    poc = max(range(bins), key=lambda i: hist[i])
    total, acc, a, z = sum(hist), hist[poc], poc, poc
    while acc < share * total and (a > 0 or z < bins - 1):
        up = hist[z + 1] if z < bins - 1 else -1
        dn = hist[a - 1] if a > 0 else -1
        if up >= dn:
            z += 1
            acc += up
        else:
            a -= 1
            acc += dn
    mid = lambda i: lo + (i + 0.5) * step  # noqa: E731
    return {"poc": mid(poc), "vah": lo + (z + 1) * step, "val": lo + a * step}


def range72(bars_1h, spot):
    xs = bars_1h[-72:]
    if not xs:
        return None
    hi, lo = max(b["h"] for b in xs), min(b["l"] for b in xs)
    pos = (spot - lo) / (hi - lo) * 100 if hi > lo else 50.0
    return {"high": hi, "low": lo, "mid": (hi + lo) / 2, "pos_pct": round(pos, 1),
            "zone": "premium" if pos > 55 else "discount" if pos < 45 else "eq"}


def period_opens(bars_1h, bars_1d, now):
    """Відкриття доби / тижня / місяця UTC і high/low попередньої доби й тижня."""
    day0 = datetime(now.year, now.month, now.day, tzinfo=timezone.utc)
    week0 = day0 - timedelta(days=now.weekday())
    month0 = datetime(now.year, now.month, 1, tzinfo=timezone.utc)

    def first_open(bars, ts):
        b = next((x for x in bars if x["t"] >= ts), None)
        return b["o"] if b else None

    def hl(bars, a, z):
        xs = [x for x in bars if a <= x["t"] < z]
        return (max(x["h"] for x in xs), min(x["l"] for x in xs)) if xs else (None, None)

    d0, w0, m0 = day0.timestamp(), week0.timestamp(), month0.timestamp()
    pdh, pdl = hl(bars_1h, d0 - 86400, d0)
    pwh, pwl = hl(bars_1d, w0 - 7 * 86400, w0)
    return {"open_do": first_open(bars_1h, d0), "open_wo": first_open(bars_1h, w0) or first_open(bars_1d, w0),
            "open_mo": first_open(bars_1d, m0), "pdh": pdh, "pdl": pdl, "pwh": pwh, "pwl": pwl}


def suggest_levels(spot, cands, merge_pct=MERGE_PCT, per_side=4):
    """cands: [(price, src)] → {support: [...], resistance: [...]} у форматі схеми desk_day.v3 `level`."""
    pts = sorted((p, s) for p, s in cands if p and p > 0)
    groups = []
    for p, s in pts:
        if groups and abs(p - groups[-1]["ref"]) / groups[-1]["ref"] * 100 <= merge_pct:
            g = groups[-1]
            g["ps"].append(p)
            if s not in g["src"]:
                g["src"].append(s)
        else:
            groups.append({"ref": p, "ps": [p], "src": [s]})
    sup, res = [], []
    for g in groups:
        price = round(sum(g["ps"]) / len(g["ps"]), 2 if spot < 100 else 0 if spot > 1000 else 1)
        lv = {"price": price, "src": g["src"][:4], "strength": max(1, min(3, len(g["src"]))), "note": None}
        (sup if price < spot else res).append(lv)
    sup.sort(key=lambda x: -x["price"])
    res.sort(key=lambda x: x["price"])
    return {"support": sup[:per_side], "resistance": res[:per_side]}


def analyze(asset, d1, h4, h1, now):
    """Усі рівні однієї монети з трьох наборів свічок (чиста функція)."""
    if not h1:
        raise RuntimeError("немає годинних свічок")
    spot = h1[-1]["c"]
    c1, c4 = [b["c"] for b in d1], [b["c"] for b in h4]
    e = {"ema20_1d": ema(c1, 20), "ema50_1d": ema(c1, 50), "ema200_1d": ema(c1, 200),
         "ema20_4h": ema(c4, 20), "ema50_4h": ema(c4, 50), "ema200_4h": ema(c4, 200)}
    day0 = datetime(now.year, now.month, now.day, tzinfo=timezone.utc)
    week0 = day0 - timedelta(days=now.weekday())
    vw = {"day": vwap(h1, day0.timestamp()), "week": vwap(h1, week0.timestamp())}
    vp = {"h72": volume_profile(h1[-72:]), "d7": volume_profile(h1[-168:])}
    rng = range72(h1, spot)
    op = period_opens(h1, d1, now)
    fh1, fl1 = fractals(d1[-90:])
    fh4, fl4 = fractals(h4[-120:])
    cands = [(e["ema20_1d"], "ema20_1d"), (e["ema50_1d"], "ema_zone"), (e["ema200_1d"], "ema_zone"),
             (e["ema50_4h"], "ema_zone"), (e["ema200_4h"], "ema_zone")]
    if vw["day"]:
        cands.append((vw["day"]["vwap"], "vwap"))
    if vw["week"]:
        cands.append((vw["week"]["vwap"], "vwap"))
    for k in ("h72", "d7"):
        if vp[k]:
            cands += [(vp[k]["poc"], "poc"), (vp[k]["vah"], "vah"), (vp[k]["val"], "val")]
    for k in ("open_do", "open_wo", "open_mo", "pdh", "pdl", "pwh", "pwl"):
        cands.append((op[k], k))
    for f in fh1[:2] + fl1[:2] + fh4[:2] + fl4[:2]:
        cands.append((f["price"], "swing"))
    r = lambda x: None if x is None else round(x, 2 if spot < 100 else 1)  # noqa: E731
    rd = lambda dct: None if dct is None else {k: (r(v) if isinstance(v, float) else v) for k, v in dct.items()}  # noqa: E731
    return {"spot": r(spot), "ema": {k: r(v) for k, v in e.items()},
            "vwap": {k: rd(v) for k, v in vw.items()}, "vp": {k: rd(v) for k, v in vp.items()},
            "range72": rd(rng), "opens": {k: r(v) for k, v in op.items()},
            "fractals": {"1d": {"swing_hi": fh1, "swing_lo": fl1}, "4h": {"swing_hi": fh4, "swing_lo": fl4}},
            "suggest": suggest_levels(spot, cands)}


def main():
    now = datetime.now(timezone.utc)
    out = {"generated_at": iso(now.timestamp()), "source": "deribit public API (*-PERPETUAL)",
           "note": ("Навчальна аналітика, не фінпорада. Рівні рахує скрипт; рутина лише обирає і пояснює. "
                    "Volume Profile — з годинних свічок (наближення), premium > 55% діапазону 72 год, discount < 45%."),
           "assets": {}, "errors": {}}
    ok = False
    for a in ("BTC", "ETH"):
        try:
            d1, h1 = fetch(a, "1D", 260), fetch(a, "60", 40)
            h4 = resample(h1, 4 * 3600)
            out["assets"][a] = analyze(a, d1, h4, h1, now)
            ok = True
            x = out["assets"][a]
            print(f"=== {a} · {x['spot']:,} · 72h {x['range72']['low']:,}–{x['range72']['high']:,} "
                  f"({x['range72']['zone']} {x['range72']['pos_pct']}%) ===")
            for side in ("resistance", "support"):
                for lv in x["suggest"][side]:
                    print(f"  {side[:3]} {lv['price']:>10,}  {'+'.join(lv['src'])} (сила {lv['strength']})")
        except Exception as e:  # noqa: BLE001 — одна монета не валить іншу
            out["assets"][a] = None
            out["errors"][a] = short_err(e)
            print(f"{a}: помилка {short_err(e)}")
    write_json(OUT, out)
    print(f"→ {os.path.relpath(OUT)}")
    sys.exit(0 if ok else 2)


if __name__ == "__main__":
    main()
