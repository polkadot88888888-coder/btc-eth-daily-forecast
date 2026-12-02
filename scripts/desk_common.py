#!/usr/bin/env python3
"""Спільні помічники для скриптів табло v2 (cme_gap, polymarket, skew, night).

Лише стандартна бібліотека Python, щоб усе працювало в GitHub Actions без pip.
Джерела підібрані так, щоб відповідати з раннерів у США:
Deribit, Coinalyze (ключ COINALYZE_API_KEY), OKX, Yahoo, Polymarket Gamma.
Binance і Bybit напряму НЕ використовуються (гео-блок).

Головне правило: якщо джерело не відповіло, поле = null, а причина пишеться
в `errors` / `detail`. Числа не вигадуються.
"""
import json, math, os, time, urllib.parse, urllib.request
from datetime import datetime, timedelta, timezone

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DATA = os.path.join(ROOT, "data")
DESK = os.path.join(DATA, "desk")
CZ_KEY = os.environ.get("COINALYZE_API_KEY", "").strip()
CZ_SYMBOL = "BTCUSDT_PERP.A"   # Binance BTCUSDT-перп через агрегатор Coinalyze
H = 3600


# ─── час ─────────────────────────────────────────────────────────────────
def now_ts():
    return int(time.time())


def iso(ts):
    """Unix-секунди → '2026-12-01T06:35:00Z' (формат схеми табло)."""
    if ts is None:
        return None
    return datetime.fromtimestamp(int(ts), timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def day(ts):
    return datetime.fromtimestamp(int(ts), timezone.utc).strftime("%Y-%m-%d")


def _last_sunday(year, month):
    d = datetime(year, month + 1, 1, tzinfo=timezone.utc) - timedelta(days=1) if month < 12 \
        else datetime(year, 12, 31, tzinfo=timezone.utc)
    while d.weekday() != 6:
        d -= timedelta(days=1)
    return d


def cet_offset_h(ts):
    """Зсув CET/CEST від UTC (+1 зима / +2 літо) за правилом ЄС, без tzdata."""
    dt = datetime.fromtimestamp(ts, timezone.utc)
    start = _last_sunday(dt.year, 3).replace(hour=1)
    end = _last_sunday(dt.year, 10).replace(hour=1)
    return 2 if start <= dt < end else 1


# ─── мережа ──────────────────────────────────────────────────────────────
def get_json(url, headers=None, timeout=30, tries=3, ua="Mozilla/5.0"):
    last = None
    for i in range(tries):
        try:
            req = urllib.request.Request(url, headers={"User-Agent": ua, **(headers or {})})
            with urllib.request.urlopen(req, timeout=timeout) as r:
                return json.load(r)
        except Exception as e:  # noqa: BLE001 — будь-яка мережева помилка = повтор
            last = e
            code = getattr(e, "code", None)
            if code in (401, 403, 404):
                break
            time.sleep(1.5 * (i + 1))
    raise RuntimeError(f"{url.split('?')[0]}: {last}")


def short_err(e, n=160):
    s = str(e).replace("\n", " ")
    return s[:n]


# ─── запис ───────────────────────────────────────────────────────────────
def clean(o):
    """NaN/inf → None, щоб JSON був валідним (allow_nan=False)."""
    if isinstance(o, float):
        return None if (math.isnan(o) or math.isinf(o)) else o
    if isinstance(o, dict):
        return {k: clean(v) for k, v in o.items()}
    if isinstance(o, (list, tuple)):
        return [clean(v) for v in o]
    return o


def write_json(path, obj):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(clean(obj), f, ensure_ascii=False, indent=2, allow_nan=False)
        f.write("\n")
    os.replace(tmp, path)


def read_json(path, default=None):
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return default


def money(v):
    """59486.3 → '59 486' (пробіл як роздільник тисяч)."""
    return f"{float(v):,.0f}".replace(",", " ")


def rnd(v, n=2):
    return None if v is None else round(float(v), n)


# ─── джерела годинних рядів BTC ──────────────────────────────────────────
def deribit_candles(instrument="BTC-PERPETUAL", hours=48, resolution="60"):
    """Годинні свічки Deribit: {t: (o, h, l, c)}; t — початок години, сек."""
    end = now_ts() * 1000
    q = urllib.parse.urlencode({"instrument_name": instrument, "resolution": resolution,
                                "start_timestamp": end - hours * H * 1000, "end_timestamp": end})
    r = get_json("https://www.deribit.com/api/v2/public/get_tradingview_chart_data?" + q)["result"]
    if r.get("status") != "ok":
        raise RuntimeError(f"deribit candles status {r.get('status')}")
    out = {}
    for i, t in enumerate(r["ticks"]):
        out[t // 1000] = (r["open"][i], r["high"][i], r["low"][i], r["close"][i])
    return out


def deribit_dvol(hours=48, currency="BTC"):
    """DVOL щогодини: {t: close}."""
    end = now_ts() * 1000
    q = urllib.parse.urlencode({"currency": currency, "resolution": "3600",
                                "start_timestamp": end - hours * H * 1000, "end_timestamp": end})
    rows = get_json("https://www.deribit.com/api/v2/public/get_volatility_index_data?" + q)["result"]["data"]
    return {row[0] // 1000: row[4] for row in rows}


def coinalyze(path, hours=48, interval="1hour"):
    if not CZ_KEY:
        raise RuntimeError("немає COINALYZE_API_KEY")
    params = {"symbols": CZ_SYMBOL, "interval": interval,
              "from": now_ts() - hours * H, "to": now_ts()}
    d = get_json(f"https://api.coinalyze.net/v1/{path}?{urllib.parse.urlencode(params)}",
                 headers={"api_key": CZ_KEY})
    hist = d[0].get("history") if d else None
    if not hist:
        raise RuntimeError(f"coinalyze {path}: порожньо")
    return hist


def okx_rows(path):
    d = get_json("https://www.okx.com/api/v5/" + path)
    if str(d.get("code")) != "0":
        raise RuntimeError(f"okx {path.split('?')[0]}: code {d.get('code')} {d.get('msg')}")
    return d["data"]


def hourly_series(hours=48):
    """Збирає годинні ряди для індексу перекосу й нічного монітора.

    Повертає dict:
      price  {t: (o,h,l,c)}   Deribit BTC-PERPETUAL
      oi     {t: BTC}          Coinalyze (Binance) → запасний OKX BTC-USDT-SWAP
      cvd    {t: BTC за год}   Coinalyze ohlcv (2·bv − v) → запасний OKX taker-volume
      liq    {t: (long, short) BTC}  лише Coinalyze, інакше {}
      funding {t: %}           Coinalyze → запасний OKX (поточна ставка)
      dvol   {t: пункти}       Deribit
      src    {що: джерело}, errors [..]
    """
    s = {"price": {}, "oi": {}, "cvd": {}, "liq": {}, "funding": {}, "dvol": {},
         "src": {}, "errors": []}

    try:
        s["price"] = deribit_candles(hours=hours)
        s["src"]["price"] = "deribit"
    except Exception as e:
        s["errors"].append(f"price: {short_err(e)}")
    try:
        s["dvol"] = deribit_dvol(hours=hours)
        s["src"]["dvol"] = "deribit"
    except Exception as e:
        s["errors"].append(f"dvol: {short_err(e)}")

    # OI
    try:
        s["oi"] = {x["t"]: x["c"] for x in coinalyze("open-interest-history", hours)}
        s["src"]["oi"] = "coinalyze"
    except Exception as e:
        s["errors"].append(f"oi coinalyze: {short_err(e)}")
        try:
            rows = okx_rows("rubik/stat/contracts/open-interest-history?instId=BTC-USDT-SWAP&period=1H&limit=100")
            s["oi"] = {int(r[0]) // 1000: float(r[2]) for r in rows}
            s["src"]["oi"] = "okx"
        except Exception as e2:
            s["errors"].append(f"oi okx: {short_err(e2)}")

    # CVD
    try:
        s["cvd"] = {x["t"]: 2 * x["bv"] - x["v"] for x in coinalyze("ohlcv-history", hours)
                    if x.get("bv") is not None and x.get("v") is not None}
        if not s["cvd"]:
            raise RuntimeError("немає полів v/bv")
        s["src"]["cvd"] = "coinalyze"
    except Exception as e:
        s["errors"].append(f"cvd coinalyze: {short_err(e)}")
        try:
            rows = okx_rows("rubik/stat/taker-volume?ccy=BTC&instType=CONTRACTS&period=1H")
            cvd = {}
            for r in rows:   # [ts, sellVol, buyVol] у USD для контрактів
                t = int(r[0]) // 1000
                px = (s["price"].get(t) or (None, None, None, None))[3]
                if px:
                    cvd[t] = (float(r[2]) - float(r[1])) / px
            s["cvd"] = cvd
            s["src"]["cvd"] = "okx"
        except Exception as e2:
            s["errors"].append(f"cvd okx: {short_err(e2)}")

    # Ліквідації: у монетах є лише в Coinalyze (OKX віддає тільки останні ~100 ордерів).
    try:
        s["liq"] = {x["t"]: (x.get("l", 0) or 0, x.get("s", 0) or 0) for x in coinalyze("liquidation-history", hours)}
        s["src"]["liq"] = "coinalyze"
    except Exception as e:
        s["errors"].append(f"liq: {short_err(e)}")

    # Funding (у відсотках за 8 год)
    try:
        s["funding"] = {x["t"]: x["c"] for x in coinalyze("funding-rate-history", hours)}
        s["src"]["funding"] = "coinalyze"
    except Exception as e:
        s["errors"].append(f"funding coinalyze: {short_err(e)}")
        try:
            r = okx_rows("public/funding-rate?instId=BTC-USDT-SWAP")[0]
            t = (now_ts() // H) * H
            s["funding"] = {t: float(r["fundingRate"]) * 100}
            s["src"]["funding"] = "okx"
        except Exception as e2:
            s["errors"].append(f"funding okx: {short_err(e2)}")
    return s


def complete_hours(series, now=None):
    """Відсортовані початки ЗАВЕРШЕНИХ годинних свічок ціни."""
    now = now or now_ts()
    return sorted(t for t in series["price"] if t + H <= now)


def latest_at_or_before(d, t):
    keys = [k for k in d if k <= t]
    return d[max(keys)] if keys else None
