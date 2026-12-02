#!/usr/bin/env python3
"""Нічний монітор BTC: вікно 22:30–07:30 CET/CEST, тобто 21:30–06:30 UTC взимку і 20:30–05:30 UTC влітку
(S13, переказ своїми словами). У файл і на табло — лише UTC.

Сім плиток у фіксованому порядку (docs/board-v2-spec.md, розділ 2.3 «Ніч»):
  рух BTC за 1 год (макс.) → ліквідації 4 год → OI 4 год → funding → CVD 4 год → DVOL → блоки ≥200 BTC.
Пороги з плейбука S13 §2.9: рух 1.5%, ліквідації 300 BTC, OI ±4%, funding > 0.02% / < −0.01%,
CVD 4 000 BTC, DVOL > 45 або ±3 п. за 4 год, блок ≥ 200 BTC.

Окремо: сигнали №9 (9a–9d), що спрацювали за ніч, та індекс перекосу −3…+3 на кінець вікна
(формули — у scripts/skew.py). Висновки futures/options — шаблон із чисел; рутина може переписати.

Пише data/night.json:
  {"schema": "night/v1", "night_monitor": {...}, "skew_index": {...}, "errors": [...]}
Блоки `night_monitor` і `skew_index` мають форму схеми desk_day/v1 (розділ 7.3).
Якщо джерело не відповіло, значення = null, а причина — у `detail` і `errors`.

Запуск: python3 scripts/night.py            # останнє (або поточне) нічне вікно
        python3 scripts/night.py 2026-12-01  # вікно, що ЗАКІНЧУЄТЬСЯ вранці цієї дати
"""
import os, sys, urllib.parse
from datetime import datetime, timezone

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from desk_common import (DATA, H, cet_offset_h, day, get_json, hourly_series, iso, latest_at_or_before,
                         money, now_ts, read_json, rnd, short_err, write_json)
import skew

OUT = os.path.join(DATA, "night.json")
TH = {"price_move": 1.5, "liq_4h": 300, "oi_4h": 4.0, "funding": 0.02, "funding_neg": -0.01,
      "cvd_4h": 4000, "dvol": 45, "dvol_4h": 3, "blocks": 1, "block_size": 200}


def night_window(ref_date=None):
    """(from_ts, to_ts, in_progress). Вікно 22:30 (вечір D−1) → 07:30 (ранок D) CET/CEST."""
    now = now_ts()
    if ref_date:
        d = datetime.strptime(ref_date, "%Y-%m-%d").replace(tzinfo=timezone.utc)
    else:
        local = datetime.fromtimestamp(now + cet_offset_h(now) * H, timezone.utc)
        d = local.replace(hour=0, minute=0, second=0, microsecond=0)
        # після 22:30 CET/CEST вікно «завтрашнього» ранку вже почалось
        if local.hour * 60 + local.minute >= 22 * 60 + 30:
            d = d.fromtimestamp(d.timestamp() + 86400, timezone.utc)
    morning = int(d.timestamp())
    to_ts = morning + 7 * H + 30 * 60
    to_ts -= cet_offset_h(to_ts) * H
    from_ts = morning - H - 30 * 60          # 22:30 попереднього дня
    from_ts -= cet_offset_h(from_ts) * H
    in_progress = from_ts <= now < to_ts
    return from_ts, min(to_ts, now), in_progress


MAX_PAGES = 15


def deribit_blocks(t0, t1, currency="BTC"):
    """Блокові угоди опціонів Deribit ≥200 BTC у вікні. Розмір = найбільша нога.
    Повертає (блоки, к-сть угод, сторінок, truncated): truncated=True, якщо зупинились на ліміті сторінок,
    а Deribit ще мав угоди (has_more) — тоді частина ночі не переглянута."""
    trades, end, pages, truncated = [], t1 * 1000, 0, False
    while True:
        if pages >= MAX_PAGES:
            truncated = True
            break
        q = urllib.parse.urlencode({"currency": currency, "kind": "option", "count": 1000,
                                    "start_timestamp": t0 * 1000, "end_timestamp": end, "sorting": "desc"})
        r = get_json("https://www.deribit.com/api/v2/public/get_last_trades_by_currency_and_time?" + q)["result"]
        batch = r.get("trades") or []
        trades += batch
        pages += 1
        if not r.get("has_more") or not batch:
            break
        end = min(x["timestamp"] for x in batch) - 1
        if pages >= MAX_PAGES:
            truncated = True
            break
    groups = {}
    for x in trades:
        b = x.get("block_trade_id")
        if b:
            groups.setdefault(b, []).append(x)
    out = []
    for bid, legs in groups.items():
        big = max(legs, key=lambda x: x.get("amount", 0))
        size = big.get("amount", 0)
        if size < TH["block_size"]:
            continue
        out.append({"at": iso(min(x["timestamp"] for x in legs) // 1000),
                    "instrument": big["instrument_name"],
                    "side": "buy" if big.get("direction") == "buy" else "sell",
                    "size_btc": round(size, 1),
                    "structure": describe_block(legs)})
    out.sort(key=lambda b: -b["size_btc"])
    return out[:10], len(trades), pages, truncated


def describe_block(legs):
    names = {}
    for x in legs:
        p = x["instrument_name"].split("-")
        if len(p) == 4:
            names[x["instrument_name"]] = (x.get("direction"), p[1], p[2], p[3])
    if not names:
        return None
    if len(names) == 1:
        d, exp, k, cp = next(iter(names.values()))
        verb = "купівля" if d == "buy" else "продаж"
        kind = "коллів" if cp == "C" else "путів"
        return f"{verb} {kind} {exp} {int(float(k)) // 1000}k (за ініціатором угоди)"
    exps = {v[1] for v in names.values()}
    kinds = {v[3] for v in names.values()}
    if len(exps) > 1:
        what = "календар/діагональ"
    elif len(kinds) == 2:
        what = "комбінація коллів і путів"
    else:
        what = "спред"
    return f"{what}, ніг: {len(names)}"


def series_in(d, t0, t1):
    return {t: v for t, v in d.items() if t0 <= t < t1}


def main():
    ref = sys.argv[1] if len(sys.argv) > 1 else None
    w0, w1, live = night_window(ref)
    hours_back = int((now_ts() - w0) / H) + 30   # + 24 год для мінімуму/максимуму доби
    errors = []
    s = hourly_series(hours=max(48, hours_back))
    errors += s["errors"]
    src = s["src"]
    approx = skew.source_tag(s)

    # свічки, що перетинають вікно (21:00-свічка входить частково)
    all_hours = sorted(t for t in s["price"] if t + H <= now_ts())
    win_idx = [i for i, t in enumerate(all_hours) if t + H > w0 and t < w1]

    metrics = []

    # 1. Рух BTC за 1 год (макс.)
    pm = None
    if win_idx:
        moves = [(s["price"][all_hours[i]][3] / s["price"][all_hours[i]][0] - 1) * 100 for i in win_idx]
        pm = max(moves, key=abs)
        lo = min(s["price"][all_hours[i]][2] for i in win_idx)
        hi = max(s["price"][all_hours[i]][1] for i in win_idx)
        detail = f"напрям {'▲' if pm > 0 else '▼'}; мінімум ночі ${money(lo)}, максимум ${money(hi)}"
    else:
        detail = "немає даних: свічки Deribit"
    metrics.append({"key": "price_move", "label": "Рух BTC за 1 год (макс.)", "value": rnd(abs(pm)) if pm is not None else None,
                    "unit": "%", "threshold": TH["price_move"],
                    "triggered": pm is not None and abs(pm) >= TH["price_move"], "detail": detail})

    # rolling-вікна 4 год, що закінчуються всередині ночі
    ws = [skew.window_stats(s, all_hours, i) for i in win_idx]
    ws = [x for x in ws if x]

    # 2. Ліквідації за 4 год (макс.). Беремо лише вікна, де Coinalyze дав хоч одну годину ліквідацій:
    #    дані за 48 год можуть бути, а в нічних 4-год вікнах — ні (тоді liq_* = None).
    liq_ws = [x for x in ws if x.get("liq_long_4h") is not None or x.get("liq_short_4h") is not None]
    if s["liq"] and liq_ws:
        best = max(liq_ws, key=lambda x: (x["liq_long_4h"] or 0) + (x["liq_short_4h"] or 0))
        ll, ls = best["liq_long_4h"] or 0, best["liq_short_4h"] or 0
        lq = ll + ls
        metrics.append({"key": "liq_4h", "label": "Ліквідації за 4 год", "value": round(lq),
                        "unit": "BTC", "threshold": TH["liq_4h"], "triggered": lq >= TH["liq_4h"],
                        "detail": f"лонги {ll:.0f} / шорти {ls:.0f} (Binance-перп, Coinalyze)"})
    else:
        why = ("немає даних: Coinalyze не дав ліквідацій за години ночі" if s["liq"]
               else "немає даних: ліквідації в BTC лише з Coinalyze (потрібен ключ)")
        metrics.append({"key": "liq_4h", "label": "Ліквідації за 4 год", "value": None, "unit": "BTC",
                        "threshold": TH["liq_4h"], "triggered": False, "detail": why})

    # 3. OI за 4 год (макс. за модулем)
    oi_ws = [x for x in ws if x["oi_chg_pct_4h"] is not None]
    if oi_ws:
        b = max(oi_ws, key=lambda x: abs(x["oi_chg_pct_4h"]))
        v = b["oi_chg_pct_4h"]
        last_oi = latest_at_or_before(s["oi"], all_hours[win_idx[-1]])
        where = "Binance-перп" if src.get("oi") == "coinalyze" else "≈ OKX BTC-USDT-SWAP"
        metrics.append({"key": "oi_4h", "label": "OI за 4 год", "value": rnd(v), "unit": "%",
                        "threshold": TH["oi_4h"], "triggered": abs(v) >= TH["oi_4h"],
                        "detail": f"OI {last_oi / 1000:.1f} тис. BTC, {where}" if last_oi else where})
    else:
        metrics.append({"key": "oi_4h", "label": "OI за 4 год", "value": None, "unit": "%",
                        "threshold": TH["oi_4h"], "triggered": False, "detail": "немає даних: OI"})

    # 4. Funding (останнє у вікні)
    f = ws[-1]["funding_pct"] if ws else None
    if f is not None:
        hot = f >= TH["funding"] or f <= TH["funding_neg"]
        norm = "перегрів лонгів" if f >= TH["funding"] else "перекіс у шорти" if f <= TH["funding_neg"] else "норма"
        where = ("" if src.get("funding") == "coinalyze"
                 else "; ≈ OKX: поточна ставка на момент запуску, не нічна")
        metrics.append({"key": "funding", "label": "Funding", "value": rnd(f, 4), "unit": "%",
                        "threshold": TH["funding"], "triggered": hot, "detail": f"{norm}{where}"})
    else:
        metrics.append({"key": "funding", "label": "Funding", "value": None, "unit": "%",
                        "threshold": TH["funding"], "triggered": False, "detail": "немає даних: funding"})

    # 5. CVD за 4 год (макс. за модулем)
    cvd_ws = [x for x in ws if x["cvd_btc_4h"] is not None]
    if cvd_ws:
        b = max(cvd_ws, key=lambda x: abs(x["cvd_btc_4h"]))
        v = b["cvd_btc_4h"]
        where = "Coinalyze, Binance-перп" if src.get("cvd") == "coinalyze" else "≈ OKX taker-volume, поріг для Binance"
        metrics.append({"key": "cvd_4h", "label": "CVD перпа за 4 год", "value": round(v), "unit": "BTC",
                        "threshold": TH["cvd_4h"], "triggered": abs(v) >= TH["cvd_4h"], "detail": where})
    else:
        metrics.append({"key": "cvd_4h", "label": "CVD перпа за 4 год", "value": None, "unit": "BTC",
                        "threshold": TH["cvd_4h"], "triggered": False, "detail": "немає даних: CVD"})

    # 6. DVOL (на кінець вікна) і зміна за 4 год
    dv = s["dvol"]
    if dv and win_idx:
        t_end = all_hours[win_idx[-1]]
        v_end = latest_at_or_before(dv, t_end)
        d4 = []
        for i in win_idx:
            a, b = latest_at_or_before(dv, all_hours[i]), latest_at_or_before(dv, all_hours[i] - 4 * H)
            if a is not None and b is not None:
                d4.append(a - b)
        d4m = max(d4, key=abs) if d4 else None
        trig = (v_end is not None and v_end > TH["dvol"]) or (d4m is not None and abs(d4m) >= TH["dvol_4h"])
        det = f"найбільша зміна за 4 год {d4m:+.1f} п." if d4m is not None else None
        metrics.append({"key": "dvol", "label": "DVOL", "value": rnd(v_end, 1), "unit": "п.",
                        "threshold": TH["dvol"], "triggered": bool(trig), "detail": det})
    else:
        d4m, v_end = None, None
        metrics.append({"key": "dvol", "label": "DVOL", "value": None, "unit": "п.", "threshold": TH["dvol"],
                        "triggered": False, "detail": "немає даних: DVOL Deribit"})

    # 7. Блоки ≥200 BTC
    blocks = []
    try:
        blocks, n_trades, pages, truncated = deribit_blocks(w0, w1)
        bdet = (blocks[0]["structure"] if blocks else f"переглянуто угод: {n_trades}")
        if truncated:
            bdet = f"{bdet}; вибірку обрізано: переглянуто {n_trades} угод, частину ночі не охоплено"
            errors.append(f"blocks: вибірку обрізано на {pages} сторінках ({n_trades} угод), Deribit мав ще")
        metrics.append({"key": "blocks", "label": "Блоки ≥200 BTC", "value": len(blocks), "unit": "шт.",
                        "threshold": TH["blocks"], "triggered": len(blocks) >= TH["blocks"], "detail": bdet})
    except Exception as e:
        errors.append(f"blocks: {short_err(e)}")
        metrics.append({"key": "blocks", "label": "Блоки ≥200 BTC", "value": None, "unit": "шт.",
                        "threshold": TH["blocks"], "triggered": False, "detail": "немає даних: угоди Deribit"})

    # Сигнали №9 за ніч (перше спрацювання кожного коду й палива)
    signals, seen = [], set()
    for x in ws:
        for sg in skew.signals_from(x):
            k = (sg["code"], sg["fuel"])
            if k in seen:
                continue
            seen.add(k)
            signals.append({**sg, "at_ts": x["end"], "price": x["price"]})
    try:
        skew.log_signals(signals, approx)
    except Exception as e:
        errors.append(f"signals.jsonl: {short_err(e)}")
    sig_out = [{"code": x["code"], "at": iso(x["at_ts"]), "fuel": x["fuel"], "text": x["text"][:280],
                "check_due": iso(x["at_ts"] + 24 * H), "result": None} for x in signals][:12]

    # Індекс перекосу на кінець вікна
    sk = None
    if ws:
        sk = skew.skew_from(ws[-1])
        # skew.py у workflow іде раніше й уже пише в історію значення «сьогодні 11:00».
        # «Учора» = останній запис з датою раніше за ранок цієї ночі; сама ніч додається останньою.
        night_day = day(w1)
        prev = [h for h in ((read_json(os.path.join(DATA, "skew.json"), {}) or {}).get("history") or [])
                if isinstance(h, dict) and str(h.get("date", "")) < night_day]
        sk["prev"] = prev[-1]["value"] if prev else None
        sk["history"] = (prev + [{"date": night_day, "value": sk["value"]}])[-14:]

    alarms = sum(1 for m in metrics if m["triggered"])
    nm = {
        "window": {"from_utc": iso(w0), "to_utc": iso(w1),
                   "label": (datetime.fromtimestamp(w0, timezone.utc).strftime("%H:%M") + "–"
                             + datetime.fromtimestamp(w0 + 9 * H, timezone.utc).strftime("%H:%M") + " UTC"
                             + (" (триває)" if live else ""))},
        "checked_at": iso(now_ts()),
        "metrics": metrics,
        "blocks": blocks,
        "signals": sig_out,
        "alarms_count": alarms,
        "verdict": verdict(metrics, signals, d4m, v_end),
        "sources": sorted(set(src.values()) | {"deribit"}),
    }
    out = {"schema": "night/v1", "generated_at": iso(now_ts()), "ok": bool(win_idx),
           "approx": approx, "night_monitor": nm if win_idx else None, "skew_index": sk,
           "thresholds": TH, "errors": errors}
    write_json(OUT, out)
    print(f"night.json: вікно {iso(w0)}→{iso(w1)}{' (триває)' if live else ''}, тривог {alarms}, "
          f"сигнали {[x['code'] for x in sig_out]}, перекіс {sk['value'] if sk else None}; помилки: {errors}")


def m_by(metrics, key):
    return next((m for m in metrics if m["key"] == key), {})


def verdict(metrics, signals, d4m, dvol):
    """Шаблонний висновок із чисел (рутина може переписати своїми словами)."""
    liq, oi, cvd, pm = (m_by(metrics, k) for k in ("liq_4h", "oi_4h", "cvd_4h", "price_move"))
    fut = []
    if liq.get("value") is None:
        fut.append("Ліквідацій у BTC немає в даних.")
    elif liq.get("triggered"):
        fut.append(f"Ліквідації до {liq['value']} BTC за 4 год ({liq.get('detail', '').split(' (')[0]}).")
    else:
        fut.append("Ліквідації спокійні.")
    if oi.get("value") is not None:
        fut.append(f"OI змінювався до {oi['value']:+.1f}% за 4 год" + (" — це тривога." if oi.get("triggered") else "."))
    if pm.get("triggered"):
        fut.append(f"Різкий рух ціни {pm['value']:.1f}% за годину.")
    fuels = {x["fuel"] for x in signals} - {"none"}
    if "short_squeeze" in fuels:
        fut.append("Є паливо для сквізу вгору (шорти набирають).")
    if "long_squeeze" in fuels:
        fut.append("Є паливо для сквізу вниз (лонги набирають).")
    if not fuels and cvd.get("value") is not None:
        fut.append("Палива для сквізу за сигналами №9 немає.")
    opt = []
    if dvol is None:
        opt.append("DVOL недоступний.")
    else:
        opt.append(f"DVOL {dvol:.1f}" + (" — вище 45: опціони дорогі, купувати рух дорого." if dvol > 45
                                          else " — помірний: купівля руху не переплачена."))
        if d4m is not None and abs(d4m) >= 3:
            opt.append(f"Різка зміна волатильності {d4m:+.1f} п. за 4 год.")
    b = m_by(metrics, "blocks")
    if b.get("value"):
        opt.append(f"Великих блоків за ніч: {b['value']}.")
    return {"futures": " ".join(fut)[:280], "options": " ".join(opt)[:280]}


if __name__ == "__main__":
    main()
