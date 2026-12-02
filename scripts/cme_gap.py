#!/usr/bin/env python3
"""Геп CME BTC (ф'ючерс BTC=F) зі статистикою закриття і журналом.

Джерело: Yahoo Finance, годинні свічки BTC=F за ~2 роки (без ключа).
Геп = пауза в торгах ≥ 8 год між двома годинними свічками (вихідні або свято).
  fri_close — закриття останньої свічки перед паузою (назва поля зі специфікації,
              хоча з 2026 р. CME закривається в суботу вранці UTC);
  open      — відкриття першої свічки після паузи;
  закрито   — коли ціна після відкриття торкнулась fri_close
              (геп угору: low ≤ fri_close; геп униз: high ≥ fri_close).
Статистика: частка вихідних гепів, закритих за 1 і за 5 днів від відкриття,
окремо для малих гепів (≤ 0.5%).
Дзеркальний рівень: 2·open − fri_close (формула зі специфікації, з S13 ще НЕ звірена,
див. docs/board-v2-spec.md, розділ 14, п. 5).

Пише data/desk/cme_gaps.json:
  current — блок `cme_gap` у формі схеми desk_day/v1 (або null + причина в errors);
  gaps    — журнал усіх гепів (старі записи зберігаються, навіть коли випадають з вікна Yahoo).

Запуск: python3 scripts/cme_gap.py
"""
import os, sys, time
from datetime import datetime, timezone

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from desk_common import DESK, H, day, get_json, iso, now_ts, read_json, short_err, write_json

OUT = os.path.join(DESK, "cme_gaps.json")
MIN_GAP_H = 8          # коротші паузи — щоденне обслуговування або збої даних
WEEKEND_MIN_H = 18     # вихідна пауза; коротша → CME майже 24/7, геп — артефакт свічок
SMALL_PCT = 0.5
RECENT_DAYS = 9        # «поточний» геп — не старший за 9 днів


def fetch_yahoo():
    errs = []
    for host in ("query1", "query2"):
        for rng in ("730d", "60d"):
            url = f"https://{host}.finance.yahoo.com/v8/finance/chart/BTC=F?interval=1h&range={rng}"
            try:
                d = get_json(url, tries=2, ua="Mozilla/5.0")
                r = d["chart"]["result"][0]
                q = r["indicators"]["quote"][0]
                bars = []
                for i, t in enumerate(r["timestamp"]):
                    o, h, l, c = q["open"][i], q["high"][i], q["low"][i], q["close"][i]
                    v = (q.get("volume") or [None] * len(r["timestamp"]))[i]
                    if None in (o, h, l, c):
                        continue
                    bars.append((t, o, h, l, c, v))
                if len(bars) < 50:
                    raise RuntimeError(f"замало свічок: {len(bars)}")
                return bars, f"yahoo BTC=F 1h {rng}"
            except Exception as e:
                errs.append(f"{host}/{rng}: {short_err(e, 90)}")
                time.sleep(2)
    raise RuntimeError("; ".join(errs))


def find_gaps(raw):
    """raw: (t, o, h, l, c, volume). Свічки з нульовим обсягом — це не угоди, а
    службові рядки розрахункової ціни; їх відкидаємо, але пам'ятаємо їхню ціну:
    якщо відкриття після паузи точно дорівнює ціні перед паузою, Yahoo, схоже,
    скопіював її, і справжнє відкриття невідоме (open_suspect)."""
    bars, settle = [], {}
    for b in raw:
        if b[5] == 0:
            settle[len(bars)] = b[4]      # індекс наступної справжньої свічки
            continue
        bars.append(b[:5])
    gaps = []
    for i in range(1, len(bars)):
        t_prev, t = bars[i - 1][0], bars[i][0]
        pause_h = (t - (t_prev + H)) / H
        if pause_h < MIN_GAP_H:
            continue
        fri_close, opn = bars[i - 1][4], bars[i][1]
        days = {datetime.fromtimestamp(x, timezone.utc).weekday() for x in range(t_prev, t + 1, H)}
        kind = "weekend" if (5 in days or 6 in days) else "holiday"
        gap_usd = opn - fri_close
        suspect = opn == fri_close or opn == settle.get(i)
        g = {"date": day(t), "close_at": iso(t_prev + H), "open_at": iso(t), "open_ts": t,
             "kind": kind, "pause_h": round(pause_h, 1), "open_suspect": suspect,
             "fri_close": round(fri_close, 2), "open": round(opn, 2),
             "gap_usd": round(gap_usd, 2), "gap_pct": round(gap_usd / fri_close * 100, 3),
             "dir": "up" if gap_usd > 0 else "down" if gap_usd < 0 else "none",
             "filled": gap_usd == 0, "filled_at": iso(t) if gap_usd == 0 else None, "fill_hours": 0 if gap_usd == 0 else None,
             "checked_to": None}
        if gap_usd != 0:
            for b in bars[i:]:
                hit = (b[3] <= fri_close) if gap_usd > 0 else (b[2] >= fri_close)
                if hit:
                    g["filled"], g["filled_at"] = True, iso(b[0])
                    g["fill_hours"] = round((b[0] - t) / H, 1)
                    break
        g["checked_to"] = iso(bars[-1][0] + H)
        gaps.append(g)
    return gaps


def merge(old, new):
    """Нові дані перезаписують старі за `open_at`; старі поза вікном Yahoo лишаються."""
    by = {g["open_at"]: g for g in (old or [])}
    for g in new:
        by[g["open_at"]] = g
    return sorted(by.values(), key=lambda g: g["open_at"])


def pct(a, b):
    return round(a / b * 100) if b else None


def stats(gaps, now):
    wk = [g for g in gaps if g["kind"] == "weekend" and g["dir"] != "none" and not g.get("open_suspect")]
    d1 = [g for g in wk if _ts(g["open_at"]) + 24 * H <= now]
    d5 = [g for g in wk if _ts(g["open_at"]) + 5 * 24 * H <= now]
    f1 = sum(1 for g in d1 if g["filled"] and g["fill_hours"] is not None and g["fill_hours"] <= 24)
    f5 = sum(1 for g in d5 if g["filled"] and g["fill_hours"] is not None and g["fill_hours"] <= 120)
    sm = [g for g in d1 if abs(g["gap_pct"]) <= SMALL_PCT]
    fs = sum(1 for g in sm if g["filled"] and g["fill_hours"] is not None and g["fill_hours"] <= 24)
    return {"sample_n": len(d1), "fill_1d_pct": pct(f1, len(d1)), "fill_5d_pct": pct(f5, len(d5)),
            "small_gap_pct": SMALL_PCT, "fill_1d_small_pct": pct(fs, len(sm))}


def bucket_note(g, gaps, now):
    """Скільки схожих за розміром гепів закривались за добу (своїми словами)."""
    a = abs(g["gap_pct"])
    lo, hi, name = ((0, SMALL_PCT, "малі (≤0.5%)") if a <= SMALL_PCT else
                    (SMALL_PCT, 1.5, "середні (0.5–1.5%)") if a <= 1.5 else
                    (1.5, 999, "великі (>1.5%)"))
    same = [x for x in gaps if x["kind"] == "weekend" and x["dir"] != "none" and not x.get("open_suspect")
            and (lo < abs(x["gap_pct"]) or lo == 0) and abs(x["gap_pct"]) <= hi
            and _ts(x["open_at"]) + 24 * H <= now and x["open_at"] != g["open_at"]]
    if not same:
        return None
    f = sum(1 for x in same if x["filled"] and x["fill_hours"] is not None and x["fill_hours"] <= 24)
    return (f"Геп {g['gap_pct']:+.2f}%: {name} гепи в історії закривались за добу "
            f"у {round(f / len(same) * 100)}% випадків (n={len(same)}).")


def _ts(s):
    return int(datetime.strptime(s, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc).timestamp())


def current_block(gaps, source, now):
    recent = [g for g in gaps if _ts(g["open_at"]) >= now - RECENT_DAYS * 86400]
    st = stats(gaps, now)
    open_gaps = sorted([g for g in gaps if not g["filled"] and g["dir"] != "none" and not g.get("open_suspect")],
                       key=lambda g: g["open_at"], reverse=True)[:10]
    og = [{"date": g["date"], "level": g["fri_close"], "dir": g["dir"],
           "age_days": max(0, int((now - _ts(g["open_at"])) // 86400)),
           "size_pct": round(abs(g["gap_pct"]), 2)} for g in open_gaps]
    if not recent:
        return {"mode": "none", "fri_close": None, "open": None, "open_at": None, "gap_usd": None,
                "gap_pct": None, "dir": "none", "filled": False, "filled_at": None, "mirror_level": None,
                "open_gaps": og, "stats": st,
                "note": "За останні 9 днів CME не мав паузи ≥8 год: схоже, торгує без вихідних, гепу немає.",
                "source": source[:40]}
    g = recent[-1]
    mode = "weekend" if (g["kind"] == "weekend" and g["pause_h"] >= WEEKEND_MIN_H) else "24x7_artifact"
    note = bucket_note(g, gaps, now)
    if g.get("open_suspect"):
        note = ("Відкриття після паузи в даних Yahoo збігається з ціною перед паузою: схоже на копію, "
                "справжній розмір гепу невідомий.")
    if g["kind"] == "holiday":
        note = ((note + " ") if note else "") + "Пауза через свято, не вихідні."
    return {"mode": mode, "fri_close": g["fri_close"], "open": g["open"], "open_at": g["open_at"],
            "gap_usd": g["gap_usd"], "gap_pct": round(g["gap_pct"], 2), "dir": g["dir"],
            "filled": g["filled"], "filled_at": g["filled_at"],
            "mirror_level": round(2 * g["open"] - g["fri_close"], 2) if g["dir"] != "none" else None,
            "open_gaps": og, "stats": st, "note": note[:280] if note else None, "source": source[:40]}


def main():
    now = now_ts()
    prev = read_json(OUT, {}) or {}
    out = {"schema": "cme_gaps/v1", "updated": iso(now), "ok": False, "source": None,
           "params": {"min_gap_h": MIN_GAP_H, "weekend_min_h": WEEKEND_MIN_H, "small_gap_pct": SMALL_PCT,
                      "fill_rule": "закрито, коли ціна після відкриття торкнулась закриття перед паузою",
                      "mirror_formula": "2·open − fri_close (не звірено з S13)"},
           "current": None, "gaps": prev.get("gaps") or [], "errors": []}
    try:
        bars, source = fetch_yahoo()
        out["source"] = source
        out["gaps"] = merge(prev.get("gaps"), find_gaps(bars))
        out["current"] = current_block(out["gaps"], source, now)
        out["last_bar"] = iso(bars[-1][0])
        out["last_price"] = round(bars[-1][4], 2)
        out["ok"] = True
    except Exception as e:
        out["errors"].append(f"yahoo: {short_err(e, 400)}")
        # журнал лишається; поточний геп — null, бо свіжих даних немає
    for g in out["gaps"]:
        g.pop("open_ts", None)
    write_json(OUT, out)
    c = out["current"]
    print("cme_gaps.json:", "ok" if out["ok"] else "FAIL", "| гепів у журналі:", len(out["gaps"]),
          "| поточний:", (c["mode"], c["gap_pct"], "закрито" if c["filled"] else "відкритий") if c else None,
          "| статистика:", c["stats"] if c else None, "| помилки:", out["errors"])


if __name__ == "__main__":
    main()
