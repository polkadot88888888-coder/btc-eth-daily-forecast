#!/usr/bin/env python3
"""Індекс перекосу −3…+3 і сигнали №9 (9a–9d) для BTC.

Специфікація: docs/board-v2-spec.md, розділ 10.1 (індекс) і плейбук S13 §2.9 (сигнали).
Ідея S13, переказ своїми словами: індекс показує, скільки «палива» для сквізу
накопичилось, а не куди піде ціна.

Джерела (усе доступне з GitHub Actions):
  ціна  — Deribit BTC-PERPETUAL, 1 год;
  OI, funding, CVD, ліквідації — Coinalyze (Binance BTCUSDT-перп, ключ COINALYZE_API_KEY);
  без ключа — OKX BTC-USDT-SWAP (OI, taker-volume → CVD, funding) з міткою «≈ OKX».

Пише:
  data/skew.json       — поточний індекс, сигнали зараз, історія по днях (14);
  data/signals.jsonl   — журнал сигналів (дописується; скануються ВСІ завершені години від останнього
                         запису, до 44 год назад) + перевірка заднім числом:
                         «сквіз = рух ≥1.5% у бік палива протягом 24 год після сигналу».

Запуск: python3 scripts/skew.py
"""
import json, os, sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from desk_common import (DATA, H, complete_hours, day, deribit_candles, hourly_series, iso,
                         latest_at_or_before, money, now_ts, read_json, rnd, short_err, write_json)

OUT = os.path.join(DATA, "skew.json")
SIGNALS = os.path.join(DATA, "signals.jsonl")

# Пороги розділу 10.1 і S13 §2.9
OI_PCT = 1.5          # OI ↑ ≥ 1.5% за 4 год
FUND_HOT = 0.02       # funding ≥ +0.02% — перегрів лонгів
FUND_NEG = -0.01      # funding ≤ −0.01% — перекіс у шорти
FUND_9C = 0.01        # 9c: funding ≥ 0.01%
CVD_SKEW = 1500       # ±1 500 BTC за 4 год
CVD_9A = 4000         # 9a: |CVD 4 год| ≥ 4 000 BTC
SQUEEZE_PCT = 1.5     # критерій перевірки сигналу

LABELS = {-3: "шорти переповнені", -2: "шорти переповнені", -1: "шорти трохи переповнені",
          0: "рівновага", 1: "лонги трохи переповнені", 2: "лонги переповнені", 3: "лонги переповнені"}


def window_stats(s, hours, i):
    """Метрики за 4 год, що закінчуються свічкою hours[i] (включно)."""
    if i < 4:
        return None
    t, t0 = hours[i], hours[i - 4]
    price, oi, cvd = s["price"], s["oi"], s["cvd"]
    p_now, p_then = price[t][3], price[t0][3]
    out = {"t": t, "end": t + H, "price": p_now,
           "price_chg_pct_4h": (p_now / p_then - 1) * 100 if p_then else None}
    o_now, o_then = latest_at_or_before(oi, t), latest_at_or_before(oi, t0)
    out["oi"] = o_now
    out["oi_chg_pct_4h"] = (o_now / o_then - 1) * 100 if (o_now and o_then) else None
    # максимальний приріст OI за 1–4 год (S13: «OI ↑ ≥1.5% за 1–4 год»)
    best = None
    for k in range(1, 5):
        o_k = latest_at_or_before(oi, hours[i - k])
        if o_now and o_k:
            v = (o_now / o_k - 1) * 100
            best = v if best is None else max(best, v)
    out["oi_up_max_pct"] = best
    win = hours[i - 3:i + 1]
    have = [h for h in win if h in cvd]
    out["cvd_btc_4h"] = sum(cvd[h] for h in have) if len(have) >= 3 else None
    f = s["funding"]
    out["funding_pct"] = None
    if f:
        out["funding_pct"] = latest_at_or_before(f, t)
        if out["funding_pct"] is None and s["src"].get("funding") == "okx":
            out["funding_pct"] = f[min(f)]   # OKX дає лише поточну ставку
    lows = [price[h][2] for h in hours[max(0, i - 23):i + 1]]
    highs = [price[h][1] for h in hours[max(0, i - 23):i + 1]]
    out["at_24h_low"] = len(lows) >= 20 and price[t][2] <= min(lows)
    out["at_24h_high"] = len(highs) >= 20 and price[t][1] >= max(highs)
    liq = s["liq"]
    if liq:
        ls = [liq[h] for h in win if h in liq]
        out["liq_long_4h"] = sum(x[0] for x in ls) if ls else None
        out["liq_short_4h"] = sum(x[1] for x in ls) if ls else None
    else:
        out["liq_long_4h"] = out["liq_short_4h"] = None
    return out


def skew_from(w):
    """Індекс перекосу за розділом 10.1."""
    oi_c, px_c = w["oi_chg_pct_4h"], w["price_chg_pct_4h"]
    if oi_c is None or px_c is None:
        oi_s = 0
    elif oi_c >= OI_PCT and px_c > 0:
        oi_s = 1
    elif oi_c >= OI_PCT and px_c < 0:
        oi_s = -1
    else:
        oi_s = 0
    f = w["funding_pct"]
    f_s = 0 if f is None else (1 if f >= FUND_HOT else -1 if f <= FUND_NEG else 0)
    c = w["cvd_btc_4h"]
    c_s = 0 if c is None else (1 if c >= CVD_SKEW else -1 if c <= -CVD_SKEW else 0)
    value = max(-3, min(3, oi_s + f_s + c_s))
    missing = [n for n, v in (("OI", oi_c), ("funding", f), ("CVD", c)) if v is None]
    return {
        "value": value,
        "label": LABELS[value],
        "components": {
            "oi": {"score": oi_s, "oi_chg_pct_4h": rnd(oi_c), "price_chg_pct_4h": rnd(px_c)},
            "funding": {"score": f_s, "funding_pct": rnd(f, 4)},
            "cvd": {"score": c_s, "cvd_btc_4h": rnd(c, 0)},
        },
        "meaning": meaning(value, missing),
    }


def meaning(v, missing):
    if v <= -2:
        t = "Шорти набрали багато позицій: є паливо для сквізу вгору."
    elif v == -1:
        t = "Шорти трохи переважають: паливо для сквізу вгору невелике."
    elif v == 0:
        t = "Перекосу немає: ні лонги, ні шорти не переповнені."
    elif v == 1:
        t = "Лонги трохи переважають: паливо для сквізу вниз невелике."
    else:
        t = "Лонги набрали багато позицій: є паливо для сквізу вниз."
    t += " Індекс показує паливо, а не напрям."
    if missing:
        t += " Немає даних: " + ", ".join(missing) + " (рахуємо як 0)."
    return t


def signals_from(w):
    """Сигнали №9 у точці w. Повертає список {code, fuel, text}."""
    out = []
    px, cvd, f = w["price_chg_pct_4h"], w["cvd_btc_4h"], w["funding_pct"]
    oi_up = w["oi_up_max_pct"]
    if cvd is not None and abs(cvd) >= CVD_9A:
        side = "купівлі" if cvd > 0 else "продажі"
        out.append({"code": "9a", "fuel": "none",
                    "text": f"CVD перпа за 4 год {'+' if cvd > 0 else '−'}{money(abs(cvd))} BTC: дуже сильні ринкові {side}."})
    if None not in (px, cvd, oi_up) and px < 0 and cvd < 0 and oi_up >= OI_PCT:
        extra = " Фандинг ≤ 0 підсилює сигнал." if (f is not None and f <= 0) else ""
        out.append({"code": "9b", "fuel": "short_squeeze",
                    "text": f"Ціна й CVD униз, OI +{oi_up:.1f}%: шорти набирають, є паливо для сквізу вгору.{extra}"})
    if None not in (px, cvd, oi_up, f) and px > 0 and cvd > 0 and oi_up >= OI_PCT and f >= FUND_9C:
        out.append({"code": "9c", "fuel": "long_squeeze",
                    "text": f"Ціна й CVD угору, OI +{oi_up:.1f}%, фандинг {f:.3f}%: лонги набирають, є паливо для сквізу вниз."})
    if cvd is not None and w["at_24h_low"] and cvd >= CVD_SKEW:
        out.append({"code": "9d", "fuel": "short_squeeze",
                    "text": f"Ціна на мінімумі 24 год, а CVD {cvd:+.0f} BTC: продажі поглинають (дивергенція)."})
    if cvd is not None and w["at_24h_high"] and cvd <= -CVD_SKEW:
        out.append({"code": "9d", "fuel": "long_squeeze",
                    "text": f"Ціна на максимумі 24 год, а CVD {cvd:+.0f} BTC: покупки поглинають (дивергенція)."})
    return out


def source_tag(s):
    src = s["src"]
    if src.get("oi") == "okx" or src.get("cvd") == "okx":
        return "≈ OKX (без ключа Coinalyze; пороги S13 задані для Binance)"
    return "Coinalyze, Binance BTCUSDT-перп"


# ─── журнал сигналів ─────────────────────────────────────────────────────
def load_signals():
    rows = []
    try:
        with open(SIGNALS, encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if line:
                    try:
                        rows.append(json.loads(line))
                    except Exception:
                        pass
    except FileNotFoundError:
        pass
    return rows


def save_signals(rows):
    os.makedirs(os.path.dirname(SIGNALS), exist_ok=True)
    tmp = SIGNALS + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        for r in rows:
            f.write(json.dumps(r, ensure_ascii=False, allow_nan=False) + "\n")
    os.replace(tmp, SIGNALS)


def log_signals(new, source):
    """Дописує нові сигнали. Той самий код і паливо протягом 4 год не дублюються."""
    rows = load_signals()
    added = []
    for sg in new:
        dup = any(r.get("code") == sg["code"] and r.get("fuel") == sg["fuel"]
                  and abs(r.get("at_ts", 0) - sg["at_ts"]) < 4 * H for r in rows)
        if dup:
            continue
        row = {"code": sg["code"], "at": iso(sg["at_ts"]), "at_ts": sg["at_ts"], "fuel": sg["fuel"],
               "text": sg["text"], "check_due": iso(sg["at_ts"] + 24 * H), "result": None,
               "price_at": sg.get("price"), "source": source}
        rows.append(row)
        added.append(row)
    rows.sort(key=lambda r: r.get("at_ts", 0))
    save_signals(rows)
    return added


def backcheck():
    """Перевірка заднім числом: чи був рух ≥1.5% у бік палива за 24 год."""
    rows = load_signals()
    due = [r for r in rows if r.get("result") is None and not r.get("checked")
           and r.get("at_ts") and r["at_ts"] + 24 * H <= now_ts()]
    if not due:
        return 0
    oldest = min(r["at_ts"] for r in due)
    hours = int((now_ts() - oldest) / H) + 2
    if hours > 24 * 30:
        hours = 24 * 30
    try:
        c = deribit_candles(hours=hours)
    except Exception as e:
        print("backcheck: свічки недоступні:", short_err(e))
        return 0
    n = 0
    for r in due:
        p0 = r.get("price_at")
        win = [v for t, v in c.items() if r["at_ts"] <= t < r["at_ts"] + 24 * H]
        if not p0 or len(win) < 20:
            continue
        hi, lo = max(v[1] for v in win), min(v[2] for v in win)
        r["max_up_pct"] = round((hi / p0 - 1) * 100, 2)
        r["max_down_pct"] = round((lo / p0 - 1) * 100, 2)
        if r["fuel"] == "short_squeeze":
            r["result"] = "confirmed" if r["max_up_pct"] >= SQUEEZE_PCT else "failed"
        elif r["fuel"] == "long_squeeze":
            r["result"] = "confirmed" if r["max_down_pct"] <= -SQUEEZE_PCT else "failed"
        r["checked"] = True
        n += 1
    save_signals(rows)
    return n


SCAN_MAX_H = 44   # скільки годин назад скануємо сигнали (ряд 48 год мінус 4 год на перше вікно)


def scan_signals(s, hours, since_ts):
    """Сигнали №9 у КОЖНІЙ завершеній годині після since_ts (а не лише в останній).
    Так журнал покриває й денні години 07:30–22:30, які night.py не бачить."""
    out = []
    start = max(4, len(hours) - SCAN_MAX_H)
    for i in range(start, len(hours)):
        if hours[i] + H <= since_ts:
            continue
        w = window_stats(s, hours, i)
        if not w:
            continue
        out += [{**x, "at_ts": w["end"], "price": w["price"]} for x in signals_from(w)]
    return out


def last_logged_ts():
    rows = load_signals()
    return max((r.get("at_ts") or 0 for r in rows), default=0)


def compute(s=None):
    """Індекс на останній завершеній годині + сигнали за всі години від останнього запису в журналі.
    Повертає (skew, signals_now, w, s, signals_scanned)."""
    s = s or hourly_series(hours=48)
    hours = complete_hours(s)
    if len(hours) < 5:
        return None, [], None, s, []
    i = len(hours) - 1
    w = window_stats(s, hours, i)
    sk = skew_from(w)
    sig = [{**x, "at_ts": w["end"], "price": w["price"]} for x in signals_from(w)]
    scanned = scan_signals(s, hours, last_logged_ts())
    return sk, sig, w, s, scanned


def main():
    prev = read_json(OUT, {}) or {}
    out = {"schema": "skew/v1", "generated_at": iso(now_ts()), "ok": False,
           "skew_index": None, "signals_now": [], "inputs": None, "source": None, "errors": [],
           "history": prev.get("history") or []}
    try:
        sk, sig, w, s, scanned = compute()
        out["errors"] = s["errors"]
        out["source"] = source_tag(s)
        out["sources"] = s["src"]
        if sk is None:
            out["errors"].append("замало годинних свічок для вікна 4 год")
        else:
            hist = [h for h in (prev.get("history") or []) if h.get("date") != day(w["end"])]
            prev_val = hist[-1]["value"] if hist else None
            hist.append({"date": day(w["end"]), "value": sk["value"]})
            hist = hist[-14:]
            sk["prev"] = prev_val
            sk["history"] = hist
            out["skew_index"] = sk
            out["history"] = hist
            out["at"] = iso(w["end"])
            out["inputs"] = {k: (rnd(v, 4) if isinstance(v, float) else v) for k, v in w.items()
                             if k not in ("t", "end")}
            # у журнал — усі години від останнього запису (дублікати того ж коду й палива в межах 4 год відсікаються)
            added = log_signals(scanned + [x for x in sig if x not in scanned], out["source"])
            out["signals_scanned"] = len(scanned)
            out["signals_now"] = [{k: v for k, v in r.items() if k != "at_ts"} for r in
                                  [{"code": x["code"], "at": iso(x["at_ts"]), "fuel": x["fuel"], "text": x["text"],
                                    "check_due": iso(x["at_ts"] + 24 * H), "result": None} for x in sig]]
            out["signals_logged"] = len(added)
            out["ok"] = True
    except Exception as e:
        out["errors"].append(f"compute: {short_err(e)}")
    try:
        out["backchecked"] = backcheck()
    except Exception as e:
        out["errors"].append(f"backcheck: {short_err(e)}")
    write_json(OUT, out)
    sk = out["skew_index"]
    print("skew.json:", sk["value"] if sk else None, sk["label"] if sk else "",
          "| сигнали:", [x["code"] for x in out["signals_now"]], "| помилки:", out["errors"])


if __name__ == "__main__":
    main()
