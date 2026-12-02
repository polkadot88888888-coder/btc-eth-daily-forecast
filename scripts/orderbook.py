#!/usr/bin/env python3
"""Стакан і дельта тейкерів для методу Savage (research/methodologies/savage.md §2, §3.3, §3.4).

Без цього файлу стан ринку Savage рахується «приблизно» (state_approx), стеля C, і Savage не потрапляє в
«Найкращі сетапи» й на паперовий рахунок. Джерела доступні з GitHub Actions (Binance/Bybit — ні):
  • дисбаланс стакану I(d) = (Σбіди − Σаски) / (Σбіди + Σаски) у межах d = 0,25 / 0,5 / 1% від середньої ціни —
    спот OKX BTC-USDT (+ Coinbase BTC-USD, якщо відповідає) і ф'ючерс OKX BTC-USDT-SWAP; середнє з N знімків;
  • дельта тейкерів споту OKX (rubik taker-volume, 1H): Δ = купівлі ринком − продажі ринком за 6/6 попер./24/72 год.

    python3 scripts/orderbook.py                       # 5 знімків через 30 с (Actions, ≈2,5 хв)
    python3 scripts/orderbook.py --snapshots 1         # один знімок (рутина, ≈3 с)

Пише data/orderbook.json; поле generated_at — щоб рутина бачила свіжість (старший за 3 год → state_approx).
Падіння одного джерела не валить інші: поле стає null, причина — в errors.
"""
import argparse
import json
import os
import sys
import time
from datetime import datetime, timezone

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from desk_common import get_json  # noqa: E402

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
OUT = os.path.join(ROOT, "data", "orderbook.json")
OKX = "https://www.okx.com/api/v5/"
CB = "https://api.exchange.coinbase.com/"
DEPTHS = (0.25, 0.5, 1.0)


def imbalance(bids, asks):
    """bids/asks: [(ціна, обсяг)]. Повертає {d: I(d)} від середньої ціни."""
    if not bids or not asks:
        return None
    mid = (max(p for p, _ in bids) + min(p for p, _ in asks)) / 2
    out = {}
    for d in DEPTHS:
        lo, hi = mid * (1 - d / 100), mid * (1 + d / 100)
        b = sum(q for p, q in bids if p >= lo)
        a = sum(q for p, q in asks if p <= hi)
        out[str(d)] = round((b - a) / (b + a), 3) if b + a > 0 else None
    return out


def okx_book(inst):
    j = get_json(f"{OKX}market/books-full?instId={inst}&sz=5000")
    d = (j.get("data") or [{}])[0]
    return ([(float(x[0]), float(x[1])) for x in d.get("bids") or []],
            [(float(x[0]), float(x[1])) for x in d.get("asks") or []])


def coinbase_book(product):
    j = get_json(f"{CB}products/{product}/book?level=2")
    return ([(float(x[0]), float(x[1])) for x in j.get("bids") or []],
            [(float(x[0]), float(x[1])) for x in j.get("asks") or []])


def avg(snaps):
    res = {}
    for d in map(str, DEPTHS):
        xs = [s[d] for s in snaps if s and s.get(d) is not None]
        res[d] = round(sum(xs) / len(xs), 3) if xs else None
    return res


def dominance(I):
    """§3.3: біди домінують — I(1%) ≥ +0,15 і I(0,5%) ≥ 0; аски — дзеркально."""
    if not I or I.get("1.0") is None or I.get("0.5") is None:
        return None
    if I["1.0"] >= 0.15 and I["0.5"] >= 0:
        return "bids"
    if I["1.0"] <= -0.15 and I["0.5"] <= 0:
        return "asks"
    return "none"


def taker_delta(ccy):
    j = get_json(f"{OKX}rubik/stat/taker-volume?ccy={ccy}&instType=SPOT&period=1H")
    rows = sorted(((int(r[0]), float(r[2]) - float(r[1])) for r in j.get("data") or []), key=lambda x: x[0])
    if len(rows) < 12:
        return None
    ds = [x[1] for x in rows]

    def tot(a, b=None):
        part = ds[-a:] if b is None else ds[-a:-b]
        return round(sum(part), 1)

    d6, d6p = tot(6), tot(12, 6)
    return {"unit": ccy, "d6": d6, "d6_prev": d6p, "d24": tot(24), "d72": tot(72) if len(ds) >= 72 else None,
            "negative_weakening": d6 > d6p and d6p < 0,
            "last_hour_utc": datetime.fromtimestamp(rows[-1][0] / 1000, timezone.utc).strftime("%Y-%m-%dT%H:%MZ")}


def main(argv=None):
    ap = argparse.ArgumentParser(description="Стакан і дельта тейкерів для Savage → data/orderbook.json")
    ap.add_argument("--snapshots", type=int, default=5)
    ap.add_argument("--gap", type=float, default=30.0, help="секунд між знімками")
    ap.add_argument("--out", default=OUT)
    a = ap.parse_args(argv)
    venues = {"BTC": {"spot": [("okx", "BTC-USDT"), ("coinbase", "BTC-USD")], "perp": [("okx", "BTC-USDT-SWAP")]},
              "ETH": {"spot": [("okx", "ETH-USDT"), ("coinbase", "ETH-USD")], "perp": [("okx", "ETH-USDT-SWAP")]}}
    snaps = {(c, k, v): [] for c, kv in venues.items() for k, vs in kv.items() for v in vs}
    errors = {}
    for i in range(max(1, a.snapshots)):
        for key in snaps:
            _, _, (venue, inst) = key
            try:
                b, s = okx_book(inst) if venue == "okx" else coinbase_book(inst)
                snaps[key].append(imbalance(b, s))
            except Exception as e:  # noqa: BLE001
                errors[f"{venue}:{inst}"] = f"{type(e).__name__}: {e}"[:160]
        if i + 1 < a.snapshots:
            time.sleep(a.gap)
    out = {"generated_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
           "source": "OKX books-full (spot, swap), Coinbase level2 (spot), OKX rubik taker-volume (spot, 1H)",
           "method": "I(d) = (Σbids − Σasks)/(Σbids + Σasks) у межах d% від mid; середнє з N знімків; savage.md §3.3",
           "snapshots": max(1, a.snapshots), "assets": {}, "errors": errors}
    for c, kv in venues.items():
        A = {}
        for k, vs in kv.items():
            per = {f"{v}:{inst}": avg(snaps[(c, k, (v, inst))]) for v, inst in vs if snaps[(c, k, (v, inst))]}
            per = {n: x for n, x in per.items() if any(val is not None for val in x.values())}
            comb = avg(list(per.values())) if per else None
            A[k] = {"I": comb, "dominance": dominance(comb), "venues": per} if per else None
        try:
            A["taker_spot"] = taker_delta(c)
        except Exception as e:  # noqa: BLE001
            A["taker_spot"] = None
            errors[f"taker:{c}"] = f"{type(e).__name__}: {e}"[:160]
        sp, pp = (A.get("spot") or {}).get("dominance"), (A.get("perp") or {}).get("dominance")
        A["spot_perp_divergence"] = (sp == "bids" and pp == "asks") or (sp == "asks" and pp == "bids")
        A["state_data_ok"] = bool(A.get("spot")) and bool(A.get("taker_spot"))
        out["assets"][c] = A
    os.makedirs(os.path.dirname(a.out), exist_ok=True)
    with open(a.out, "w", encoding="utf-8") as f:
        json.dump(out, f, ensure_ascii=False, indent=1)
        f.write("\n")
    for c, A in out["assets"].items():
        sp, pp, t = A.get("spot") or {}, A.get("perp") or {}, A.get("taker_spot") or {}
        print(f"{c}: спот I={sp.get('I')} → {sp.get('dominance')}; ф'ючерс I={pp.get('I')} → {pp.get('dominance')}; "
              f"Δ тейкерів 6г {t.get('d6')} (попер. {t.get('d6_prev')}), 24г {t.get('d24')}"
              + (" · негатив слабшає" if t.get("negative_weakening") else "")
              + (" · розкореляція спот/ф'ючерс" if A.get("spot_perp_divergence") else "")
              + ("" if A.get("state_data_ok") else " · ! даних для стану бракує → state_approx"))
    if errors:
        print("! помилки: " + "; ".join(f"{k}: {v}" for k, v in errors.items()))
    print(f"→ {os.path.relpath(a.out, ROOT)}")


if __name__ == "__main__":
    main()
