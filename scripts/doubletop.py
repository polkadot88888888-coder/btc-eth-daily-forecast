#!/usr/bin/env python3
"""Мультибиржевые деривативы BTC/ETH (Binance + Bybit + OKX) → data/doubletop.json.

Раньше файл писала отдельная задача Claude через коннектор DOUBLETOP; с 20.12.2026 она не могла
записать его в репозиторий, и данные устарели. Коннектор — прокси к Coinalyze, поэтому берём то же
самое напрямую ключом COINALYZE_API_KEY прямо в GitHub Action (macro-snapshot и intraday-check).

Биржа не ответила → её поля нет, имя попадает в "missing"; сумма OI и изменение за 24 ч считаются
только по биржам, у которых есть обе точки. Нет ни одной биржи по монете → файл НЕ перезаписываем
(старый updated_utc честно покажет возраст) и выходим с ошибкой.
"""
import datetime as dt
import json
import os
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
OUT = os.path.join(ROOT, "data", "doubletop.json")
KEY = os.environ.get("COINALYZE_API_KEY", "").strip()
SYMBOLS = {
    "BTC": {"binance": "BTCUSDT_PERP.A", "bybit": "BTCUSDT.6", "okx": "BTCUSDT_PERP.3"},
    "ETH": {"binance": "ETHUSDT_PERP.A", "bybit": "ETHUSDT.6", "okx": "ETHUSDT_PERP.3"},
}
PATHS = {"oi": "open-interest-history", "funding": "funding-rate-history",
         "ls": "long-short-ratio-history", "liq": "liquidation-history"}


def fetch(path, symbols, now):
    """{symbol: history} за последние 24 ч, часовые свечи. На 429 ждём, сколько просит API, и повторяем раз."""
    q = urllib.parse.urlencode({"symbols": ",".join(symbols), "interval": "1hour",
                                "from": now - 24 * 3600, "to": now})
    req = urllib.request.Request(f"https://api.coinalyze.net/v1/{path}?{q}",
                                 headers={"api_key": KEY, "User-Agent": "btc-eth-daily/doubletop"})
    for attempt in (0, 1):
        try:
            with urllib.request.urlopen(req, timeout=25) as r:
                return {x["symbol"]: x.get("history") or [] for x in json.load(r)}
        except urllib.error.HTTPError as e:
            if e.code != 429 or attempt:
                raise
            time.sleep(min(float(e.headers.get("Retry-After") or 30), 60) + 1)


def coin(raw, symbols):
    """Одна монета из сырых рядов raw = {oi|funding|ls|liq: {symbol: history}}; None — нет OI ни на одной бирже."""
    oi, before, funding, ls, longs, shorts, liq_ex = {}, {}, {}, {}, 0.0, 0.0, []
    for ex, sym in symbols.items():
        h = raw["oi"].get(sym)
        if h:
            oi[ex], before[ex] = round(h[-1]["c"], 1), h[0]["o"]
        h = raw["funding"].get(sym)
        if h:
            funding[ex] = round(h[-1]["c"], 5)
        h = raw["ls"].get(sym)
        if h:
            ls[ex] = {"ratio": round(h[-1]["r"], 4), "long_pct": round(h[-1]["l"], 2),
                      "ratio_24h_ago": round(h[0]["r"], 4)}
        h = raw["liq"].get(sym)
        if h:
            liq_ex.append(ex)
            longs += sum(x.get("l") or 0 for x in h)
            shorts += sum(x.get("s") or 0 for x in h)
    if not oi:
        return None
    total, was = sum(oi.values()), sum(before.values())
    side = None if not liq_ex else ("лонги" if longs > shorts * 1.3 else
                                    "шорты" if shorts > longs * 1.3 else "сбалансировано")
    return {"oi_coins": oi, "oi_total_coins": round(total, 1),
            "oi_chg_24h_pct": round((total - was) / was * 100, 2) if was else None,
            "funding_8h_pct": funding,
            "funding_avg_8h_pct": round(sum(funding.values()) / len(funding), 5) if funding else None,
            "long_short": ls,
            "liq_coins": {"long": round(longs, 2), "short": round(shorts, 2)} if liq_ex else None,
            "liq_side": side, "missing": [ex for ex in symbols if ex not in oi]}


def main():
    if not KEY:
        sys.exit("doubletop: нет COINALYZE_API_KEY")
    now, every = int(time.time()), [s for m in SYMBOLS.values() for s in m.values()]
    raw = {}
    for name, path in PATHS.items():
        try:
            raw[name] = fetch(path, every, now)
        except Exception as e:
            print(f"doubletop: {path}: {type(e).__name__} {getattr(e, 'code', '')}")
            raw[name] = {}
    coins = {c: coin(raw, m) for c, m in SYMBOLS.items()}
    if not all(coins.values()):
        sys.exit("doubletop: нет OI, старый файл не трогаю")
    out = {"updated_utc": dt.datetime.fromtimestamp(now, dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
           "source": "Coinalyze (Binance .A, Bybit .6, OKX .3) — те же данные, что в DoubleTop",
           "units": "OI и ликвидации — в монетах (BTC/ETH), не в $; funding — % за 8 ч; long_short — доля аккаунтов",
           "window": "последние 24 ч, часовые свечи (OI, long/short, ликвидации)", "coins": coins}
    with open(OUT, "w", encoding="utf-8") as f:
        json.dump(out, f, ensure_ascii=False, indent=1)
        f.write("\n")
    print("doubletop.json:", json.dumps(out, ensure_ascii=False))


if __name__ == "__main__":
    main()
