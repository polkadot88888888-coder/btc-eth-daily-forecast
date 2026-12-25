#!/usr/bin/env python3
"""Стисла вижимка для кроку 5 (табло v3): усе, що рутині треба для рішень, на одному екрані (≈120 рядків).

Замість читання плейбуків і JSON-довідників цілком (doubletop.md 120 КБ, doubletop_options.json 90 КБ,
s13_setups.json 40 КБ, claude_playbook.json 35 КБ) рутина запускає один скрипт і пише лише «чому»:

    python3 scripts/desk_prep.py            # ≈5–10 с: стакан (1 знімок) + Claude BTC/ETH наживо
    python3 scripts/desk_prep.py --offline  # лише файли data/ (без мережі)
    python3 scripts/desk_prep.py --skeleton /tmp/desk_in.json   # + скелет desk_in з усіма обов'язковими полями

Розділи: свіжість даних · драбина (обидві монети) · рівні · Savage (стакан, дельта, стеля) · DOUBLETOP (лише
board_use=daily, рядки матриці, анти-умови) · S13 (ворота й готові факти з драбини) · Claude (експірація §4, ноги).
Скрипт не вирішує за рутину: режим, тези, літери й тексти — її робота.
"""
import argparse
import json
import os
import statistics as st
import subprocess
import sys
from datetime import datetime, timezone

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path.insert(0, HERE)
DATA = os.path.join(ROOT, "data")


def rj(*p):
    try:
        with open(os.path.join(ROOT, *p), encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return None


def age_h(ts):
    if isinstance(ts, (int, float)):   # derivs.json: unix-секунди
        return (datetime.now(timezone.utc).timestamp() - (ts / 1000 if ts > 1e12 else ts)) / 3600
    try:
        t = datetime.fromisoformat(str(ts).replace("Z", "+00:00"))
        return (datetime.now(timezone.utc) - t).total_seconds() / 3600
    except ValueError:
        return None


def k(x):
    return f"{x / 1000:.1f}k" if isinstance(x, (int, float)) and x >= 10000 else (f"{x:g}" if isinstance(x, (int, float)) else "—")


def cut(x, n):
    """Обрізати за словом, з «…» (а не посеред слова)."""
    x = str(x or "")
    if len(x) <= n:
        return x
    w = x[:n - 1].rsplit(" ", 1)[0].rstrip(",;:—-")
    return (w or x[:n - 1]) + "…"


def num(x, fmt="{:.2f}"):
    return fmt.format(x) if isinstance(x, (int, float)) and not isinstance(x, bool) else "—"


def has_event(r):
    """Подія високого рівня в серії; серія за межами календаря (events_complete: false) — теж «подія»."""
    return bool(r.get("has_high_event")) or r.get("events_complete") is False


def ev_short(row):
    ev = [e for e in row.get("events_inside") or [] if isinstance(e, dict)]
    out = ", ".join(f'{"!" if e.get("tier") == "high" else ""}{str(e.get("name", "")).split(" (")[0].split(":")[0]} '
                    f'{str(e.get("utc", ""))[8:10]}.{str(e.get("utc", ""))[5:7]}' for e in ev) or "—"
    return out + (" + ! календар не покриває (вважаємо, що подія є)" if row.get("events_complete") is False else "")


def section(t):
    print(f"\n== {t} ==")


def freshness():
    section("Свіжість даних (старше 20 год → «даних немає: <джерело>»)")
    files = [("options_ladder.json", "generated_at"), ("ta_levels.json", "generated_at"), ("orderbook.json", "generated_at"),
             ("oi_funding.json", "generated_at"), ("night.json", "generated_at"), ("skew.json", "generated_at"), ("derivs.json", "updated"),
             ("liqmap.json", "fetched_at_utc")]
    out = []
    for f, key in files:
        d = rj("data", f)
        ts = (d or {}).get(key) or (d or {}).get("generated_at") or (d or {}).get("updated") or (d or {}).get("fetched_at_utc")
        a = age_h(ts) if ts else None
        out.append(f"{f.replace('.json', '')} " + ("НЕМАЄ" if d is None else f"{a:.1f} год" if a is not None else "?")
                   + (" !" if a is not None and a > 20 else ""))
    print(" · ".join(out))
    lad = rj("data", "options_ladder.json") or {}
    if lad.get("events_note") and "!" in str(lad.get("events_note")):
        print("! " + str(lad["events_note"]))


def ladder():
    lad = rj("data", "options_ladder.json") or {}
    for cur in ("BTC", "ETH"):
        rows = ((lad.get("assets") or {}).get(cur) or {}).get("expiries") or []
        section(f"Драбина {cur} (код · днів до 08:00 UTC · ATM IV · ±1σ · OI% · max pain · P/C · події, ! = високий рівень)")
        for r in rows:
            if not isinstance(r, dict) or (r.get("dte") or 0) > 95:
                continue
            print(f'{r.get("code", ""):8} {num(r.get("dte")):>5}д iv {num(r.get("atm_iv"), "{:4.1f}")} '
                  f'±{num(r.get("em_pct"), "{:4.1f}")}% oi {num(r.get("oi_share_pct"), "{:4.1f}")}% '
                  f'mp {k(r.get("max_pain"))} pc {num(r.get("pc_ratio"))} · {ev_short(r)}')


def windows(rows, lo, hi):
    """Серії з dte у [lo, hi] (dte як у драбині, 2 знаки — те саме число, що друкує ladder())."""
    inw = [r for r in rows if isinstance(r.get("dte"), (int, float)) and lo <= round(r["dte"], 2) <= hi]
    return [r["code"] for r in inw if not has_event(r)], [r["code"] for r in inw if has_event(r)]


def levels():
    t = rj("data", "ta_levels.json") or {}
    for cur in ("BTC", "ETH"):
        a = (t.get("assets") or {}).get(cur) or {}
        if not a:
            continue
        e, r, vp, op = a.get("ema") or {}, a.get("range72") or {}, (a.get("vp") or {}).get("h72") or {}, a.get("opens") or {}
        vw = (a.get("vwap") or {}).get("day") or {}
        section(f"Рівні {cur} (ta_levels; інших рівнів не вигадувати)")
        print(f'ціна {k(a.get("spot"))} · 72 год {k(r.get("low"))}–{k(r.get("high"))}, {r.get("pos_pct")}% висоти → {r.get("zone")}')
        print(f'EMA 1D 20/50/200: {k(e.get("ema20_1d"))}/{k(e.get("ema50_1d"))}/{k(e.get("ema200_1d"))} · '
              f'4H 20/50/200: {k(e.get("ema20_4h"))}/{k(e.get("ema50_4h"))}/{k(e.get("ema200_4h"))}')
        print(f'POC/VAH/VAL 72г: {k(vp.get("poc"))}/{k(vp.get("vah"))}/{k(vp.get("val"))} · VWAP дня {k(vw.get("vwap"))} '
              f'(±1σ {k(vw.get("dn1"))}–{k(vw.get("up1"))}) · PDH/PDL {k(op.get("pdh"))}/{k(op.get("pdl"))} · '
              f'PWH/PWL {k(op.get("pwh"))}/{k(op.get("pwl"))}')
        sg = a.get("suggest") or {}
        for side in ("support", "resistance"):
            xs = [f'{k(x.get("price"))}({"+".join(x.get("src") or [])})' for x in (sg.get(side) or [])[:5]]
            if xs:
                print(f'{"підтримки" if side == "support" else "опори"}: ' + ", ".join(xs))


def savage(offline):
    section("Savage (§3.3–3.4, §6.3): стакан і дельта тейкерів")
    ob = rj("data", "orderbook.json")
    a = age_h((ob or {}).get("generated_at")) if ob else None
    if not ob or a is None or a > 3:
        print("стакану немає або він старший за 3 год → state_approx: true, стеля C (Savage не піде в picks)")
        return
    for cur, A in (ob.get("assets") or {}).items():
        sp, pp, t = A.get("spot") or {}, A.get("perp") or {}, A.get("taker_spot") or {}
        print(f'{cur}: спот I(0,25/0,5/1%) {list((sp.get("I") or {}).values())} → {sp.get("dominance")} · '
              f'ф\'ючерс {list((pp.get("I") or {}).values())} → {pp.get("dominance")} · Δ 6г {t.get("d6")} (попер. {t.get("d6_prev")}), '
              f'24г {t.get("d24")}{" · негатив слабшає" if t.get("negative_weakening") else ""}'
              f'{" · розкореляція спот/ф" if A.get("spot_perp_divergence") else ""}'
              f'{"" if A.get("state_data_ok") else " · ! неповно → state_approx"}')
    print("Стан = накопичення / розподіл / баланс за §3.4; state_approx: false лише коли стакан і дельта є (тоді стеля не C).")


def doubletop():
    o = rj("data", "desk", "doubletop_options.json") or {}
    section("DOUBLETOP: опціонні структури (лише board_use=daily; інше — лише в тексті)")
    for s in o.get("strategies") or []:
        if s.get("board_use") != "daily":
            continue
        er = s.get("expiry_rule") or {}
        E = er.get("default") or er.get("E")
        if isinstance(er.get("E_near"), list) or isinstance(er.get("E_far"), list):
            ser = " · ".join(f'{n} {v[0]}–{v[1]} дн.' for n, v in (("коротка", er.get("E_near")), ("дальня", er.get("E_far")))
                             if isinstance(v, list))
        elif isinstance(E, list) and len(E) == 2:
            ser = f"серія {E[0]}–{E[1]} дн."
        else:
            ser = cut(E or er.get("E_near") or "—", 40)
        print(f'{s["id"]:6} {s.get("O") or "—":3} {cut(s.get("name", ""), 58)} · {ser} · події: {er.get("events", "?")}')
    print("Матриця (умови → кут):")
    for r in o.get("selection_matrix") or []:
        print(f'  {r.get("O", "—"):3} {" & ".join(r.get("when") or [])} → {r.get("angle")} {r.get("ids") or ""}'
              + (f' · {r["note"]}' if r.get("note") else ""))
    print("Анти-умови: " + " | ".join(cut(x, 90) for x in (o.get("anti_conditions") or [])[:6]))
    print("expiry_choice_reason: назви, ЯКЕ правило серії спрацювало (напр. «правило новини: 3–5 днів після події», "
          "а не «від 30 днів»), і чому не сусідні серії.")
    flows_context()
    gamma_squeeze()
    print("Картка «Структури курсу · сьогодні» на табло заповнюється сама з сетапів дня; окремо писати не треба.")


def gamma_squeeze():
    """Фільтр G (doubletop.md §4): страйки з найбільшим OI найближчої серії, відстань у σ і DTE + паливо 9b/9c.
    Кандидат на гамма-сквіз — страйк із топ-5 OI на ≤1σ і DTE ≤ 7. Лише факти; висновок робить метод."""
    fuel = s13_fuel()
    for cur in ("BTC", "ETH"):
        o = rj("data", f"options_{cur}.json") or {}
        S, sig, dte = o.get("spot"), o.get("em_1sigma_usd"), o.get("dte")
        if not (isinstance(S, (int, float)) and isinstance(sig, (int, float)) and sig > 0):
            print(f"Гамма-сквіз {cur}: даних немає (options_{cur}.json) → фільтр G не рахуємо як виконаний")
            continue
        rows = [("кол", x) for x in o.get("top_calls") or []] + [("пут", x) for x in o.get("top_puts") or []]
        near = []
        for kind, x in rows:
            K, oi = x.get("strike"), x.get("oi")
            if not isinstance(K, (int, float)) or not isinstance(oi, (int, float)):
                continue
            z = (K - S) / sig
            if abs(z) <= 1.5:
                near.append((abs(z), kind, K, oi, z))
        near.sort()
        flag = isinstance(dte, (int, float)) and dte <= 7 and any(a <= 1 for a, *_ in near)
        items = ", ".join(f"{kind} {K:g} (OI {oi:g}, {z:+.2f}σ, {100 * (K - S) / S:+.1f}%)" for _, kind, K, oi, z in near[:4])
        print(f"Гамма-сквіз {cur} [{o.get('code', '?')}, DTE {num(dte, '{:.1f}')}, 1σ ±{sig:g}]: "
              f"{items or 'великих страйків у межах 1,5σ немає'}{' · ⚠ кандидат' if flag else ''} · паливо {fuel}")
    print("Фільтр G (стрім 18.12): закриття 4H ЗА великим страйком у бік пробою → гамма-сквіз, сетап за пробоєм +1 бал і "
          "тримати довше, проти пробою ≤C; продана нога лише за страйком; окремою угодою не публікуємо (doubletop.md §4).")


def s13():
    s = rj("data", "desk", "s13_setups.json") or {}
    lad = rj("data", "options_ladder.json") or {}
    section("S13: ворота (* — обов'язкові) і факти з драбини")
    for cur in ("BTC", "ETH"):
        rows = [r for r in ((lad.get("assets") or {}).get(cur) or {}).get("expiries") or [] if isinstance(r, dict)]
        for lo, hi in ((5, 14), (14, 30)):
            ok, ev = windows(rows, lo, hi)
            print(f'{cur} серії {lo}–{hi} дн.: без події високого рівня {ok or "немає"}; з подією {ev or "—"}')
    print("S13 fuel (night.json signals + skew.json signals_now): " + s13_fuel())
    print("gates_failed пиши саме цими id (до двокрапки):")
    for x in s.get("setups") or []:
        ch = [c for c in x.get("checklist") or [] if isinstance(c, dict)]
        gates = "; ".join(f'{c.get("id")}*: {cut(c.get("text", ""), 70)}' for c in ch if c.get("gate"))
        rest = [c.get("id") for c in ch if not c.get("gate")]
        print(f'{x["id"]} ({x.get("kind")}): {cut(x.get("name", ""), 50)}\n    ворота {gates or "—"}'
              f'\n    інші ({len(rest)}): {", ".join(map(str, rest)) or "—"}')


def s13_fuel():
    n = (rj("data", "night.json") or {}).get("night_monitor") or {}
    sk = rj("data", "skew.json") or {}
    codes = set()
    for x in (n.get("signals") or []) + (sk.get("signals_now") or []):
        c = x.get("code") or x.get("id") if isinstance(x, dict) else x
        for want in ("9b", "9c", "9d"):
            if want in str(c):
                codes.add(want)
    fuel = "9b" if "9b" in codes else "9c" if "9c" in codes else "9d" if "9d" in codes else "none"
    return f'сигнали {sorted(codes) or "немає"} → fuel: "{fuel}"'


def flows_context():
    """Рядок для DOUBLETOP flows/context: derivs.json + ta_levels (щоб не відкривати 3 файли)."""
    d = rj("data", "derivs.json") or {}
    t = (rj("data", "ta_levels.json") or {}).get("assets") or {}
    a = age_h(d.get("updated")) if d.get("updated") else None
    liq = {"лонги": "long", "шорти": "short"}.get(str(d.get("liq_side", "")).strip().lower(), "mixed" if d.get("liq_side") else None)
    try:
        fund = float(str(d.get("funding", "")).replace("%", "").replace("+", ""))
    except ValueError:
        fund = None
    print(f'DOUBLETOP flows (derivs.json, {num(a, "{:.0f}")} год{" — СТАРЕ: поля flows = null" if a is None or a > 20 else ""}): '
          f'funding_pct {num(fund, "{:.4f}")} · oi_chg_24h_pct {num(d.get("oi_chg_num"))} · liq_side {json.dumps(liq)}')
    for cur in ("BTC", "ETH"):
        A = t.get(cur) or {}
        e, r = A.get("ema") or {}, A.get("range72") or {}
        sp, e50, e200 = A.get("spot"), e.get("ema50_1d"), e.get("ema200_1d")
        htf = ("up" if sp > e50 > e200 else "down" if sp < e50 < e200 else "mixed") if all(
            isinstance(x, (int, float)) for x in (sp, e50, e200)) else None
        print(f'DOUBLETOP context {cur}: htf (ціна/EMA50/EMA200 1D) {json.dumps(htf)} · range [{r.get("low")}, {r.get("high")}] · '
              f'range_pos_pct {r.get("pos_pct")}')


def oi_funding():
    """Фільтр H для всіх методів: хто відкриває позиції, місце, режим, правило і його вага."""
    section("OI × фандинг (фільтр H, для ВСІХ методів; самому не перераховувати)")
    d = rj("data", "oi_funding.json") or {}
    a = age_h(d.get("generated_at")) if d.get("generated_at") else None
    if a is None or a > 20:
        print("даних немає: oi_funding" + ("" if a is None else f" ({a:.0f} год)") + " → python3 scripts/oi_funding.py")
        return
    for cur in ("BTC", "ETH"):
        x = (d.get("assets") or {}).get(cur)
        if not x:
            continue
        r = (d.get("rules") or {}).get(x.get("rule") or "")
        print(f'{cur} ({num(age_h(x["at"]), "{:.0f}")} год, {x.get("source")}): {x.get("who_text")} · OI 24г {num(x.get("oi_chg24_pct"))}% · '
              f'фандинг {num(x.get("funding"), "{:.4f}")}% (зміна {num(x.get("funding_chg24"), "{:+.4f}")}) · {x.get("regime")} · '
              f'місце {x.get("place")} ({num((x.get("range_pos") or 0) * 100, "{:.0f}")}% 20-ден. діапазону)')
        if r:
            print(f'  правило {x["rule"]}: {r["verdict"]} — {r["say"]} {r["do"]} Вплив: '
                  + ("+1 бал лонгу, шорт ≤C" if r.get("weight") else "підказка, оцінку не міняє")
                  + (f' · вихід, коли OI ≤ {num(x["oi_exit"], "{:.0f}")}' if x.get("oi_exit") else ""))
        else:
            print("  правило: немає → «OI і фандинг перекосу не показують»")
        print("  T9: " + ", ".join(f'{"+" if c["ok"] else "–"} {c["label"].lower()}' for c in x.get("checklist") or []))


def claude(offline):
    section("Claude (claude.md §3–§9): метрики, експірація за §4, ноги за §5")
    if offline:
        print("офлайн: запусти python3 scripts/claude_desk.py BTC / ETH")
        return
    for cur in ("BTC", "ETH"):
        try:
            r = subprocess.run([sys.executable, os.path.join(HERE, "claude_desk.py"), cur], cwd=ROOT,
                               capture_output=True, text=True, timeout=90)
            lines = [ln for ln in r.stdout.splitlines() if " dte=" not in ln]   # без таблиці серій (вона є вище)
            print("\n".join(lines) or r.stderr.strip()[-300:])
        except (OSError, subprocess.SubprocessError) as e:
            print(f"{cur}: no_data ({type(e).__name__})")


# ─────────────────────────────────────────── скелет /tmp/desk_in.json
TODO = "<заповни"   # validate_desk відхиляє будь-який текст із цим маркером: забути заповнити не вийде


def _t(what):
    return f"{TODO}: {what}>"


ENUM_VIEW = "<long_only|long_bias|neutral|short_bias|short_only|stand_aside>"
ENUM_DQ = "<ok|approx|no_data>"
ENUM_REGIME = "<trend_up|trend_down|range|mixed>"
ENUM_VERDICT = "<chosen|ok|too_short|too_long|event_inside|illiquid|no_data>"


def _claude_json(cur, offline):
    if offline:
        return None
    try:
        r = subprocess.run([sys.executable, os.path.join(HERE, "claude_desk.py"), cur, "--json"], cwd=ROOT,
                           capture_output=True, text=True, timeout=90)
        return json.loads(r.stdout.strip().splitlines()[-1])
    except (OSError, subprocess.SubprocessError, ValueError, IndexError):
        return None


def _claude_asset(cur, offline):
    o = _claude_json(cur, offline)
    if not o:
        return {"regime": "<rich|cheap|fair|event|shock|weekend|no_data>", "trend": "<up|down|range|null>",
                "metrics": {k: None for k in ("dvol", "ivp365", "rv_ref", "rv_pk", "vrp", "vrp_pk", "term", "rr25", "z10")},
                "chosen_expiry": None, "no_trade_reason": _t("чому угоди немає, ≤90, або null")}
    m = o.get("metrics") or {}
    ch = next((x for x in (o.get("structures") or {}).values() if isinstance(x, dict) and x.get("chosen_expiry")), {})
    r1 = lambda x: round(x, 2) if isinstance(x, (int, float)) else None   # noqa: E731
    return {"regime": o.get("regime") or "<rich|cheap|fair|event|shock|weekend|no_data>",
            "trend": o.get("trend") if o.get("trend") in ("up", "down", "range") else None,
            "metrics": {"dvol": r1(m.get("dvol")), "ivp365": r1(m.get("ivp365")), "rv_ref": r1(m.get("rv_ref")),
                        "rv_pk": r1(m.get("rv_pk")), "vrp": r1(ch.get("vrp")), "vrp_pk": r1(ch.get("vrp_pk")),
                        "term": r1(m.get("term")), "rr25": r1(ch.get("rr25")), "z10": r1(m.get("z10"))},
            "chosen_expiry": ch.get("chosen_expiry"),
            "no_trade_reason": None if ch else _t("чому угоди немає, ≤90")}


def _considered(cur, lo, hi, sell):
    """Механічна підказка вердиктів за вікном методу (рутина може змінити; chosen ставить сама)."""
    rows = [r for r in (((rj("data", "options_ladder.json") or {}).get("assets") or {}).get(cur) or {}).get("expiries") or []
            if isinstance(r, dict) and isinstance(r.get("dte"), (int, float))]
    out = []
    for r in rows[:10]:
        d = round(r["dte"], 2)
        v = ("too_short" if d < lo else "too_long" if d > hi else
             "event_inside" if sell and has_event(r) else "ok")
        note = ("календар не покриває" if r.get("events_complete") is False else
                ev_short(r)[:90] if v == "event_inside" else None)
        out.append({"code": r["code"], "verdict": v, "note": note})
    return out


def skeleton(path, offline):
    """Скелет desk_in з УСІМА обов'язковими вкладеними полями й переліками. Числа з файлів data/ уже вписано;
    «<…|…>» — обрати одне значення; «<заповни: …>» — написати текст. Невибране/незаповнене валідатор відхилить."""
    d = rj("data", "derivs.json") or {}
    fresh = d.get("updated") and (age_h(d["updated"]) or 99) <= 20
    try:
        fund = float(str(d.get("funding", "")).replace("%", "").replace("+", "")) if fresh else None
    except ValueError:
        fund = None
    liq = {"лонги": "long", "шорти": "short"}.get(str(d.get("liq_side", "")).strip().lower(), "mixed") if fresh else None
    ta = (rj("data", "ta_levels.json") or {}).get("assets") or {}
    btc = ta.get("BTC") or {}
    rg = btc.get("range72") or {}
    s13 = rj("data", "desk", "s13_setups.json") or {}
    fuel = s13_fuel().split('fuel: "')[-1].rstrip('"')
    common = lambda: {"headline": _t("≤160, що метод бачить"), "view": ENUM_VIEW,   # noqa: E731
                      "why_today": [_t("що бачить і чому САМЕ сьогодні, ≤280")], "setup_ids": [],
                      "none_reason": _t("чому сетапів немає (або null, якщо setup_ids непорожній)"), "avoid": [],
                      "data_quality": ENUM_DQ, "retro": None}
    zone = {"side": "<long|short|tp>", "lo": 0, "hi": 0, "weight": 0, "factors": ["<poc|vah|ema50_4h|put_wall…>"]}
    sk = {
        "_як": "Скелет від desk_prep.py. Замінити всі «<…>»; зайві зони/сценарії — видалити; ключ, що починається з «_», скрипт ігнорує.",
        "summary": {"mood": _t("≤40"), "dir": "<up|down|flat>", "headline": _t("≤160"), "tldr": [_t("2–4 пункти")]},
        "ladder_comment": _t("що драбина каже сьогодні, ≤280"),
        "options_meaning": [_t("1–4 пункти")], "eth_meaning": [_t("1–3 пункти")],
        "methodologies": {
            "savage": {**common(), "state": "<accumulation|distribution|balance>", "state_approx": True,
                       "zones": [zone], "scenarios": [_t("≤280")]},
            "doubletop": {**common(), "expiries_considered": [], "regime": ENUM_REGIME,
                          "context": {"htf": "<up|down|mixed>", "range": [rg.get("low") or 0, rg.get("high") or 0],
                                      "range_pos_pct": rg.get("pos_pct"), "dvol": None,
                                      "iv_state": "<cheap|neutral|expensive>", "risk": "<on|off|dead>", "events_48h": []},
                          "hypothesis": {"hold": _t("що тримає ідею"), "lose": _t("що її ламає")},
                          "zones": [zone], "scenarios": [_t("≤280")],
                          "flows": {"funding_pct": fund, "oi_chg_24h_pct": d.get("oi_chg_num") if fresh else None,
                                    "liq_side": liq, "aligned": None},
                          "matrix_row": _t("рядок selection_matrix, ≤90, або null"), "cancelled": []},
            "s13": {**common(), "expiries_considered": _considered("BTC", 5, 14, True), "regime": ENUM_REGIME,
                    "iv": {"dvol": None, "state": "<high|mid|low>", "trend": "<falling|rising|flat>"}, "fuel": fuel,
                    "evaluated": [{"id": x["id"], "name": cut(x.get("name", ""), 90), "fit": "<ok|wait|no>",
                                   "gates_failed": [], "why": _t("чому, ≤280; для no — id воріт у gates_failed"),
                                   "setup_id": None}
                                  for x in s13.get("setups") or [] if isinstance(x, dict)][:10]},
            "claude": {**common(), "expiries_considered": _considered("BTC", 7, 14, True), "version": "1.1",
                       "btc": _claude_asset("BTC", offline), "eth": _claude_asset("ETH", offline)},
        },
        "setups": [],
        "_приклад_лінійного": {"id": "sav-a-btc", "method": "savage", "type": "linear", "code": "A",
                               "title": "≤90", "asset": "BTC", "status": "<active|watch>", "grade": "<A|B|C>",
                               "score": 0, "why": "≤280", "trigger": "≤280", "invalidation": "≤280",
                               "valid_until": "YYYY-MM-DDT19:00:00Z", "risk_pct": 0.5,
                               "side": "<long|short>", "entry": {"lo": 0, "hi": 0}, "stop": 0, "tp": [0]},
        "_приклад_опціонного": {"id": "dt-o2-btc", "method": "doubletop", "type": "options", "code": "dt-07",
                                "title": "≤90", "asset": "BTC", "status": "<active|watch>", "grade": "<A|B|C|null для S13>",
                                "score": 0, "why": "≤280", "trigger": "≤280", "invalidation": "≤280",
                                "valid_until": "YYYY-MM-DDT19:00:00Z", "risk_pct": 0.5,
                                "view": "<bull|bear|neutral|long_vol|short_vol|hedge>", "structure": "bull_call_spread",
                                "structure_label": "Бичачий колл-спред (дебет)",
                                "legs": [{"side": "buy", "type": "call", "strike": 0, "expiry": "18DEC26", "qty": 0.1},
                                         {"side": "sell", "type": "call", "strike": 0, "expiry": "18DEC26", "qty": 0.1}],
                                "contracts": 0.1, "expiry_choice_reason": "≤280: яке правило серії спрацювало і чому не сусідні",
                                "exit_plan": "≤280"},
        "remove_setups": [], "why_top": {}, "mail_lines": [_t("🧭 Метод: що — чому (оцінка)")],
    }
    with open(path, "w", encoding="utf-8") as f:
        json.dump(sk, f, ensure_ascii=False, indent=1)
    print(f"\nскелет desk_in → {path} (замінити всі «<…>»; приклади сетапів — у ключах _приклад_*)")


def main(argv=None):
    ap = argparse.ArgumentParser(description="Стисла вижимка для кроку 5 табло")
    ap.add_argument("--offline", action="store_true")
    ap.add_argument("--skeleton", metavar="PATH", help="записати скелет desk_in (напр. /tmp/desk_in.json)")
    a = ap.parse_args(argv)
    print(f"desk_prep · {datetime.now(timezone.utc).strftime('%Y-%m-%d %H:%M')} UTC · навчальна аналітика, не фінпорада")
    if not a.offline:   # свіжий знімок стакану (≈3 с): Savage дивиться стан на момент рутини
        try:
            subprocess.run([sys.executable, os.path.join(HERE, "orderbook.py"), "--snapshots", "1"], cwd=ROOT,
                           capture_output=True, text=True, timeout=60)
        except (OSError, subprocess.SubprocessError):
            pass
        oi_at = (rj("data", "oi_funding.json") or {}).get("generated_at")
        if not oi_at or (age_h(oi_at) or 0) > 3:   # запис Actions свіжий — не чіпаємо (там Binance, тут запасний OKX)
            try:
                subprocess.run([sys.executable, os.path.join(HERE, "oi_funding.py")], cwd=ROOT,
                               capture_output=True, text=True, timeout=90)
            except (OSError, subprocess.SubprocessError):
                pass
    freshness()
    ladder()
    levels()
    oi_funding()
    savage(a.offline)
    doubletop()
    s13()
    claude(a.offline)
    if a.skeleton:
        skeleton(a.skeleton, a.offline)


if __name__ == "__main__":
    main()
