#!/usr/bin/env python3
"""OI × фандинг: хто зараз відкриває позиції, де стоїть ціна і що це означало раніше (BTC, ETH).

Ідея з курсу DOUBLETOP, своїми словами: сам OI не каже, на чиєму боці нові позиції. Разом із фандингом каже:
  OI ↑ + фандинг ↓ (або ≤ 0) — відкривають шорти;   OI ↑ + фандинг ↑ — відкривають лонги;
  OI ↓ + фандинг ↓           — закривають лонги;    OI ↓ + фандинг ↑ — закривають шорти.
Далі важливе місце: підтримка, опір чи середина 20-денного діапазону.

Правила RULES і числа в них перевірені на годинних даних Bybit 2021-01…2026-12 (BTC+ETH разом, події не частіше
однієї на 24 год): research/oi-funding.md. Це слабкий фільтр (у середньому частки відсотка за добу), а не окремий сетап.

Джерела: ціна — Deribit; OI і фандинг — Coinalyze (Binance, ключ COINALYZE_API_KEY), без ключа — OKX.
Пише data/oi_funding.json і журнал data/oi_signals.jsonl (через 24 год сам перевіряє, чи пішла ціна в бік сигналу).

Запуск: python3 scripts/oi_funding.py
"""
import json, os, sys, urllib.parse

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from desk_common import (CZ_KEY, DATA, H, deribit_candles, get_json, iso, latest_at_or_before, now_ts,
                         okx_rows, read_json, rnd, short_err, write_json)

OUT = os.path.join(DATA, "oi_funding.json")
LOG = os.path.join(DATA, "oi_signals.jsonl")
ASSETS = {"BTC": "BTCUSDT_PERP.A", "ETH": "ETHUSDT_PERP.A"}
OI_PCT = 3.0       # зміна OI за 24 год, від якої кажемо «росте/падає»
FUND_CHG = 0.005   # зміна ставки (% за 8 год) за 24 год
MOVE_PCT = 1.0     # рух ціни за 24 год, від якого кажемо «падає/росте»
EDGE = 0.25        # нижня/верхня чверть 20-денного діапазону = підтримка/опір
RANGE_H = 480

# Рядок правила: напрям, вага для агентів (бал до оцінки), тексти, історія.
# avg24 — середній рух за 24 год У БІК СИГНАЛУ, %; lo/hi — 90% інтервал; p1/p2 — те саме у 2021–23 і 2024–26.
# weight = 1 лише там, де інтервал вищий за нуль І обидва періоди в плюсі. Решта — підказка без впливу на оцінку.
RULES = {
    "breakout_fuel": {"dir": "long", "weight": 1, "verdict": "за лонг",
                      "title": "Опір штурмують, а натовп шортить",
                      "say": "Ціна біля опору росте, нові позиції — шорти. Їхні стопи вище — паливо для пробою.",
                      "do": "Не шортити опір. Лонг — після закриття 4H над рівнем або на ретесті.",
                      "n": 172, "avg24": 0.62, "lo": 0.22, "hi": 1.02, "p1": 0.79, "p2": 0.41},
    "flushed_longs": {"dir": "long", "weight": 1, "verdict": "за лонг",
                      "title": "Лонгів уже винесло",
                      "say": "Ціна впала до підтримки, OI зменшився, фандинг нуль або мінус: слабкі лонги закриті.",
                      "do": "Можна шукати відскок від рівня за звичайним тригером методу.",
                      "n": 159, "avg24": 0.8, "lo": 0.29, "hi": 1.32, "p1": 1.05, "p2": 0.65},
    "catching_knife": {"dir": "avoid_long", "weight": 0, "verdict": "обережно з лонгом",
                       "title": "Натовп ловить падаючий ніж",
                       "say": "Ціна впала до підтримки, OI росте, а фандинг не падає: купують лонги, їх ще можуть винести.",
                       "do": "Не купувати підтримку. Чекати, поки OI впаде або фандинг піде в мінус.",
                       "n": 292, "avg24": 0.31, "lo": -0.08, "hi": 0.73, "p1": 0.4, "p2": 0.22},
    "squeeze_setup": {"dir": "long", "weight": 0, "verdict": "спостерігати",
                      "title": "Сетап стріму: шорти тиснуть у підтримку",
                      "say": "Ціна біля підтримки, OI росте, фандинг падає: шорти набирають, можливий різкий викуп.",
                      "do": "Входити, лише коли ціна перестала падати. Вихід — коли розвантажилась половина доданого OI.",
                      "n": 208, "avg24": 0.42, "lo": -0.05, "hi": 0.89, "p1": 1.05, "p2": -0.05},
    "trend_up_shorts": {"dir": "long", "weight": 0, "verdict": "радше лонг",
                        "title": "Тренд угору, проти нього шортять",
                        "say": "Висхідний тренд, OI росте, фандинг падає: нові шорти стоять проти тренду.",
                        "do": "Лонг за трендом від рівня. Шорт проти тренду не брати.",
                        "n": 147, "avg24": 0.37, "lo": 0.0, "hi": 0.76, "p1": 0.65, "p2": 0.02},
    "trend_down_crowded": {"dir": "avoid_short", "weight": 0, "verdict": "обережно з шортом",
                           "title": "Тренд униз, але шортів уже багато",
                           "say": "Низхідний тренд, OI росте, фандинг падає: у шорт заходить натовп, легко зловити викуп.",
                           "do": "Не шортити навздогін. Шорт — лише від опору після відскоку.",
                           "n": 313, "avg24": 0.46, "lo": 0.1, "hi": 0.81, "p1": 0.78, "p2": 0.02},
    "trend_down_ok": {"dir": "short", "weight": 0, "verdict": "радше шорт",
                      "title": "Тренд униз без тисняви в шортах",
                      "say": "Низхідний тренд, OI росте, фандинг майже не змінився: шорти ще не переповнені.",
                      "do": "Шорт за трендом від рівня, не з середини руху.",
                      "n": 371, "avg24": 0.23, "lo": -0.1, "hi": 0.56, "p1": 0.27, "p2": 0.18},
}
ORDER = ["breakout_fuel", "flushed_longs", "squeeze_setup", "catching_knife", "trend_up_shorts",
         "trend_down_crowded", "trend_down_ok"]
WHO = {("up", "down"): ("shorts_open", "Відкривають шорти"), ("up", "up"): ("longs_open", "Відкривають лонги"),
       ("up", "flat"): ("both_open", "Набирають обидва боки"),
       ("down", "down"): ("longs_close", "Закривають лонги"), ("down", "up"): ("shorts_close", "Закривають шорти"),
       ("down", "flat"): ("both_close", "Закривають позиції")}
CALM = ("calm", "Без перекосу")


# ─── чиста логіка (тести: tests/test_oi_funding.py) ──────────────────────
def oi_state(chg):
    return None if chg is None else "up" if chg >= OI_PCT else "down" if chg <= -OI_PCT else "flat"


def fund_state(now, chg):
    """Фандинг ≤ 0 = платять шорти, тож це «вниз» навіть без зміни за добу."""
    if now is None:
        return None
    if now <= 0 or (chg is not None and chg <= -FUND_CHG):
        return "down"
    if chg is not None and chg >= FUND_CHG:
        return "up"
    return "flat" if chg is not None else None


def match_rule(regime, place, move, oi, fund, fund_now):
    """Перше правило, що підходить. Порядок = сила доказів і конкретність місця."""
    hit = {
        "breakout_fuel": place == "resistance" and move == "up" and oi == "up" and fund == "down",
        "flushed_longs": place == "support" and move == "down" and oi == "down" and fund_now is not None and fund_now <= 0,
        "squeeze_setup": place == "support" and move == "down" and oi == "up" and fund == "down",
        "catching_knife": place == "support" and move == "down" and oi == "up" and fund in ("flat", "up"),
        "trend_up_shorts": regime == "trend_up" and oi == "up" and fund == "down",
        "trend_down_crowded": regime == "trend_down" and oi == "up" and fund == "down",
        "trend_down_ok": regime == "trend_down" and oi == "up" and fund == "flat",
    }
    return next((k for k in ORDER if hit[k]), None)


def ema(vals, n):
    k, e = 2 / (n + 1), vals[0]
    for v in vals[1:]:
        e += k * (v - e)
    return e


def snapshot(price, oi, fund, regime, hours, i):
    """Стан на завершеній годині hours[i]. Лише дані до цієї години включно."""
    t, c = hours[i], price[hours[i]][3]
    if i < 24:
        return None
    win = hours[max(0, i - RANGE_H + 1):i + 1]
    hi, lo = max(price[h][1] for h in win), min(price[h][2] for h in win)
    pos = (c - lo) / (hi - lo) if hi > lo else None
    chg = (c / price[hours[i - 24]][3] - 1) * 100
    o1, o0 = latest_at_or_before(oi, t), latest_at_or_before(oi, t - 24 * H)
    oic = (o1 / o0 - 1) * 100 if o1 and o0 else None
    f1, f0 = latest_at_or_before(fund, t), latest_at_or_before(fund, t - 24 * H)
    fc = f1 - f0 if f1 is not None and f0 is not None else None
    place = None if pos is None else "support" if pos <= EDGE else "resistance" if pos >= 1 - EDGE else "middle"
    move = "up" if chg >= MOVE_PCT else "down" if chg <= -MOVE_PCT else "flat"
    ost, fst = oi_state(oic), fund_state(f1, fc)
    low4 = min(price[h][2] for h in hours[i - 3:i + 1])
    stopped = low4 > min(price[h][2] for h in hours[max(0, i - 23):i - 3])
    return {"t": t, "price": c, "chg24_pct": chg, "range_lo": lo, "range_hi": hi, "range_pos": pos, "place": place,
            "move": move, "oi": o1, "oi_prev": o0, "oi_chg24_pct": oic, "oi_state": ost, "funding": f1,
            "funding_chg24": fc, "funding_state": fst, "stopped": stopped, "regime": regime,
            "who": WHO.get((ost, fst), CALM) if ost and fst else (None, "Немає даних"),
            "rule": match_rule(regime, place, move, ost, fst, f1)}


def checklist(s):
    """Чотири умови сетапу зі стріму. Усі разом = squeeze_setup і ціна вже стоїть."""
    return [{"key": "place", "label": "Ціна біля підтримки", "ok": s["place"] == "support"},
            {"key": "oi", "label": "OI росте", "ok": s["oi_state"] == "up"},
            {"key": "funding", "label": "Фандинг падає або мінус", "ok": s["funding_state"] == "down"},
            {"key": "stopped", "label": "Падіння зупинилось", "ok": bool(s["stopped"])}]


def regime_of(closes, spot):
    """Як у бектесті: ціна проти EMA50 і EMA200 на 1D (рахуємо по годинах)."""
    if len(closes) < 200 * 24:
        return None
    a, b = ema(closes, 50 * 24), ema(closes, 200 * 24)
    return "trend_up" if spot > a > b else "trend_down" if spot < a < b else "range"


# ─── дані ────────────────────────────────────────────────────────────────
def cz(path, symbol, hours):
    if not CZ_KEY:
        raise RuntimeError("немає COINALYZE_API_KEY")
    q = urllib.parse.urlencode({"symbols": symbol, "interval": "1hour", "from": now_ts() - hours * H, "to": now_ts()})
    d = get_json(f"https://api.coinalyze.net/v1/{path}?{q}", headers={"api_key": CZ_KEY})
    hist = d[0].get("history") if d else None
    if not hist:
        raise RuntimeError(f"coinalyze {path}: порожньо")
    return {x["t"]: x["c"] for x in hist}


def fetch(cur, hours=96):
    """OI, фандинг і джерело. Обидва ряди беремо з ОДНІЄЇ біржі, щоб не змішувати."""
    errs = []
    try:
        return cz("open-interest-history", ASSETS[cur], hours), cz("funding-rate-history", ASSETS[cur], hours), \
            "Binance (Coinalyze)", errs
    except Exception as e:  # noqa: BLE001
        errs.append(short_err(e))
    inst = f"{cur}-USDT-SWAP"
    oi = {int(r[0]) // 1000: float(r[2]) for r in
          okx_rows(f"rubik/stat/contracts/open-interest-history?instId={inst}&period=1H&limit=100")}
    # OKX: ставка кожної виплати, відома наперед → ставимо її на початок періоду
    rows = okx_rows(f"public/funding-rate-history?instId={inst}&limit=40")
    fund = {int(r["fundingTime"]) // 1000 - 8 * H: float(r["fundingRate"]) * 100 for r in rows}
    cur_ = okx_rows(f"public/funding-rate?instId={inst}")[0]
    fund[int(cur_["fundingTime"]) // 1000 - 8 * H] = float(cur_["fundingRate"]) * 100
    return oi, fund, "OKX", errs


def closes_long(cur):
    """Годинні закриття за 250 днів (Deribit віддає до ~5000 свічок за раз)."""
    out = {}
    end = now_ts() * 1000
    for k in range(2):
        q = urllib.parse.urlencode({"instrument_name": f"{cur}-PERPETUAL", "resolution": "60",
                                    "start_timestamp": end - (k + 1) * 3000 * H * 1000,
                                    "end_timestamp": end - k * 3000 * H * 1000})
        r = get_json("https://www.deribit.com/api/v2/public/get_tradingview_chart_data?" + q)["result"]
        out.update(zip((t // 1000 for t in r["ticks"]), zip(r["open"], r["high"], r["low"], r["close"])))
    return out


# ─── журнал ──────────────────────────────────────────────────────────────
def load_log(path=LOG):
    rows = []
    try:
        with open(path, encoding="utf-8") as f:
            rows = [json.loads(x) for x in f if x.strip()]
    except FileNotFoundError:
        pass
    return rows


def update_log(rows, cur, snaps, price, now):
    """Нові сигнали (те саме правило — не частіше разу на 24 год) і перевірка тих, яким минуло 24 год."""
    for s in snaps:
        if s["rule"] and not any(r["asset"] == cur and r["rule"] == s["rule"] and abs(r["at_ts"] - s["t"] - H) < 24 * H
                                 for r in rows):
            rows.append({"asset": cur, "rule": s["rule"], "at": iso(s["t"] + H), "at_ts": s["t"] + H,
                         "price": s["price"], "result_pct": None})
    for r in rows:
        if r["asset"] == cur and r["result_pct"] is None and r["at_ts"] + 24 * H <= now:
            c = price.get(r["at_ts"] + 23 * H)
            if c:
                sign = 1 if RULES[r["rule"]]["dir"] in ("long", "avoid_short") else -1
                r["result_pct"] = round(sign * (c[3] / r["price"] - 1) * 100, 2)
    rows.sort(key=lambda r: (r["at_ts"], r["asset"]))
    return rows


def live_stats(rows):
    out = {}
    for k in RULES:
        v = [r["result_pct"] for r in rows if r["rule"] == k and r["result_pct"] is not None]
        out[k] = {"n": len(v), "avg24": rnd(sum(v) / len(v)) if v else None,
                  "win": round(100 * sum(x > 0 for x in v) / len(v)) if v else None}
    return out


def one(cur, rows):
    price = closes_long(cur)
    now = now_ts()
    hours = sorted(t for t in price if t + H <= now)
    reg = regime_of([price[h][3] for h in hours], price[hours[-1]][3])
    oi, fund, src, errs = fetch(cur)
    first = max(24, len(hours) - 60)
    snaps = [x for x in (snapshot(price, oi, fund, reg, hours, i) for i in range(first, len(hours))) if x]
    s = snaps[-1]
    update_log(rows, cur, snaps, price, now)
    out = {k: (rnd(v, 5) if isinstance(v, float) else v) for k, v in s.items() if k not in ("t", "who")}
    out.update(at=iso(s["t"] + H), who=s["who"][0], who_text=s["who"][1], source=src, errors=errs, checklist=checklist(s))
    if s["rule"] == "squeeze_setup" and s["oi"] and s["oi_prev"]:
        out["oi_exit"] = rnd(s["oi"] - (s["oi"] - s["oi_prev"]) / 2, 0)
    tail = hours[-72:]
    out["series"] = {"price": [rnd(price[h][3], 1) for h in tail],
                     "oi": [rnd(latest_at_or_before(oi, h), 0) for h in tail],
                     "funding": [rnd(latest_at_or_before(fund, h), 5) for h in tail]}
    return out


def main():
    rows = load_log()
    out = {"schema": "oi_funding/v1", "generated_at": iso(now_ts()), "ok": False, "assets": {}, "errors": []}
    prev = read_json(OUT, {}) or {}
    for cur in ASSETS:
        try:
            out["assets"][cur] = one(cur, rows)
        except Exception as e:  # noqa: BLE001 — одна монета не ламає іншу
            out["errors"].append(f"{cur}: {short_err(e)}")
            if (prev.get("assets") or {}).get(cur):
                out["assets"][cur] = prev["assets"][cur]   # лишається зі своїм старим часом at
    out["ok"] = not out["errors"]
    out["rules"] = RULES
    out["live"] = live_stats(rows)
    write_json(OUT, out)
    with open(LOG + ".tmp", "w", encoding="utf-8") as f:
        f.writelines(json.dumps(r, ensure_ascii=False) + "\n" for r in rows)
    os.replace(LOG + ".tmp", LOG)
    for cur, a in out["assets"].items():
        print(f'{cur}: {a["who_text"]} · OI {a["oi_chg24_pct"]}% · фандинг {a["funding"]}% (зміна {a["funding_chg24"]}) · '
              f'{a["regime"]} · {a["place"]} · правило {a["rule"]} · {a["source"]}')
    print("помилки:", out["errors"])


if __name__ == "__main__":
    main()
