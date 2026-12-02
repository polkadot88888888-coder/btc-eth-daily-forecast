#!/usr/bin/env python3
"""Драбина опціонних експірацій Deribit (BTC, ETH) → data/options_ladder.json.

Usage:
    python3 scripts/options_ladder.py            # BTC і ETH, до 40 днів
    python3 scripts/options_ladder.py --days 30  # інший горизонт

Що в файлі (по кожній монеті, по кожній експірації до ~40 днів, плюс найближча
місячна, навіть якщо вона далі):
    code, expiry_utc, kind (daily|weekly|monthly|quarterly), dte (дробово, дні),
    atm_iv (mark_iv біля ATM, %, інтерполяція між двома страйками навколо форварда),
    em_usd / em_pct (очікуваний хід 1σ до експірації: spot × IV × √(dte/365)),
    range_1s [низ, верх], max_pain, max_pain_sigma, pc_ratio (OI путів / OI коллів),
    top_calls / top_puts (топ-3 страйки за OI), oi_share_pct, atm_spread_pct,
    events_inside (події від «зараз» до 08:00 UTC експірації), has_high_event,
    strikes (страйки, що реально є на Deribit у межах ±3σ: рутина бере страйки ЛИШЕ звідси),
    far (true — додаткова дальня місячна/квартальна за горизонтом, для дальніх ніг O1/O3).
Плюс ще FAR_MONTHLIES (2) наступні місячні/квартальні з позначкою far.
Якщо вбудований календар подій закінчується раніше за найдальшу серію драбини — events_warning у файлі;
рядки, пізніші за останню відому подію, мають events_complete: false (події в них неповні).

Події: спершу data/macro.json → ключ `events` (якщо колись з'явиться), інакше вбудований список нижче
(BUILTIN_EVENTS, до березня 2027; лютий–березень — попередні дати tentative) плюс data/events.json, куди
рутина дописує звірені дати ({"events": [{"utc": "2027-02-05T13:30:00Z", "name": "NFP (…)", "tier": "high",
"source": "bls.gov"}]}). Серія, пізніша за останню відому подію, має events_complete: false — і всі скрипти
(claude_desk, desk_prep, desk_assemble) вважають, що в ній Є подія високого рівня.

Тільки публічний API Deribit (get_book_summary_by_currency, get_instruments,
get_index_price), без ключів. Якщо монета не відповіла — її блок = null, причина в errors.
Навчальна аналітика, не фінпорада.
"""
import math
import os
import sys
from datetime import datetime, timedelta, timezone

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from desk_common import DATA, get_json, iso, read_json, short_err, write_json  # noqa: E402

API = "https://www.deribit.com/api/v2/public/"
MONTHS = ["JAN", "FEB", "MAR", "APR", "MAY", "JUN",
          "JUL", "AUG", "SEP", "OCT", "NOV", "DEC"]
MAX_DAYS = 40
FAR_MONTHLIES = 2      # ще 2 місячні/квартальні за горизонтом (дальня нога діагоналей O1/O3: 30–90 днів)
STRIKE_SIGMAS = 3.0    # список страйків біля ATM: ±3σ (крила кондорів) до експірації (рутина бере страйки лише звідси)
OUT = os.path.join(DATA, "options_ladder.json")

# Час у UTC. Грудень/січень: ET = UTC−5, тож 08:30 ET = 13:30 UTC, 14:00 ET = 19:00 UTC.
# Перевірено 2026-12-02 за bls.gov/schedule/news_release/{empsit,ppi}.htm і
# federalreserve.gov/monetarypolicy/fomccalendars.htm. NFP за листопад — 04.12 (не 08.12).
_BLS = "builtin: bls.gov/schedule (перевірено 2026-12-02)"
_FED = "builtin: federalreserve.gov FOMC calendar (перевірено 2026-12-01)"
_TENT = "builtin: попередня дата за типовим графіком, НЕ звірено — звірити й записати в data/events.json"
BUILTIN_EVENTS = [
    {"utc": "2026-12-04T13:30:00Z", "name": "NFP (зайнятість, листопад)", "tier": "high", "source": _BLS},
    {"utc": "2026-12-09T19:00:00Z", "name": "ФРС: рішення по ставці + прогнози (SEP)", "tier": "high", "source": _FED},
    {"utc": "2026-12-10T13:30:00Z", "name": "CPI (інфляція, листопад)", "tier": "high", "source": _BLS},
    {"utc": "2026-12-15T13:30:00Z", "name": "PPI (листопад)", "tier": "medium", "source": _BLS},
    {"utc": "2027-01-08T13:30:00Z", "name": "NFP (зайнятість, грудень)", "tier": "high", "source": _BLS},
    {"utc": "2027-01-13T13:30:00Z", "name": "CPI (інфляція, грудень)", "tier": "high", "source": _BLS},
    {"utc": "2027-01-14T13:30:00Z", "name": "PPI (грудень)", "tier": "medium", "source": _BLS},
    {"utc": "2027-01-27T19:00:00Z", "name": "ФРС: рішення по ставці", "tier": "high",
     "source": _FED + "; дата попередня до підтвердження на грудневому засіданні"},
    # Лютий–березень 2027: дати ПОПЕРЕДНІ (типовий графік BLS/ФРС), tentative: true. Краще зайва «подія»
    # (продаж премії крізь неї заборонено), ніж мовчазна дірка в календарі. Рутина звіряє й пише точні
    # дати в data/events.json (той має пріоритет над вбудованим списком для тієї самої назви місяця).
    {"utc": "2027-02-05T13:30:00Z", "name": "NFP (зайнятість, січень)", "tier": "high", "tentative": True, "source": _TENT},
    {"utc": "2027-02-10T13:30:00Z", "name": "CPI (інфляція, січень)", "tier": "high", "tentative": True, "source": _TENT},
    {"utc": "2027-02-11T13:30:00Z", "name": "PPI (січень)", "tier": "medium", "tentative": True, "source": _TENT},
    {"utc": "2027-03-05T13:30:00Z", "name": "NFP (зайнятість, лютий)", "tier": "high", "tentative": True, "source": _TENT},
    {"utc": "2027-03-10T13:30:00Z", "name": "CPI (інфляція, лютий)", "tier": "high", "tentative": True, "source": _TENT},
    {"utc": "2027-03-11T13:30:00Z", "name": "PPI (лютий)", "tier": "medium", "tentative": True, "source": _TENT},
    {"utc": "2027-03-17T18:00:00Z", "name": "ФРС: рішення по ставці + прогнози (SEP)", "tier": "high", "tentative": True,
     "source": _TENT},
]
EVENTS_FILE = os.path.join(DATA, "events.json")   # рутина може дописувати звірені дати (scripts/ не міняє)
# Скільки днів наперед вбудований календар має покривати; інакше — попередження «календар вичерпано».
EVENTS_HORIZON_DAYS = 40
EVENTS_NOTE = ("PCE, JOLTS, виступи голови ФРС у вбудований список не внесено (дати не звірено). "
               "Рутина звіряє дати подій щоразу (bls.gov, federalreserve.gov).")


# ─── час / коди ──────────────────────────────────────────────────────────
def code_to_dt(code):
    """30OCT26 → datetime 08:00 UTC (так Deribit експірує опціони)."""
    try:
        d, mon, yy = int(code[:-5]), code[-5:-2], int(code[-2:])
        return datetime(2000 + yy, MONTHS.index(mon) + 1, d, 8, 0, tzinfo=timezone.utc)
    except (ValueError, IndexError):
        return None


def dt_to_code(dt):
    return f"{dt.day}{MONTHS[dt.month - 1]}{dt.strftime('%y')}"


def norm_expiry(s):
    """'2026-12-11' | '11DEC26' | '11dec26' → '11DEC26'."""
    s = str(s).strip().upper()
    if len(s) == 10 and s[4] == "-":
        return dt_to_code(datetime.strptime(s, "%Y-%m-%d"))
    dt = code_to_dt(s)
    if dt is None:
        raise ValueError(f"не розумію дату експірації: {s!r} (треба 2026-12-11 або 11DEC26)")
    return dt_to_code(dt)   # '05DEC26' → '5DEC26': Deribit знає лише код без нуля попереду


def _last_friday(y, m):
    d = (datetime(y + (m == 12), m % 12 + 1, 1) - timedelta(days=1))
    while d.weekday() != 4:
        d -= timedelta(days=1)
    return d.date()


def expiry_kind(dt):
    d = dt.date()
    if d == _last_friday(d.year, d.month):
        return "quarterly" if d.month in (3, 6, 9, 12) else "monthly"
    return "weekly" if d.weekday() == 4 else "daily"


def parse_instrument(name):
    """BTC-25DEC26-60000-C → ('25DEC26', 60000.0, 'C')."""
    p = name.split("-")
    if len(p) != 4:
        return None
    try:
        return p[1], float(p[2]), p[3]
    except ValueError:
        return None


# ─── події ───────────────────────────────────────────────────────────────
def _norm_events(evs, default_src):
    out = []
    for e in evs if isinstance(evs, list) else []:
        if not isinstance(e, dict):
            continue
        utc = e.get("utc") or e.get("datetime_utc") or (
            f"{e['date']}T{e.get('time_utc', '12:00')}:00Z" if e.get("date") else None)
        try:
            datetime.strptime(str(utc), "%Y-%m-%dT%H:%M:%SZ")
        except ValueError:
            continue
        if e.get("name"):
            out.append({"utc": utc, "name": e["name"], "tier": e.get("tier", "high"),
                        "source": e.get("source", default_src)})
    return out


def _month_key(e):
    """Ключ «та сама подія того самого місяця»: NFP/CPI/PPI/ФРС + YYYY-MM."""
    n = str(e.get("name", "")).upper()
    kind = next((k for k in ("NFP", "CPI", "PPI", "ФРС") if k in n), n[:20])
    return kind, e["utc"][:7]


def load_events():
    """(список подій, джерело). macro.json:events має пріоритет, якщо там є список. Інакше вбудований
    список + data/events.json (рутина пише туди звірені дати; запис того самого виду й місяця замінює
    попередню вбудовану дату)."""
    m = read_json(os.path.join(DATA, "macro.json"), {}) or {}
    out = _norm_events(m.get("events") or (m.get("data") or {}).get("events"), "data/macro.json")
    if out:
        return out, "data/macro.json:events"
    extra = _norm_events((read_json(EVENTS_FILE, {}) or {}).get("events"), "data/events.json")
    if not extra:
        return BUILTIN_EVENTS, "builtin"
    keys = {_month_key(e) for e in extra}
    merged = [e for e in BUILTIN_EVENTS if _month_key(e) not in keys] + extra
    return sorted(merged, key=lambda e: e["utc"]), "builtin+data/events.json"


def _ev_dt(e):
    return datetime.strptime(e["utc"], "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)


def events_coverage_warning(events, now, horizon_days=EVENTS_HORIZON_DAYS):
    """Рядок-попередження, якщо календар подій закінчується раніше за now + horizon_days.
    Інакше None. Без цього після останньої вбудованої дати events_inside мовчки порожні,
    і ворота «без подій до експірації» пропускають ФРС/CPI."""
    last = max((_ev_dt(e) for e in events), default=None)
    if last is None or last < now + timedelta(days=horizon_days):
        till = last.strftime("%Y-%m-%d") if last else "—"
        return (f"календар подій вичерпано: остання відома подія {till}, а драбина дивиться на "
                f"{horizon_days} днів уперед. Серії після цієї дати вважаються такими, що МАЮТЬ подію "
                f"(events_complete: false → продаж премії заборонено). Звірити дати (bls.gov/schedule, "
                f"federalreserve.gov) і дописати в data/events.json.")
    return None


def mark_events_complete(ladder, events):
    """events_complete: false, якщо експірація пізніша за останню відому подію календаря — тоді events_inside
    неповні (бракує наступних NFP/CPI/ФРС), і «без подій» для цієї серії не можна вважати правдою."""
    last = max((_ev_dt(e) for e in events), default=None)
    for r in ladder:
        t = code_to_dt(r.get("code", ""))
        r["events_complete"] = bool(last and t and t <= last)
    return ladder


def events_between(events, start, end):
    return [dict(e) for e in events if start <= _ev_dt(e) < end]


# ─── розрахунок однієї експірації ───────────────────────────────────────
def max_pain(calls, puts):
    strikes = sorted(set(calls) | set(puts))
    if not strikes or (sum(calls.values()) + sum(puts.values())) <= 0:
        return None   # нова серія без OI: «найменший страйк» був би безглуздим числом

    def pay(s):
        return (sum(oi * max(0.0, s - k) for k, oi in calls.items())
                + sum(oi * max(0.0, k - s) for k, oi in puts.items()))
    return min(strikes, key=pay)


def atm_iv(ivs, fwd):
    """ivs: {strike: iv%} (середнє колл/пут). Лінійна інтерполяція навколо форварда."""
    if not ivs or not fwd:
        return None
    ks = sorted(ivs)
    lo = [k for k in ks if k <= fwd]
    hi = [k for k in ks if k >= fwd]
    if lo and hi:
        k1, k2 = lo[-1], hi[0]
        if k1 == k2:
            return ivs[k1]
        w = (fwd - k1) / (k2 - k1)
        return ivs[k1] * (1 - w) + ivs[k2] * w
    return ivs[min(ks, key=lambda k: abs(k - fwd))]


def strikes_near(strikes, spot, em, sigmas=STRIKE_SIGMAS, cap=30):
    """Страйки, що реально існують на Deribit, у межах spot ± sigmas·em (мін. 4 найближчі)."""
    ks = sorted(strikes)
    if not ks or not spot:
        return []
    if em:
        inside = [k for k in ks if abs(k - spot) <= sigmas * em]
    else:
        inside = []
    if len(inside) < 4:
        inside = sorted(sorted(ks, key=lambda k: abs(k - spot))[:4])
    if len(inside) > cap:
        inside = sorted(sorted(inside, key=lambda k: abs(k - spot))[:cap])
    return [int(k) if float(k).is_integer() else k for k in inside]


def summarize_expiry(code, rows, spot, now, events, total_oi, far=False):
    exp = code_to_dt(code)
    calls, puts, iv_c, iv_p, spreads, fwds = {}, {}, {}, {}, {}, []
    for r in rows:
        _, k, opt = parse_instrument(r["instrument_name"])
        oi = r.get("open_interest") or 0
        (calls if opt == "C" else puts)[k] = (calls if opt == "C" else puts).get(k, 0) + oi
        if r.get("mark_iv"):
            (iv_c if opt == "C" else iv_p)[k] = r["mark_iv"]
        if r.get("underlying_price"):
            fwds.append(r["underlying_price"])
        b, a, m = r.get("bid_price"), r.get("ask_price"), r.get("mark_price")
        if b and a and m:
            spreads.setdefault(k, []).append((a - b) / m * 100)
    fwd = sorted(fwds)[len(fwds) // 2] if fwds else spot
    ivs = {k: (iv_c.get(k, 0) + iv_p.get(k, 0)) / ((k in iv_c) + (k in iv_p))
           for k in set(iv_c) | set(iv_p)}
    iv = atm_iv(ivs, fwd)
    dte = max(0.0, (exp - now).total_seconds() / 86400)
    em = spot * iv / 100 * math.sqrt(dte / 365) if (spot and iv and dte) else None
    mp = max_pain(calls, puts)
    call_oi, put_oi = sum(calls.values()), sum(puts.values())
    k_atm = min(spreads, key=lambda k: abs(k - fwd)) if spreads and fwd else None
    inside = events_between(events, now, exp)
    return {
        "code": code,
        "expiry_utc": iso(exp.timestamp()),
        "kind": expiry_kind(exp),
        "dte": round(dte, 2),
        "forward": round(fwd, 2) if fwd else None,
        "atm_iv": round(iv, 1) if iv else None,
        "em_usd": round(em) if em else None,
        "em_pct": round(em / spot * 100, 2) if em else None,
        "range_1s": [round(spot - em), round(spot + em)] if em else None,
        "max_pain": mp,
        "max_pain_sigma": round((mp - spot) / em, 2) if (em and mp) else None,
        "pc_ratio": round(put_oi / call_oi, 2) if call_oi else None,
        "call_oi": round(call_oi, 1),
        "put_oi": round(put_oi, 1),
        "oi_share_pct": round((call_oi + put_oi) / total_oi * 100, 1) if total_oi else None,
        "oi_usd": round((call_oi + put_oi) * spot) if spot else None,
        "top_calls": [{"strike": k, "oi": round(v, 1)}
                      for k, v in sorted(calls.items(), key=lambda x: -x[1])[:3]],
        "top_puts": [{"strike": k, "oi": round(v, 1)}
                     for k, v in sorted(puts.items(), key=lambda x: -x[1])[:3]],
        "atm_spread_pct": (round(sum(spreads[k_atm]) / len(spreads[k_atm]), 1)
                           if k_atm is not None else None),
        "strikes_n": len(set(calls) | set(puts)),
        "strikes": strikes_near(set(calls) | set(puts), spot, em),
        "far": far,
        "events_inside": inside,
        "has_high_event": any(e.get("tier") == "high" for e in inside),
    }


def build_ladder(currency, rows, spot, now, events, max_days=MAX_DAYS, active_codes=None):
    """Чиста функція (без мережі): рядки книги → список експірацій."""
    by_code = {}
    for r in rows:
        p = parse_instrument(r.get("instrument_name", ""))
        if p and (active_codes is None or p[0] in active_codes):
            by_code.setdefault(p[0], []).append(r)
    total_oi = sum(r.get("open_interest") or 0 for r in rows)
    future = sorted((c for c in by_code if code_to_dt(c) and code_to_dt(c) > now), key=code_to_dt)
    pick = [c for c in future if (code_to_dt(c) - now).total_seconds() <= max_days * 86400]
    # найближча місячна/квартальна — завжди, навіть якщо далі горизонту,
    # плюс ще FAR_MONTHLIES наступних (позначка far): для дальньої ноги діагоналей і календарів
    monthlies = [c for c in future if expiry_kind(code_to_dt(c)) in ("monthly", "quarterly")]
    far = set()
    if monthlies and monthlies[0] not in pick:
        pick.append(monthlies[0])
    for c in [m for m in monthlies if m not in pick][:FAR_MONTHLIES]:
        pick.append(c)
        far.add(c)
    return [summarize_expiry(c, by_code[c], spot, now, events, total_oi, far=c in far) for c in pick]


# ─── мережа ──────────────────────────────────────────────────────────────
def fetch_currency(currency):
    rows = get_json(API + f"get_book_summary_by_currency?currency={currency}&kind=option",
                    timeout=60)["result"]
    inst = get_json(API + f"get_instruments?currency={currency}&kind=option&expired=false",
                    timeout=60)["result"]
    spot = get_json(API + f"get_index_price?index_name={currency.lower()}_usd")["result"]["index_price"]
    active = {parse_instrument(i["instrument_name"])[0] for i in inst
              if i.get("is_active") and parse_instrument(i["instrument_name"])}
    return rows, spot, active


def main():
    max_days = MAX_DAYS
    if "--days" in sys.argv:
        max_days = float(sys.argv[sys.argv.index("--days") + 1])
    now = datetime.now(timezone.utc)
    events, ev_src = load_events()
    out = {"generated_at": iso(now.timestamp()), "source": "deribit public API",
           "max_days": max_days, "events_source": ev_src, "events_note": EVENTS_NOTE,
           "note": "Навчальна аналітика, не фінпорада. em = spot × ATM IV × √(dte/365), 1σ.",
           "assets": {}, "errors": {}}
    ok = False
    for cur in ("BTC", "ETH"):
        try:
            rows, spot, active = fetch_currency(cur)
            ladder = build_ladder(cur, rows, spot, now, events, max_days, active)
            mark_events_complete(ladder, events)
            out["assets"][cur] = {"spot": round(spot, 2), "expiries": ladder}
            ok = True
            print(f"=== {cur} · spot ${spot:,.0f} · {len(ladder)} експірацій ===")
            for e in ladder:
                ev = ", ".join(x["name"].split(" (")[0] for x in e["events_inside"]) or "—"
                print(f"  {e['code']:>8} {e['kind']:<9} DTE {e['dte']:>5.2f}  IV {e['atm_iv']}  "
                      f"±${e['em_usd'] or 0:,} ({e['em_pct']}%)  MP {e['max_pain'] or 0:,.0f}  "
                      f"P/C {e['pc_ratio']}  події: {ev}{'' if e.get('events_complete') else ' + ? (календар не покриває)'}")
        except Exception as e:  # noqa: BLE001 — одна монета не валить іншу
            out["assets"][cur] = None
            out["errors"][cur] = short_err(e)
            print(f"{cur}: помилка {short_err(e)}")
    # горизонт попередження = найдальша серія драбини (дальні місячні 60–90 днів), а не лише 40 днів
    far_days = max([e["dte"] for a in out["assets"].values() if a for e in a["expiries"] if isinstance(e.get("dte"), (int, float))]
                   + [EVENTS_HORIZON_DAYS])
    warn = events_coverage_warning(events, now, horizon_days=int(math.ceil(far_days)))
    if warn:
        out["events_warning"] = warn
        print("! " + warn)
    write_json(OUT, out)
    print(f"→ {os.path.relpath(OUT)}")
    sys.exit(0 if ok else 2)


if __name__ == "__main__":
    main()
