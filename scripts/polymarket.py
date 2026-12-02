#!/usr/bin/env python3
"""Polymarket: до 8 ринків прогнозів, що стосуються BTC/ETH і макро.

Джерело: Gamma API (публічне, без ключа): gamma-api.polymarket.com/public-search.
Для кожної теми беремо активні події, у кожній події обираємо один ринок:
  - ФРС і макро — вихід із найбільшою ймовірністю (що ринок вважає найімовірнішим);
  - ціна BTC/ETH — поріг, найближчий до 50% (найінформативніший);
  - бінарні події — сам ринок.
Ринок з обсягом < $100k позначається weak=true («слабкий сигнал»). Обсяг — саме обраного ринку
(volumeNum), обсяг усієї події — окремо в event_volume_usd (у денний файл не йде).
Поля question, event_title, option, volume_24h_usd, event_volume_usd — службові: desk_assemble.py
їх відкидає (схема pm_market має additionalProperties:false).

Пише data/polymarket.json:
  {"schema": "polymarket/v1", "markets": [...], "errors": [...]}
Кожен ринок має поля блоку `polymarket[]` схеми desk_day/v1. `title` — тимчасово
англійське питання ринку (обрізане до 90 символів); рутина замінює його короткою
назвою українською. Оригінал — у `question`.

Запуск: python3 scripts/polymarket.py
"""
import json, os, re, sys, urllib.parse
from datetime import datetime, timezone

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from desk_common import DATA, get_json, iso, now_ts, short_err, write_json

OUT = os.path.join(DATA, "polymarket.json")
WEAK_USD = 100_000
MAX_OUT = 8
MIN_HOURS_LEFT = 36        # ринки, що закриваються за добу, майже нічого не кажуть
MAX_DAYS_LEFT = 400

# (запит, тема, як обирати ринок, ліміт на тему)
QUERIES = [
    ("fed decision", "fed", "max", 2),
    ("bitcoin price", "btc_price", "half", 3),
    ("bitcoin above", "btc_price", "half", 3),
    ("ethereum price", "eth_price", "half", 1),
    ("us recession", "macro", "max", 2),
    ("inflation us", "macro", "max", 2),
    ("crypto market structure", "crypto_policy", "max", 1),
    ("bitcoin reserve", "crypto_policy", "max", 1),
]
TOPIC_CAP = {"fed": 2, "btc_price": 3, "eth_price": 1, "macro": 2, "crypto_policy": 1, "other": 1}
REQUIRE = {  # слова, без яких подія не належить до теми (пошук Gamma широкий)
    "fed": r"\bfed\b|fomc|interest rate",
    "btc_price": r"bitcoin|\bbtc\b",
    "eth_price": r"ethereum|\beth\b",
    "macro": r"recession|inflation|cpi|gdp|unemployment",
    "crypto_policy": r"crypto|bitcoin|stablecoin",
}
EXCLUDE = r"japan|china|uk |u\.k\.|brazil|canada|euro|turkey|india|argentina|satoshi|dissent"


def parse_list(v):
    if isinstance(v, list):
        return v
    try:
        return json.loads(v or "[]")
    except Exception:
        return []


def to_ts(s):
    if not s:
        return None
    try:
        return int(datetime.fromisoformat(s.replace("Z", "+00:00")).timestamp())
    except Exception:
        return None


def market_prob(m):
    prices = parse_list(m.get("outcomePrices"))
    outs = parse_list(m.get("outcomes"))
    if not prices:
        return None, None
    try:
        p = float(prices[0])
    except Exception:
        return None, None
    return p, (outs[0] if outs else "Yes")


def pick_market(ev, how):
    ms = []
    for m in ev.get("markets") or []:
        if m.get("closed") or m.get("active") is False:
            continue
        p, outcome = market_prob(m)
        if p is None:
            continue
        ms.append((m, p, outcome))
    if not ms:
        return None
    if len(ms) == 1:
        return ms[0]
    if how == "half":
        return min(ms, key=lambda x: abs(x[1] - 0.5))
    return max(ms, key=lambda x: x[1])


def fetch_topic(q, topic, how):
    url = ("https://gamma-api.polymarket.com/public-search?"
           + urllib.parse.urlencode({"q": q, "events_status": "active", "limit_per_type": 10}))
    d = get_json(url, timeout=40)
    now = now_ts()
    out = []
    for ev in d.get("events") or []:
        if ev.get("closed") or ev.get("archived"):
            continue
        title = (ev.get("title") or "")
        if not re.search(REQUIRE[topic], title, re.I) or re.search(EXCLUDE, title, re.I):
            continue
        end = to_ts(ev.get("endDate"))
        if not end or end - now < MIN_HOURS_LEFT * 3600 or end - now > MAX_DAYS_LEFT * 86400:
            continue
        pick = pick_market(ev, how)
        if not pick:
            continue
        m, p, outcome = pick
        slug = (ev.get("slug") or "").lower()
        if not re.match(r"^[a-z0-9-]{3,120}$", slug):
            continue
        q_text = m.get("question") or title
        group = m.get("groupItemTitle")
        # обсяг саме обраного ринку (страйку), а не всієї події: тонкий страйк у великій події — слабкий сигнал
        try:
            vol = float(m.get("volumeNum") or m.get("volume") or 0)
        except (TypeError, ValueError):
            vol = 0.0
        try:
            ev_vol = float(ev.get("volume") or 0)
        except (TypeError, ValueError):
            ev_vol = 0.0
        chg = m.get("oneDayPriceChange")
        m_end = to_ts(m.get("endDate")) or end
        out.append({
            "slug": slug,
            "url": f"https://polymarket.com/event/{slug}",
            "title": q_text[:90],
            "question": q_text[:280],
            "event_title": title[:200],
            "option": group,
            "outcome": str(outcome)[:40],
            "prob": round(min(1, max(0, p)), 4),
            "prob_chg_24h": round(max(-1, min(1, float(chg))), 4) if chg is not None else None,
            "volume_usd": round(vol),
            "event_volume_usd": round(ev_vol),
            "volume_24h_usd": round(float(m.get("volume24hr") or ev.get("volume24hr") or 0)),
            "end_date": datetime.fromtimestamp(m_end, timezone.utc).strftime("%Y-%m-%d"),
            "weak": vol < WEAK_USD,
            "topic": topic,
            "note": None,
        })
    return out


def main():
    errors, cands = [], []
    for q, topic, how, _ in QUERIES:
        try:
            cands += fetch_topic(q, topic, how)
        except Exception as e:
            errors.append(f"{q}: {short_err(e)}")
    # без дублів (одна подія може знайтись кількома запитами)
    uniq = {}
    for c in cands:
        if c["slug"] not in uniq or c["volume_usd"] > uniq[c["slug"]]["volume_usd"]:
            uniq[c["slug"]] = c
    ranked = sorted(uniq.values(), key=lambda c: (-c["volume_24h_usd"], -c["volume_usd"]))
    chosen, per = [], {}
    for c in ranked:
        if per.get(c["topic"], 0) >= TOPIC_CAP.get(c["topic"], 1):
            continue
        per[c["topic"]] = per.get(c["topic"], 0) + 1
        chosen.append(c)
        if len(chosen) >= MAX_OUT:
            break
    # порядок для табло: ФРС → макро → BTC → ETH → політика
    order = {"fed": 0, "macro": 1, "btc_price": 2, "eth_price": 3, "crypto_policy": 4, "other": 5}
    chosen.sort(key=lambda c: (order[c["topic"]], -c["volume_usd"]))
    out = {"schema": "polymarket/v1", "generated_at": iso(now_ts()), "ok": bool(chosen),
           "source": "polymarket gamma public-search", "weak_below_usd": WEAK_USD,
           "markets": chosen, "candidates_n": len(uniq), "errors": errors}
    if not chosen and not errors:
        errors.append("жодного ринку не пройшло фільтри")
    write_json(OUT, out)
    print(f"polymarket.json: {len(chosen)} ринків з {len(uniq)} кандидатів; помилки: {errors}")
    for c in chosen:
        print(f"  [{c['topic']}] {c['prob']:.2f} {'(слабкий) ' if c['weak'] else ''}{c['title']}")


if __name__ == "__main__":
    main()
