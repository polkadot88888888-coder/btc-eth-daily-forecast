#!/usr/bin/env python3
"""Табло v3 BTC/ETH (специфікація: docs/board-v3-spec.md; усе, що там не змінено, — як docs/board-v2-spec.md).

Макет: ліве бічне меню (ПК ≥ 1100 px), іконкова рейка (768–1099 px), нижня панель з 5 кнопок і «Ще» (телефон).
Порядок розділів: Сьогодні (ціни, вердикт, «Найкращі сетапи дня» — якорі до розбору, KPI) → Сетапи (повні
розбори: вертикальна позиція для лінійних, драбина страйків + P&L на експірацію для опціонів) → Методи (4 картки
Savage / DOUBLETOP / S13 / Claude з розгортанням + порівняння) → Опціони (драбина експірацій, стіни OI) → Ніч → CME
→ Polymarket → Рівні → Прогнози → Статистика → 500$ → 5M (папір) → Фон.

Дані:
  data/desk/<YYYY-MM-DD>.json (desk_day/v3; v1 читається з обмеженнями), portfolio.json, stats.json, methods.json;
  data/options_ladder.json (драбина, поки денного файлу немає), reports/*.md, journal.md, data/*.json, живі ціни Deribit.
Кожен блок необов'язковий: якщо даних немає, блок показує тиху заглушку, а збірка не падає.

Запуск:
  python3 scripts/build_site.py              # лише реальні дані (так збирає GitHub Actions)
  python3 scripts/build_site.py --sample     # превʼю з прикладових даних data/desk/_sample/ (без мережі)
  python3 scripts/build_site.py --offline    # реальні файли, але без запитів до Deribit
  --out <файл>                                # куди писати (за замовчуванням site/index.html)
Зовнішніх залежностей немає (графіки — власний SVG); моно-шрифт з Google Fonts.
Навчальна аналітика, не фінансова порада. Табло угод не відкриває.
"""
import argparse
import glob
import html
import json
import math
import os
import random
import re
import subprocess
import sys
import time
import traceback
import urllib.request
from datetime import datetime, timedelta, timezone

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
REPO = "https://github.com/polkadot88888888-coder/btc-eth-daily-forecast"


def _git_tracked():
    """Файли, які відстежує git: посилання на плейбук показуємо лише для них (вада v2 №7)."""
    try:
        out = subprocess.run(["git", "-C", ROOT, "ls-files", "research", "docs"], capture_output=True,
                             text=True, timeout=10)
        return set(out.stdout.split()) if out.returncode == 0 else set()
    except (OSError, subprocess.SubprocessError):
        return set()


GIT_TRACKED = _git_tracked()
DBT = "https://www.deribit.com/api/v2/public/"
DESK = os.path.join(ROOT, "data", "desk")
NB = "\u202f"
MINUS = "\u2212"
PENDING = "Дані з'являться після ранкового запуску"


# ============================================================ дані v1 (запасні джерела)

def latest_report():
    files = glob.glob(os.path.join(ROOT, "reports", "*.md"))
    if not files:
        return None, ""
    def k(p):
        m = re.match(r"(\d{4}-\d{2}-\d{2})", os.path.basename(p))
        return (m.group(1) if m else "0", os.path.basename(p))
    best = max(files, key=k)
    with open(best, encoding="utf-8") as f:
        return os.path.basename(best), f.read()


def all_dates():
    return sorted({os.path.basename(p)[:-3]
                   for p in glob.glob(os.path.join(ROOT, "reports", "*.md"))},
                  reverse=True)


def extract_card(md):
    m = re.search(r"<!--\s*CARD\s*(\{.*?\})\s*CARD\s*-->", md, re.S)
    if not m:
        return {}, md
    body = md[:m.start()] + md[m.end():]
    try:
        return json.loads(m.group(1)), body
    except Exception:
        return {}, body


def lvl_num(s):
    if isinstance(s, (int, float)):
        return float(s)
    s = str(s).lower().replace("$", "").replace(" ", "").replace(",", "")
    mult = 1
    if s.endswith("k") or s.endswith("к"):
        mult, s = 1000, s[:-1]
    try:
        return float(s) * mult
    except ValueError:
        return None


def parse_levels(md):
    def grab(coin):
        m = re.search(rf"Уровни\s+{coin}.*?поддержк\w*[:\s]*([^\n]*?)"
                      rf"сопротивлен\w*[:\s]*([^\n]*)", md, re.I)
        if not m:
            return [], []
        s = [x.strip(" .") for x in m.group(1).split("/") if x.strip()][:3]
        r = [x.strip(" .") for x in m.group(2).split("/") if x.strip()][:3]
        return s, r
    bs, br = grab("BTC"); es, er = grab("ETH")
    return {"btc_sup": bs, "btc_res": br, "eth_sup": es, "eth_res": er}


def parse_journal():
    path = os.path.join(ROOT, "journal.md")
    brier = {"count": "—", "score": "—"}
    opens, closed = [], []
    if not os.path.exists(path):
        return brier, opens, closed
    with open(path, encoding="utf-8") as f:
        text = f.read()
    m = re.search(r"Сводный Брайер-скор.*?\n\|.*?\|\n\|[-| ]+\|\n\|(.+?)\|\n", text, re.S)
    if m:
        c = [x.strip() for x in m.group(1).split("|")]
        if len(c) >= 2:
            brier = {"count": c[0], "score": c[1]}
    seg = re.search(r"## Открытые прогнозы(.+?)\n---", text, re.S)
    if seg:
        for line in seg.group(1).splitlines():
            if not line.strip().startswith("|"):
                continue
            c = [x.strip() for x in line.strip().strip("|").split("|")]
            if len(c) < 5 or c[0] in ("№", "") or set(c[0]) <= {"-"}:
                continue
            try:
                opens.append({"n": c[0], "text": c[1], "deadline": c[3], "p": float(c[4])})
            except ValueError:
                pass
    seg = re.search(r"## Закрытые прогнозы(.+)", text, re.S)
    if seg:
        for line in seg.group(1).splitlines():
            if not line.strip().startswith("|"):
                continue
            c = [x.strip() for x in line.strip().strip("|").split("|")]
            if len(c) < 7 or c[0] in ("№", "") or set(c[0]) <= {"-"}:
                continue
            if c[5] in ("1", "0"):
                try:
                    closed.append((int(c[5]), float(c[6])))
                except ValueError:
                    closed.append((int(c[5]), None))
    return brier, opens, closed


def load_json(name):
    p = os.path.join(ROOT, "data", name)
    try:
        with open(p, encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return {}


def read_json(path):
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return None


def live_prices():
    out = {}
    for sym, k in (("BTC-PERPETUAL", "BTC"), ("ETH-PERPETUAL", "ETH")):
        try:
            req = urllib.request.Request(DBT + "ticker?instrument_name=" + sym,
                                         headers={"User-Agent": "site/1.0"})
            r = json.load(urllib.request.urlopen(req, timeout=20))["result"]
            out[k] = {"price": r.get("index_price") or r.get("mark_price"),
                      "chg": r.get("price_change") if r.get("price_change") is not None
                      else (r.get("stats") or {}).get("price_change")}
        except Exception:
            out[k] = None
    return out


def candles(sym, hours=168):
    try:
        now = int(time.time() * 1000)
        start = now - hours * 3600 * 1000
        url = (DBT + f"get_tradingview_chart_data?instrument_name={sym}-PERPETUAL"
               f"&resolution=60&start_timestamp={start}&end_timestamp={now}")
        req = urllib.request.Request(url, headers={"User-Agent": "site/1.0"})
        r = json.load(urllib.request.urlopen(req, timeout=25))["result"]
        return [c for c in r.get("close", []) if c]
    except Exception:
        return []


def synth_candles(sym, end, n=168):
    """Лише для --sample: детермінована «прогулянка», що закінчується на end."""
    rnd = random.Random("sample-" + sym)
    walk = [0.0]
    for _ in range(n - 1):
        walk.append(walk[-1] + rnd.gauss(-0.0002, 0.0042))
    return [end * math.exp(v - walk[-1]) for v in walk]


# ============================================================ дані v2 (data/desk)

DAY_RE = re.compile(r"^(\d{4}-\d{2}-\d{2})\.json$")


def load_desk(desk_dir, sample, today):
    """Останній денний файл з датою ≤ сьогодні + portfolio/stats/methods. Нічого не кидає."""
    out = {"day": None, "day_file": None, "portfolio": None, "stats": None,
           "methods": None, "skipped": []}
    try:
        names = sorted(f for f in os.listdir(desk_dir) if DAY_RE.match(f))
    except OSError:
        names = []
    for fn in reversed(names):
        d = DAY_RE.match(fn).group(1)
        if not sample and d > today:
            continue
        j = read_json(os.path.join(desk_dir, fn))
        if not isinstance(j, dict) or not str(j.get("schema", "")).startswith("desk_day/"):
            out["skipped"].append(fn)
            continue
        if j.get("sample") and not sample:
            out["skipped"].append(fn)
            continue
        out["day"], out["day_file"] = j, fn
        break
    for key, fn, prefix in (("portfolio", "portfolio.json", "desk_portfolio/"),
                            ("stats", "stats.json", "desk_stats/"),
                            ("methods", "methods.json", "desk_methods/")):
        j = read_json(os.path.join(desk_dir, fn))
        if j is None and key == "methods" and desk_dir != DESK:
            j = read_json(os.path.join(DESK, fn))
        if not isinstance(j, dict) or not str(j.get("schema", "")).startswith(prefix):
            continue
        if j.get("sample") and not sample:
            continue
        if key in ("portfolio", "stats"):
            errs = schema_check(j)
            if errs:
                # невалідний файл не показуємо: блок отримує заглушку (вада v2 №19)
                out[key + "_invalid"] = errs[:5]
                continue
        out[key] = j
    return out


def schema_check(j):
    """Перевірка схеми portfolio.json / stats.json тим самим валідатором, що й у CI. None — перевірку не вдалося
    виконати (тоді блок показуємо, а в консоль збірки пишемо попередження)."""
    try:
        sys.path.insert(0, os.path.join(ROOT, "scripts"))
        import validate_desk as vd  # noqa: WPS433 — локальний модуль репозиторію
    except Exception as e:  # noqa: BLE001
        WARNINGS.append(f"перевірка схеми недоступна: {e}")
        return None
    body = {k: v for k, v in j.items() if k not in ("sample", "sample_note")}
    fn = vd.SCHEMA_BY_TAG.get(body.get("schema"))
    if not fn:
        return [f"невідома схема {body.get('schema')!r}"]
    try:
        return vd.schema_errors(body, fn)
    except Exception as e:  # noqa: BLE001
        WARNINGS.append(f"перевірка схеми {body.get('schema')} не виконалась: {type(e).__name__}: {e}")
        return None


def day_v3(day):
    """Денний файл → (setups[], picks[]) у форматі v3. Файл v1 (до переходу рутини на v3) перетворюємо на
    лінійні сетапи з його picks, щоб табло не порожніло."""
    if not isinstance(day, dict):
        return [], []
    if day.get("schema") == "desk_day/v3":
        return [s for s in lst(day.get("setups")) if isinstance(s, dict) and s.get("id")], \
            [p for p in lst(day.get("picks")) if isinstance(p, dict)]
    setups, picks = [], []
    for i, p in enumerate(x for x in lst(day.get("picks")) if isinstance(x, dict)):
        m = p.get("method", "")
        sid = re.sub(r"[^a-z0-9-]", "", f'{MCLS.get(m, "x")}-{str(p.get("setup_id", i)).lower()}-{str(p.get("asset", "")).lower()}')[:40]
        setups.append({"id": sid, "method": m, "type": "linear", "code": p.get("setup_id"), "title": p.get("title", ""),
                       "asset": p.get("asset", "BTC"), "status": p.get("status", "watch"), "grade": p.get("grade"),
                       "why": p.get("why", ""), "side": p.get("side"), "entry": p.get("entry"), "stop": p.get("stop"),
                       "tp": lst(p.get("target")), "rr": p.get("rr"), "pick_score": p.get("pick_score"),
                       "agree_with": p.get("agree_with") or []})
        picks.append({"rank": p.get("rank") or i + 1, "setup_id": sid, "pick_score": p.get("pick_score")})
    return setups, picks


def fallback_blocks(now):
    """Поки денного файлу немає: числові блоки прямо з файлів скриптів (night.py, polymarket.py, cme_gap.py).
    Беремо лише свіжі (≤ 72 год) і лише відомих схем; слова рутини тут не з'являються."""
    out, src = {}, {}
    def fresh(ts):
        t = parse_ts(ts)
        return bool(t) and (now - t).total_seconds() <= 72 * 3600
    n = load_json("night.json")
    if str(n.get("schema", "")).startswith("night/") and fresh(n.get("generated_at")):
        if isinstance(n.get("night_monitor"), dict):
            out["night_monitor"] = n["night_monitor"]; src["night_monitor"] = ("data/night.json", n.get("generated_at"), n.get("approx"))
        if isinstance(n.get("skew_index"), dict):
            out["skew_index"] = n["skew_index"]; src["skew_index"] = ("data/night.json", n.get("generated_at"), None)
    pm = load_json("polymarket.json")
    if str(pm.get("schema", "")).startswith("polymarket/") and fresh(pm.get("generated_at")) and lst(pm.get("markets")):
        out["polymarket"] = [m for m in pm["markets"] if isinstance(m, dict)][:8]
        src["polymarket"] = ("data/polymarket.json", pm.get("generated_at"), None)
    cg = read_json(os.path.join(DESK, "cme_gaps.json")) or {}
    if str(cg.get("schema", "")).startswith("cme_gaps/") and fresh(cg.get("updated")) and isinstance(cg.get("current"), dict):
        cur = dict(cg["current"])
        cur.setdefault("source", cg.get("source"))
        out["cme_gap"] = cur; src["cme_gap"] = ("data/desk/cme_gaps.json", cg.get("updated"), None)
    return out, src


def src_note(C, key):
    s = C["blk_src"].get(key)
    if not s:
        return ""
    approx = f" · {esc(s[2])}" if s[2] else ""
    return (f'<div class="cap">з {esc(s[0])} · {dmhm(s[1])} UTC{approx}; висновок рутини з\'явиться '
            'після ранкового запуску</div>')


def load_s13_ref():
    j = read_json(os.path.join(DESK, "s13_setups.json"))
    ref = SafeMap()
    for s in lst(j.get("setups")) if isinstance(j, dict) else []:
        if isinstance(s, dict) and s.get("id"):
            ref[s["id"]] = s
    return ref


METHODS_DEFAULT = {
    "savage": {"title": "Savage", "one_liner": "Інтрадей BTC від стану ліквідності у вікні відкриття NYSE.",
               "bullets": ["Напрям дня бере зі стакану й дельти, а не з тренду.",
                           "Входить лише в дешевшій половині діапазону і лише після реакції в зоні.",
                           "Зона сильніша, коли в ній сходяться кілька факторів: кругле число, стіна опціонів, мінімум учора.",
                           "Ризик 0.5% на угоду, ранній беззбиток.",
                           "Більшу частину позиції закриває на першій перешкоді."],
               "playbook": "research/methodologies/savage.md"},
    "doubletop": {"title": "DOUBLETOP", "one_liner": "Контекст → зона злиття ≥4/6 → тригер на закритій свічці → розмір.",
                  "bullets": ["Старший таймфрейм завжди в пріоритеті.",
                              "Торгує краї рейнджу, середину рейнджу не торгує.",
                              "Вхід лише на закритій свічці після реакції в зоні.",
                              "Гіпотеза дня завжди має пару: «утримаємо → куди», «втратимо → куди».",
                              "Опціони як інструмент: спреди з купленим крилом, а не голий продаж."],
                  "playbook": "research/methodologies/doubletop.md"},
    "s13": {"title": "S13", "one_liner": "Спершу волатильність, потім напрям; опціон як конструктор із ніг.",
            "bullets": ["Страйки ставить від очікуваного ходу 1σ.",
                        "Продає час, коли IV висока і спадає; купує рух, коли IV низька.",
                        "Подія всередині проданої ноги скасовує сетап.",
                        "Паливо для сквізу (сигнал №9) — фільтр, а не напрям.",
                        "Ризик кожної конструкції обмежений купленою ногою."],
            "playbook": "research/methodologies/s13.md"},
    "claude": {"title": "Claude", "one_liner": "Спершу ціна опціонів проти реального руху ціни, потім структура з обмеженим ризиком.",
               "bullets": ["Продає опціони лише тоді, коли вони дорожчі за реальну хиткість ціни (vrp ≥ 4 і vrp за Паркінсоном ≥ 0).",
                           "Після шоку волатильності — пауза 24 год.",
                           "Перекіс показує, яку сторону продавати, а не куди піде ціна.",
                           "Продана нога не проходить через ФРС, CPI чи NFP і не коротша за 3 дні.",
                           "Коли опціони дешеві й є тренд — купує рух дебетовим спредом.",
                           "Вихід за правилом: +50% премії, стоп 2× кредиту або дельта 0.40, вихід за часом."],
               "playbook": "research/methodologies/claude.md"},
}

DEFAULT_RULES = {
    "risk_per_trade_pct": {"A": 1.0, "B": 0.5, "C": 0.25}, "risk_per_trade_max_pct": 2.0,
    "daily_loss_stop_pct": 3.0, "max_open_risk_pct": 3.0, "max_leverage": 5,
    "max_trades_per_day": 3, "allowed_grades": ["A", "B", "C"],
    "instruments": ["perp", "option_long", "option_spread"], "naked_short_options": False,
    "partials": [{"at": "tp1", "close_pct": 75}], "breakeven": "після TP1 або +1R, що раніше",
    "fees": {"perp_taker_pct": 0.05, "option_pct_of_underlying": 0.03, "option_cap_pct_of_premium": 12.5},
    "slippage_pct": 0.02, "fill_model": "touch_5m", "same_candle": "stop_first",
    "pause_rule": {"drawdown_pct": 20, "days": 7},
}


# ============================================================ дрібні помічники

def esc(x):
    return "" if x is None else html.escape(str(x))


def g(d, *path, default=None):
    for k in path:
        if isinstance(d, dict):
            d = d.get(k)
        elif isinstance(d, list) and isinstance(k, int) and -len(d) <= k < len(d):
            d = d[k]
        else:
            return default
        if d is None:
            return default
    return d


def isnum(v):
    return isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(v)


def lst(v):
    return v if isinstance(v, list) else []


def trim(v, d=1):
    if not isnum(v):
        return "—"
    s = f"{v:.{d}f}"
    return s.rstrip("0").rstrip(".") if "." in s else s


def fnum(v, d=0, sign=False):
    if not isnum(v):
        return "—"
    s = f"{abs(v):,.{d}f}".replace(",", NB)
    if v < 0 and float(s.replace(NB, "")) != 0:
        s = MINUS + s
    elif sign and v > 0:
        s = "+" + s
    return s


def usd(v, d=None):
    if not isnum(v):
        return "—"
    if d is None:
        d = 0 if abs(v) >= 100 else 2
    return (MINUS if v < 0 else "") + "$" + fnum(abs(v), d)


def kp(v):
    """Ціна коротко: $57.8k для BTC, $1 612 для ETH."""
    if not isnum(v):
        return "—"
    if abs(v) >= 10000:
        return "$" + trim(v / 1000, 1) + "k"
    return usd(v)


def big_usd(v):
    if not isnum(v):
        return "—"
    a = abs(v)
    for lim, suf in ((1e9, "B"), (1e6, "M"), (1e3, "k")):
        if a >= lim:
            return (MINUS if v < 0 else "") + "$" + trim(a / lim, 1) + suf
    return usd(v)


def pct(v, d=1, sign=False):
    return "—" if not isnum(v) else fnum(v, d, sign) + "%"


def uk_plural(n, forms):
    """forms = ("геп", "гепи", "гепів")."""
    n = abs(int(n)) if isnum(n) else 0
    if n % 10 == 1 and n % 100 != 11:
        return forms[0]
    if 2 <= n % 10 <= 4 and not 12 <= n % 100 <= 14:
        return forms[1]
    return forms[2]


def numfix(s):
    """Текст зі старих скриптів: «$3,650» → «$3 650», «16755.2» → «16 755», «24ч» → «24 год»."""
    s = str(s)
    s = re.sub(r"(?<=\d),(?=\d{3}\b)", NB, s)
    s = re.sub(r"(?<=\d),(?=\d{3}\b)", NB, s)
    s = re.sub(r"(\d+)\s?ч\b", r"\1 год", s)
    return s


# Короткі ярлики зі старих (російськомовних) файлів v1 → українською. Довгі тексти v1 не
# перекладаємо, а генеруємо з чисел (див. render_derivs, render_crossasset, render_directions).
RU_UK = {"доллар": "долар", "Доллар": "Долар", "средняя": "середня", "высокая": "висока", "низкая": "низька",
         "лонги": "лонги", "шорты": "шорти", "обе стороны": "обидва боки", "акции": "акції", "страх": "страх"}


def ru2uk(s):
    s = str(s or "")
    for a, b in RU_UK.items():
        s = re.sub(rf"(?<!\w){re.escape(a)}(?!\w)", b, s)
    return s


def ts_any(v):
    """unix-секунди або ISO-рядок → datetime UTC."""
    if isnum(v):
        try:
            return datetime.fromtimestamp(v, timezone.utc)
        except (OverflowError, OSError, ValueError):
            return None
    if isinstance(v, str):
        return parse_ts(v.replace(" ", "T", 1) if re.match(r"^\d{4}-\d{2}-\d{2} \d", v) else v)
    return v if isinstance(v, datetime) else None


STALE_H = 24


def asof(C, ts, what=""):
    """«станом на 30.11 23:47 UTC» + жовта мітка «застаріло», якщо старше 24 год від збірки."""
    dt = ts_any(ts)
    if not dt:
        return f'<div class="asof">{esc(what) + " · " if what else ""}час даних невідомий</div>'
    age = (C["now"] - dt).total_seconds() / 3600
    old = f' <span class="stale">застаріло · {fnum(age // 24 if age >= 48 else age, 0)} {"дн." if age >= 48 else "год"}</span>' if age > STALE_H else ""
    return f'<div class="asof">{esc(what) + " · " if what else ""}станом на {dt.strftime("%d.%m %H:%M")} UTC{old}</div>'


def is_stale(C, ts):
    dt = ts_any(ts)
    return (not dt) or (C["now"] - dt).total_seconds() / 3600 > STALE_H


def zone_txt(z):
    lo, hi = g(z, "lo"), g(z, "hi")
    if not isnum(lo) or not isnum(hi):
        return "—"
    if lo >= 10000:
        return f"{trim(lo / 1000, 2)}–{trim(hi / 1000, 2)}k"
    return f"{fnum(lo)}–{fnum(hi)}"


def parse_ts(s):
    if not s or not isinstance(s, str):
        return None
    try:
        dt = datetime.fromisoformat(s.replace("Z", "+00:00"))
        return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)
    except ValueError:
        return None


def hm(s):
    dt = parse_ts(s) if isinstance(s, str) else s
    return dt.strftime("%H:%M") if isinstance(dt, datetime) else "—"


def dmhm(s):
    dt = parse_ts(s) if isinstance(s, str) else s
    return dt.strftime("%d.%m %H:%M") if isinstance(dt, datetime) else "—"


def iso_ts(ts):
    return datetime.fromtimestamp(ts, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ") if isnum(ts) else None


def dm(s):
    if not s:
        return "—"
    m = re.match(r"(\d{4})-(\d{2})-(\d{2})", str(s))
    return f"{m.group(3)}.{m.group(2)}" if m else esc(s)


def prob_color(p):
    return "var(--up)" if p >= 0.6 else "var(--warn)" if p >= 0.4 else "#56b3f5"


def brier_color(v):
    if not isnum(v):
        return "var(--mut)"
    return "var(--up)" if v < 0.25 else "var(--warn)" if v < 0.30 else "var(--down)"


def md_inline(s):
    # «1 712» не розривається між тисячами (на 390 рядок інакше ламався на «1 / 712»)
    s = re.sub(r"(?<=\d) (?=\d{3}(?!\d))", "\u00a0", html.escape(str(s)))
    s = re.sub(r"\*\*(.+?)\*\*", r"<strong>\1</strong>", s)
    s = re.sub(r"`(.+?)`", r"<code>\1</code>", s)
    return s


def md_rich(s):
    """Інлайн для звіту: підсвітка чисел, %, результатів."""
    s = md_inline(s)
    # спершу заперечення цілою фразою (червоне), потім позитив, але не всередині «не …»
    s = re.sub(r"(?<![\w>])(не\s+сбыл\w+|не\s+збул\w+|не\s+дош\w+|не\s+дійш\w+|❌)", r'<b class="neg">\1</b>', s)
    s = re.sub(r"(?<![\w>])(?<!не\s)(сбыл\w+|збул\w+|✅|☑)", r'<b class="pos">\1</b>', s)
    s = re.sub(r"(?<![\w>])([+▲]\s?\d+(?:[.,]\d+)?\s?%)", r'<b class="pos">\1</b>', s)
    s = re.sub(r"(?<![\w>])([−▼]\s?\d+(?:[.,]\d+)?\s?%|-\d+(?:[.,]\d+)?\s?%)",
               r'<b class="neg">\1</b>', s)
    s = re.sub(r"(?<![\w>\d])(\$\s?\d(?:[\d.,]*\d)?(?:\s?[kкmмKM](?!\w))?)", r'<span class="num">\1</span>', s)
    return s


SEC_ICONS = [("поток", "🧠"), ("опцион", "🎯"), ("итог", "📊"), ("брайер", "📊"),
             ("рынок", "💹"), ("событ", "📅"), ("polymarket", "🔮"),
             ("таблиц", "📈"), ("прогноз", "📈"), ("уровн", "📐")]
SEC_ACCENT = ["var(--btc)", "var(--eth)", "var(--up)", "var(--cy)", "var(--warn)", "var(--m-dt)"]


def sec_icon(t):
    tl = t.lower()
    for k, ic in SEC_ICONS:
        if k in tl:
            return ic
    return "🔹"


def md_to_html(md):
    lines, out, i = md.splitlines(), [], 0
    open_sec = [False]
    sec_n = [0]

    def close():
        if open_sec[0]:
            out.append("</div>"); open_sec[0] = False

    while i < len(lines):
        ln = lines[i]
        if not ln.strip():
            i += 1; continue
        if re.match(r"^\s*---\s*$", ln):
            out.append("<hr>"); i += 1; continue
        m = re.match(r"^(#{1,6})\s+(.*)", ln)
        if m:
            lvl, txt = len(m.group(1)), m.group(2)
            if lvl == 1:
                close(); out.append(f'<div class="rlead">{md_rich(txt)}</div>')
            elif lvl == 2:
                close()
                acc = SEC_ACCENT[sec_n[0] % len(SEC_ACCENT)]; sec_n[0] += 1
                out.append(f'<div class="rsec" style="border-left-color:{acc}">'
                           f'<div class="rsec-h">{md_rich(txt)}</div>')
                open_sec[0] = True
            else:
                out.append(f'<h4 class="rsub">{md_rich(txt)}</h4>')
            i += 1; continue
        if ln.lstrip().startswith("|") and i + 1 < len(lines) and \
           re.match(r"^\s*\|[-:\s|]+\|\s*$", lines[i + 1]):
            head = [c.strip() for c in ln.strip().strip("|").split("|")]
            i += 2; rows = []
            while i < len(lines) and lines[i].lstrip().startswith("|"):
                rows.append([c.strip() for c in lines[i].strip().strip("|").split("|")]); i += 1
            th = "".join(f"<th>{md_rich(c)}</th>" for c in head)
            trs = "".join("<tr>" + "".join(f"<td>{md_rich(c)}</td>" for c in r) + "</tr>" for r in rows)
            out.append(f'<div class="tw"><table><thead><tr>{th}</tr></thead><tbody>{trs}</tbody></table></div>')
            continue
        if re.match(r"^\s*[-*]\s+", ln):
            items = []
            while i < len(lines) and re.match(r"^\s*[-*]\s+", lines[i]):
                items.append("<li>" + md_rich(re.sub(r"^\s*[-*]\s+", "", lines[i])) + "</li>"); i += 1
            out.append('<ul class="rlist">' + "".join(items) + "</ul>"); continue
        buf = [ln]; i += 1
        while i < len(lines) and lines[i].strip() and \
                not re.match(r"^(#{1,6}\s|\s*[-*]\s|\s*\||\s*---\s*$)", lines[i]):
            buf.append(lines[i]); i += 1
        out.append("<p>" + "<br>".join(md_rich(b) for b in buf) + "</p>")
    close()
    return "\n".join(out)


# ============================================================ словники UI

METHODS = ("savage", "doubletop", "s13", "claude")
MCLS = {"savage": "sav", "doubletop": "dt", "s13": "s13", "claude": "clm"}
MNAME = {"savage": "Savage", "doubletop": "DOUBLETOP", "s13": "S13", "claude": "Claude"}
MSHORT = {"savage": "Savage", "doubletop": "DT", "s13": "S13", "claude": "Claude"}
MCOL = {"savage": "var(--m-sav)", "doubletop": "var(--m-dt)", "s13": "var(--m-s13)", "claude": "var(--m-cl)"}
MCAP = {"savage": "За відкритими ефірами Savage Traderrr, своїми словами. Лише лінійні угоди на відкритті NYSE.",
        "doubletop": "За методикою курсу DOUBLETOP, своїми словами: ф'ючерси (T-сетапи) і передусім опціонні структури.",
        "s13": "Підхід трейдера S13, переказ своїми словами. Не порада і не копія чужих угод.",
        "claude": "Власна опціонна методика Claude: правила з досліджень про ціну опціонів BTC/ETH на Deribit (24 джерела, "
                  "ключові — у блоці «На чому стоїть»)."}
CLAUDE_EVIDENCE = [
    ("Премія за волатильність (VRP)", "Опціони BTC на Deribit у середньому дорожчі за рух, що потім стається, і премія більша, "
     "ніж у S&P 500 — Almeida та ін., arXiv 2410.15195; Alexander, Imeraj, J. Alternative Investments 2021.",
     "https://arxiv.org/abs/2410.15195"),
    ("Перевірка двома оцінювачами", "Незалежна нотатка: за Паркінсоном (денний high/low) премія BTC майже вдвічі менша, а в ETH "
     "майже зникає — тому продаємо лише коли vrp ≥ 4 і vrp_pk ≥ 0.", "https://bryanvine.github.io/alpha-research/paper1.html"),
    ("Хвіст продавця", "Продаж путів на S&P 500 за 1986–2018 мав кращу дохідність з поправкою на ризик, але сильний від'ємний "
     "перекіс — тому лише конструкції з обмеженим збитком (Bondarenko, огляд Cboe 2019).",
     "https://www.cboe.com/insights/posts/white-paper-shows-volatility-risk-premium-facilitated-higher-risk-adjusted-returns-for-put-index"),
    ("«Низька IV» ≠ дешево", "Захист переоцінений і в спокійних ринках (Israelov, Nielsen, J. Portfolio Management 2015) — "
     "тому IV percentile лише регулює розмір, а не вмикає купівлю.",
     "https://www.aqr.com/insights/research/journal-article/still-not-cheap-portfolio-protection-in-calm-markets"),
    ("Крива строків", "Нахил кривої IV прогнозує дохідність продажу варіації (Johnson, JFQA 2017); перевернута крива після шоку — "
     "пауза.", "https://ideas.repec.org/a/cup/jfinqa/v52y2017i06p2461-2490_00.html"),
    ("Перекіс показує, що продавати", "Тиск покупців змінює усмішку Deribit (Alexander та ін., J. Financial Markets 2023): "
     "продаємо дорожчу сторону, напрям за перекосом не обираємо.", "https://arxiv.org/abs/2109.02776"),
]


CLAUDE_PB = "research/methodologies/claude.md"


def claude_evidence_html():
    items = "".join(f'<li><b>{esc(a)}.</b> {esc(b)} <a class="lnk" href="{esc(u)}" target="_blank" rel="noopener">джерело</a></li>'
                    for a, b, u in CLAUDE_EVIDENCE)
    return ('<details class="more box"><summary>На чому стоїть · 6 ключових доказів</summary>'
            f'<ul class="rlist">{items}</ul><div class="cap">Повний перелік 24 джерел і чесні обмеження (бектесту немає) — у '
            f'плейбуку claude.md, §1, §12, §13{"" if CLAUDE_PB in GIT_TRACKED else " (у репозиторії — скоро)"}. '
            'Чи працює метод, покаже лише паперова статистика нижче.</div></details>')
VIEW = {"bull": "погляд угору", "bear": "погляд униз", "neutral": "нейтрально (коридор)",
        "long_vol": "купівля руху", "short_vol": "продаж руху", "hedge": "страховка"}
EXP_VERDICT = {"chosen": ("on", "взято"), "ok": ("ok", "можна"), "too_short": ("no", "закоротка"),
               "too_long": ("no", "задовга"), "event_inside": ("ev", "подія"), "illiquid": ("no", "тонко"),
               "no_data": ("no", "немає даних")}
KIND = {"daily": "денна", "weekly": "тижнева", "monthly": "місячна", "quarterly": "квартальна"}
CL_REGIME = {"rich": "опціони дорогі", "cheap": "опціони дешеві", "fair": "справедливо", "event": "подія у вікні",
             "shock": "після шоку", "weekend": "вихідні", "no_data": "немає даних"}
TREND = {"up": "тренд угору", "down": "тренд униз", "range": "рейндж"}
SIDE = {"long": "лонг", "short": "шорт", "neutral": "нейтрально", "tp": "фіксація"}
STATUS = {"active": "активний", "watch": "на варті", "none": "немає", "cancelled": "скасовано",
          "observe": "спостереження"}
BIAS = {"long_only": "лише лонги", "long_bias": "перевага лонгів", "neutral": "нейтрально",
        "short_bias": "перевага шортів", "short_only": "лише шорти", "stand_aside": "осторонь"}
REGIME = {"trend_up": "висхідний тренд", "trend_down": "низхідний тренд", "range": "рейндж",
          "mixed": "змішаний режим"}
SAV_STATE = {"accumulation": "накопичення", "distribution": "розподіл", "balance": "баланс"}
FIT = {"ok": ("ok", "підходить"), "wait": ("wait", "на варті"), "no": ("no", "не підходить"),
       "nd": ("nd", "немає даних")}
IV_STATE = {"high": "висока", "mid": "середня", "low": "низька"}
IV_TREND = {"falling": "спадає", "rising": "росте", "flat": "стоїть"}
DT_IV = {"cheap": "дешева", "neutral": "нейтральна", "expensive": "дорога"}
DT_RISK = {"on": "risk-on", "off": "risk-off", "dead": "мертвий ринок"}
HTF = {"up": "1W угору", "down": "1W униз", "mixed": "1W змішано"}
LVL_SRC = {"put_wall": "стіна путів", "call_wall": "стіна коллів", "max_pain": "max pain",
           "ema20_1d": "EMA20", "ema_zone": "зона EMA", "cme_gap": "геп CME",
           "liq_cluster": "ліквідації", "round": "кругле", "open_do": "відкр. дня",
           "open_wo": "відкр. тижня", "open_mo": "відкр. місяця", "nymo": "NY опівночі",
           "pdh": "PDH", "pdl": "PDL", "pwh": "PWH", "pwl": "PWL", "poc": "POC", "val": "VAL",
           "vah": "VAH", "vwap": "VWAP", "swing": "свінг", "report": "звіт"}
FACTOR = {"round1000": "кругле 1000", "round500": "кругле 500", "put_wall": "стіна путів",
          "call_wall": "стіна коллів", "pdl": "PDL", "pdh": "PDH", "liq_cluster": "ліквідації",
          "vah_prev": "VAH учора", "val_prev": "VAL учора", "ask_wall": "стіна асків",
          "bid_wall": "стіна бідів", "range_low": "низ рейнджу", "range_high": "верх рейнджу",
          "swing1D": "свінг 1D"}
STRUCT = {"buy_call": "купівля колла", "buy_put": "купівля путу", "vertical": "вертикальний спред",
          "diagonal": "діагональ", "straddle": "стредл", "condor_buy": "купівля кондора",
          "hedge_put": "хедж путом", "range_hedge": "хедж-сендвіч", "covered_put": "покритий пут", "none": "немає"}
REASON = {"tp1": "TP1", "tp2": "TP2", "tp3": "TP3", "stop": "стоп", "breakeven": "беззбиток",
          "time": "час", "invalidated": "інвалідація", "expiry": "експірація"}
PT_STATUS = {"planned": "план", "open": "відкрита", "closed": "закрита", "cancelled": "скасована",
             "expired": "минула без входу", "infeasible": "неможлива (мін. розмір)"}
INSTR = {"perp": "перп", "option_long": "куплений опціон", "option_spread": "опціонний спред",
         "option_multi": "опціонна структура"}
REAL = {"unrealistic": ("red", "нереалістично"), "very_unlikely": ("red", "дуже малоймовірно"),
        "unlikely": ("amber", "малоймовірно"), "possible": ("green", "можливо")}
# класи з префіксом l-: короткі «app»/«hyp»/«ok» збігались із класами каркаса й гіпотези DOUBLETOP
LESSON = {"hypothesis": ("l-hyp", "гіпотеза"), "confirmed": ("l-ok", "підтверджено"),
          "rejected": ("l-rej", "відкинуто"), "applied": ("l-applied", "застосовано")}
SCOPE = {"all": "усе", "forecasts": "прогнози", "savage": "Savage", "doubletop": "DOUBLETOP",
         "s13": "S13", "claude": "Claude", "paper": "папір", "signals": "сигнали"}
FUEL = {"short_squeeze": "паливо вгору", "long_squeeze": "паливо вниз", "none": "без палива"}
GRADE_ORDER = {"A": 0, "B": 1, "C": 2}


class SafeMap(dict):
    """Словник підписів: .get() з ключем не того типу (список, словник) дає default, а не TypeError."""
    def get(self, k, default=None):
        try:
            return dict.get(self, k, default)
        except TypeError:
            return default


for _n in ("MCLS", "MNAME", "MCOL", "MCAP", "VIEW", "EXP_VERDICT", "KIND", "CL_REGIME", "TREND", "SIDE", "STATUS", "BIAS", "REGIME", "SAV_STATE", "FIT", "IV_STATE",
           "IV_TREND", "DT_IV", "DT_RISK", "HTF", "LVL_SRC", "FACTOR", "STRUCT", "REASON", "PT_STATUS", "INSTR",
           "REAL", "LESSON", "SCOPE", "FUEL", "GRADE_ORDER"):
    globals()[_n] = SafeMap(globals()[_n])


def mpill(m):
    return f'<span class="mpill {MCLS.get(m, "")}">{esc(MNAME.get(m, m))}</span>'


GRADE_TIP = "оцінка якості за правилами методу: A найкраща, C — лише для спостереження"


def grade_badge(gr, score=None):
    if gr in ("A", "B", "C"):
        b = f'<span class="grade {gr}" title="{GRADE_TIP}"><i class="gl">оцінка </i>{gr}</span>'
    else:
        b = '<span class="grade x">—</span>'
    if isnum(score):
        b += f'<span class="gscore mono" title="бали 0–10">{fnum(score)}</span>'
    return b


# Сетапи Savage у плейбуку звуться літерами A/B/C — їх легко сплутати з оцінкою якості A/B/C.
# На табло показуємо номером, як T1/T2 у DOUBLETOP: «Savage №1».
SAV_CODE = {"A": "№1", "B": "№2", "C": "№3"}


def sav_code(c):
    return SAV_CODE.get(str(c or "").upper(), str(c or ""))


def st_badge(s):
    return f'<span class="st {esc(s)}">{esc(STATUS.get(s, s))}</span>'


def mean(text):
    return f'<div class="mean">{md_inline(text)}</div>' if text else ""


def pending(what=""):
    sub = f"<span>{esc(what)}</span>" if what else ""
    return f'<div class="empty pend"><i class="pdot"></i><div><b>{PENDING}</b>{sub}</div></div>'


def empty(src, when=None):
    if when:
        return f'<div class="empty">Даних немає: {esc(src)} не відповіло о {esc(when)}.</div>'
    return f'<div class="empty">Даних немає: {esc(src)}.</div>'


WARNINGS = []


def guarded(fn, what, fallback=None):
    """Запасний шлях: якщо рутина записала поле не того типу, блок не валить усю збірку.
    Показуємо тиху заглушку і пишемо попередження в консоль збірки."""
    try:
        return fn()
    except Exception as e:  # noqa: BLE001 — навмисно ловимо все: табло має зібратись
        tb = traceback.extract_tb(e.__traceback__)
        WARNINGS.append(f"{what}: {type(e).__name__}: {e} (рядок {tb[-1].lineno if tb else '?'})")
        if fallback is not None:
            try:
                return fallback()
            except Exception as e2:  # noqa: BLE001
                WARNINGS.append(f"{what} (заглушка): {type(e2).__name__}: {e2}")
        return f'<div class="empty">Блок «{esc(what)}» не зібрався: дані мають неочікуваний формат. Решта табло працює.</div>'


def section(sid, title, body, sub="", icon=""):
    """icon лишився в сигнатурі для сумісності; емодзі в заголовках більше не малюємо (стиль терміналу)."""
    s = f'<div class="ssub">{sub}</div>' if sub else ""
    return f'<section id="{sid}" class="sec"><h2 class="sh">{title}</h2>{s}{body}</section>'


def card(inner, cls="", d=None):
    st = f' style="--d:{d}s"' if d is not None else ""
    return f'<div class="card fade {cls}"{st}>{inner}</div>'


# ============================================================ SVG-компоненти

def _labels(items, y, width=320, cw=6.0):
    """items: (x, text, cls, priority). Ставить підписи без накладань, пріоритет першим."""
    placed, out = [], []
    for x, text, cls, _ in sorted(items, key=lambda t: t[3]):
        w = len(text) * cw + 4
        x = max(w / 2 + 1, min(width - w / 2 - 1, x))
        a, b = x - w / 2, x + w / 2
        if any(not (b < pa or a > pb) for pa, pb in placed):
            continue
        placed.append((a, b))
        out.append(f'<text x="{x:.1f}" y="{y}" class="{cls}" text-anchor="middle">{esc(text)}</text>')
    return "".join(out)


DASH43 = ' stroke-dasharray="4 3"'
DASH53 = ' stroke-dasharray="5 3"'


def spread_ys(ys, step, top, bottom):
    """Розводить підписи по вертикалі без накладань (§3.4): згори вниз із кроком step, потім, якщо останній
    вийшов за низ, знизу вгору. ys — бажані y; повертає нові y у тому ж порядку."""
    if not ys:
        return []
    order = sorted(range(len(ys)), key=lambda i: ys[i])
    out = [ys[i] for i in order]
    for i in range(len(out)):
        lo_ = top if i == 0 else out[i - 1] + step
        out[i] = max(out[i], lo_)
    if out[-1] > bottom:
        out[-1] = bottom
        for i in range(len(out) - 2, -1, -1):
            out[i] = min(out[i], out[i + 1] - step)
    res = [0.0] * len(ys)
    for k, i in enumerate(order):
        res[i] = out[k]
    return res


def kfmt(v):
    """Ціна для підписів графіків: 59 876 (BTC), 1 668 (ETH), 0.0512 (дрібні)."""
    if not isnum(v):
        return "—"
    return fnum(v, 0) if abs(v) >= 100 else trim(v, 2)


def kshort(v):
    """Страйк коротко: 61k, 1 650."""
    if not isnum(v):
        return "—"
    if abs(v) >= 10000:
        return trim(v / 1000, 1) + "k"
    return fnum(v, 0)


def pct_from(v, spot):
    if not (isnum(v) and isnum(spot) and spot):
        return ""
    return pct((v / spot - 1) * 100, 1, True)


def setup_spot(s, C):
    return g(C, "spot", s.get("asset", "BTC"))


def mid_entry(s):
    lo, hi = g(s, "entry", "lo"), g(s, "entry", "hi")
    return (lo + hi) / 2 if isnum(lo) and isnum(hi) else None


def lin_state(s, spot):
    """Стан лінійного сетапу відносно ціни на момент збірки (§3.6): watch | zone | ran | dead."""
    lo, hi, stop = g(s, "entry", "lo"), g(s, "entry", "hi"), s.get("stop")
    tps = [t for t in lst(s.get("tp")) if isnum(t)]
    if not (isnum(spot) and isnum(lo) and isnum(hi) and isnum(stop)):
        return "watch"
    long_ = s.get("side") != "short"
    if (long_ and spot <= stop) or (not long_ and spot >= stop):
        return "dead"
    if tps and ((long_ and spot >= tps[0]) or (not long_ and spot <= tps[0])):
        return "ran"
    if lo <= spot <= hi:
        return "zone"
    return "watch"


LIN_STATE = {"watch": ("watch", "на варті"), "zone": ("zone", "у зоні входу"), "ran": ("ran", "ціна втекла"),
             "dead": ("dead", "скасовано: ціна за стопом")}


def r_of(s, tp):
    m, stop = mid_entry(s), s.get("stop")
    if not (isnum(m) and isnum(stop) and isnum(tp)) or m == stop:
        return None
    return (tp - m) / (m - stop)


def vpos_svg(s, spot, compact=False, uid=""):
    """Вертикальна позиція як Long/Short Position у TradingView (§3). Ціна вгору = вище на екрані."""
    lo_e, hi_e, stop = g(s, "entry", "lo"), g(s, "entry", "hi"), s.get("stop")
    if not (isnum(lo_e) and isnum(hi_e) and isnum(stop)):
        return ""
    tps = [t for t in lst(s.get("tp")) if isnum(t)][:3]
    long_ = s.get("side") != "short"
    m = (lo_e + hi_e) / 2
    if compact:
        W, H, BX0, BX1, LX, T, B = 200, 150, 8, 120, 128, 8, 142
    else:
        W, H, BX0, BX1, LX, T, B = 320, 248, 8, 168, 176, 12, 236
    core = [stop, lo_e, hi_e] + tps
    lo, hi = min(core), max(core)
    span = max(hi - lo, m * 0.012)
    if (hi - lo) < span:
        c = (hi + lo) / 2
        lo, hi = c - span / 2, c + span / 2
    spot_in = isnum(spot) and lo - 0.5 * span <= spot <= hi + 0.5 * span
    if spot_in:
        lo, hi = min(lo, spot), max(hi, spot)
    pad = 0.06 * span
    lo, hi = lo - pad, hi + pad

    def Y(v):
        return T + (hi - v) / (hi - lo) * (B - T)
    st = lin_state(s, spot)
    side_w = "Лонг" if long_ else "Шорт"
    title = (f'{side_w} {esc(s.get("asset", ""))}: вхід {kfmt(lo_e)}–{kfmt(hi_e)}, стоп {kfmt(stop)}, цілі '
             + " / ".join(kfmt(t) for t in tps))
    tid = f"t-{esc(uid or s.get('id', 'x'))}{'-c' if compact else ''}"
    S = [f'<svg class="vpos{" cmp" if compact else ""}{" dead" if st == "dead" else ""}" viewBox="0 0 {W} {H}" '
         f'role="img" aria-labelledby="{tid}"><title id="{tid}">{title}</title>'
         f'<desc>R/R {trim(s.get("rr"), 2)}</desc><g class="box">']
    ym, ys = Y(m), Y(stop)
    S.append(f'<rect x="{BX0}" y="{min(ym, ys):.1f}" width="{BX1 - BX0}" height="{abs(ys - ym):.1f}" '
             f'fill="var(--down)" fill-opacity=".16"/>')
    prev = m
    for i, t in enumerate(tps):
        op = (0.20, 0.14, 0.09)[i]
        y1, y2 = Y(prev), Y(t)
        S.append(f'<rect x="{BX0}" y="{min(y1, y2):.1f}" width="{BX1 - BX0}" height="{abs(y2 - y1):.1f}" '
                 f'fill="var(--up)" fill-opacity="{op}"/>')
        prev = t
    for i, t in enumerate(tps):
        dash = '' if i == 0 else ' stroke-dasharray="4 3"'
        S.append(f'<line class="l-tp{i + 1}" x1="{BX0}" x2="{BX1}" y1="{Y(t):.1f}" y2="{Y(t):.1f}" '
                 f'stroke="var(--up)" stroke-width="1.5"{dash}/>')
    yh, yl = Y(hi_e), Y(lo_e)
    if yl - yh < 5:
        c = (yh + yl) / 2
        yh, yl = c - 2.5, c + 2.5
    zcls = ' class="ez on"' if st == "zone" else ' class="ez"'
    S.append(f'<rect{zcls} x="{BX0}" y="{yh:.1f}" width="{BX1 - BX0}" height="{yl - yh:.1f}" fill="var(--ink)" '
             f'fill-opacity=".10" stroke="var(--mut)" stroke-width="1"/>'
             f'<line x1="{BX0}" x2="{BX1}" y1="{ym:.1f}" y2="{ym:.1f}" stroke="var(--ink)" stroke-opacity=".6"/>')
    S.append(f'<line x1="{BX0}" x2="{BX1}" y1="{ys:.1f}" y2="{ys:.1f}" stroke="var(--down)" stroke-width="2"/>')
    if isnum(s.get("rr")) and not compact and tps:
        # лівий верхній кут зеленої зони (лонг) / лівий нижній (шорт): поза смугою входу і її рамкою
        ry = Y(tps[-1]) + 13 if long_ else Y(tps[-1]) - 5
        S.append(f'<text x="{BX0 + 6}" y="{ry:.1f}" class="rr">R/R {trim(s["rr"], 2)}</text>')
    S.append('</g>')
    # ціна зараз
    if isnum(spot):
        if spot_in:
            yp = Y(spot)
            S.append(f'<line x1="0" x2="{BX1 + 2}" y1="{yp:.1f}" y2="{yp:.1f}" stroke="var(--cy)" stroke-width="1.4" '
                     f'stroke-dasharray="3 3"/><circle cx="{BX0}" cy="{yp:.1f}" r="3.5" fill="var(--cy)"/>')
        else:
            up = spot > hi
            ya = T + 2 if up else B - 2
            tri = (f'M{BX0 + 6} {ya + 6} L{BX0 + 14} {ya + 6} L{BX0 + 10} {ya - 2} Z' if up
                   else f'M{BX0 + 6} {ya - 6} L{BX0 + 14} {ya - 6} L{BX0 + 10} {ya + 2} Z')
            S.append(f'<path d="{tri}" fill="var(--cy)"/><text x="{BX0 + 18}" y="{ya + (5 if up else -1):.1f}" '
                     f'class="lp cy">зараз {kfmt(spot)} · ціна {"вище" if up else "нижче"} на '
                     f'{abs(spot / (hi if up else lo) - 1) * 100:.1f}%</text>')
        if st == "ran" and not compact:
            S.append(f'<text x="{(BX0 + BX1) / 2:.0f}" y="{T + 10}" text-anchor="middle" class="lp wn">▲ вхід уже далеко</text>'
                     if long_ else
                     f'<text x="{(BX0 + BX1) / 2:.0f}" y="{B - 2}" text-anchor="middle" class="lp wn">▼ вхід уже далеко</text>')
    # підписи праворуч
    items = []  # (y_бажаний, рядок1, клас1, рядок2, клас_рядка)
    if compact:
        # мініграфік: ціни праворуч, як у TradingView — по одному рядку на рівень
        for i, t in enumerate(tps):
            items.append((Y(t), f"TP{i + 1} {kshort(t)}", "up", "", f"l-tp{i + 1}"))
        items.append((ym, f"вхід {kshort(m)}", "ink", "", "l-en"))
        items.append((ys, f"стоп {kshort(stop)}", "dn", "", "l-st"))
        if isnum(spot) and spot_in:
            items.append((Y(spot), f"зараз {kshort(spot)}", "now", "", "l-now"))
    for i, t in enumerate(tps if not compact else []):
        rr_ = r_of(s, t)
        items.append((Y(t), f'TP{i + 1}' + (f' · {trim(rr_, 2)}R' if isnum(rr_) else ""), "up",
                      f'{kfmt(t)} · {pct_from(t, spot)}' if isnum(spot) else kfmt(t), f"l-tp{i + 1}"))
    if not compact:
        items.append((ym, "вхід", "ink", f'{kfmt(lo_e)}–{kfmt(hi_e)}' + (f' · {pct_from(m, spot)}' if isnum(spot) else ""), "l-en"))
        items.append((ys, "стоп · −1R", "dn", f'{kfmt(stop)}' + (f' · {pct_from(stop, spot)}' if isnum(spot) else ""), "l-st"))
        if isnum(spot) and spot_in:
            items.append((Y(spot), f"зараз {kfmt(spot)}", "now", "", "l-now"))
    step = 19 if compact else 26
    want = [it[0] - 4 for it in items]
    got = spread_ys(want, step, T + 8, B - 10)
    for (yw, l1, c1, l2, lc), yg in zip(items, got):
        if abs(yg - (yw - 4)) > 2:
            S.append(f'<line class="{lc}" x1="{BX1}" y1="{yw:.1f}" x2="{LX - 2}" y2="{yg + 4:.1f}" stroke="var(--line)"/>')
        if c1 == "now":
            wpx = len(l1) * (5.6 if compact else 6.6) + 10
            S.append(f'<g class="{lc}"><rect x="{LX}" y="{yg - 7:.1f}" width="{wpx:.0f}" height="17" rx="8.5" '
                     f'fill="var(--cy)" fill-opacity=".15"/><text x="{LX + 5}" y="{yg + 5:.1f}" class="lb cy">{esc(l1)}</text></g>')
            continue
        S.append(f'<g class="{lc}"><text x="{LX}" y="{yg:.1f}" class="lb {c1}">{esc(l1)}</text>'
                 + (f'<text x="{LX}" y="{yg + 13:.1f}" class="lp">{esc(l2)}</text>' if l2 and not compact else "")
                 + "</g>")
    S.append("</svg>")
    return "".join(S)


def vpos_sr_table(s, spot):
    rows = [("стоп", s.get("stop"))] + [("вхід", f'{kfmt(g(s, "entry", "lo"))}–{kfmt(g(s, "entry", "hi"))}')] + \
        [(f"TP{i + 1}", t) for i, t in enumerate(lst(s.get("tp"))) if isnum(t)]
    body = "".join(f"<tr><td>{esc(a)}</td><td>{kfmt(b) if isnum(b) else esc(b)}</td></tr>" for a, b in rows)
    return f'<table class="sr-only"><caption>Рівні сетапу</caption>{body}<tr><td>зараз</td><td>{kfmt(spot)}</td></tr></table>'


def exp_iso(code):
    """4DEC26 → 2026-12-04T08:00:00Z (Deribit експірує о 08:00 UTC); None, якщо код не розібрано."""
    m = re.match(r"^(\d{1,2})([A-Z]{3})(\d{2})$", str(code or ""))
    mon = {"JAN": 1, "FEB": 2, "MAR": 3, "APR": 4, "MAY": 5, "JUN": 6, "JUL": 7, "AUG": 8, "SEP": 9, "OCT": 10,
           "NOV": 11, "DEC": 12}
    if not m or m.group(2) not in mon:
        return None
    return f"20{m.group(3)}-{mon[m.group(2)]:02d}-{int(m.group(1)):02d}T08:00:00Z"


def exp_short(code):
    """4DEC26 → 04.12."""
    m = re.match(r"^(\d{1,2})([A-Z]{3})(\d{2})$", str(code or ""))
    mon = {"JAN": 1, "FEB": 2, "MAR": 3, "APR": 4, "MAY": 5, "JUN": 6, "JUL": 7, "AUG": 8, "SEP": 9, "OCT": 10,
           "NOV": 11, "DEC": 12}
    if not m or m.group(2) not in mon:
        return esc(code)
    return f"{int(m.group(1)):02d}.{mon[m.group(2)]:02d}"


def leg_label(lg, multi, many, contracts):
    act = "КУП" if lg.get("side") == "buy" else "ПРОД"
    q = lg.get("qty")
    mult = ""
    if isnum(q) and isnum(contracts) and contracts and abs(q / contracts - 1) > 1e-6:
        mult = f"{trim(q / contracts, 2)}× "
    if multi:
        return f'{mult}{act} {"колл" if lg.get("type") == "call" else "пут"} {kshort(lg.get("strike"))} · {exp_short(lg.get("expiry"))}'
    if many:
        return f'{mult}{act} {"C" if lg.get("type") == "call" else "P"} {kshort(lg.get("strike"))}'
    return f'{mult}{act} {"колл" if lg.get("type") == "call" else "пут"} {kfmt(lg.get("strike"))}'


def fit_len(text, cap=84, cw=5.9):
    """Текст ширший за чип стискаємо атрибутом textLength, а не обрізаємо."""
    return f' textLength="{cap}" lengthAdjust="spacingAndGlyphs"' if len(text) * cw > cap else ""


def _payoff(s):
    return [(p["price"], p["pnl"]) for p in lst(s.get("payoff"))
            if isinstance(p, dict) and isnum(p.get("price")) and isnum(p.get("pnl"))]


def _interp(pts, x):
    for (x1, y1), (x2, y2) in zip(pts, pts[1:]):
        if x1 <= x <= x2:
            return y1 + (y2 - y1) * ((x - x1) / (x2 - x1) if x2 != x1 else 0)
    return pts[0][1] if x < pts[0][0] else pts[-1][1]


def profit_regions(pts):
    """Ділянки ціни, де P&L > 0: [(від, до, відкрито_знизу, відкрито_згори)]."""
    out, cur = [], None
    for i, (x, y) in enumerate(pts):
        if y > 0 and cur is None:
            if i == 0:
                cur = [x, True]
            else:
                x0, y0 = pts[i - 1]
                cur = [x0 + (x - x0) * (-y0) / (y - y0) if y != y0 else x, False]
        elif y <= 0 and cur is not None:
            x0, y0 = pts[i - 1]
            xe = x0 + (x - x0) * y0 / (y0 - y) if y0 != y else x
            out.append((cur[0], xe, cur[1], False))
            cur = None
    if cur is not None:
        out.append((cur[0], pts[-1][0], cur[1], True))
    return out


HALO = ' stroke="var(--card)" stroke-width="3" stroke-linejoin="round" paint-order="stroke"'


def opt_svg(s, spot, compact=False):
    """Опціонна структура (§4): ноги драбиною страйків, P&L на експірацію горизонтально, ціна вертикально."""
    pts = _payoff(s)
    legs = [lg for lg in lst(s.get("legs")) if isinstance(lg, dict) and isnum(lg.get("strike"))]
    ml = s.get("max_loss")
    if len(pts) < 3 or not legs or not isnum(ml):
        return ""
    unl = bool(s.get("unlimited_profit"))
    em = s.get("em_usd")
    bes = [b for b in lst(s.get("breakevens")) if isnum(b)]
    strikes = sorted({lg["strike"] for lg in legs})
    if compact:
        W, H, FX0, FX1, PX, T, B = 220, 150, 8, 150, 156, 8, 142
    else:
        W, H, FX0, FX1, PX, T, B = 340, 282, 104, 256, 262, 14, 252
    ref = spot if isnum(spot) else (strikes[0] + strikes[-1]) / 2
    core = strikes + bes + ([ref - 1.2 * em, ref + 1.2 * em] if isnum(em) else [])
    lo, hi = max(min(core), pts[0][0]), min(max(core), pts[-1][0])
    if hi <= lo:
        lo, hi = pts[0][0], pts[-1][0]
    pad = 0.04 * (hi - lo)
    lo, hi = lo - pad, hi + pad

    def Y(v):
        return T + (hi - v) / (hi - lo) * (B - T)
    vis = [(x, y) for x, y in pts if lo <= x <= hi]
    vis = [(lo, _interp(pts, lo))] + vis + [(hi, _interp(pts, hi))]
    L = ml
    P = s.get("max_profit") if isnum(s.get("max_profit")) else 0
    P = max(P, max(y for _, y in vis), 0.01)
    k = (FX1 - FX0) / (L + P)
    kL = kP = k
    MINP = 10   # мінімальна ширина смуги прибутку в px: у кондора +$4 проти −$46 вона була б 2–3 px
    if P * k < MINP and L > 0:
        kP, kL = MINP / P, (FX1 - FX0 - MINP) / L
    x0 = FX0 + L * kL

    def X(pnl):
        return max(FX0, min(FX1, x0 + pnl * (kP if pnl > 0 else kL)))
    est = bool(s.get("estimated"))
    near = exp_short(s.get("expiry"))
    S = [f'<svg class="opsvg{" cmp" if compact else ""}" viewBox="0 0 {W} {H}" role="img" aria-label="'
         f'{esc(s.get("structure_label") or s.get("title") or "")}: прибуток і збиток на {near} залежно від ціни">']
    # ±1σ
    if isnum(em) and isnum(spot):
        y1, y2 = Y(min(spot + em, hi)), Y(max(spot - em, lo))
        S.append(f'<rect x="{FX0}" y="{y1:.1f}" width="{FX1 - FX0}" height="{y2 - y1:.1f}" fill="var(--cy)" fill-opacity=".06"/>')
        if not compact:
            # підписи ±1σ малюємо після кривої (нижче), щоб лінії їх не перекреслювали
            pass
    for kk in strikes:
        if lo <= kk <= hi:
            S.append(f'<line x1="{FX0}" x2="{FX1}" y1="{Y(kk):.1f}" y2="{Y(kk):.1f}" stroke="var(--line)"/>')
    # точні перетини нуля: без них полігон заливки зрізав кут і червоне виходило за криву (стренгл)
    zc = []
    for (xa, ya), (xb, yb) in zip(vis, vis[1:]):
        zc.append((xa, ya))
        if ya * yb < 0:
            zc.append((xa + (xb - xa) * (-ya) / (yb - ya), 0.0))
    vis = zc + [vis[-1]]
    # заливка прибутку і збитку
    curve = [(X(y), Y(x)) for x, y in vis]
    prof = [(X(max(y, 0)), Y(x)) for x, y in vis]
    loss = [(X(min(y, 0)), Y(x)) for x, y in vis]
    for poly, col in ((prof, "var(--up)"), (loss, "var(--down)")):
        ptxt = " ".join(f"{a:.1f},{b:.1f}" for a, b in poly)
        S.append(f'<polygon points="{x0:.1f},{Y(vis[0][0]):.1f} {ptxt} {x0:.1f},{Y(vis[-1][0]):.1f}" fill="{col}" fill-opacity=".22"/>')
    S.append(f'<line x1="{x0:.1f}" x2="{x0:.1f}" y1="{T}" y2="{B}" stroke="var(--mut)"/>')
    S.append(f'<polyline points="{" ".join(f"{a:.1f},{b:.1f}" for a, b in curve)}" fill="none" stroke="var(--ink)" '
             f'stroke-width="1.6" stroke-linejoin="round"{DASH53 if est else ""}/>')
    # прибуток росте за межею
    # ±1σ: усередині смуги біля правого краю поля, поверх ліній, з «ореолом» кольору тла
    # ±1σ: усередині смуги біля ЛІВОГО краю поля (праворуч колонка цін «макс +…» — там вони налазили)
    if isnum(em) and isnum(spot) and not compact:
        if spot + em <= hi:
            S.append(f'<text x="{FX0 + 3}" y="{Y(spot + em) + 11:.1f}" text-anchor="start" class="sg"{HALO}>+1σ</text>')
        if spot - em >= lo:
            S.append(f'<text x="{FX0 + 3}" y="{Y(spot - em) - 4:.1f}" text-anchor="start" class="sg"{HALO}>−1σ</text>')
    # над і під полем графіка (не на лінії прибутку), від осі нуля праворуч
    if pts[-1][0] > hi and pts[-1][1] > vis[-1][1] + 0.5:
        S.append(f'<text x="{x0 + 4:.1f}" y="{T - 3}" class="sg up"{HALO}>↑ {"без межі" if unl else "далі більше"}</text>')
    if pts[0][0] < lo and pts[0][1] > vis[0][1] + 0.5:
        S.append(f'<text x="{x0 + 4:.1f}" y="{B + 11}" class="sg up"{HALO}>↓ далі більше</text>')
    # беззбитки
    pcol_end = W - 2
    for b in bes:
        if lo <= b <= hi:
            S.append(f'<line x1="{FX0}" x2="{pcol_end if not compact else W - 2}" y1="{Y(b):.1f}" y2="{Y(b):.1f}" '
                     f'stroke="var(--ink)" stroke-opacity=".7" stroke-dasharray="1 3"/>')
    # ціна зараз
    if isnum(spot) and lo <= spot <= hi:
        yp = Y(spot)
        S.append(f'<line x1="{0 if compact else FX0}" x2="{PX - 4}" y1="{yp:.1f}" y2="{yp:.1f}" stroke="var(--cy)" stroke-width="1.3" stroke-dasharray="3 3"/>'
                 f'<circle cx="{FX0}" cy="{yp:.1f}" r="3.5" fill="var(--cy)"/>')
    # ноги
    contracts = s.get("contracts")
    multi = len({lg.get("expiry") for lg in legs}) > 1
    many = len(legs) > 4
    if compact:
        for kk in strikes:
            if lo <= kk <= hi:
                S.append(f'<line x1="{FX0 - 6}" x2="{FX0}" y1="{Y(kk):.1f}" y2="{Y(kk):.1f}" stroke="var(--mut)" stroke-width="2"/>')
    else:
        lg_sorted = sorted(legs, key=lambda lg: (-lg["strike"], lg.get("expiry") or ""))
        want = [Y(min(max(lg["strike"], lo), hi)) - 10 for lg in lg_sorted]
        got = spread_ys(want, 22, T - 4, B - 20)
        for lg, yw, yg in zip(lg_sorted, want, got):
            buy = lg.get("side") == "buy"
            S.append(f'<line x1="92" y1="{yg + 10:.1f}" x2="{FX0}" y2="{yw + 10:.1f}" stroke="var(--line)"/>')
            S.append(f'<rect x="2" y="{yg:.1f}" width="90" height="20" rx="6" '
                     + ('fill="#23274a" stroke="var(--ink)" stroke-opacity=".7"' if buy
                        else 'fill="var(--card)" stroke="var(--mut)" stroke-dasharray="3 2"')
                     + f'/><text x="47" y="{yg + 14:.1f}" text-anchor="middle" class="leg"{fit_len(leg_label(lg, multi, many, contracts))}>'
                       f'{esc(leg_label(lg, multi, many, contracts))}</text>')
    # колонка цін
    items = []
    for b in bes:
        if lo <= b <= hi:
            items.append((Y(b), f"БЕ {kfmt(b)}", "ink", pct_from(b, spot)))
        elif not compact:
            # беззбитковість поза полем графіка — стрілка на краю, щоб друга межа зони прибутку не зникала
            items.append((T + 6, f"БЕ {kfmt(b)} ↑", "ink", "вище поля") if b > hi else (B - 6, f"БЕ {kfmt(b)} ↓", "ink", "нижче поля"))
    if not compact:
        # макс. прибуток і збиток — за повним payoff (а не лише видимою частиною), підпис притиснуто до краю поля
        full_mx, full_mn = max(y for _, y in pts), min(y for _, y in pts)
        if unl:
            items.append((T + 6, "+ без межі ↑", "up", ""))
        for val, cls, sign in (((full_mx, "up", "+"),) if not unl else ()) + ((full_mn, "dn", MINUS),):
            if (sign == "+" and val <= 0) or (sign == MINUS and val >= 0):
                continue
            tol = max(abs(val) * 0.01, 0.5)
            segs, cur = [], []
            for x, y in pts:
                if abs(y - val) <= tol:
                    cur.append(x)
                elif cur:
                    segs.append(cur)
                    cur = []
            if cur:
                segs.append(cur)
            shown = ml if sign == MINUS and isnum(ml) else (s.get("max_profit") if isnum(s.get("max_profit")) else abs(val))
            for seg in segs[:2]:
                z0, z1 = min(seg), max(seg)
                lab = f"макс {sign}${fnum(abs(shown), 0)}"
                if z1 >= pts[-1][0] - 1e-9 and z0 > pts[0][0]:
                    sub = f"≥ {kfmt(z0)}"
                elif z0 <= pts[0][0] + 1e-9 and z1 < pts[-1][0]:
                    sub = f"≤ {kfmt(z1)}"
                else:
                    sub = f"{kfmt(z0)}–{kfmt(z1)}" if z1 - z0 > (hi - lo) * 0.01 else f"≈ {kfmt(z0)}"
                ypos = max(T + 6, min(B - 6, Y((max(z0, lo) + min(z1, hi)) / 2)))
                items.append((ypos, lab, cls, sub))
    if isnum(spot) and lo <= spot <= hi:
        items.append((Y(spot), f"зараз {kfmt(spot)}", "now", ""))
    want = [it[0] - 4 for it in items]
    got = spread_ys(want, 22 if compact else 31, T + 8, B - 10)   # 31: дворядковий підпис + ≥14 px до лінії «зараз»
    for (yw, l1, c1, l2), yg in zip(items, got):
        if c1 == "now":
            wpx = len(l1) * (6.0 if compact else 6.6) + 10
            px_ = min(PX, W - wpx - 1)
            if abs(yg + 1.5 - (yw + 4)) > 3:   # пігулку відсунуто від її лінії — тонка виноска до лінії «зараз»
                S.append(f'<path d="M{PX - 4:.1f},{yw + 4:.1f} L{px_ - 1:.1f},{yg + 1.5:.1f}" stroke="var(--cy)" '
                         f'stroke-width="1" fill="none" opacity=".8"/>')
            S.append(f'<rect x="{px_:.0f}" y="{yg - 7:.1f}" width="{wpx:.0f}" height="17" rx="8.5" fill="var(--card)"/>'
                     f'<rect x="{px_:.0f}" y="{yg - 7:.1f}" width="{wpx:.0f}" height="17" rx="8.5" fill="var(--cy)" fill-opacity=".15"/>'
                     f'<text x="{px_ + 5:.0f}" y="{yg + 5:.1f}" class="lb cy">{esc(l1)}</text>')
            continue
        S.append(f'<text x="{PX}" y="{yg:.1f}" class="lb {c1}"{HALO}>{esc(l1)}</text>'
                 + (f'<text x="{PX}" y="{yg + 13:.1f}" class="lp"{HALO}>{esc(l2)}</text>' if l2 and not compact else ""))
    if not compact:
        ax = [(FX0, f"{MINUS}${fnum(L, 0)}", "start"), (x0, "0", "middle"),
              (FX1, "→ без межі" if unl else f"+${fnum(P, 0)}", "end")]
        for xx, tt, anc in ax:
            if anc == "middle" and (x0 - FX0 < 30 or FX1 - x0 < 30):
                continue
            S.append(f'<text x="{xx:.1f}" y="{H - 6}" text-anchor="{anc}" class="ax">{esc(tt)}</text>')
    S.append("</svg>")
    return "".join(S)


def opt_sentence(s, spot):
    """Одне речення простими словами (§4.6 п.1) — з даних, рутина його не пише."""
    pts = _payoff(s)
    if len(pts) < 3:
        return ""
    asset = esc(s.get("asset", ""))
    when = f'{exp_short(s.get("expiry"))} о 08:00 UTC'
    regs = profit_regions(pts)

    def px(v):
        return f'{kfmt(v)}' + (f' ({pct_from(v, spot)} від зараз)' if isnum(spot) else "")
    if s.get("view") == "hedge":
        b = s.get("breakevens") or []
        first = f'Страхує монети від падіння нижче {px(b[0])}; коштує {usd((s.get("net") or {}).get("usd"))}.' if b else ""
    elif not regs:
        first = "За цінами розрахунку структура не має ділянки прибутку."
    elif len(regs) == 1:
        a, b, open_lo, open_hi = regs[0]
        # сітка payoff (±3σ) може не дійти до другої беззбитковості (діагональ, календар): тоді зона не відкрита,
        # а закінчується на ній — інакше речення «вище X» хибне
        bes_all = sorted(x for x in lst(s.get("breakevens")) if isnum(x))
        if open_hi and any(x > a + 1 for x in bes_all):
            b, open_hi = min(x for x in bes_all if x > a + 1), False
        if open_lo and any(x < b - 1 for x in bes_all):
            a, open_lo = max(x for x in bes_all if x < b - 1), False
        if open_hi and not open_lo:
            first = f"Заробляє, якщо {when} {asset} буде вище {px(a)}."
        elif open_lo and not open_hi:
            first = f"Заробляє, якщо {when} {asset} буде нижче {px(b)}."
        else:
            first = f"Заробляє, якщо {when} {asset} буде між {kfmt(a)} і {kfmt(b)}."
    elif len(regs) == 2 and regs[0][2] and regs[-1][3]:
        first = f"Потрібен рух: заробляє, якщо {when} {asset} буде нижче {px(regs[0][1])} або вище {px(regs[1][0])}."
    else:
        first = f"Заробляє, якщо {when} {asset} буде в одній із зон: " + ", ".join(f"{kfmt(a)}–{kfmt(b)}" for a, b, _, _ in regs) + "."
    parts = [first]
    mp, ml = s.get("max_profit"), s.get("max_loss")
    if s.get("unlimited_profit"):
        parts.append("Прибуток угору не обмежений.")
    elif isnum(mp):
        parts.append(f"Найбільше +${fnum(mp, 0)}.")
    if isnum(ml):
        parts.append(f"Найбільше {MINUS}${fnum(ml, 0)} — більше втратити не можна.")
    if isnum(s.get("pop")):
        parts.append(f"Шанс прибутку за цінами опціонів ≈{s['pop'] * 100:.0f}%.")
    if s.get("estimated"):
        parts.append(f"Дальня нога оцінена за формулою, реальний результат залежить від IV на {exp_short(s.get('expiry'))}.")
    return " ".join(parts)


def gauge_svg(v):
    """Шкала перекосу −3…+3 в один рядок. Мінус = шорти переповнені = паливо вгору (зелене), плюс = паливо вниз."""
    if not isnum(v):
        return ""
    v = max(-3, min(3, int(round(v))))
    S = ['<svg class="gauge" viewBox="0 0 330 30" role="img" '
         f'aria-label="індекс перекосу {v} зі шкали від −3 до +3: мінус — паливо вгору, плюс — паливо вниз">']
    S.append('<text x="0" y="17" class="ge l">паливо вгору ←</text>')
    for i, k in enumerate(range(-3, 4)):
        x = 96 + i * 20
        col = "var(--up)" if k < 0 else "var(--down)" if k > 0 else "var(--mut)"
        on = k == v
        op = 0.95 if on else 0.35
        S.append(f'<rect x="{x}" y="{6 if on else 9}" width="17" height="{14 if on else 8}" rx="3" fill="{col}" fill-opacity="{op:.2f}"/>')
        if on:
            lab = (MINUS + str(-k)) if k < 0 else ("+" + str(k) if k > 0 else "0")
            S.append(f'<text x="{x + 8.5}" y="29" text-anchor="middle" class="gl on">{lab}</text>')
    S.append('<text x="330" y="17" text-anchor="end" class="ge s">→ паливо вниз</text>')
    S.append("</svg>")
    return "".join(S)


def mini_scale(score):
    if not isnum(score):
        return ""
    s = max(-1, min(1, int(round(score))))
    S = ['<svg class="mscale" viewBox="0 0 96 12" aria-hidden="true">']
    for i, k in enumerate((-1, 0, 1)):
        col = "var(--sk-s)" if k < 0 else "var(--sk-l)" if k > 0 else "var(--mut)"
        op = 0.95 if k == s else 0.15
        S.append(f'<rect x="{1 + i * 32}" y="2" width="30" height="8" rx="2.5" fill="{col}" fill-opacity="{op}"/>')
    S.append("</svg>")
    return "".join(S)


def spark(vals, up):
    vals = [v for v in vals if isnum(v)]
    if len(vals) < 3:
        return ""
    vals = vals[-48:]
    lo, hi = min(vals), max(vals)
    rng = (hi - lo) or 1
    n = len(vals)
    pts = " ".join(f"{i / (n - 1) * 100:.2f},{2 + 16 * (1 - (v - lo) / rng):.2f}" for i, v in enumerate(vals))
    col = "var(--up)" if up else "var(--down)"
    return (f'<svg class="spark" viewBox="0 0 100 20" preserveAspectRatio="none" aria-hidden="true">'
            f'<polyline points="{pts}" fill="none" stroke="{col}" stroke-width="1.3" '
            f'vector-effect="non-scaling-stroke" stroke-linejoin="round"/></svg>')


def price_chart(sym, vals, levels, wk_chg=None):
    """Тижневий графік: лінія кольору активу, вісь Y (3 мітки), лінії рівнів з підписами праворуч.
    levels: [(ціна, "sup"|"res", підпис)]. Підписи — HTML поверх SVG, тож шрифт не розтягується."""
    col = "var(--btc)" if sym == "BTC" else "var(--eth)"
    if len(vals) < 3:
        return (f'<div class="chartbox"><div class="chdr"><span class="cl {sym.lower()}">{sym}</span></div>'
                '<div class="empty">Даних немає: свічки Deribit.</div></div>')
    W, H, pad = 100.0, 46.0, 4.0
    lo, hi = min(vals), max(vals)
    vis = [lv for lv in levels if isnum(lv[0])]
    rng = (hi - lo) or 1
    n = len(vals)
    def y(v):
        return pad + (H - 2 * pad) * (1 - (v - lo) / rng)
    def x(i):
        return i / (n - 1) * W
    line = " ".join(f"{x(i):.2f},{y(v):.2f}" for i, v in enumerate(vals))
    area = f"0,{H} {line} {W},{H}"
    gid = f"cg{sym}"
    lvls, labs = "", []
    for v, kind, tag in vis:
        if not lo <= v <= hi:
            continue
        yy = y(v)
        c2 = "var(--up)" if kind == "sup" else "var(--down)"
        lvls += (f'<line x1="0" y1="{yy:.1f}" x2="100" y2="{yy:.1f}" stroke="{c2}" '
                 f'stroke-width=".5" stroke-dasharray="2 2" opacity=".7" vector-effect="non-scaling-stroke"/>')
        labs.append((yy / H * 100, f'{kp(v).replace("$", "")} {tag}'.strip(), kind))
    # підписи рівнів без накладань (мінімум 11% висоти між ними)
    labs.sort()
    placed, lab_html = [], ""
    for top, txt, kind in labs:
        if any(abs(top - t) < 11 for t in placed):
            continue
        placed.append(top)
        lab_html += f'<span class="lvlab {kind}" style="top:{top:.1f}%">{esc(txt)}</span>'
    yax = "".join(f'<span class="yax" style="top:{y(v) / H * 100:.1f}%">{kp(v).replace("$", "")}</span>'
                  for v in (hi, (hi + lo) / 2, lo))
    out = [l for l in (f'{l[2]}' for l in vis if not lo <= l[0] <= hi)]
    far = (f'<div class="cap">поза тижневим діапазоном: '
           + ", ".join(esc(f"{kp(v).replace('$', '')} {t}".strip()) for v, _, t in vis if not lo <= v <= hi) + "</div>") if out else ""
    chg = ""
    if isnum(wk_chg):
        chg = f' <span class="chg {"up" if wk_chg >= 0 else "down"}">{"▲" if wk_chg >= 0 else "▼"}{abs(wk_chg):.1f}% за тиждень</span>'
    return (
        f'<div class="chartbox"><div class="chdr"><span class="cl {sym.lower()}">{sym}{chg}</span>'
        f'<span class="cmm">макс. {usd(hi)} · мін. {usd(lo)}</span></div>'
        f'<div class="pcw"><div class="yaxw">{yax}</div><div class="pcin">'
        f'<svg class="bigspark" viewBox="0 0 100 46" preserveAspectRatio="none" aria-hidden="true">'
        f'<defs><linearGradient id="{gid}" x1="0" y1="0" x2="0" y2="1">'
        f'<stop offset="0" stop-color="{col}" stop-opacity=".26"/>'
        f'<stop offset="1" stop-color="{col}" stop-opacity="0"/></linearGradient></defs>'
        f'{lvls}<polygon points="{area}" fill="url(#{gid})"/>'
        f'<polyline points="{line}" fill="none" stroke="{col}" stroke-width="1.6" '
        f'vector-effect="non-scaling-stroke" stroke-linejoin="round"/>'
        f'<circle cx="100" cy="{y(vals[-1]):.1f}" r="1.6" fill="{col}"/></svg>{lab_html}</div></div>{far}</div>')


def line_curve(vals, ref=0.25, note="", W=340):
    """Крива ковзного Брайера (вада v2 №13): висота 120, мітки 0.15 / 0.25 по Y, пунктир «монетка 0.25»
    підписаний прямо на лінії. Вісь перевернута: менший Брайер вище, тож «вгору» = краще."""
    vals = [v for v in vals if isnum(v)]
    if len(vals) < 2:
        return '<div class="empty">Замало даних для кривої.</div>'
    H, L, R, T, B = 120, 40, W - 8, 10, 108
    lo = min(min(vals), 0.15) - 0.01
    hi = max(max(vals), ref) + 0.01
    n = len(vals)

    def y(v):
        return T + (v - lo) / (hi - lo) * (B - T)

    def x(i):
        return L + i / (n - 1) * (R - L)
    pts = " ".join(f"{x(i):.1f},{y(v):.1f}" for i, v in enumerate(vals))
    col = brier_color(vals[-1])
    S = [f'<svg class="curve" viewBox="0 0 {W} {H}" role="img" aria-label="ковзний Брайер у часі">']
    for t in (0.15, ref):
        S.append(f'<line x1="{L}" x2="{R}" y1="{y(t):.1f}" y2="{y(t):.1f}" stroke="var(--line)"'
                 f'{DASH43 if t == ref else ""}/>'
                 f'<text x="{L - 5}" y="{y(t) + 4:.1f}" text-anchor="end" class="ax">{t:.2f}</text>')
    S.append(f'<text x="{R}" y="{y(ref) - 4:.1f}" text-anchor="end" class="ax">монетка 0.25</text>')
    S.append(f'<polyline points="{pts}" fill="none" stroke="{col}" stroke-width="2" stroke-linejoin="round"/>'
             f'<circle cx="{x(n - 1):.1f}" cy="{y(vals[-1]):.1f}" r="3" fill="{col}"/>'
             f'<text x="{x(n - 1) - 6:.1f}" y="{y(vals[-1]) + 15:.1f}" text-anchor="end" class="ax">{vals[-1]:.3f}</text></svg>')
    return "".join(S) + (f'<div class="cap">вісь перевернута: лінія вище = прогнози точніші; вище пунктиру = краще '
                         f'за «монетку» 0.25{note}</div>')


def calib_svg(bins):
    pts = [b for b in lst(bins) if isnum(g(b, "p_mean")) and isnum(g(b, "hit_rate")) and isnum(g(b, "n"))]
    if not pts:
        return '<div class="empty">Замало даних для калібрування.</div>'
    W, H, L, R, T, B = 300, 214, 34, 290, 24, 184
    def X(p):
        return L + p * (R - L)
    def Y(p):
        return B - p * (B - T)
    maxn = max(b["n"] for b in pts) or 1
    S = [f'<svg class="calib" viewBox="0 0 {W} {H}" role="img" aria-label="калібрування прогнозів">',
         f'<rect x="{L}" y="{T}" width="{R - L}" height="{B - T}" fill="none" stroke="var(--line)"/>']
    for t in (0.25, 0.5, 0.75):
        S.append(f'<line x1="{X(t):.0f}" y1="{T}" x2="{X(t):.0f}" y2="{B}" stroke="var(--line)" stroke-width=".6"/>'
                 f'<line x1="{L}" y1="{Y(t):.0f}" x2="{R}" y2="{Y(t):.0f}" stroke="var(--line)" stroke-width=".6"/>')
    S.append(f'<line x1="{X(0)}" y1="{Y(0)}" x2="{X(1)}" y2="{Y(1)}" stroke="var(--mut)" stroke-dasharray="4 3"/>')
    for b in pts:
        r = 3 + 7 * math.sqrt(b["n"] / maxn)
        col = "var(--up)" if abs(b["hit_rate"] - b["p_mean"]) <= 0.1 else "var(--warn)"
        S.append(f'<circle cx="{X(b["p_mean"]):.1f}" cy="{Y(b["hit_rate"]):.1f}" r="{r:.1f}" fill="{col}" '
                 f'fill-opacity=".55" stroke="{col}"><title>p≈{b["p_mean"]:.2f}: сталося {b["hit_rate"] * 100:.0f}% · n = {b["n"]}</title></circle>')
    for t, lab in ((0, "0"), (0.5, "0.5"), (1, "1")):
        S.append(f'<text x="{X(t):.0f}" y="{B + 14}" text-anchor="middle" class="ax">{lab}</text>'
                 f'<text x="{L - 6}" y="{Y(t) + 4:.0f}" text-anchor="end" class="ax">{lab}</text>')
    S.append(f'<text x="{(L + R) / 2:.0f}" y="{H - 2}" text-anchor="middle" class="ax">ми казали p →</text>')
    # підпис осі Y горизонтально над віссю: не налазить на мітку 0.5
    S.append(f'<text x="{L - 6}" y="{T - 10}" text-anchor="start" class="ax">↑ сталося</text>')
    S.append("</svg>")
    return "".join(S)


def dual(make):
    """Два варіанти SVG: вузький (телефон) і широкий (десктоп). viewBox ≈ реальна ширина в пікселях,
    тож шрифт графіка лишається 11–12 px на будь-якій ширині, а не розтягується разом з контейнером."""
    return f'<div class="vn">{make(330)}</div><div class="vw">{make(700)}</div>'


def eq_svg(curve, log=True, start=500.0, target=5e6, W=320, H=None):
    pts = [(g(p, "date"), g(p, "equity")) for p in lst(curve) if isnum(g(p, "equity")) and g(p, "equity") > 0]
    if not log:
        pts = pts[-30:]
    if not pts:
        return '<div class="empty">Крива з\'явиться після першого дня рахунку.</div>'
    H = H or (130 if log else 170)
    L, R, T, B = 48, W - 8, 10, H - 22
    S = [f'<svg class="eqc" viewBox="0 0 {W} {H}" style="max-width:{W}px" role="img" aria-label="крива капіталу">']
    if log:
        lo = math.log10(min(start, min(e for _, e in pts)) * 0.8)
        hi = math.log10(target)
        def Y(e):
            return B - (math.log10(e) - lo) / (hi - lo) * (B - T)
        for m, lab in ((500, "$500"), (5e3, "$5k"), (5e4, "$50k"), (5e5, "$500k"), (5e6, "$5M")):
            yy = Y(m)
            S.append(f'<line x1="{L}" y1="{yy:.1f}" x2="{R}" y2="{yy:.1f}" stroke="var(--line)" '
                     f'stroke-dasharray="{"0" if m == 500 else "3 3"}"/>'
                     f'<text x="{L - 6}" y="{yy + 3.5:.1f}" text-anchor="end" class="ax">{lab}</text>')
    else:
        es = [e for _, e in pts] + [start]
        lo, hi = min(es), max(es)
        pad = (hi - lo) * 0.12 or hi * 0.01
        lo, hi = lo - pad, hi + pad
        def Y(e):
            return B - (e - lo) / (hi - lo) * (B - T)
        for v in (hi - pad, lo + pad):
            S.append(f'<text x="{L - 6}" y="{Y(v) + 3.5:.1f}" text-anchor="end" class="ax">{usd(v)}</text>'
                     f'<line x1="{L}" y1="{Y(v):.1f}" x2="{R}" y2="{Y(v):.1f}" stroke="var(--line)" stroke-width=".6"/>')
        if lo <= start <= hi:
            S.append(f'<line x1="{L}" y1="{Y(start):.1f}" x2="{R}" y2="{Y(start):.1f}" stroke="var(--mut)" '
                     f'stroke-dasharray="3 3"/>')
    n = len(pts)
    def X(i):
        return L + (i / (n - 1) if n > 1 else 1) * (R - L)
    line = " ".join(f"{X(i):.1f},{Y(e):.1f}" for i, (_, e) in enumerate(pts))
    up = pts[-1][1] >= start
    col = "var(--up)" if up else "var(--down)"
    gid = "eqg" + ("l" if log else "n") + ("-m" if W < 500 else "-d")   # dual(): унікальний id для кожного варіанта
    if n > 1:
        S.append(f'<defs><linearGradient id="{gid}" x1="0" y1="0" x2="0" y2="1">'
                 f'<stop offset="0" stop-color="{col}" stop-opacity=".25"/>'
                 f'<stop offset="1" stop-color="{col}" stop-opacity="0"/></linearGradient></defs>'
                 f'<polygon points="{X(0):.1f},{B} {line} {X(n - 1):.1f},{B}" fill="url(#{gid})"/>'
                 f'<polyline points="{line}" fill="none" stroke="{col}" stroke-width="1.8" stroke-linejoin="round"/>')
    S.append(f'<circle cx="{X(n - 1):.1f}" cy="{Y(pts[-1][1]):.1f}" r="3" fill="{col}"/>')
    S.append(f'<text x="{L}" y="{H - 4}" class="ax">{dm(pts[0][0])}</text>'
             f'<text x="{R}" y="{H - 4}" text-anchor="end" class="ax">{dm(pts[-1][0])}</text>')
    S.append("</svg>")
    return "".join(S)


def eq_pct_svg(curve, start=500.0, W=340, H=170):
    """30 днів рахунку у % від старту (вада v2 №4): межі не вужчі за ±2%, мітка 0% штрихом, 3 дати."""
    pts = [(g(p, "date"), g(p, "equity")) for p in lst(curve) if isnum(g(p, "equity")) and g(p, "equity") > 0][-30:]
    if not pts:
        return '<div class="empty">Крива з\'явиться після першого дня рахунку.</div>'
    pc = [(e / start - 1) * 100 for _, e in pts]
    lo, hi = min(-2.0, min(pc)) - 0.5, max(2.0, max(pc)) + 0.5
    L, R, T, B = 46, W - 8, 10, H - 24

    def Y(v):
        return B - (v - lo) / (hi - lo) * (B - T)
    n = len(pts)

    def X(i):
        return L + (i / (n - 1) if n > 1 else 1) * (R - L)
    S = [f'<svg class="eqc" viewBox="0 0 {W} {H}" role="img" aria-label="рахунок за 30 днів у відсотках від старту">']
    for v in (hi - 0.5, (hi + lo) / 2, lo + 0.5, 0.0):
        dash = ' stroke-dasharray="4 3"' if v == 0 else ""
        stroke = "var(--mut)" if v == 0 else "var(--line)"
        S.append(f'<line x1="{L}" x2="{R}" y1="{Y(v):.1f}" y2="{Y(v):.1f}" stroke="{stroke}"{dash} stroke-width="{1 if v == 0 else .6}"/>'
                 f'<text x="{L - 6}" y="{Y(v) + 3.5:.1f}" text-anchor="end" class="ax">{pct(v, 1, True) if v else "0%"}</text>')
    line = " ".join(f"{X(i):.1f},{Y(v):.1f}" for i, v in enumerate(pc))
    col = "var(--up)" if pc[-1] >= 0 else "var(--down)"
    if n > 1:
        S.append(f'<polyline points="{line}" fill="none" stroke="{col}" stroke-width="2" stroke-linejoin="round"/>')
    S.append(f'<circle cx="{X(n - 1):.1f}" cy="{Y(pc[-1]):.1f}" r="3" fill="{col}"/>')
    for i, anc in ((0, "start"), ((n - 1) // 2, "middle"), (n - 1, "end")):
        S.append(f'<text x="{X(i):.1f}" y="{H - 6}" text-anchor="{anc}" class="ax">{dm(pts[i][0])}</text>')
    S.append("</svg>")
    return "".join(S)


def gap_svg(gp, spot):
    fri, op, mir = g(gp, "fri_close"), g(gp, "open"), g(gp, "mirror_level")
    if not isnum(fri) or not isnum(op):
        return ""
    vals = [v for v in (fri, op, mir, spot) if isnum(v)]
    lo, hi = min(vals), max(vals)
    span = (hi - lo) or hi * 0.01
    lo, hi = lo - span * 0.1, hi + span * 0.1
    def X(v):
        return 8 + (v - lo) / (hi - lo) * 304
    col = "var(--up)" if op > fri else "var(--down)"
    a, b = sorted((X(fri), X(op)))
    S = [f'<svg class="gapsvg" viewBox="0 0 320 {68 if isnum(spot) else 56}" role="img" aria-label="геп CME">',
         '<line x1="4" y1="28" x2="316" y2="28" class="lx"/>']
    if g(gp, "filled"):
        S.append(f'<rect x="{a:.1f}" y="22" width="{max(b - a, 2):.1f}" height="12" rx="3" fill="none" '
                 f'stroke="{col}" stroke-dasharray="3 2.5"/>')
    else:
        S.append(f'<rect x="{a:.1f}" y="22" width="{max(b - a, 2):.1f}" height="12" rx="3" fill="{col}" fill-opacity=".35"/>')
    S.append(f'<circle cx="{X(fri):.1f}" cy="28" r="4.5" fill="var(--bg)" stroke="var(--ink)" stroke-width="1.6"/>'
             f'<circle cx="{X(op):.1f}" cy="28" r="4.5" fill="var(--ink)"/>')
    top = [(X(fri), "пт", "ld", 0), (X(op), "відкр.", "ld", 1)]
    bot = [(X(fri), kp(fri).replace("$", ""), "lp", 0), (X(op), kp(op).replace("$", ""), "lp", 1)]
    if isnum(mir):
        S.append(f'<line x1="{X(mir):.1f}" y1="20" x2="{X(mir):.1f}" y2="36" stroke="var(--warn)" stroke-width="2"/>')
        top.append((X(mir), "дзеркало", "ld wn", 2))
        bot.append((X(mir), kp(mir).replace("$", ""), "lp wn", 2))
    if isnum(spot):
        S.append(f'<line x1="{X(spot):.1f}" y1="17" x2="{X(spot):.1f}" y2="56" stroke="var(--cy)" '
                 f'stroke-width="1.3" stroke-dasharray="2.5 2"/>')
    S.append(_labels(top, 12))
    S.append(_labels(bot, 52))
    if isnum(spot):
        S.append(_labels([(X(spot), "зараз " + kp(spot).replace("$", ""), "ld cy", 0)], 66))
    S.append("</svg>")
    return "".join(S)


def short_px(v):
    if v >= 10000:
        return "$" + trim(v / 1000, 1) + "k"
    if v >= 1000:
        return "$" + trim(v / 1000, 2) + "k"
    return f"${v:.0f}"


def walls_svg(strikes, spot, mp, walls=(), W=340):
    """Карта опціонних стін: OI коллів угору (зелені) і путів униз (червоні) по страйках.
    Домен осі X завжди містить ціну, max pain і обидві стіни; страйки за межею — стрілкою."""
    strikes = [s for s in lst(strikes) if isnum(g(s, "k")) and isnum(g(s, "c")) and isnum(g(s, "p"))]
    ref = spot if isnum(spot) else mp
    if not strikes or not isnum(ref):
        return ""
    must = [v for v in (spot, mp, *walls) if isnum(v)]
    lo_d = min([ref * 0.85] + must)
    hi_d = max([ref * 1.15] + must)
    maxoi = max((s["c"] + s["p"]) for s in strikes) or 1
    kept = [s for s in strikes if (s["c"] + s["p"]) >= maxoi * 0.03 and lo_d <= s["k"] <= hi_d]
    cap = max(12, min(30, W // 22))
    if len(kept) > cap:
        keep_k = {v for v in walls if isnum(v)}
        kept = sorted(kept, key=lambda s: (s["k"] not in keep_k, -(s["c"] + s["p"])))[:cap]
    kept.sort(key=lambda s: s["k"])
    if not kept:
        return ""
    outside = [s for s in strikes if (s["c"] + s["p"]) >= maxoi * 0.25 and not lo_d <= s["k"] <= hi_d]
    lo, hi = min([s["k"] for s in kept] + must), max([s["k"] for s in kept] + must)
    pad = (hi - lo) * 0.05 or hi * 0.01
    lo, hi = lo - pad, hi + pad
    L, Rr, top, half = 14, W - 14, 48, 58
    y0 = top + half
    H = y0 + half + 26
    def X(v):
        return L + (v - lo) / (hi - lo) * (Rr - L)
    maxbar = max(max(s["c"] for s in kept), max(s["p"] for s in kept)) or 1
    steps = sorted({b["k"] - a["k"] for a, b in zip(kept, kept[1:]) if b["k"] > a["k"]})
    step_px = (X(lo + steps[0]) - X(lo)) if steps else 20
    bw = max(2.5, min(14.0, step_px * 0.7))
    S = [f'<svg class="walls" viewBox="0 0 {W} {H}" style="max-width:{W}px" role="img" aria-label="опціонні стіни за страйками">']
    S.append(f'<line x1="{L}" y1="{y0}" x2="{Rr}" y2="{y0}" stroke="var(--line)" stroke-width="1"/>')
    for s in kept:
        x = X(s["k"])
        ch = s["c"] / maxbar * half
        ph = s["p"] / maxbar * half
        tip = f'<title>{short_px(s["k"])}: колли {fnum(s["c"])} · пути {fnum(s["p"])}</title>'
        if ch > 0.4:
            S.append(f'<rect x="{x - bw / 2:.1f}" y="{y0 - ch:.1f}" width="{bw:.1f}" height="{ch:.1f}" rx="1.5" fill="var(--up)" opacity=".8">{tip}</rect>')
        if ph > 0.4:
            S.append(f'<rect x="{x - bw / 2:.1f}" y="{y0:.1f}" width="{bw:.1f}" height="{ph:.1f}" rx="1.5" fill="var(--down)" opacity=".8">{tip}</rect>')
    if isnum(spot):
        S.append(f'<line x1="{X(spot):.1f}" y1="{top - 10}" x2="{X(spot):.1f}" y2="{y0 + half}" stroke="var(--cy)" stroke-width="1.3" stroke-dasharray="4 3"/>')
        # підпис ціни — з протилежного від max pain боку своєї лінії, щоб не перетинав пунктир max pain
        lab_px = "ціна " + kp(spot).replace("$", "")
        wl = len(lab_px) * 6.6
        left = isnum(mp) and mp > spot
        xs = X(spot) + (-4 if left else 4)
        if left and xs - wl < 2:
            left, xs = False, X(spot) + 4
        elif not left and xs + wl > W - 2:
            left, xs = True, X(spot) - 4
        S.append(f'<text x="{xs:.1f}" y="{top - 14}" class="ax cy" text-anchor="{"end" if left else "start"}">{esc(lab_px)}</text>')
    if isnum(mp):
        # max pain — рядком вище, якщо підписи ціни й max pain наклались би
        lab_mp = f"max pain {short_px(mp)}"
        clash = isnum(spot) and abs(X(mp) - X(spot)) < max(60, (len(lab_mp) + 11) * 3.8)
        S.append(f'<line x1="{X(mp):.1f}" y1="{top - (22 if clash else 10)}" x2="{X(mp):.1f}" y2="{y0 + half}" stroke="var(--warn)" stroke-width="1.2" stroke-dasharray="3 3"/>')
        S.append(_labels([(X(mp), lab_mp, "ax wn", 0)], top - (26 if clash else 14), W, 7.2))
    # підписуємо всі помітні страйки (стіни, топ за OI, краї); якщо тісно (< 28 px) — під кутом −45° (вада v2 №3)
    tk = sorted({kept[0]["k"], kept[-1]["k"], *[v for v in walls if isnum(v)],
                 *[s_["k"] for s_ in sorted(kept, key=lambda s_: -(s_["c"] + s_["p"]))[:8]]})
    gaps = [X(b) - X(a) for a, b in zip(tk, tk[1:])]
    if gaps and min(gaps) < 28:
        for v in tk:
            S.append(f'<text x="{X(v):.1f}" y="{y0 + half + 12}" class="ax" text-anchor="end" '
                     f'transform="rotate(-45 {X(v):.1f} {y0 + half + 12})">{short_px(v)}</text>')
        S[0] = S[0].replace(f'viewBox="0 0 {W} {H}"', f'viewBox="0 0 {W} {H + 32}"')
    else:
        S.append(_labels([(X(v), short_px(v), "ax", i) for i, v in enumerate(tk)], y0 + half + 16, W, 7.2))
    if outside:
        far = max(outside, key=lambda s: s["c"] + s["p"])
        side_right = far["k"] > hi
        S.append(f'<text x="{Rr if side_right else L}" y="10" class="ax mut" text-anchor="{"end" if side_right else "start"}">'
                 f'{"→" if side_right else "←"} {short_px(far["k"])}: OI {fnum(far["c"] + far["p"])}</text>')
    S.append("</svg>")
    return "".join(S)


def walls_legend():
    return ('<div class="smlegend"><span class="smd buy"></span>колли — опір згори'
            '<span class="smd sell"></span>пути — підтримка знизу'
            '<span class="smd mp"></span>max pain<span class="smd px"></span>ціна</div>')


# ============================================================ блоки v1 («Фон», китів)

def _flow_kind(t):
    k = str(t.get("t", "")).lower()
    return "call" if k.startswith(("кол", "call", "c")) else "put" if k.startswith(("пут", "put", "p")) else ""


def _flow_size(t):
    m = re.search(r"[\d.]+", str(t.get("sz", "")).replace(",", "."))
    try:
        return float(m.group(0)) if m else 0.0
    except ValueError:
        return 0.0


def flow_verdict_uk(trades):
    """Вижимка потоку українською з чисел угод (тексти звіту v1 — російською, їх не показуємо)."""
    agg = {}
    for t in trades:
        side = "sell" if str(t.get("s", "")).startswith("s") else "buy"
        agg[(side, _flow_kind(t))] = agg.get((side, _flow_kind(t)), 0) + _flow_size(t)
    bp, sp, bc, sc = (agg.get(k, 0) for k in (("buy", "put"), ("sell", "put"), ("buy", "call"), ("sell", "call")))
    bear, bull = bp + sc, bc + sp
    if not (bear or bull):
        return "Великих угод з розміром немає.", "—"
    if bear > bull * 1.3:
        v = "Великі гравці переважно купують захист униз (пути) або продають колли: чекають тиску або бокового руху."
        net = "переважають купівлі путів"
    elif bull > bear * 1.3:
        v = "Великі гравці переважно купують колли або продають пути: ставлять, що глибокого падіння не буде."
        net = "переважають бичачі угоди"
    else:
        v = "Великі угоди врівноважені: захист униз і ставки вгору приблизно порівну."
        net = "рівновага"
    return v, net


def render_flow(fl):
    if not fl or not isinstance(fl, dict):
        return ""
    trades = [t for t in (fl.get("trades") or []) if isinstance(t, dict)]
    verdict, net = flow_verdict_uk(trades)
    chips_ = ""
    if fl.get("pc"):
        chips_ += f'<span class="fchip">P/C: {esc(numfix(fl["pc"]))}</span>'
    sk = re.findall(r"[+−-]?\d+(?:[.,]\d+)?", str(fl.get("skew") or ""))
    if sk:
        dear = "пути дорожчі" if not sk[0].startswith(("-", "−")) else "колли дорожчі"
        chips_ += f'<span class="fchip">Скью: {esc("…".join(sk[:2]))} ({dear})</span>'
    chips_ += f'<span class="fchip">Нетто: {esc(net)}</span>'
    if fl.get("range"):
        chips_ += f'<span class="fchip hot">очікуваний коридор {esc(numfix(fl["range"]))}</span>'
    rows = ""
    for t in trades[:5]:
        cls = "sell" if str(t.get("s", "")).startswith("s") else "buy"
        word = "продаж" if cls == "sell" else "купівля"
        kind = {"call": "колл", "put": "пут"}.get(_flow_kind(t), esc(t.get("t", "")))
        k = _parse_strike(t.get("k", ""))
        parts = " ".join(x for x in (kind, esc(t.get("e", "")), short_px(k) if k else "") if x)
        sz = f' · <span class="mono">{esc(numfix(t["sz"]))}</span>' if t.get("sz") else ""
        rows += f'<div class="ftr"><span class="ftag {cls}">{word}</span><span>{parts}{sz}</span></div>'
    return ('<div class="flowc"><div class="fh">Потік великих гравців</div>'
            f'<div class="fverdict">{esc(verdict)}</div>'
            f'<div class="fchips">{chips_}</div>{rows}'
            '<div class="fnote">Вижимка з чисел угод. Розгорнутий коментар — в архівному звіті (мовою оригіналу).</div></div>')


def _parse_strike(s):
    s = str(s).replace("$", "").replace(",", "").strip().lower()
    mult = 1.0
    if s.endswith("k"):
        mult, s = 1000.0, s[:-1]
    elif s.endswith("m"):
        mult, s = 1e6, s[:-1]
    try:
        return float(s) * mult
    except ValueError:
        return None


def render_strikemap(flow, spot, W=340):
    """Карта страйків: де великі гравці продали (червоне) / купили (зелене) відносно ціни.
    Підписи угод стоять окремою колонкою ліворуч, тож лінія ціни їх ніколи не перекреслює."""
    if not flow or not isinstance(flow, dict) or not isnum(spot) or not spot:
        return ""
    pts = []
    for t in (flow.get("trades") or [])[:6]:
        k = _parse_strike(t.get("k", ""))
        if k:
            pts.append((k, t))
    if not pts:
        return ""
    narrow = W < 500
    labels = []
    for k, t in pts:
        sell = str(t.get("s", "")).startswith("s")
        kind = {"call": "колл", "put": "пут"}.get(_flow_kind(t), str(t.get("t", "")))
        sz = numfix(t.get("sz", ""))
        if narrow:
            sz = sz.replace(" BTC", "")
        labels.append(f'{"прод" if sell else "куп"} {kind} {t.get("e", "")} {short_px(k)} · {sz}'.strip())
    cw = 7.0
    lab_w = min(W * (0.55 if narrow else 0.42), max(len(x) for x in labels) * cw + 6)
    L0 = 10
    L, R = L0 + lab_w + 12, W - 16
    ks = [k for k, _ in pts] + [spot]
    lo, hi = min(ks), max(ks)
    pad = (hi - lo) * 0.10 or hi * 0.02
    lo, hi = lo - pad, hi + pad
    def X(v):
        return L + (v - lo) / (hi - lo) * (R - L)
    rowH, top = 24, 26
    H = top + len(pts) * rowH + 26
    axisY = H - 22
    S = [f'<svg class="walls" viewBox="0 0 {W} {H}" style="max-width:{W}px" role="img" aria-label="карта страйків великих угод">']
    S.append(f'<line x1="{L}" y1="{axisY}" x2="{R}" y2="{axisY}" stroke="var(--line)" stroke-width="1"/>')
    S.append(_labels([(X(v), short_px(v), "ax", i) for i, v in enumerate((lo + pad, hi - pad, (lo + hi) / 2))],
                     axisY + 16, W, cw))
    xs = X(spot)
    S.append(f'<line x1="{xs:.1f}" y1="{top - 8}" x2="{xs:.1f}" y2="{axisY}" stroke="var(--cy)" stroke-width="1.3" stroke-dasharray="4 3"/>')
    S.append(_labels([(xs, "ціна " + kp(spot).replace("$", ""), "ax cy", 0)], top - 12, W, cw))
    for i, ((k, t), label) in enumerate(zip(pts, labels)):
        y = top + i * rowH + 10
        x = X(k)
        sell = str(t.get("s", "")).startswith("s")
        col = "var(--down)" if sell else "var(--up)"
        S.append(f'<line x1="{L0 + lab_w + 4:.1f}" y1="{y}" x2="{x - 6:.1f}" y2="{y}" stroke="{col}" stroke-width="1" stroke-dasharray="1 3" opacity=".45"/>')
        S.append(f'<line x1="{x:.1f}" y1="{y}" x2="{x:.1f}" y2="{axisY}" stroke="{col}" stroke-width="1" opacity=".25"/>')
        S.append(f'<circle cx="{x:.1f}" cy="{y}" r="4.5" fill="{col}"/>')
        S.append(f'<text x="{L0}" y="{y + 4:.0f}" fill="{col}" class="ax">{esc(label)}</text>')
    S.append("</svg>")
    return "".join(S)


def render_liqmap(lm):
    if not lm or not isinstance(lm, dict) or not lm.get("data"):
        return ""
    tiles = ""
    for coin in ("BTC", "ETH"):
        m = lm["data"].get(coin) or {}
        if not m or m.get("error"):
            continue
        def lvl(x):
            amt = (f'≈{fnum(x["amount"])} {coin}' if isnum(x.get("amount"))
                   else f'{trim(x.get("share_pct"), 1)}% сили')
            return f'{usd(x["price"])} <span class="muted">({pct(x["dist_pct"], 1, True)} · {amt})</span>'
        for side, title, cls in (("long_below", "лонги згорять нижче", "down"),
                                 ("short_above", "шорти згорять вище", "up")):
            arr = [x for x in (m.get(side) or []) if isinstance(x, dict) and isnum(x.get("price")) and isnum(x.get("dist_pct"))]
            if not arr:
                continue
            near = min(arr, key=lambda x: abs(x["dist_pct"]))
            rest = "<br>".join(lvl(x) for x in arr if x is not near)
            tiles += (f'<div class="tile"><div class="tl">{coin} · {title}</div>'
                      f'<div class="tv mono">{usd(near["price"])}</div>'
                      f'<div class="ts {cls}">{pct(near["dist_pct"], 1, True)}</div>'
                      f'<div class="ts mut" style="margin-top:4px">{rest}</div></div>')
    if not tiles:
        return ""
    src = {m.get("source") for m in lm["data"].values() if isinstance(m, dict)}
    where = "OKX + Hyperliquid" if any("hyperliquid" in (x or "") and "okx" in (x or "") for x in src) else "OKX"
    note = (f"≈ Оцінка за {where}: де згорять позиції з плечем 10–100×. Такі зони часто притягують ціну, "
            "а після каскаду ліквідацій буває відскок." if any("okx" in (x or "") for x in src) else
            "≈ Оцінка за обсягом (без кількостей): відносна сила зон.")
    return (f'<div class="macro dv two">{tiles}</div>' + mean(note))


def _num_of(s):
    m = re.search(r"[+−-]?\d+(?:[.,]\d+)?", str(s or ""))
    if not m:
        return None
    try:
        return float(m.group(0).replace(",", ".").replace("−", "-"))
    except ValueError:
        return None


def derivs_verdict_uk(d):
    parts = []
    oc = d.get("oi_chg_num") if isnum(d.get("oi_chg_num")) else _num_of(d.get("oi_chg"))
    if isnum(oc):
        parts.append(f"Відкритий інтерес {'зріс' if oc >= 0 else 'впав'} на {pct(abs(oc), 1)} за добу"
                     + (" (набір позицій)" if oc >= 2 else " (закриття позицій)" if oc <= -2 else ""))
    fr = _num_of(d.get("funding"))
    if isnum(fr):
        parts.append(f"funding {fnum(fr, 3, True)}%: " + ("перекіс у лонги" if fr > 0.01 else "перекіс у шорти" if fr < 0 else "нейтральний"))
    if d.get("liq24"):
        side = str(d.get("liq_side") or "").lower()
        who = "сильніше лонги" if "лонг" in side else "сильніше шорти" if "шорт" in side else "обидва боки"
        parts.append(f"ліквідацій за добу {numfix(d['liq24'])} ({who})")
    return (". ".join(parts) + ".") if parts else ""


def render_derivs(d, C):
    if not d or not isinstance(d, dict):
        return ""
    tiles = ""
    oi, oic = d.get("oi"), d.get("oi_chg")
    if oi:
        up = not str(oic or "").lstrip().startswith("-")
        sub = f'<div class="ts {"up" if up else "down"}">{esc(numfix(oic))}</div>' if oic else ""
        tiles += f'<div class="tile"><div class="tl">Відкритий інтерес</div><div class="tv mono">{esc(numfix(oi))}</div>{sub}</div>'
    liq, side = d.get("liq24"), d.get("liq_side", "")
    if liq:
        sl = str(side).lower()
        cls = "down" if "лонг" in sl else "up" if "шорт" in sl else "mut"
        tiles += (f'<div class="tile"><div class="tl">Ліквідації 24 год</div><div class="tv mono">{esc(numfix(liq))}</div>'
                  f'<div class="ts {cls}">{esc(ru2uk(side))}</div></div>')
    fnd = d.get("funding")
    if fnd:
        up = not str(fnd).lstrip().startswith("-")
        tiles += (f'<div class="tile"><div class="tl">Funding</div><div class="tv mono">{esc(fnd)}</div>'
                  f'<div class="ts {"up" if up else "down"}">8 год</div></div>')
    dv = d.get("dvol")
    if dv:
        t_ = ts_any(d.get("updated"))   # момент виміру: у «Ночі» DVOL на 06:30, у методах — на час рутини
        tiles += (f'<div class="tile"><div class="tl">DVOL{" · " + t_.strftime("%H:%M") + " UTC" if t_ else ""}</div><div class="tv mono">{esc(dv)}</div>'
                  f'<div class="ts mut">очікувана волатильність</div></div>')
    if not tiles:
        return ""
    return (f'<div class="h">Деривативи · 24 год</div>{asof(C, d.get("updated"), "Coinalyze")}'
            f'<div class="macro dv">{tiles}</div>' + mean(derivs_verdict_uk(d)))


def macro_tiles(macro, C):
    data = (macro or {}).get("data", {})
    order = [("SP500", "S&P 500"), ("NASDAQCOM", "Nasdaq"), ("DGS10", "10Y", "%"),
             ("DCOILWTICO", "WTI"), ("VIXCLS", "VIX")]
    out = ""
    for it in order:
        sid, label = it[0], it[1]
        suffix = it[2] if len(it) > 2 else ""
        row = data.get(sid)
        if not row or not isnum(row.get("value")):
            continue
        val, pct_, bp = row.get("value"), row.get("pct_change"), row.get("change_bp")
        if suffix == "%":
            valtxt, sub = f"{val:.2f}%", (f"{fnum(bp, 0, True)} б.п." if isnum(bp) else "")
            cls = "up" if (bp or 0) >= 0 else "down"
        else:
            valtxt = fnum(val, 0) if val >= 100 else fnum(val, 2)
            sub = pct(pct_, 2, True) if isnum(pct_) else ""
            cls = "up" if (pct_ or 0) >= 0 else "down"
        out += (f'<div class="tile"><div class="tl">{label}</div>'
                f'<div class="tv mono">{valtxt}</div><div class="ts {cls}">{sub}</div></div>')
    ts = (macro or {}).get("fetched_at_unix") or (macro or {}).get("fetched_at_utc")
    return (f'<div class="h">Макро · на закритті</div>{asof(C, ts, "FRED")}<div class="macro">{out}</div>') if out else ""


def radar_word(x):
    c, d = x.get("corr"), x.get("dir", "flat")
    if not isnum(c) or abs(c) < 0.3 or d not in ("up", "down"):
        return "зв'язок слабкий — явного сигналу немає"
    return "тягне BTC угору" if d == "up" else "тисне BTC униз"


def render_crossasset(ca, C):
    if not ca or not isinstance(ca, dict):
        return ""
    tiles = ""
    for t in ca.get("tiles") or []:
        cls = "up" if t.get("up") else "down"
        tiles += (f'<div class="tile"><div class="tl">{esc(ru2uk(t.get("label", "")))}</div>'
                  f'<div class="tv mono">{esc(numfix(t.get("val", "")))}</div>'
                  f'<div class="ts {cls}">{esc(numfix(t.get("pct", "")))}</div></div>')
    if not tiles:
        return ""
    rows = ""
    for x in ca.get("radar") or []:
        asset = esc(ru2uk(x.get("asset", "")))
        if not isnum(x.get("corr")):
            rows += (f'<div class="radrow"><span class="rasset">{asset}</span>'
                     f'<span class="rmut">немає даних</span></div>')
            continue
        c = x["corr"]
        word = radar_word(x)
        d = x.get("dir", "flat") if "слабкий" not in word else "flat"
        arrow = {"up": "▲", "down": "▼"}.get(d, "•")
        dcls = {"up": "up", "down": "down"}.get(d, "mut")
        ccol = "--up" if c >= 0.3 else "--down" if c <= -0.3 else "--mut"
        rows += (f'<div class="radrow"><span class="rasset">{asset}</span>'
                 f'<span class="rcorr mono" style="color:var({ccol})">{fnum(c, 2, True)}</span>'
                 f'<span class="rbias {dcls}">{arrow} {esc(word)}</span></div>')
    radar = ""
    if rows:
        radar = ('<div class="radar"><div class="radk">Радар кореляцій · куди тягне BTC '
                 '<span class="rmut">(~20 дн.)</span></div>' + rows + '</div>')
    return f'<div class="h">Крос-активи</div>{asof(C, ca.get("updated"))}<div class="macro ca">{tiles}</div>{radar}'


def render_directions(dd, C):
    if not dd or not isinstance(dd, dict) or not dd.get("assets"):
        return ""
    badge = {"up": ("▲", "угору", "up"), "down": ("▼", "униз", "down"), "flat": ("◆", "нейтрально", "mut")}
    rows = ""
    for a in dd["assets"]:
        ar, word, cls = badge.get(a.get("dir", "flat"), badge["flat"])
        mv = a.get("move")
        mvh = f'<span class="chg {"up" if mv >= 0 else "down"}">{pct(mv, 2, True)}</span>' if isnum(mv) else ""
        drv = sorted([x for x in lst(a.get("drivers")) if isinstance(x, dict) and isnum(x.get("corr")) and isnum(x.get("move"))],
                     key=lambda x: -(x.get("mag") or 0))[:2]
        why = "; ".join(f'{ru2uk(x.get("from", ""))} {"↑" if x["move"] >= 0 else "↓"}{abs(x["move"]):.2f}% '
                        f'({"пряма" if x["corr"] >= 0 else "зворотна"} зв\'язка {fnum(x["corr"], 2, True)})' for x in drv)
        name = "Bitcoin" if a.get("key") == "BTC" else ru2uk(a.get("name", ""))
        conf = ru2uk(a.get("conf", ""))
        rows += ('<div class="dirrow">'
                 f'<div class="dirhead"><span class="dirn">{esc(name)}</span>'
                 f'<span class="dirlvl mono">{esc(numfix(a.get("level") or ""))} {mvh}</span></div>'
                 f'<div class="dirbadge {cls}">{ar} {word}<span class="dirconf">· упевненість {esc(conf)}</span></div>'
                 + (f'<div class="dirwhy">чому: {esc(why)}</div>' if why else "") + '</div>')
    return (f'<div class="h">Нахил дня за крос-активами · долар · золото · BTC</div>{asof(C, dd.get("updated"))}{rows}'
            '<div class="dirnote">Окрема модель: схильність на день із тиску крос-активів, не гарантія і не вердикт табло.</div>')


# ============================================================ 0. Навігація, шапка, банери

# Табло v4: один розділ = один екран. Групи — у меню й нижній панелі, розділи групи — перемикачем угорі екрана.
GROUPS = [("today", "Сьогодні", ["today"]), ("setups", "Сетапи", ["setups", "methods", "smc"]), ("levels", "Рівні", ["levels", "cme"]),
          ("options", "Опціони", ["options"]), ("score", "Точність", ["forecasts", "stats", "paper"]),
          ("market", "Ринок", ["oi", "night", "pm", "bg"])]
SEC_NAME = {"today": "Сьогодні", "setups": "Сетапи дня", "methods": "Чотири методи", "smc": "Смарт мані", "levels": "Рівні й графік", "cme": "Геп CME",
            "options": "Опціони", "forecasts": "Прогнози", "stats": "Статистика", "paper": "Рахунок $500",
            "oi": "OI і фандинг", "night": "Ніч", "pm": "Polymarket", "bg": "Фон"}
GROUP_OF = {x: k for k, _, xs in GROUPS for x in xs}
_IC = {
    "today": '<path d="M3 11.5 12 4l9 7.5"/><path d="M5.5 10v9.5h13V10"/>',
    "setups": '<circle cx="12" cy="12" r="8"/><circle cx="12" cy="12" r="3.5"/><path d="M12 2v3M12 19v3M2 12h3M19 12h3"/>',
    "methods": '<rect x="4" y="4" width="7" height="7" rx="1.5"/><rect x="13" y="4" width="7" height="7" rx="1.5"/><rect x="4" y="13" width="7" height="7" rx="1.5"/><rect x="13" y="13" width="7" height="7" rx="1.5"/>',
    "options": '<path d="M12 3 3 8l9 5 9-5-9-5Z"/><path d="m3 13 9 5 9-5"/>',
    "night": '<path d="M20 14.5A8 8 0 0 1 9.5 4a8 8 0 1 0 10.5 10.5Z"/>',
    "cme": '<rect x="3.5" y="5" width="17" height="15" rx="2"/><path d="M3.5 10h17M8 3v4M16 3v4"/>',
    "pm": '<circle cx="12" cy="11" r="7"/><path d="M8 21h8M12 18v3"/>',
    "levels": '<path d="M4 7h16M4 12h10M4 17h13"/>',
    "forecasts": '<path d="m3 17 6-6 4 4 8-8"/><path d="M15 7h6v6"/>',
    "score": '<path d="m3 17 6-6 4 4 8-8"/><path d="M15 7h6v6"/>',
    "market": '<circle cx="12" cy="12" r="8.5"/><path d="M3.5 12h17M12 3.5c2.6 2.4 2.6 14.6 0 17M12 3.5c-2.6 2.4-2.6 14.6 0 17"/>',
    "stats": '<path d="M5 20V11M12 20V5M19 20v-7"/>',
    "paper": '<rect x="3" y="6" width="18" height="13" rx="2"/><path d="M16 12.5h2.5M3 10h18"/>',
    "bg": '<circle cx="12" cy="12" r="8.5"/><path d="M3.5 12h17M12 3.5c2.6 2.4 2.6 14.6 0 17M12 3.5c-2.6 2.4-2.6 14.6 0 17"/>',
    "more": '<circle cx="5" cy="12" r="1.6"/><circle cx="12" cy="12" r="1.6"/><circle cx="19" cy="12" r="1.6"/>',
}


def icon(k, size=16):
    return (f'<svg class="ic" width="{size}" height="{size}" viewBox="0 0 24 24" fill="none" stroke="currentColor" '
            f'stroke-width="1.6" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">{_IC.get(k, "")}</svg>')


def freshness(C):
    day, now = C["day"], C["now"]
    if not day:
        return "warn", C["built"].strftime("%H:%M") + " UTC", "табло без ранкових даних"
    gen = parse_ts(day.get("generated_at"))
    age = (now - gen).total_seconds() / 3600 if gen else 999
    srcs = lst(day.get("sources"))
    bad = [s for s in srcs if isinstance(s, dict) and s.get("ok") is False]
    label = (gen.strftime("%H:%M") + " UTC") if gen else "—"
    if age > 36:
        return "old", label, f"дані за {dm(day.get('date'))}"
    if day.get("date") != C["today"] or bad:
        why = f"джерел із проблемою: {len(bad)}" if bad else "файл не сьогоднішній"
        return "warn", label, why
    return "ok", label, "дані свіжі"


def night_alarms(nm):
    """Тривоги ночі — з тих самих плиток, що й «✓ спрацювало» (одне джерело для шапки, меню і розділу «Ніч»)."""
    if not isinstance(nm, dict):
        return None
    mets = [m for m in lst(nm.get("metrics")) if isinstance(m, dict)]
    if mets:
        return sum(1 for m in mets if m.get("triggered"))
    return int(nm["alarms_count"]) if isnum(nm.get("alarms_count")) else None


def nav_counts(C):
    a = night_alarms(C["blk"].get("night_monitor")) or 0
    n = len([x for x in C["setups"] if x.get("status") in ("active", "watch")])
    return {"setups": (str(n), "") if n else ("", ""), "market": (f"⚠{a}", "wn") if a else ("", "")}


def nav_items(C, cls="", subs=True):
    cnt = nav_counts(C)
    out = ""
    for k, v, xs in GROUPS:
        n, ncls = cnt.get(k, ("", ""))
        sub = ""
        if subs and len(xs) > 1:
            sub = '<ul class="subs">' + "".join(f'<li><a href="#{x}" data-s="{x}">{esc(SEC_NAME[x])}</a></li>' for x in xs) + "</ul>"
        out += (f'<li data-g="{k}"><a href="#{xs[0]}" class="{cls}">{icon(k)}<span class="nl">{esc(v)}</span>'
                + (f'<span class="nc mono {ncls}">{esc(n)}</span>' if n else "") + f'</a>{sub}</li>')
    return out


def render_nav(C):
    cls, label, why = C["fresh"]
    sample = '<span class="samplepill">приклад</span>' if C["sample"] else ""
    side = (f'<nav class="side" aria-label="Розділи"><div class="sh0"><div class="st0">Табло · {dm(C["date"])}{sample}</div>'
            f'<div class="fresh {cls}" title="{esc(why)}"><i></i>аналіз {esc(label)}</div></div>'
            f'<ul class="navl">{nav_items(C)}</ul>'
            '<div class="sfoot"><div class="disc0">навчальна аналітика, не фінпорада</div></div></nav>')
    cnt = nav_counts(C)
    tb = ""
    for k, v, xs in GROUPS:
        n, ncls = cnt.get(k, ("", ""))
        tb += (f'<a href="#{xs[0]}" data-g="{k}">{icon(k, 20)}<span>{esc(v)}</span>'
               + (f'<b class="mono {ncls}">{esc(n.replace("⚠", ""))}</b>' if n else "") + "</a>")
    return side + f'<nav class="tabbar" aria-label="Розділи (телефон)">{tb}</nav>'


def render_seg(C):
    """Перемикач розділів усередині групи (Точність: Прогнози · Статистика · Рахунок)."""
    return "".join(f'<nav class="seg" data-g="{k}" aria-label="{esc(v)}">'
                   + "".join(f'<a href="#{x}" data-s="{x}">{esc(SEC_NAME[x])}</a>' for x in xs) + "</nav>"
                   for k, v, xs in GROUPS if len(xs) > 1)


def render_mtop(C):
    cls, label, why = C["fresh"]
    sample = ""   # у прикладі позначка одна — плашка «ПРИКЛАД» під шапкою (на 390 дві поспіль дублювали одна одну)
    return (f'<header class="mtop" id="top"><h1>Табло · {dm(C["date"])}</h1>'
            f'<span class="fresh {cls}" title="{esc(why)}"><i></i>{esc(label)}</span>{sample}</header>')


def render_banners(C):
    out = ""
    if C["sample"]:
        out += ('<div class="banner sample"><b class="ph">ПРИКЛАД: вигадані числа</b><span class="dk"><b>Прикладові дані.</b> '
                'Це превʼю верстки на вигаданих числах (<code>data/desk/_sample</code>), а не реальний ринок.</span></div>')
    cls = C["fresh"][0]
    if cls == "old":
        out += (f'<div class="banner old"><b>Текст аналізу старий</b>, за {dm(g(C, "day", "date"))}: '
                'новий ранковий аналіз не прийшов. Ціни, OI і фандинг нижче — свіжі.</div>')
    if not C["day"]:
        out += ('<div class="banner pend"><i class="pdot"></i><div><b>Табло чекає першого ранкового запуску v3.</b> '
                'Сетапи дня, вердикт, методи і паперовий рахунок заповняться після нього '
                '(рутина ≈12:00 UTC, до запуску <span class="mono cd" data-kind="forecast">—</span>). '
                'Поки що показуємо ціни, драбину експірацій, опціони, прогнози, числа нічних скриптів і фон.</div></div>')
    return out


def render_navlist(C):
    return ""   # v4: запасний список не потрібен, усі групи є в нижній панелі


# ============================================================ 1. Сьогодні

def levels_now(sym, C, n=4):
    """Рівні, розкладені відносно ЖИВОЇ ціни: свіжіше джерело (скрипт або ранковий файл). Пробитий опір стає підтримкою.
    Повертає (підтримки, опори, час джерела) — по n найближчих, від ціни назовні."""
    px = g(C, "prices", sym, "price")
    ta, day = C.get("ta") or {}, C["day"]
    t1, t2 = parse_ts(ta.get("generated_at")), parse_ts(g(day, "generated_at"))
    a, b = g(ta, "assets", sym, "suggest"), g(day, "levels", sym.lower())
    src, at = (a, t1) if t1 and (not t2 or t1 > t2) and isinstance(a, dict) else (b, t2)
    if not isnum(px) or not isinstance(src, dict):
        return [], [], None
    al = [x for x in lst(src.get("support")) + lst(src.get("resistance")) if isinstance(x, dict) and isnum(x.get("price"))]
    return (sorted([x for x in al if x["price"] < px], key=lambda x: -x["price"])[:n],
            sorted([x for x in al if x["price"] >= px], key=lambda x: x["price"])[:n], at)


def near_levels(sym, C):
    """Найближчі до ціни підтримка й опір: спершу сильні (2+ крапки), рівень ближче 0,3% нічого не каже."""
    px = g(C, "prices", sym, "price")
    sup, res, _ = levels_now(sym, C, 9)
    def pick(xs):
        xs = [x for x in xs if abs(x["price"] / px - 1) >= .003]
        strong = [x for x in xs if (x.get("strength") or 0) >= 2]
        return (strong or xs)[0]["price"] if xs else None
    return pick(sup), pick(res)


def coin_card(sym, name, C):
    p, vals = g(C, "prices", sym) or {}, C["candles"][sym]
    px, chg = p.get("price"), p.get("chg")
    up = (chg or 0) >= 0
    ch = f'<span class="chg {"up" if up else "down"}">{"▲" if up else "▼"}{abs(chg):.1f}%</span>' if isnum(chg) else ""
    lo, hi = near_levels(sym, C)
    ruler = ""
    if isnum(lo) and isnum(hi) and isnum(px):
        pos = max(3, min(97, (px - lo) / (hi - lo) * 100))
        ruler = (f'<div class="rul" role="img" aria-label="підтримка {usd(lo)}, ціна {usd(px)}, опір {usd(hi)}"><div class="rtr"><i style="left:{pos:.0f}%"></i></div>'
                 f'<div class="rlb"><span class="up"><b class="mono">{usd(lo)}</b> підтримка, {abs(lo / px - 1) * 100:.1f}% нижче</span>'
                 f'<span class="down"><b class="mono">{usd(hi)}</b> опір, {(hi / px - 1) * 100:.1f}% вище</span></div></div>')
    return (f'<a class="coin {sym.lower()}" href="#levels"><div class="nm">{name}</div>'
            f'<div class="prl"><span class="pr">{usd(px)}</span>{ch}<span class="spw">{spark(vals[-168:], up)}</span></div>{ruler}</a>')





MOOD = {"up": ("▲", "ціна росте", "up"), "down": ("▼", "ціна під тиском", "down"), "flat": ("◆", "ціна стоїть", "mut")}


def render_verdict(C):
    day, card_ = C["day"], C["card"]
    s = g(day, "summary") or {}
    if not s.get("headline"):
        return f'<div class="verdict mfl"><div class="kick">Головне</div>{pending("головна думка дня одним реченням")}</div>'
    d = s.get("dir", "flat")
    ar, word, bcls = MOOD.get(d, MOOD["flat"])
    tl = [t for t in lst(s.get("tldr")) if str(t).strip()]
    ul = "".join(f"<li>{md_inline(t)}</li>" for t in tl)
    more = (f'<ul class="tldr2 dk">{ul}</ul><details class="more ph"><summary>детальніше</summary><ul class="tldr2">{"".join(f"<li>{md_inline(t)}</li>" for t in tl)}</ul></details>'
            if tl else "")
    when = parse_ts(g(day, "generated_at"))
    at = f'<span class="cap0">{when.strftime("%d.%m %H:%M")} UTC</span>' if when else ""
    return (f'<div class="verdict {"mup" if d == "up" else "mdn" if d == "down" else "mfl"}"><div class="kick">Головне {at}'
            + ("" if C["fresh"][0] == "old" else f'<span class="vb {bcls}">{ar} {word}</span>') + f'</div><p class="vh">{md_inline(s["headline"])}</p>{more}</div>')


# ── OI × фандинг: хто відкриває позиції
OI_TONE = {"long": "up", "avoid_short": "up", "short": "down", "avoid_long": "down"}
OI_PLACE = {"support": "біля підтримки", "resistance": "біля опору", "middle": "посередині діапазону"}
OI_REG = {"trend_up": "тренд угору", "trend_down": "тренд униз", "range": "рейндж"}


def oi_plane(C):
    """Карта: по вертикалі OI, по горизонталі фандинг. Чотири кути = хто діє. Крапки — BTC і ETH зараз."""
    A = g(C, "oi", "assets") or {}
    W, HH, x0, y0, w, h = 340, 236, 8, 8, 324, 200
    cx, cy = x0 + w / 2, y0 + h / 2
    def pt(oic, fc):
        # корінь зі знаком: малі зміни видно, великі не вилітають за край
        f = lambda v, m: max(-1, min(1, (abs(v) / m) ** .5 * (1 if v >= 0 else -1)))
        return cx + f(fc, .03) * (w / 2 - 12), cy - f(oic, 12) * (h / 2 - 12)
    qx, qy = (.005 / .03) ** .5 * (w / 2 - 12), (3 / 12) ** .5 * (h / 2 - 12)
    out = (f'<rect x="{x0}" y="{y0}" width="{w}" height="{h}" rx="12" class="pbg"/>'
           f'<rect x="{x0}" y="{y0}" width="{w / 2 - qx}" height="{h / 2 - qy}" rx="12" class="pq a"/>'
           f'<rect x="{cx + qx}" y="{y0}" width="{w / 2 - qx}" height="{h / 2 - qy}" rx="12" class="pq b"/>'
           f'<rect x="{x0}" y="{cy + qy}" width="{w / 2 - qx}" height="{h / 2 - qy}" rx="12" class="pq c"/>'
           f'<rect x="{cx + qx}" y="{cy + qy}" width="{w / 2 - qx}" height="{h / 2 - qy}" rx="12" class="pq d"/>')
    for tx, ty, an, a, b in ((x0 + 10, y0 + 20, "start", "відкривають", "шорти"), (x0 + w - 10, y0 + 20, "end", "відкривають", "лонги"),
                             (x0 + 10, y0 + h - 24, "start", "закривають", "лонги"), (x0 + w - 10, y0 + h - 24, "end", "закривають", "шорти")):
        out += f'<text x="{tx}" y="{ty}" text-anchor="{an}" class="pl">{a}</text><text x="{tx}" y="{ty + 15}" text-anchor="{an}" class="pl b">{b}</text>'
    out += f'<text x="{cx}" y="{y0 + 20}" text-anchor="middle" class="pl">↑ OI росте</text><text x="{cx}" y="{y0 + h - 10}" text-anchor="middle" class="pl">↓ OI падає</text>'
    labs = []
    for sym, col in (("BTC", "var(--btc)"), ("ETH", "var(--eth)")):
        a = A.get(sym) or {}
        o, f = lst(g(a, "series", "oi")), lst(g(a, "series", "funding"))
        if not isnum(a.get("oi_chg24_pct")) or not isnum(a.get("funding_chg24")):
            continue
        fc = a["funding_chg24"]
        if a.get("funding_state") == "down" and fc > -.005:
            fc = -.007        # фандинг ≤ 0: шорти платять, тож крапка ліворуч навіть без зміни за добу
        x, y = pt(a["oi_chg24_pct"], fc)
        out += f'<circle cx="{x:.1f}" cy="{y:.1f}" r="7" fill="{col}" stroke="#0c0e1d" stroke-width="2"/>'
        labs.append([x, y, sym, col])
    # близькі крапки: одну підписуємо вгору, другу вниз, інакше назви злипаються
    near = len(labs) == 2 and abs(labs[0][1] - labs[1][1]) < 18 and abs(labs[0][0] - labs[1][0]) < 70
    for i, (x, y, sym, col) in enumerate(labs):
        if near:
            up_ = (y, i) == min((l[1], k) for k, l in enumerate(labs))
            out += f'<text x="{x:.1f}" y="{y - 13 if up_ else y + 21:.1f}" text-anchor="middle" class="ps0" style="fill:{col}">{sym}</text>'
        else:
            r = x < x0 + w - 60
            out += f'<text x="{x + (12 if r else -12):.1f}" y="{y + 4:.1f}" text-anchor="{"start" if r else "end"}" class="ps0" style="fill:{col}">{sym}</text>'
    out += (f'<text x="{x0}" y="{HH - 8}" class="px0">← фандинг падає</text><text x="{x0 + w}" y="{HH - 8}" text-anchor="end" class="px0">фандинг росте →</text>')
    return f'<svg class="plane" viewBox="0 0 {W} {HH}" role="img" aria-label="Карта OI і фандингу">{out}</svg>'


def oi_proof(r):
    """Одне чесне речення про минуле правила."""
    t = f'{r["n"]} випадків з 2021: у середньому {pct(r["avg24"], 1, True)} за добу в цей бік'
    if r.get("weight"):
        return f'<span class="pf ok">перевірено</span> {t}'
    why = "з 2024 майже не працює" if r["p2"] < .1 else "може бути випадковістю"
    return f'<span class="pf">слабкий доказ</span> {t}, але {why}'


def oi_row(sym, C):
    a = g(C, "oi", "assets", sym)
    if not isinstance(a, dict):
        return ""
    r = g(C, "oi", "rules", a.get("rule") or "")
    tone = OI_TONE.get(g(r, "dir"), "mut") if r else "mut"
    nums = f'OI {pct(a.get("oi_chg24_pct"), 1, True)} за добу · фандинг {trim(a.get("funding"), 3) if isnum(a.get("funding")) else "—"}% · {OI_REG.get(a.get("regime"), "")}, {OI_PLACE.get(a.get("place"), "")}'
    body = (f'<p class="oit">{esc(r["title"])}</p><p class="oid">{esc(r["do"])}</p><p class="cap">{oi_proof(r)}</p>' if r else
            '<p class="oid">Сигналу немає: орієнтуйся на рівні, а не на позиції натовпу.</p>')
    return (f'<div class="oir"><div class="oih"><span class="cl {sym.lower()}">{sym}</span><b>{esc(a.get("who_text") or "Немає даних")}</b>'
            + (f'<span class="vb {tone}">{esc(r["verdict"])}</span>' if r else "") + f'</div>{body}<div class="cap mono">{esc(nums)}</div></div>')


def oi_at(C):
    t = max((x for x in (parse_ts(g(C, "oi", "assets", k, "at")) for k in ("BTC", "ETH")) if x), default=None)
    if not t:
        return ""
    old = (C["now"] - t).total_seconds() / 3600 > 12
    return f'<span class="cap0">{t.strftime("%d.%m %H:%M")} UTC{" · старі дані" if old else ""}</span>'


def render_oi_card(C):
    if not g(C, "oi", "assets"):
        return ""
    return (f'<div class="card oic"><div class="kick">Хто відкриває позиції {oi_at(C)}<a class="lnk" href="#oi">як це читати →</a></div>'
            f'<div class="oig">{oi_plane(C)}<div>{oi_row("BTC", C)}{oi_row("ETH", C)}</div></div></div>')


def render_oi(C):
    """Повний екран «OI і фандинг»: карта, сетап стріму, що ці правила означали раніше."""
    if not g(C, "oi", "assets"):
        return section("oi", "OI і фандинг", empty("OI і фандинг (oi_funding.py)"))
    chk = ""
    for sym in ("BTC", "ETH"):
        cs = [c for c in lst(g(C, "oi", "assets", sym, "checklist")) if isinstance(c, dict)]
        n = sum(bool(c.get("ok")) for c in cs)
        ex = g(C, "oi", "assets", sym, "oi_exit")
        chk += (f'<div><div class="chh"><span class="cl {sym.lower()}">{sym}</span><b class="mono">{n} з {len(cs)}</b></div>'
                + "".join(f'<div class="chk {"on" if c.get("ok") else ""}"><i>{"✓" if c.get("ok") else ""}</i>{esc(c.get("label"))}</div>' for c in cs)
                + (f'<div class="cap">Вихід: коли OI впаде до {fnum(ex)} {sym}.</div>' if isnum(ex) else "") + "</div>")
    rows = ""
    now_ = {g(C, "oi", "assets", k, "rule") for k in ("BTC", "ETH")}
    for k, r in sorted((g(C, "oi", "rules") or {}).items(), key=lambda kv: (-kv[1].get("weight", 0), -kv[1].get("avg24", 0))):
        lv = g(C, "oi", "live", k) or {}
        live = f'{pct(lv["avg24"], 1, True)} · {lv["n"]}' if lv.get("n") else "ще немає"
        rows += (f'<tr{" class=now" if k in now_ else ""}><td data-l="Що сталося"><b>{esc(r["title"])}</b><span class="sd">{esc(r["say"])}</span></td>'
                 f'<td data-l="Висновок"><span class="vb {"mut" if r["verdict"] == "спостерігати" else OI_TONE.get(r["dir"], "mut")}">{esc(r["verdict"])}</span></td>'
                 f'<td data-l="2021–2023" class="num mono">{pct(r["p1"], 1, True)}</td><td data-l="2024–2026" class="num mono">{pct(r["p2"], 1, True)}</td>'
                 f'<td data-l="Випадків" class="num mono">{r["n"]}</td><td data-l="Наживо" class="num mono">{live}</td></tr>')
    body = (card(f'<div class="kick">Зараз {oi_at(C)}</div><div class="oig">{oi_plane(C)}<div>{oi_row("BTC", C)}{oi_row("ETH", C)}</div></div>'
                 + mean("OI росте — відкривають нові позиції, падає — закривають. Фандинг каже, хто саме: падає — шорти, росте — лонги."))
            + card('<div class="kick">Сетап зі стріму: відскок від підтримки</div>'
                   f'<div class="chg2">{chk}</div>' + mean("Вхід лише коли є всі чотири умови. З 2024 сетап у середньому виходить у нуль, тому це спостереження, а не сигнал."))
            + card('<div class="kick">Чи працювало це раніше</div><div class="tw"><table class="stab oitab"><thead><tr><th>Що сталося</th><th>Висновок</th>'
                   f'<th>2021–23</th><th>2024–26</th><th>Випадків</th><th>Наживо</th></tr></thead><tbody>{rows}</tbody></table></div>'
                   + mean("Середній рух ціни за добу в бік сигналу, BTC і ETH разом. Оцінку сетапу змінюють лише два перші правила: вони були в плюсі в обох періодах.")))
    return section("oi", "OI і фандинг", body)


NO_PICKS = ("Сьогодні сетапу з перевагою немає. Краще почекати."
            "")


def setup_by_id(C):
    return {s.get("id"): s for s in C["setups"]}


def pick_meta(s, C):
    asset = esc(s.get("asset", ""))
    if s.get("type") == "options":
        dte = s.get("dte")
        parts = ["опціони", asset, esc(VIEW.get(s.get("view"), s.get("view", "")))]
        exp = f'до {exp_short(s.get("expiry"))}' + (f', {fnum(dte, 0)} дн.' if isnum(dte) else "")
        parts.append(exp)
        if (s.get("net") or {}).get("type") == "credit" and isnum(s.get("pop")):
            parts.append(f'P(прибутку) {s["pop"] * 100:.0f}%')
        elif isnum(s.get("rr")):
            parts.append(f'R/R {trim(s["rr"], 2)}')
        return " · ".join(parts)
    spot = setup_spot(s, C)
    parts = ["лінійний", asset, esc(SIDE.get(s.get("side"), s.get("side", "")))]
    if isnum(s.get("rr")):
        parts.append(f'R/R {trim(s["rr"], 2)}')
    m = mid_entry(s)
    if isnum(m) and isnum(spot) and spot:
        dist = (m / spot - 1) * 100
        parts.append(f'вхід за {abs(dist):.1f}% {"нижче" if dist < 0 else "вище"} ціни')
    return " · ".join(parts)


def pick_meta_short(s):
    """Для телефона: «BTC · лонг · R/R 1.75» / «ETH · погляд униз · до 25.12»."""
    asset = esc(s.get("asset", ""))
    if s.get("type") == "options":
        parts = [asset, esc(VIEW.get(s.get("view"), s.get("view", ""))), f'до {exp_short(s.get("expiry"))}']
    else:
        parts = [asset, esc(SIDE.get(s.get("side"), s.get("side", "")))]
        if isnum(s.get("rr")):
            parts.append(f'R/R {trim(s["rr"], 2)}')
    return " · ".join(parts)


def grade_or_fit(s):
    if s.get("method") == "s13":
        return f'<span class="grade ok">{"ok" if s.get("status") == "active" else "чек."}</span>'
    return grade_badge(s.get("grade"))


def pickrow(s, C, rank=None, score=None):
    m = s.get("method", "")
    r = f'<span class="rk mono">{rank}</span>' if rank else ""
    sc = f'<span class="ps mono">{fnum(score)}</span>' if isnum(score) else ""
    return (f'<a class="pickrow{"" if rank else " nr"}" href="#{esc(s.get("id", ""))}">{r}<span class="pr1">{mpill(m)}'
            f'<span class="pt1">{md_inline(s.get("title", ""))}</span></span>'
            f'<span class="pg">{grade_or_fit(s)}{sc}<span class="arr" aria-hidden="true">→</span></span>'
            f'<span class="pm1"><span class="pml">{pick_meta(s, C)}</span><span class="pms">{pick_meta_short(s)}</span></span></a>')


def picks_list(C):
    day = C["day"]
    by = setup_by_id(C)
    out = []
    for p in sorted([p for p in C["picks"] if isinstance(p, dict)],
                    key=lambda p: p["rank"] if isnum(p.get("rank")) else 99):
        s = by.get(p.get("setup_id"))
        if s:
            out.append((p, s))
    return out[:5]


def render_best(C):
    day = C["day"]
    head = '<div class="kick">Сетапи дня<a class="lnk" href="#setups">усі розбори →</a></div>'
    if not day:
        return f'<div class="best none">{head}{pending("до 5 найкращих сетапів з чотирьох методів, з переходом до розбору")}</div>'
    pk = picks_list(C)
    if not pk:
        weak = [s for s in ordered_setups(C) if s.get("status") in ("active", "watch")][:3]
        if weak:
            # Сильних (A/B) немає, але слабші сетапи є: показуємо їх тут же, щоб блок не суперечив розділу «Сетапи».
            n = len(weak)
            note = "Сильних сетапів немає. Ці слабкі, лише для навчання:" if n > 1 else "Сильних сетапів немає. Цей слабкий, лише для навчання:"
            rows = "".join(f'<div class="pkw">{pickrow(s, C, i + 1, s.get("pick_score"))}</div>'
                           for i, s in enumerate(weak))
            return (f'<div class="best">{head}<p class="nonep">{note}</p>{rows}'
                    '<a class="lnk" href="#methods">що бачать методи ↓</a></div>')
        return (f'<div class="best none">{head}<p class="nonep">{NO_PICKS}</p>'
                '<a class="lnk" href="#methods">що бачать методи ↓</a></div>')
    # На телефоні видно 3 рядки. Серед них має бути хоча б одна опціонна структура (DOUBLETOP — передусім
    # опціони): якщо топ-3 — самі ф'ючерси, третій рядок поступається найкращій опціонній.
    vis = list(range(min(3, len(pk))))
    if not any(pk[i][1].get("type") == "options" for i in vis):
        j = next((i for i in range(3, len(pk)) if pk[i][1].get("type") == "options"), None)
        if j is not None:
            vis[-1] = j
    rows = "".join(f'<div class="pkw{"" if i in vis else " xtra"}">{pickrow(s, C, i + 1, p.get("pick_score"))}'
                   + '</div>'
                   for i, (p, s) in enumerate(pk))
    hidden = [i for i in range(len(pk)) if i not in vis]
    # «ще N» на телефоні розгортає список на місці (без JS — веде до розбору першого схованого сетапу)
    more = (f'<a class="lnk pmore ph" href="#{esc(pk[hidden[0]][1].get("id", ""))}" '
            'onclick="this.closest(\'.best\').classList.add(\'allp\');this.remove();return false">'
            f'ще {len(hidden)} ↓</a>' if hidden else "")
    return f'<div class="best">{head}<div class="pkl">{rows}</div>{more}</div>'


def next_event(C):
    ev = [e for e in lst(g(C, "ladder", "events_next")) if isinstance(e, dict) and parse_ts(e.get("utc"))]
    ev = [e for e in ev if parse_ts(e["utc"]) > C["now"]]
    return min(ev, key=lambda e: parse_ts(e["utc"])) if ev else None


EV_SHORT = [("ФРС", "ФРС"), ("FOMC", "ФРС"), ("CPI", "CPI"), ("NFP", "NFP"), ("PPI", "PPI"), ("PCE", "PCE")]


def ev_short(name):
    for k, v in EV_SHORT:
        if k.lower() in str(name).lower():
            return v
    return str(name).split(" ")[0][:10]


def render_kpi(C):
    st = C["stats"]
    b = g(st, "forecasts", "brier")
    n = g(st, "forecasts", "n")
    if not isnum(b):
        try:
            b = float(C["brier"]["score"])
        except (TypeError, ValueError):
            b = None
        n = C["brier"].get("count")
    nm = C["blk"].get("night_monitor")
    if night_alarms(nm) is not None:
        a = night_alarms(nm)
        night = f'<b class="mono {"wn" if a else "mut"}">{a}{" ⚠" if a else ""}</b>'
        nsub = "тривог за ніч" if a else "ніч спокійна"
    else:
        night, nsub = '<b class="mono mut">—</b>', "монітор після запуску"
    e = next_event(C)
    if e:
        dt_ = parse_ts(e["utc"])
        hrs = (dt_ - C["now"]).total_seconds() / 3600
        when = f"{hrs:.0f} год" if hrs < 48 else f"{hrs / 24:.0f} д"
        ev = (f'<a class="k" href="#ladder" title="{esc(e.get("name"))}"><span class="kk">Подія</span>'
              f'<b class="mono{" wn" if hrs < 48 else ""}">{esc(ev_short(e.get("name")))} {when}</b>'
              f'<span class="ks">{dt_.strftime("%d.%m %H:%M")} UTC</span></a>')
    else:
        ev = '<a class="k" href="#ladder"><span class="kk">Подія</span><b class="mono mut">—</b><span class="ks">календар у драбині</span></a>'
    acc = round((.25 - b) / .25 * 100) if isnum(b) else None
    return (f'<div class="kpi">{ev}'
            f'<a class="k" href="#forecasts"><span class="kk">Точність прогнозів</span><b class="mono">{acc if acc is not None else "—"}/100</b>'
            f'<span class="ks">монетка = 0 · {esc(n) if n not in (None, "") else "—"} закритих</span></a>'
            f'<a class="k" href="#night"><span class="kk">Ніч</span>{night}<span class="ks">{nsub}</span></a></div>')


def render_today(C):
    return (f'<section id="today" class="sec today"><h2 class="sh vh0">Сьогодні</h2>'
            f'<div class="px2">{coin_card("BTC", "BITCOIN", C)}{coin_card("ETH", "ETHEREUM", C)}</div>'
            f'<div class="t2">{guarded(lambda: render_verdict(C), "головне")}{guarded(lambda: render_best(C), "сетапи дня")}</div>'
            f'{guarded(lambda: render_oi_card(C), "OI і фандинг")}{guarded(lambda: render_kpi(C), "KPI")}</section>')


# ============================================================ 2. Сетапи (повні розбори)

def legs_table(s):
    rows = ""
    for lg in lst(s.get("legs")):
        if not isinstance(lg, dict):
            continue
        exp = lg.get("expiry", "")
        dte = None
        dt_ = None
        m = re.match(r"^(\d{1,2})([A-Z]{3})(\d{2})$", str(exp))
        if m:
            mon = ["JAN", "FEB", "MAR", "APR", "MAY", "JUN", "JUL", "AUG", "SEP", "OCT", "NOV", "DEC"]
            if m.group(2) in mon:
                dt_ = datetime(2000 + int(m.group(3)), mon.index(m.group(2)) + 1, int(m.group(1)), 8, tzinfo=timezone.utc)
        gen = parse_ts(s.get("priced_at") or "")
        if dt_ and gen:
            dte = (dt_ - gen).total_seconds() / 86400
        rows += (f'<tr><td data-l="Дія">{"купити" if lg.get("side") == "buy" else "продати"}'
                 + (f' ×{trim(lg["qty"], 3)}' if isnum(lg.get("qty")) else "") + "</td>"
                 f'<td data-l="Тип">{"колл" if lg.get("type") == "call" else "пут"}</td>'
                 f'<td data-l="Страйк" class="mono">{kfmt(lg.get("strike"))}</td>'
                 f'<td data-l="Експірація" class="mono">{exp_short(exp)}' + (f' <span class="muted">({fnum(dte, 0)} дн.)</span>' if isnum(dte) else "") + "</td>"
                 f'<td data-l="Ціна за 1 монету" class="mono">{usd(lg.get("price_usd"))}</td>'
                 f'<td data-l="IV · Δ" class="mono">{trim(lg.get("iv"), 1)}% · {fnum(lg.get("delta"), 2, True) if isnum(lg.get("delta")) else "—"}</td></tr>')
    if not rows:
        return ""
    # телефон: одна нога — один рядок («Купити 0.1 колл 60 000 · 18.12 — $2 251 за монету»), IV і Δ дрібно
    mob = ""
    for lg in lst(s.get("legs")):
        if not isinstance(lg, dict):
            continue
        q = f' {trim(lg["qty"], 3)}' if isnum(lg.get("qty")) else ""
        mob += (f'<li><b>{"Купити" if lg.get("side") == "buy" else "Продати"}{q} {"колл" if lg.get("type") == "call" else "пут"} '
                f'<span class="mono">{kfmt(lg.get("strike"))}</span></b> · {exp_short(lg.get("expiry", ""))} — '
                f'<span class="mono">{usd(lg.get("price_usd"))}</span> за монету'
                f'<span class="lgk mono">IV {trim(lg.get("iv"), 1)}% · Δ {fnum(lg.get("delta"), 2, True) if isnum(lg.get("delta")) else "—"}</span></li>')
    return ('<div class="tw legs-d"><table class="legs"><thead><tr><th>Дія</th><th>Тип</th><th>Страйк</th><th>Експірація</th>'
            f'<th>Ціна за 1 монету</th><th>IV · Δ</th></tr></thead><tbody>{rows}</tbody></table></div>'
            f'<ul class="legs-m">{mob}</ul>')


def opt_ev(s, S0=None):
    """Очікуваний результат на експірації за payoff і лог-нормальним розподілом (IV iv_ref, r = 0) — грубо."""
    pts = sorted((p["price"], p["pnl"]) for p in lst(s.get("payoff"))
                 if isinstance(p, dict) and isnum(p.get("price")) and isnum(p.get("pnl")))
    iv, t = s.get("iv_ref"), s.get("dte")
    if len(pts) < 2 or not isnum(iv) or iv <= 0 or not isnum(t) or t <= 0 or not isnum(S0):
        return None
    sd = iv / 100 * math.sqrt(t / 365)
    mu = math.log(S0) - sd * sd / 2
    lo_, hi_ = S0 * math.exp(-5 * sd), S0 * math.exp(5 * sd)

    def pnl(x):
        if x <= pts[0][0]:
            return pts[0][1]
        if x >= pts[-1][0]:
            return pts[-1][1]
        for (a, ya), (b, yb) in zip(pts, pts[1:]):
            if a <= x <= b:
                return ya + (yb - ya) * (x - a) / (b - a) if b > a else ya
        return 0.0
    n, acc, wsum = 400, 0.0, 0.0
    for i in range(n):
        x = lo_ + (hi_ - lo_) * (i + 0.5) / n
        w = math.exp(-((math.log(x) - mu) ** 2) / (2 * sd * sd)) / x
        acc += w * pnl(x)
        wsum += w
    return acc / wsum if wsum else None


def edu_only(s):
    """Кредитна структура, що ризикує >5× прибутку при P < 90%: після комісій очікування ≈ 0 або < 0."""
    mp_, ml_, pop = s.get("max_profit"), s.get("max_loss"), s.get("pop")
    return ((s.get("net") or {}).get("type") == "credit" and isnum(mp_) and isnum(ml_) and mp_ > 0
            and ml_ / mp_ > 5 and (not isnum(pop) or pop < 0.9))


def opt_chips(s, spot=None):
    net = s.get("net") or {}
    gk = s.get("greeks") or {}
    ch = []
    if isnum(net.get("usd")):
        ch.append(f'{"Кредит" if net.get("type") == "credit" else "Дебет"} {usd(net["usd"])}')
    ch.append("Макс +без межі" if s.get("unlimited_profit") else f'Макс +{usd(s.get("max_profit"))}')
    ch.append(f'Макс {MINUS}{usd(s.get("max_loss"))}')
    mp_, ml_ = s.get("max_profit"), s.get("max_loss")
    if net.get("type") == "credit" and isnum(mp_) and isnum(ml_) and mp_ > 0:
        ch.append(f'ризик:прибуток {trim(ml_ / mp_, 1)}:1')
    # EV — лише для кредитних структур: там аргумент «часто виграє» треба звірити з «скільки втрачає, коли програє».
    # Дебетові за IV ринку завжди дають EV ≈ −витрати (їх перевага — у прогнозі напрямку, а не в ціні).
    ev = opt_ev(s, spot) if net.get("type") == "credit" else None
    if isnum(ev):
        ch.append(f'EV за IV ринку ≈ {usd(ev, 2)}')
    for b in lst(s.get("breakevens")):
        ch.append(f"БЕ {kfmt(b)}")
    if isnum(s.get("pop")):
        ch.append(f'P(прибутку) {s["pop"] * 100:.0f}%')
    # нульові тета/вега у старих файлах — це «біржа не дала греку», а не справжній нуль: не показуємо
    th, vg = gk.get("theta"), gk.get("vega")
    if isnum(th) and abs(th) >= 0.005:
        ch.append(f'Тета {fnum(th, 2, True)} $/день')
    if isnum(gk.get("delta")):
        ch.append(f'Δ {fnum(gk["delta"], 3, True)}')
    if isnum(vg) and abs(vg) >= 0.005:
        ch.append(f'Вега {fnum(vg, 2, True)} $ на 1 п. IV')
    c = s.get("contracts")
    unit = f'{trim(c, 3)} {esc(s.get("asset", ""))}' if isnum(c) else "мінімальний контракт"
    src = " · ціни прикладу" if s.get("price_source") == "sample" else (f' · ціни Deribit {dmhm(s.get("priced_at"))} UTC' if s.get("priced_at") else "")
    gl = []
    if isnum(th) and abs(th) >= 0.005:
        gl.append(f'тета {fnum(th, 2, True)} $/день — на стільки {"дешевшає" if th < 0 else "дорожчає"} позиція щодня, якщо ціна стоїть')
    if isnum(vg) and abs(vg) >= 0.005:
        gl.append(f'вега {fnum(vg, 2, True)} $ — на стільки {"дорожчає" if vg > 0 else "дешевшає"} позиція, якщо IV зросте на 1 пункт')
    glt = (" " + "; ".join(gl) + ".") if gl else ""
    glt = glt[:2].upper() + glt[2:] if glt else ""   # лише перша літера; capitalize() робив «IV» → «iv»
    return ('<div class="ochips">' + "".join(f'<span class="oc mono">{esc(x)}</span>' for x in ch) + "</div>"
            f'<div class="cap">Розрахунок на {unit} — мінімальний контракт Deribit; комісії входу враховано{src}.{glt}</div>')


def oi_line(s, C):
    """Чи згодні OI і фандинг із напрямом лінійного сетапу (живі дані, не ранкові)."""
    a = g(C, "oi", "assets", s.get("asset") or "")
    if s.get("type") == "options" or not isinstance(a, dict):
        return ""
    r = g(C, "oi", "rules", a.get("rule") or "")
    if not r:
        return '<div class="kv"><span class="kl">OI і фандинг:</span> без перекосу, сетап не підсилюють і не ламають</div>'
    good = OI_TONE.get(r["dir"]) == ("down" if s.get("side") == "short" else "up")
    return (f'<div class="kv"><span class="kl">OI і фандинг:</span> <b class="{"up" if good else "wn"}">{"за" if good else "проти"}</b> · '
            f'{esc(r["title"][0].lower() + r["title"][1:])}{"" if r.get("weight") else " (слабкий доказ)"}</div>')


def setup_card(s, C):
    sid = esc(s.get("id", ""))
    m = s.get("method", "")
    spot = setup_spot(s, C)
    is_opt = s.get("type") == "options"
    dim = s.get("status") == "infeasible"
    if is_opt:
        net = s.get("net") or {}
        head = (f'<span class="sidechip v">{esc(VIEW.get(s.get("view"), s.get("view", "")))}</span>'
                f'<span>{esc(s.get("asset", ""))} · {esc(s.get("structure_label") or "")}</span>')
        if s.get("code") in ("dt-p1", "dt-p4") or "ведення" in str(s.get("title", "")).lower():
            head += '<span class="st watch">ведення</span>'
        graph = opt_svg(s, spot)
        gcap = (f'<div class="gcap">Прибуток/збиток на {exp_short(s.get("expiry"))} 08:00 UTC'
                f'{" (≈ оцінка)" if s.get("estimated") else ""} · смуга — ±1<span class="sigl">σ</span> (≈2 з 3 разів)</div>')
        under = f'<p class="osent">{opt_sentence(s, spot)}</p>'
        extra = legs_table(s) + opt_chips(s, spot)
        if edu_only(s):
            head += '<span class="st watch" title="ризик більш ніж у 5 разів більший за прибуток, а ймовірність нижча за 90%">лише для навчання механіки</span>'
    else:
        long_ = s.get("side") != "short"
        m_ = mid_entry(s)
        risk = abs(m_ - s["stop"]) / m_ * 100 if isnum(m_) and isnum(s.get("stop")) and m_ else None
        stc, stw = LIN_STATE[lin_state(s, spot)]
        head = (f'<span class="sidechip {"long" if long_ else "short"}">{"ЛОНГ" if long_ else "ШОРТ"}</span>'
                f'<span>{esc(s.get("asset", ""))}' + (f' · R/R {trim(s["rr"], 2)}' if isnum(s.get("rr")) else "")
                + (f' · ризик до стопу {risk:.1f}%' if isnum(risk) else "") + '</span>'
                f'<span class="lst {stc}">{stw}</span>')
        graph = vpos_svg(s, spot) + vpos_sr_table(s, spot)
        gcap = ""
        tps = [t for t in lst(s.get("tp")) if isnum(t)]
        nb = "\u00a0"   # нерозривний пробіл: «TP2 60 600» не розривається посередині пари
        lv = " · ".join(x.replace(" ", nb) for x in [f'стоп {kfmt(s.get("stop"))}', f'вхід {zone_txt(s.get("entry"))}']
                        + [f"TP{i + 1} {kfmt(t)}" for i, t in enumerate(tps)])
        under = f'<div class="cap mono lvline dk">{lv}</div>'
        extra = ""
    vu = s.get("valid_until")
    vu_t = f"Діє до {dmhm(vu)} UTC" if vu else ""
    grade = grade_or_fit(s)
    status = st_badge(s.get("status", "")) if s.get("status") != "infeasible" else '<span class="st none">не проходить ліквідність</span>'
    ps = f'<span class="ps mono" title="оцінка 0–100">{fnum(s.get("pick_score"))}</span>' if isnum(s.get("pick_score")) else ""
    why_more = [x for x in lst(s.get("why_more")) if x]
    rows = []
    # однаковий набір полів для всіх опціонних карток: вхід за умови · скасування · вхід відкритий до ·
    # чому ця експірація · план виходу (вада v3: у частини карток «Вхід за умови» не було, а «Діє до» означало
    # то вікно входу, то день експірації)
    if s.get("trigger"):
        rows.append(("Вхід за умови", s["trigger"]))
    elif is_opt:
        rows.append(("Вхід за умови", "без окремої умови: відкривати за поточними цінами Deribit, поки сетап чинний"))
    if s.get("invalidation"):
        rows.append(("Скасування", s["invalidation"]))
    if vu:
        exp_at = parse_ts(exp_iso(s.get("expiry"))) if is_opt and exp_iso(s.get("expiry")) else None
        if is_opt and exp_at and parse_ts(vu) and parse_ts(vu) >= exp_at:
            rows.append(("Вхід відкритий до", "наступного ранкового запуску; позиція живе до експірації " + f"{dmhm(vu)} UTC"))
        else:
            rows.append(("Вхід відкритий до" if is_opt else "Діє до", f"{dmhm(vu)} UTC"))
    if is_opt and s.get("expiry_choice_reason"):
        rows.append(("Чому ця експірація", s["expiry_choice_reason"]))
    if is_opt and s.get("exit_plan"):
        rows.append(("План виходу", s["exit_plan"]))
    kv = "".join(f'<div class="kv"><span class="kl">{esc(a)}:</span> {md_inline(b)}</div>' for a, b in rows)
    agree = ""
    if lst(s.get("agree_with")):
        agree = '<span class="agree">згода: ' + ", ".join(esc(MNAME.get(a, a)) for a in s["agree_with"]) + "</span>"
    paper = f'<span class="ptag">у паперовому рахунку · {esc(s["paper_id"])}</span>' if s.get("paper_id") else ""
    return (f'<article class="setup{" dim" if dim else ""}" id="{sid}" data-type="{"options" if is_opt else "linear"}" '
            f'data-asset="{esc(s.get("asset", ""))}">'
            f'<div class="sgl"><div class="shd">{head}</div>{gcap}<div class="sgraph">{graph}</div>{under}'
            + '</div>'
            f'<div class="sgrt"><div class="stop0">{mpill(m)}{code_chip(s)}{grade}{ps}{status}</div>'
            f'<h3 class="stitle">{md_inline(s.get("title", ""))}</h3>'
            f'<p class="swhy">{md_inline(s.get("why", ""))}</p>'
            + oi_line(s, C) + (f'<details class="more"><summary>умови, вихід і деталі</summary>{bullets(why_more) if why_more else ""}{kv}{extra}</details>')
            + f'<div class="slinks"><a class="lnk" href="#m-{esc(m)}">розбір методу ↓</a>{agree}{paper}</div></div></article>')


def code_chip(s):
    """Код плейбуку (A, T2, DT-07, S13-5) — для звірки з плейбуком; технічні id Claude (cl-…) не показуємо."""
    c = str(s.get("code") or "")
    if not c or c.startswith("cl-"):
        return ""
    if s.get("method") == "savage":
        return f'<span class="code mono" title="сетап {esc(c)} у плейбуку Savage">{esc(sav_code(c))}</span>'
    return f'<span class="code mono" title="код у плейбуку">{esc(c.upper() if c.startswith(("dt-", "s13-")) else c)}</span>'


def ordered_setups(C):
    pk = [s.get("id") for _, s in picks_list(C)]
    rank = {sid: i for i, sid in enumerate(pk)}

    def key(s):
        if s.get("status") == "infeasible":
            return (2, 0, 0)
        if s.get("id") in rank:
            return (0, rank[s["id"]], 0)
        return (1, -(s.get("pick_score") or 0), GRADE_ORDER.get(s.get("grade"), 3))
    return sorted(C["setups"], key=key)


def render_setups(C):
    day = C["day"]
    if not day:
        body = pending("усі сетапи дня: вертикальна позиція для лінійних, драбина страйків і P&L для опціонів")
        return section("setups", "Сетапи", body)
    ss = ordered_setups(C)
    if not ss:
        body = (f'<div class="card"><p class="nonep">{NO_PICKS}</p><a class="lnk" href="#methods">що бачать методи ↓</a></div>')
        return section("setups", "Сетапи", body)
    n_lin = sum(1 for s in ss if s.get("type") != "options")
    filt = ('<div class="filt" hidden>'
            + "".join(f'<button type="button" data-f="{k}"{" aria-pressed=true" if k == "all" else ""}>{v}</button>'
                      for k, v in (("all", f"Усі {len(ss)}"), ("linear", f"Лінійні {n_lin}"),
                                   ("options", f"Опціони {len(ss) - n_lin}"), ("BTC", "BTC"), ("ETH", "ETH")))
            + "</div>")
    body = filt + "".join(guarded(lambda s=s: setup_card(s, C), f"сетап {s.get('id')}") for s in ss)
    plans = [t for t in lst(day.get("paper_trades")) if isinstance(t, dict)]
    if plans:
        rows = ""
        for t in plans:
            pl = t.get("plan") or {}
            rows += (f'<div class="prow">{mpill(t.get("method", ""))}<a class="mono lnk" href="#{esc(t.get("setup_id", ""))}">{esc(t.get("setup_id", ""))}</a>'
                     f'<span>{esc(SIDE.get(t.get("side"), t.get("side", "")))} {esc(t.get("asset", ""))} · {esc(INSTR.get(t.get("instrument"), t.get("instrument", "")))}</span>'
                     f'<span class="mono">ризик {usd(pl.get("risk_usd"))}</span>'
                     f'<span class="st watch">{esc(PT_STATUS.get(t.get("status"), t.get("status", "")))}</span></div>')
        body += f'<details class="more box"><summary><span>Плани для навчального рахунку · {len(plans)}</span></summary>{rows}{mean("Плани виконує лише скрипт за 5-хв свічками після факту; реальних ордерів немає.")}</details>'
    return section("setups", "Сетапи", body,
                   sub="Літера — якість за правилами методу: A сильний, B середній, C слабкий.")


# ============================================================ 3. Ніч

NIGHT_ORDER = ["price_move", "liq_4h", "oi_4h", "funding", "cvd_4h", "dvol", "dvol_4h", "blocks"]


def fval(v):
    if not isnum(v):
        return "—"
    if abs(v) >= 100:
        return fnum(v, 0)
    if abs(v) >= 1:
        return trim(v, 2).replace("-", MINUS)
    return trim(v, 4).replace("-", MINUS)


def render_night(C):
    day = C["day"]
    nm = C["blk"].get("night_monitor")
    if not day and not isinstance(nm, dict):
        return section("night", "Ніч", pending("7 плиток нічного монітора 21:30–06:30 UTC, сигнали №9 і склад індексу перекосу"), icon="🌙")
    if not isinstance(nm, dict):
        return section("night", "Ніч", empty("нічний монітор (night.py)"), icon="🌙")
    mets = [m for m in lst(nm.get("metrics")) if isinstance(m, dict)]
    mets.sort(key=lambda m: NIGHT_ORDER.index(m.get("key")) if m.get("key") in NIGHT_ORDER else 99)
    tiles = ""
    for m in mets:
        hit = bool(m.get("triggered"))
        thr = f'<div class="thr">поріг {fval(m.get("threshold"))}</div>' if isnum(m.get("threshold")) else ""
        det = f'<div class="ndet">{esc(m.get("detail"))}</div>' if m.get("detail") else ""
        tag = '<span class="hitt">✓ спрацювало</span>' if hit else ""
        unit = f'<small>{esc(m.get("unit", ""))}</small>' if isnum(m.get("value")) and m.get("unit") else ""
        lab = esc(m.get("label", m.get("key", "")))
        if m.get("key") == "dvol" and parse_ts(g(nm, "window", "to_utc")):
            lab += f' · {hm(g(nm, "window", "to_utc"))} UTC'      # DVOL на кінець вікна, не на час рутини
        tiles += (f'<div class="tile nm{" hit" if hit else ""}"><div class="tl">{lab}</div>'
                  f'<div class="tv mono">{fval(m.get("value"))}{unit}</div>{thr}{det}{tag}</div>')
    win = g(nm, "window", "label") or "21:30–06:30 UTC"
    if not re.search(r"UTC", str(win)):
        # місто чи часовий пояс власника на публічному табло не показуємо (вада v2 №34)
        f_, t_ = g(nm, "window", "from_utc"), g(nm, "window", "to_utc")
        win = f"{hm(f_)}–{hm(t_)} UTC" if parse_ts(f_) and parse_ts(t_) else "нічне вікно, UTC"
    sub = f'вікно {esc(win)} · перевірено {dmhm(nm.get("checked_at"))} UTC'
    body = f'<div class="card"><div class="macro dv nmg">{tiles}</div>'
    blocks = [b for b in lst(nm.get("blocks")) if isinstance(b, dict)]
    if blocks:
        rows = "".join(f'<div class="ftr"><span class="ftag {"buy" if b.get("side") == "buy" else "sell"}">'
                       f'{"купівля" if b.get("side") == "buy" else "продаж"}</span><span class="mono">{esc(b.get("instrument", ""))}</span>'
                       f'<span>{fnum(b.get("size_btc"))} BTC · {esc(b.get("structure", ""))} · {hm(b.get("at"))} UTC</span></div>'
                       for b in blocks)
        body += f'<details class="more"><summary>великі блоки за ніч · {len(blocks)}</summary><div class="blk">{rows}</div></details>'
    sigs = [s for s in lst(nm.get("signals")) if isinstance(s, dict)]
    if sigs:
        rows = ""
        for s in sigs:
            res = s.get("result")
            stt = ("✅ підтвердилось" if res == "confirmed" else "❌ не підтвердилось" if res == "failed"
                   else f'перевіримо {dmhm(s.get("check_due"))} UTC')
            rows += (f'<div class="sig"><span class="code mono">{esc(s.get("code", ""))}</span>'
                     f'<span class="sigt">{md_inline(s.get("text", ""))}<span class="sigm">{esc(FUEL.get(s.get("fuel"), ""))} · {stt}</span></span></div>')
        body += f'<div class="sigs"><div class="h">Сигнали №9</div>{rows}</div>'
    v = nm.get("verdict") or {}
    if v.get("futures") or v.get("options"):
        body += '<div class="nv">'
        if v.get("futures"):
            body += f'<div><b>Ф\'ючерси:</b> {md_inline(v["futures"])}</div>'
        if v.get("options"):
            body += f'<div><b>Опціони:</b> {md_inline(v["options"])}</div>'
        body += "</div>"
    body += src_note(C, "night_monitor") + "</div>"
    sk = C["blk"].get("skew_index")
    if isinstance(sk, dict) and isinstance(sk.get("components"), dict):
        c = sk["components"]
        rows = ""
        for key, lab, det in (("oi", "OI", lambda x: f'OI {pct(x.get("oi_chg_pct_4h"), 1, True)} · ціна {pct(x.get("price_chg_pct_4h"), 1, True)} за 4 год'),
                              ("funding", "Funding", lambda x: f'{fval(x.get("funding_pct"))}%'),
                              ("cvd", "CVD", lambda x: f'{fnum(x.get("cvd_btc_4h"), 0, True)} BTC за 4 год')):
            x = c.get(key) or {}
            rows += (f'<div class="skr"><span class="skl">{lab}</span>{mini_scale(x.get("score"))}'
                     f'<b class="mono">{fnum(x.get("score"), 0, True)}</b><span class="skd">{esc(det(x))}</span></div>')
        hist = " → ".join(f'{dm(h.get("date"))}: {fnum(h.get("value"), 0, True)}' for h in lst(sk.get("history"))[-5:] if isinstance(h, dict))
        body += (f'<div class="card"><div class="h">Склад індексу перекосу · {fnum(sk.get("value"), 0, True)}</div>{rows}'
                 + (f'<div class="cap mono">{esc(hist)}</div>' if hist else "")
                 + mean("Мінус — шорти переповнені (паливо вгору, зелене), плюс — лонги переповнені (паливо вниз, червоне). Це паливо, а не напрям.")
                 + "</div>")
    return section("night", "Ніч", body, sub=sub, icon="🌙")


# ============================================================ 4. Опціони

def opt_merge(o, raw, C, spot=None):
    """Денний блок опціонів + сирий файл options_*.json. Сирий файл підмішуємо ЛИШЕ якщо це та сама
    експірація (code), інакше наступного дня в одній картці змішались би 4DEC і 11DEC.
    spot — єдина ціна сторінки (та сама, що в hero), від неї рахується σ max pain."""
    o = dict(o) if isinstance(o, dict) else {}
    raw = raw if isinstance(raw, dict) else {}
    if o.get("code") and raw.get("code") and raw.get("code") != o.get("code"):
        raw = {}
    from_raw = not o
    for k_new, k_raw in (("code", "code"), ("expiry", "expiry"), ("spot", "spot"), ("max_pain", "max_pain"),
                         ("pc_ratio", "pc"), ("call_oi", "call_oi"), ("put_oi", "put_oi"),
                         ("wall_call", "wall_call"), ("wall_put", "wall_put")):
        if o.get(k_new) is None and raw.get(k_raw) is not None:
            o[k_new] = raw[k_raw]
    for k in ("em_1sigma_usd", "max_pain_sigma", "top_calls", "top_puts", "put_payout_at"):
        if o.get(k) in (None, []) and raw.get(k) not in (None, []):
            o[k] = raw[k]
    if not isnum(o.get("pc_ratio")) and isnum(raw.get("pc_ratio")):
        o["pc_ratio"] = raw["pc_ratio"]
    if not isnum(o.get("dte")) and o.get("expiry"):
        try:
            ex = datetime.strptime(str(o["expiry"])[:10], "%Y-%m-%d").replace(hour=8, tzinfo=timezone.utc)
            o["dte"] = max(0.0, (ex - C["now"]).total_seconds() / 86400)
        except ValueError:
            pass
    st = [x for x in lst(raw.get("strikes")) if isinstance(x, dict) and isnum(x.get("k"))]
    if not o.get("top_calls") and st:
        o["top_calls"] = [{"strike": x["k"], "oi": x.get("c", 0)} for x in sorted(st, key=lambda x: -(x.get("c") or 0))[:5] if x.get("c")]
        o["top_puts"] = [{"strike": x["k"], "oi": x.get("p", 0)} for x in sorted(st, key=lambda x: -(x.get("p") or 0))[:5] if x.get("p")]
    # графік і списки «Топ» мають показувати те саме: якщо найбільший пут/колл у сирих страйках не збігається
    # зі списком дня, графік малюємо зі списків дня, а не з чужого файлу
    if st and o.get("top_puts") and o.get("top_calls"):
        mp_ = max(st, key=lambda x: x.get("p") or 0)["k"]
        mc_ = max(st, key=lambda x: x.get("c") or 0)["k"]
        if g(o, "top_puts", 0, "strike") != mp_ or g(o, "top_calls", 0, "strike") != mc_:
            st = []
    if not st:
        ks = {}
        for r in lst(o.get("top_calls")):
            if isnum(g(r, "strike")) and isnum(g(r, "oi")):
                ks.setdefault(r["strike"], {"k": r["strike"], "c": 0, "p": 0})["c"] = r["oi"]
        for r in lst(o.get("top_puts")):
            if isnum(g(r, "strike")) and isnum(g(r, "oi")):
                ks.setdefault(r["strike"], {"k": r["strike"], "c": 0, "p": 0})["p"] = r["oi"]
        st = sorted(ks.values(), key=lambda x: x["k"])
        o["_strikes_note"] = "графік — лише топ-страйки з цього блоку" if st else ""
    o["_strikes"] = st
    if isnum(spot):
        o["spot"] = spot
    if not isnum(o.get("em_1sigma_usd")) and isnum(o.get("spot")) and isnum(o.get("dte")) and isnum(C.get("dvol")):
        o["em_1sigma_usd"] = o["spot"] * C["dvol"] / 100 * math.sqrt(max(o["dte"], 0.01) / 365)
        o["em_approx"] = True
    # σ max pain завжди від тієї ж ціни, що й підпис «ціна» на графіку
    if isnum(o.get("max_pain")) and isnum(o.get("spot")) and isnum(o.get("em_1sigma_usd")) and o["em_1sigma_usd"]:
        o["max_pain_sigma"] = (o["max_pain"] - o["spot"]) / o["em_1sigma_usd"]
    o["_ts"] = (g(C, "day", "generated_at") if not from_raw else None) or raw.get("generated_at") or raw.get("updated")
    return o


def sbars(rows, cls):
    rows = [r for r in lst(rows) if isnum(g(r, "strike")) and isnum(g(r, "oi"))][:5]
    if not rows:
        return '<div class="empty">—</div>'
    mx = max(r["oi"] for r in rows) or 1
    return "".join(f'<div class="sbar {cls}"><span class="sk mono">{short_px(r["strike"])}</span>'
                   f'<span class="sb"><i style="width:{r["oi"] / mx * 100:.0f}%"></i></span>'
                   f'<span class="so mono">{fnum(r["oi"])}</span></div>' for r in rows)


def opt_panel(o, asset, C):
    if not o.get("code") and not o.get("max_pain"):
        return empty(f"опціони {asset} (Deribit)")
    em = o.get("em_1sigma_usd")
    approx = "≈" if o.get("em_approx") else ""
    head = " · ".join(x for x in (esc(o.get("code", "")), f'DTE {trim(o["dte"], 1)}' if isnum(o.get("dte")) else "",
                                  f'1σ {approx}±{usd(em)}' if isnum(em) else "",
                                  f'ціна {kp(o.get("spot"))}' if isnum(o.get("spot")) else "") if x)
    mps = o.get("max_pain_sigma")
    mps_t = f'{approx}{fnum(mps, 2, True)}σ від ціни' if isnum(mps) else (
        f'{pct((o["max_pain"] - o["spot"]) / o["spot"] * 100, 1, True)} від ціни' if isnum(o.get("max_pain")) and isnum(o.get("spot")) and o["spot"] else "")
    pc = o.get("pc_ratio")
    pc_t = "путів більше" if isnum(pc) and pc > 1 else "коллів більше" if isnum(pc) else ""
    tiles = (f'<div class="tile"><div class="tl">Max pain</div><div class="tv mono wn">{kp(o.get("max_pain"))}</div><div class="ts mut">{mps_t}</div></div>'
             f'<div class="tile"><div class="tl">P/C за OI</div><div class="tv mono">{trim(pc, 2) if isnum(pc) else "—"}</div><div class="ts mut">{pc_t}</div></div>'
             f'<div class="tile"><div class="tl">Стіни пут / колл</div><div class="tv mono">{kp(o.get("wall_put"))} / {kp(o.get("wall_call"))}</div>'
             f'<div class="ts mut">найбільший OI</div></div>')
    walls = ""
    if o.get("_strikes"):
        wl = (o.get("wall_put"), o.get("wall_call"))
        walls = dual(lambda W: walls_svg(o["_strikes"], o.get("spot"), o.get("max_pain"), wl, W))
        if walls.strip() and "<svg" in walls:
            walls += walls_legend() + (f'<div class="cap">{esc(o["_strikes_note"])}</div>' if o.get("_strikes_note") else "")
    bars = (f'<details class="more"><summary>найбільші страйки списком</summary><div class="sbars"><div><div class="h">Топ колли за OI</div>{sbars(o.get("top_calls"), "call")}</div>'
            f'<div><div class="h">Топ пути за OI</div>{sbars(o.get("top_puts"), "put")}</div></div></details>')
    means = [m for m in lst(o.get("meaning")) if m][:4]
    if not means and isnum(o.get("max_pain")) and isnum(o.get("spot")):
        side = "вище" if o["max_pain"] > o["spot"] else "нижче"
        means = [f"Max pain {side} ціни; стіна путів {kp(o.get('wall_put'))}, стіна коллів {kp(o.get('wall_call'))}. "
                 "Тлумачення дня з'явиться після ранкового запуску."]
    mtxt = "".join(mean(m) for m in means)
    pay = [x for x in lst(o.get("put_payout_at")) if isnum(g(x, "price")) and isnum(g(x, "usd"))]
    pay_t = ""
    if pay:
        pay_t = ('<div class="cap">Виплати по путах нижче стіни: '
                 + " · ".join(f'при {kp(x["price"])} ≈ {big_usd(x["usd"])}' for x in pay) + "</div>")
    return (f'<div class="ohead mono">{head}</div>{asof(C, o.get("_ts"), "Deribit")}'
            f'<div class="macro o3">{tiles}</div>{walls}{bars}{mtxt}{pay_t}')


def tabs(name, panes):
    """CSS-вкладки на radio. panes: [(label, cls, html)]."""
    ins, labs, bodies = "", "", ""
    for i, (label, cls, body) in enumerate(panes, 1):
        iid = f"{name}-{i}"
        ins += f'<input type="radio" name="{name}" id="{iid}" class="t{i}"{" checked" if i == 1 else ""}>'
        labs += f'<label for="{iid}" class="l{i} {cls}">{esc(label)}</label>'
        bodies += f'<div class="tp p{i}">{body}</div>'
    return f'<div class="tabs">{ins}<div class="tabbar">{labs}</div>{bodies}</div>'


def build_ladder(day, now, sample):
    """Драбина експірацій (§5.2): з денного файлу або, поки його немає, прямо з data/options_ladder.json
    (≤ 20 год, експіровані серії відкинуто, dte перераховано). Повертає (ladder | None, примітка)."""
    dl = day.get("ladder") if day and isinstance(day.get("ladder"), dict) else None
    t_raw = None if sample else parse_ts(load_json("options_ladder.json").get("generated_at"))
    if dl and not (t_raw and t_raw > (parse_ts(dl.get("generated_at")) or t_raw) and (now - t_raw).total_seconds() <= 20 * 3600):
        return dl, ""
    if not dl and day and day.get("schema") == "desk_day/v3" and day.get("ladder") is None:
        return None, "драбина у денному файлі порожня (дані застаріли або скрипт не відпрацював)"
    if sample:
        return None, ""
    raw = load_json("options_ladder.json")
    gen = parse_ts(raw.get("generated_at"))
    if not gen or not isinstance(raw.get("assets"), dict):
        return None, ""
    if (now - gen).total_seconds() > 20 * 3600:
        return None, f"драбина застаріла: {gen.strftime('%d.%m %H:%M')} UTC"
    out = {"generated_at": raw["generated_at"], "events_next": [], "comment": None}
    evs = {}
    for a in ("BTC", "ETH"):
        x = raw["assets"].get(a) or {}
        rows = []
        for e in lst(x.get("expiries")):
            t = parse_ts(g(e, "expiry_utc"))
            if not t or t <= now:
                continue
            e = dict(e)
            e["dte"] = round((t - now).total_seconds() / 86400, 2)
            # числа свіжі, а «хто яку дату взяв» — з ранкового файлу
            e["used_by"] = next((lst(r.get("used_by")) for r in lst(g(dl, a.lower(), "expiries"))
                                 if isinstance(r, dict) and r.get("code") == e.get("code")), [])
            for ev in lst(e.get("events_inside")):
                if isinstance(ev, dict) and ev.get("utc"):
                    evs[(ev["utc"], ev.get("name"))] = ev
            rows.append(e)
        out[a.lower()] = {"spot": x.get("spot"), "expiries": sorted(rows, key=lambda r: r["dte"])}
    out["events_next"] = sorted([e for e in evs.values() if parse_ts(e["utc"]) and parse_ts(e["utc"]) > now
                                 and e.get("tier") in ("high", "medium")], key=lambda e: e["utc"])[:8]
    return out, "" if dl else "хто яку дату взяв, з'явиться після ранкового запуску"


def ev_chip(ev):
    t = parse_ts(ev.get("utc"))
    return (f'<span class="evc {"hi" if ev.get("tier") == "high" else "md"}" title="{esc(ev.get("name"))}'
            f'{" · " + t.strftime("%d.%m %H:%M") + " UTC" if t else ""}">{esc(ev_short(ev.get("name")))}</span>')


STRUCT_SHORT = {"bull_call_spread": "колл-спред", "bear_put_spread": "пут-спред", "bull_put_spread": "пут-кредит",
                "bear_call_spread": "колл-кредит", "iron_condor": "кондор", "iron_fly": "метелик", "long_call": "колл",
                "long_put": "пут", "long_straddle": "стредл", "long_strangle": "стренгл", "call_calendar": "календар",
                "put_calendar": "календар", "call_diagonal": "діагональ", "put_diagonal": "діагональ",
                "double_diagonal": "подв. діагональ", "double_calendar": "подв. календар", "call_butterfly": "метелик",
                "put_butterfly": "метелик", "broken_wing_butterfly": "BWB", "protective_put": "захисний пут",
                "cash_secured_put": "покритий пут", "risk_reversal": "risk reversal", "put_ratio": "ratio"}


def used_dots(ids, C):
    """Хто взяв серію: чип «метод · коротка назва структури», кожен — якір на картку сетапу."""
    by = setup_by_id(C)
    out = ""
    for sid in lst(ids):
        s = by.get(sid)
        if not s:
            continue
        m = s.get("method", "")
        short = STRUCT_SHORT.get(s.get("structure"), "") or (s.get("structure_label") or "").split(" (")[0].lower()
        mn = MNAME.get(m, m) if m != "doubletop" else "DT"
        out += (f'<a class="udot" href="#{esc(sid)}" title="{esc(MNAME.get(m, m))} · {esc(s.get("title", ""))}" '
                f'style="--mc:{MCOL.get(m, "var(--cy)")}"><i></i>{esc(mn)}{(" · " + esc(short)) if short else ""}</a>')
    return out


def ladder_panel(L, asset, C):
    rows = [r for r in lst(g(L, asset.lower(), "expiries")) if isinstance(r, dict)]
    if not rows:
        return empty(f"драбина {asset}")
    rows.sort(key=lambda r: r.get("dte") if isnum(r.get("dte")) else 99)
    # серії з часткою OI < 1%, яких не взяв жоден метод, лише забирають увагу
    keep = [r for r in rows if lst(r.get("used_by")) or not (isnum(r.get("oi_share_pct")) and r["oi_share_pct"] < 1)]
    rows = keep or rows
    trs, cards, prev = "", "", set()
    for i, r in enumerate(rows):
        evs = [e for e in lst(r.get("events_inside")) if isinstance(e, dict)]
        keys = {(e.get("utc"), e.get("name")) for e in evs}
        new = [e for e in evs if (e.get("utc"), e.get("name")) not in prev]
        if new and i > 0:
            sep = " · ".join(f'{esc(ev_short(e.get("name")))} {dm((e.get("utc") or "")[:10])}' for e in
                             sorted(new, key=lambda e: e.get("utc") or ""))
            trs += f'<tr class="evsep"><td colspan="10">─── {sep} ─── <span>усе нижче проходить через ці події</span></td></tr>'
            cards += f'<div class="lcsep">─── {sep} ───</div>'
        prev = keys
        thin = isnum(r.get("oi_share_pct")) and r["oi_share_pct"] < 1
        used = lst(r.get("used_by"))
        rng = r.get("range_1s") if isinstance(r.get("range_1s"), list) and len(r.get("range_1s")) == 2 else None
        unk = ('<span class="evc md" title="календар подій не покриває цю дату: пізніші NFP/CPI/ФРС не враховано">+?</span>'
               if r.get("events_complete") is False else "")
        chips = ("".join(ev_chip(e) for e in evs) + unk) or '<span class="muted">—</span>'
        em = (f'±{usd(r.get("em_usd"))} · {trim(r.get("em_pct"), 1)}%' if isnum(r.get("em_usd")) else "—")
        oi = (f'<span class="{"muted" if thin else ""}">{trim(r.get("oi_share_pct"), 1)}%{" · тонко" if thin else ""}</span>'
              if isnum(r.get("oi_share_pct")) else "—")
        kind = esc(KIND.get(r.get("kind"), r.get("kind", "")))
        trs += (f'<tr class="{"used" if used else ""}"><td class="mono"><b>{esc(r.get("code", ""))}</b><sub>{kind}</sub></td>'
                f'<td class="mono num">{trim(r.get("dte"), 1)}</td><td class="mono num">{trim(r.get("atm_iv"), 1)}%</td>'
                f'<td class="mono num">{em}</td>'
                f'<td class="mono num">{(kfmt(rng[0]) + "–" + kfmt(rng[1])) if rng else "—"}</td>'
                f'<td>{chips}</td><td class="mono num">{kfmt(r.get("max_pain"))}</td>'
                f'<td class="mono num">{trim(r.get("pc_ratio"), 2)}</td><td class="mono num">{oi}</td>'
                f'<td class="ub">{used_dots(used, C)}</td></tr>')
        cards += (f'<div class="lcard{" used" if used else ""}"><div class="lc1"><b class="mono">{esc(r.get("code", ""))}</b> · {kind} · '
                  f'{trim(r.get("dte"), 1)} дн.<span class="lcr">{"".join(ev_chip(e) for e in evs)}{unk}{used_dots(used, C)}</span></div>'
                  f'<div class="lc2 mono">IV {trim(r.get("atm_iv"), 1)}% · хід {em}'
                  + (f' · 1σ {kfmt(rng[0])}–{kfmt(rng[1])}' if rng else "")
                  + f' · max pain {kfmt(r.get("max_pain"))} · P/C {trim(r.get("pc_ratio"), 2)}'
                  + (f' · OI {trim(r.get("oi_share_pct"), 1)}%' if isnum(r.get("oi_share_pct")) else "")
                  + f'{" · тонко" if thin else ""}</div></div>')
    table = ('<div class="tw dk2"><table class="ltab"><thead><tr><th>Експірація</th><th>Днів</th><th>ATM IV</th><th>Хід ±1<span class="nc">σ</span></th>'
             '<th>Діапазон 1<span class="nc">σ</span></th><th>Події всередині</th><th>Max pain</th><th>P/C</th><th>OI</th><th>Хто взяв</th></tr></thead>'
             f'<tbody>{trs}</tbody></table></div>')
    spot = g(L, asset.lower(), "spot")
    head = f'<div class="ohead mono">{asset} · ціна {kfmt(spot)} · серії до 40 днів + дві наступні місячні (для правил «від 30 днів» і дальніх ніг)</div>' if isnum(spot) else ""
    return head + table + f'<div class="lcards ph2">{cards}</div>'


LADDER_HELP = (
    "**Як читати драбину.** Кожен рядок — дата, коли опціони цієї серії закінчуються (о 08:00 UTC). **Днів** — скільки "
    "лишилось. **ATM IV** — яку річну хиткість ціни закладає ринок у цю дату. **Хід ±1σ** — на скільки ціна зазвичай "
    "встигає зміститися до цієї дати: приблизно 2 з 3 разів вона закінчує в межах «діапазону 1σ». **Події всередині** — "
    "новини, що трапляться до цієї дати: ФРС (ставка), CPI (інфляція), NFP (зайнятість). Після таких новин ціна часто "
    "робить різкий рух, а опціони дешевшають. Тому методи, що **продають** час, беруть лише серії без подій, а методи, що "
    "**купують** рух, — серії на кілька днів **після** події. **Max pain** — ціна, за якої покупці опціонів цієї серії "
    "втратили б найбільше; слабкий магніт, не прогноз. **P/C** — путів на один колл: більше 1 означає, що страхуються від падіння.")
LADDER_RULES = [
    ("savage", "опціонів не торгує", "—"),
    ("doubletop", "за правилом стратегії: купівля — від 30 днів; під новину — на 3–5 днів пізніше події; продана нога "
                  "календаря чи діагоналі — ближня серія до події", "купівлі на піку IV; серії менше 4 днів без внутрішньоденного тригера"),
    ("s13", "5–14 днів", "будь-яка подія до експірації проданої ноги"),
    ("claude", "кредитні спреди й кондор 7–14 днів (≈10); дебетова вертикаль 14–30 (≈21); серед придатних — найбільший OI",
               "продані ноги з dte < 3; продаж через подію"),
]


def render_ladder(C):
    L, note = C["ladder"], C["ladder_note"]
    if not L:
        body = (f'<div class="empty">{esc(note)}</div>' if note else
                pending("драбина експірацій: денні, тижнева, наступна, місячна; IV, хід ±1σ, події всередині, хто яку дату взяв"))
        return f'<div id="ladder" class="subsec"><div class="h2">Драбина експірацій</div>{body}</div>'
    com = mean(L.get("comment")) if L.get("comment") else ""
    tb = tabs("lad", [("BTC", "btc", ladder_panel(L, "BTC", C)), ("ETH", "eth", ladder_panel(L, "ETH", C))])
    rules = "".join(f'<tr><td data-l="Метод">{mpill(m)}</td><td data-l="Дата">{esc(a)}</td><td data-l="Уникає" class="sub">{esc(b)}</td></tr>'
                    for m, a, b in LADDER_RULES)
    helpb = (f'<details class="more lhelp" id="ladder-help"><summary>Як читати драбину і як методи обирають дату</summary>'
             f'<p class="lhp">{md_inline(LADDER_HELP)}</p><div class="tw"><table class="stab cards compact lr"><thead><tr><th>Метод</th>'
             f'<th>Яку дату бере</th><th>Чого уникає</th></tr></thead><tbody>{rules}</tbody></table></div></details>')
    ts = asof(C, L.get("generated_at"), "Deribit + календар подій")
    nt = f'<div class="cap">{esc(note)}</div>' if note else ""
    return (f'<div id="ladder" class="subsec"><div class="h2">Драбина експірацій</div>'
            f'<div class="card">{ts}{com}{tb}{nt}{helpb}</div></div>')


def render_options(C):
    day = C["day"]
    ob = opt_merge(g(day, "options"), C["opt_raw"]["BTC"], C, C.get("spot", {}).get("BTC"))
    oe = opt_merge(g(day, "options", "eth"), C["opt_raw"]["ETH"], C, C.get("spot", {}).get("ETH"))
    body = guarded(lambda: render_ladder(C), "драбина експірацій")
    walls = card(tabs("opt", [("BTC", "btc", opt_panel(ob, "BTC", C)), ("ETH", "eth", opt_panel(oe, "ETH", C))]))
    body += (f'<div id="walls" class="subsec"><div class="h2">Стіни OI і max pain · найближча значима серія</div>'
             '<div class="cap">Перша серія, на яку припадає ≥ 3% усього OI і до якої лишилось ≥ 12 год (денні серії з ~1% OI '
             'пропускаємо), тому вона може бути не найближчою в драбині.</div>' + walls)
    fl = (C["card"] or {}).get("flow") if not C["sample"] else None
    if isinstance(fl, dict) and fl:
        inner = render_flow(fl)
        sm = dual(lambda W: render_strikemap(fl, g(C, "spot", "BTC"), W))
        if "<svg" in sm:
            inner += ('<div class="h">Карта великих угод · де продають і купують</div>' + sm +
                      '<div class="smlegend"><span class="smd sell"></span>продано (ставка проти)'
                      '<span class="smd buy"></span>куплено (ставка за)<span class="smd px"></span>ціна зараз</div>')
        rd = parse_ts((C["report_date"] or "") + "T12:00:00Z") if C["report_date"] else None
        stale = is_stale(C, rd)
        body += (f'<details class="more box"><summary><span>Потік і карта великих угод'
                 f'{" <span class=stale>застаріло</span>" if stale else ""}</span></summary>'
                 f'{asof(C, rd, "з архівного звіту " + dm(C["report_date"]))}{inner}</details>')
    body += "</div>"
    return section("options", "Опціони", body,
                   sub="Найближчі дати експірації та ціни, де стоїть найбільше контрактів.")


# ============================================================ 5. Геп CME

def render_cme(C):
    day = C["day"]
    gp = C["blk"].get("cme_gap")
    if not day and not isinstance(gp, dict):
        return section("cme", "Геп CME", pending("закриття п'ятниці → відкриття, % гепу, дзеркальний рівень і статистика закриття"), icon="📅")
    if not isinstance(gp, dict):
        return section("cme", "Геп CME", empty("геп CME (cme_gap.py)"), icon="📅")
    if gp.get("mode") == "none":
        return section("cme", "Геп CME", card('<p class="nonep">Цього тижня гепу немає.</p>'), icon="📅")
    d = gp.get("dir")
    cls = "up" if d == "up" else "down"
    status = (f'закрито {dmhm(gp.get("filled_at"))} UTC' if gp.get("filled") else "відкритий")
    head = (f'<div class="gaph"><b class="mono {cls}">{pct(gp.get("gap_pct"), 2, True)}</b>'
            f'<span class="mono">{usd(gp.get("fri_close"))} → {usd(gp.get("open"))}</span>'
            f'<span class="st {"none" if gp.get("filled") else "watch"}">{status}</span></div>')
    svg = gap_svg(gp, g(C, "spot", "BTC"))
    st = gp.get("stats") or {}
    stat = ""
    if isnum(st.get("sample_n")):
        stat = (f'<div class="cap">Вибірка: {fnum(st["sample_n"])} {uk_plural(st["sample_n"], ("геп", "гепи", "гепів"))}. За 1 день закрито {pct(st.get("fill_1d_pct"), 0)}, '
                f'за 5 днів {pct(st.get("fill_5d_pct"), 0)}'
                + (f'; малі (до {pct(st.get("small_gap_pct"), 1)}) за день {pct(st.get("fill_1d_small_pct"), 0)}' if isnum(st.get("fill_1d_small_pct")) else "")
                + ".</div>")
    mir = f'<div class="cap">Дзеркальний рівень: <b class="mono wn">{usd(gp.get("mirror_level"))}</b> (від відкриття в бік гепу ще на його розмір).</div>' if isnum(gp.get("mirror_level")) else ""
    warn = ""
    if gp.get("mode") == "24x7_artifact":
        warn = '<div class="banner pend small">CME торгує цілодобово, тож цей геп частково артефакт свічок.</div>'
    og = [x for x in lst(gp.get("open_gaps")) if isinstance(x, dict)]
    ogt = ""
    if og:
        spot_ = g(C, "day", "spot", "btc") if isnum(g(C, "day", "spot", "btc")) else None

        def to_lvl(x):
            lv = x.get("level")
            return (f' · до рівня {pct((lv / spot_ - 1) * 100, 1, True)}'
                    if isnum(lv) and isnum(spot_) and spot_ else "")
        rows = "".join(f'<div class="ogr"><span class="mono">{dm(x.get("date"))}</span> · <span class="mono {"up" if x.get("dir") == "up" else "down"}">{usd(x.get("level"))}</span>'
                       f' · геп {"угору" if x.get("dir") == "up" else "униз"} {pct(x.get("size_pct"), 1)}{to_lvl(x)}'
                       f' · <span class="muted">{fnum(x.get("age_days"))} дн.</span></div>' for x in og)
        ogt = f'<div class="h" style="margin-top:12px">Незакриті гепи</div>{rows}'
    src = f'<div class="cap">джерело: {esc(gp.get("source"))}</div>' if gp.get("source") else ""
    ts = C["blk_src"]["cme_gap"][1] if C["blk_src"].get("cme_gap") else g(C, "day", "generated_at")
    body = card(asof(C, ts, "CME") + head + svg + warn + mean(gp.get("note")) + mir + stat + ogt + src + src_note(C, "cme_gap"))
    return section("cme", "Геп CME", body, icon="📅")


# ============================================================ 6. Polymarket

def pm_row(m):
    p = g(m, "prob")
    ch = g(m, "prob_chg_24h")
    cht = '<span class="chg"></span>'
    if isnum(ch) and abs(ch) >= 0.005:
        cht = f'<span class="chg {"up" if ch > 0 else "down"}">{"▲" if ch > 0 else "▼"}{abs(ch) * 100:.0f} п.</span>'
    weak = '<span class="wtag">слабкий сигнал</span>' if m.get("weak") else ""
    url = m.get("url") or ""
    title = md_inline(m.get("title", ""))
    orig = '<span class="wtag">оригінальна назва</span>' if m.get("_orig") else ""
    if url.startswith("https://polymarket.com/"):
        title = f'<a href="{esc(url)}" target="_blank" rel="noopener">{title} ↗</a>'
    return (f'<div class="pm{" weak" if m.get("weak") else ""}"><div class="pmt">{title}{orig}{weak}</div>'
            f'<div class="pmb"><span class="bar"><i style="width:{(p or 0) * 100:.0f}%;background:{prob_color(p or 0)}"></i></span>'
            f'<b class="mono">{(p or 0) * 100:.0f}%</b>{cht}</div>'
            f'<div class="pmm">{esc(m.get("outcome", ""))} · обсяг {big_usd(m.get("volume_usd"))} · до {dm(m.get("end_date"))}</div>'
            f'{mean(m.get("note"))}</div>')


def render_pm(C):
    day = C["day"]
    ms = [m for m in lst(C["blk"].get("polymarket")) if isinstance(m, dict)]
    if C["blk_src"].get("polymarket"):
        # запасні дані скрипта: назви ще англійські, поки рутина не перепише їх українською
        ms = [{**m, "_orig": True} for m in ms]
    if not day and not ms:
        return section("pm", "Polymarket", pending("до 8 ринків прогнозів з імовірністю і зміною за добу"), icon="🔮")
    if not ms:
        return section("pm", "Polymarket", empty("Polymarket (polymarket.py)"), icon="🔮")
    body = "".join(pm_row(m) for m in ms[:4])
    if len(ms) > 4:
        body += f'<details class="more"><summary>Ще ринки · {len(ms) - 4}</summary>' + "".join(pm_row(m) for m in ms[4:]) + "</details>"
    if C["blk_src"].get("polymarket"):
        body += src_note(C, "polymarket").replace("висновок рутини", "назви українською")
    return section("pm", "Polymarket", card(body), icon="🔮",
                   sub="Імовірність = ціна контракту «так». Ринки з обсягом до $100k — слабкий сигнал.")


# ============================================================ 7. Рівні

def lvl_chip(x, kind):
    if isinstance(x, dict):
        price = x.get("price")
        src = " · ".join(str(LVL_SRC.get(s, s)) for s in lst(x.get("src")) if isinstance(s, str) and s)
        stn = x.get("strength")
        dots = ""
        if isnum(stn):
            k = max(0, min(3, int(stn)))
            dots = f'<span class="str">{"•" * k}<span class="off">{"•" * (3 - k)}</span></span>'
        note = f' title="{esc(x.get("note"))}"' if x.get("note") else ""
        return (f'<span class="chip {kind}"{note}><span class="mono">{kp(price)}</span>{dots}'
                + (f'<span class="src">{esc(src)}</span>' if src else "") + "</span>")
    return f'<span class="chip {kind}"><span class="mono">{md_inline(str(x))}</span></span>'


def render_levels(C):
    day = C["day"]
    lv_day = g(day, "levels") if day else None
    blocks, nums, note = "", {}, ""
    for coin in ("btc", "eth"):
        sup, res, at = levels_now(coin.upper(), C) if not C["sample"] else ([], [], None)
        if not sup and not res and isinstance(lv_day, dict) and isinstance(lv_day.get(coin), dict):
            sup = lst(lv_day[coin].get("support")); res = lst(lv_day[coin].get("resistance"))
        if sup or res:
            if at:
                note = f'<div class="cap">рівні пораховано {at.strftime("%d.%m %H:%M")} UTC</div>'
            def tag(x, dflt):
                srcs = [str(LVL_SRC.get(a, a)) for a in lst(g(x, "src")) if isinstance(a, str)]
                return srcs[0] if srcs else dflt
            nums[coin] = ([(g(x, "price"), "sup", tag(x, "підтримка")) for x in sup]
                          + [(g(x, "price"), "res", tag(x, "опір")) for x in res])
        else:
            sup = C["lv"].get(f"{coin}_sup") or []; res = C["lv"].get(f"{coin}_res") or []
            nums[coin] = ([(lvl_num(x), "sup", "підтримка") for x in sup] + [(lvl_num(x), "res", "опір") for x in res])
            sup = [{"price": lvl_num(x)} if isnum(lvl_num(x)) else x for x in sup]
            res = [{"price": lvl_num(x)} if isnum(lvl_num(x)) else x for x in res]
            if sup or res:
                note = f'<div class="cap">рівні з останнього звіту {dm(C["report_date"])}; теги джерел з\'являться після ранкового запуску</div>'
        if not sup and not res:
            continue
        blocks += (f'<div><div class="lvc {coin}">{coin.upper()}</div>'
                   f'<div class="lvrow"><span class="lk">підтримка</span><span class="lvch">{"".join(lvl_chip(x, "sup") for x in sup)}</span></div>'
                   f'<div class="lvrow"><span class="lk">опір</span><span class="lvch">{"".join(lvl_chip(x, "res") for x in res)}</span></div></div>')
    lv_html = f'<div class="lvgrid">{blocks}</div>{note}' if blocks else empty("рівні (звіт дня)")
    charts = ""
    for sym in ("BTC", "ETH"):
        cv = C["candles"][sym]
        wk = (cv[-1] / cv[0] - 1) * 100 if len(cv) > 2 and cv[0] else None
        charts += price_chart(sym, cv, nums.get(sym.lower(), []), wk)
    liq = render_liqmap(C["liqmap"])
    body = card(lv_html) + card(f'<div class="h">Ціна за тиждень · лінії рівнів</div>{charts}')
    if liq:
        lts = (C["liqmap"] or {}).get("fetched_at_utc")
        body += (f'<details class="more box"><summary><span>Карта ліквідацій · оцінка'
                 f'{" <span class=stale>застаріло</span>" if is_stale(C, lts) else ""}</span></summary>{asof(C, lts)}{liq}</details>')
    return section("levels", "Рівні", body, sub="Більше крапок — сильніший рівень.")


# ============================================================ 3. Методи (картки з розгортанням) і порівняння

def zones_html(zones, m):
    rows = ""
    for z in lst(zones):
        if not isinstance(z, dict):
            continue
        side = z.get("side", "")
        w = z.get("weight")
        wt = (f"{trim(w, 1)}/6" if m == "doubletop" else f"вага {trim(w, 1)}") if isnum(w) else ""
        facs = "".join(f'<span class="fac">{esc(FACTOR.get(f, LVL_SRC.get(f, f)))}</span>' for f in lst(z.get("factors")))
        rows += (f'<div class="zrow"><span class="zs {esc(side)}">{esc(SIDE.get(side, side))}</span>'
                 f'<span class="mono zr">{zone_txt(z)}</span><span class="zw mono">{wt}</span><span class="zf">{facs}</span></div>')
    return rows or '<div class="cap">Зон сьогодні немає.</div>'


def scen_html(items):
    items = [s for s in lst(items) if s]
    if not items:
        return '<div class="cap">Сценаріїв немає.</div>'

    def fmt(s):
        s = md_inline(s)
        m = re.match(r"^(Якщо[^,→]*?)(,|→)", s)
        if m:
            s = f"<b>{m.group(1)}</b>{s[len(m.group(1)):]}"
        return f"<li>{s}</li>"
    return '<ul class="scen">' + "".join(fmt(s) for s in items) + "</ul>"


def bullets(items):
    items = [s for s in lst(items) if s]
    return ('<ul class="rlist">' + "".join(f"<li>{md_inline(s)}</li>" for s in items) + "</ul>") if items else '<div class="cap">—</div>'


def playbook_link(pb):
    """Посилання на плейбук у гілці main — лише якщо файл відстежує git (вада v2 №7)."""
    if not pb:
        return ""
    if pb in GIT_TRACKED:
        return (f'<div class="cap">Плейбук: <a href="{REPO}/blob/main/{esc(pb)}" target="_blank" rel="noopener">'
                f'{esc(os.path.basename(pb))}</a> (гілка main)</div>')
    return '<div class="cap">Повний текст плейбуку й перелік джерел — скоро.</div>'


def how_html(m, C):
    md = (C["methods"] or {}).get(m) or METHODS_DEFAULT[m]
    return f'<p class="ol">{md_inline(md.get("one_liner", ""))}</p>{bullets(md.get("bullets"))}', md.get("playbook")


def mblk(title, body):
    return f'<div class="mblk"><div class="mbh">{esc(title)}</div>{body}</div>'


def msub(title, body, open_=False):
    return (f'<details class="msub"{" open" if open_ else ""}><summary>{esc(title)}</summary>'
            f'<div class="msb">{body}</div></details>')


def exp_chips(items):
    out = ""
    for e in lst(items):
        if not isinstance(e, dict):
            continue
        cls, word = EXP_VERDICT.get(e.get("verdict"), ("no", e.get("verdict", "")))
        out += (f'<span class="xc {cls}" title="{esc(e.get("note", ""))}"><span class="xh"><b class="mono">{exp_short(e.get("code"))}</b> {esc(word)}</span>'
                + (f'<span class="xn">{esc(e.get("note"))}</span>' if e.get("note") else "") + "</span>")
    return f'<div class="xchips">{out}</div>' if out else ""


def s13_code(sid):
    m = re.match(r"^s13-(\d+)", str(sid or ""))
    return f"S13-{m.group(1)}" if m else str(sid or "")


def s13_table(data, C):
    rows = ""
    for e in lst(data.get("evaluated")):
        if not isinstance(e, dict):
            continue
        ref = C["s13ref"].get(e.get("id"), {})
        fk = "nd" if e.get("no_data") else e.get("fit", "no")
        fcls, ftxt = FIT.get(fk, ("no", fk))
        # що саме НЕ виконано: fail_text з s13_setups.json; без нього — «умова не виконана: <умова>»
        chk = {c.get("id"): (c.get("fail_text") or (f"умова не виконана — {c.get('text')}" if c.get("text") else None))
               for c in lst(ref.get("checklist")) if isinstance(c, dict)}
        gates = [chk.get(x) or x for x in lst(e.get("gates_failed"))]
        gt = f'<div class="gates">бракує: {"; ".join(esc(x) for x in gates)}</div>' if gates else ""
        link = f' · <a class="lnk" href="#{esc(e["setup_id"])}">структура ↓</a>' if e.get("setup_id") else ""
        rows += (f'<tr><td data-l="Сетап">{md_inline(e.get("name") or ref.get("name", ""))}<span class="sd mono">{esc(s13_code(e.get("id")))}</span></td>'
                 f'<td data-l="Стан"><span class="fit {fcls}">{ftxt}</span></td>'
                 f'<td data-l="Чому" class="why">{md_inline(e.get("why", ""))}{gt}{link}</td></tr>')
    if not rows:
        return '<div class="cap">Розбору шести сетапів сьогодні немає.</div>'
    return ('<div class="tw"><table class="stab s13t compact"><thead><tr><th>Сетап</th><th>Стан</th><th>Чому</th></tr></thead>'
            f'<tbody>{rows}</tbody></table></div>')


# «Структури курсу · сьогодні» (DOUBLETOP): рядок на кожен тип, про який просив власник, зі станом і причиною.
# Взято = сьогодні є сетап DOUBLETOP цієї родини. Інакше причина: з data["structures"] (якщо рутина її дала,
# {родина: "чому"}), або виведена з режиму, IV, подій і відкритих позицій. Рутині нічого писати не треба.
DT_FAMILIES = [
    ("vertical", "Вертикальний спред", {"bull_call_spread", "bear_put_spread", "bull_put_spread", "bear_call_spread"}),
    ("calendar", "Календар", {"call_calendar", "put_calendar", "double_calendar"}),
    ("diagonal", "Діагональ", {"call_diagonal", "put_diagonal"}),
    ("double_diagonal", "Подвійна діагональ", {"double_diagonal"}),
    ("condor", "Кондор / метелик", {"iron_condor", "iron_fly", "call_butterfly", "put_butterfly", "broken_wing_butterfly"}),
    ("long_vol", "Стредл / стренгл", {"long_straddle", "long_strangle"}),
    ("hedge", "Хедж (захисний пут)", {"protective_put"}),
    ("roll", "Ролювання відкритої", set()),
]


def dt_structures(data, C):
    ss = [s for s in C["setups"] if s.get("method") == "doubletop" and s.get("type") == "options"]
    over = data.get("structures") if isinstance(data.get("structures"), dict) else {}
    regime = data.get("regime")
    cx = data.get("context") or {}
    ivs = cx.get("iv_state")
    rng = regime == "range"
    trend = regime in ("trend_up", "trend_down")
    # події високого рівня в найближчих серіях BTC (драбина) — для кондора, календаря і стредла
    L = C.get("ladder") or {}
    exps = [e for e in lst(g(L, "btc", "expiries")) if isinstance(e, dict)]
    ev_soon = any(e.get("has_high_event") and isnum(e.get("dte")) and e["dte"] <= 4 for e in exps)
    clean_2_3w = [e for e in exps if isnum(e.get("dte")) and 10 <= e["dte"] <= 24 and not e.get("has_high_event")]
    open_opts = [p for p in lst(g(C, "portfolio", "open")) if isinstance(p, dict) and p.get("type") == "options"]
    open_long = [p for p in lst(g(C, "portfolio", "open")) if isinstance(p, dict) and p.get("side") == "long"]
    auto = {
        "vertical": ("немає направленої тези з ціллю біля опору" if not trend
                     else "напрям є, але ціль не обмежена опором — курс тоді радить простішу купівлю або нічого"),
        "calendar": ("у курсі календар — лише опис механіки; як щоденний кут не пропонується, а продана нога "
                     "≤ 14 днів сьогодні проходить через подію" if not clean_2_3w else
                     "у курсі календар — лише опис механіки, щоденним кутом не пропонується"),
        "diagonal": "потрібен тренд із рівнями по дорозі" if not trend else "тренд є, але немає рівнів по дорозі або дальньої серії",
        "double_diagonal": ("окремого шаблону в курсі немає; потрібен рейндж і коротка серія без події" if not rng
                            else "окремого шаблону в курсі немає; рейндж сьогодні краще бере кондор"),
        "condor": ("ціна не в рейнджі — продаж часу між краями не має меж" if not rng else
                   "у кожній серії на 2–3 тижні є подія високого рівня" if not clean_2_3w else
                   "IV дешева — продавати час невигідно" if ivs == "cheap" else "рейндж без чітких країв"),
        "long_vol": ("немає події за 1–4 дні: без тригера стредл згорає щодня" if not ev_soon else
                     "IV дорога — подію вже закладено в ціну" if ivs == "expensive" else "немає тези на великий хід"),
        "hedge": ("на паперовому рахунку немає відкритого лонга, який треба страхувати" if not open_long else
                  "лонг відкритий, але ціна ще не підійшла до опору"),
        "roll": "немає відкритої опціонної позиції, яку можна переставити" if not open_opts else "ролювати поки рано: план виходу ще чинний",
    }
    rows = ""
    for key, name, types in DT_FAMILIES:
        hit = [s for s in ss if s.get("structure") in types or (key == "roll" and "roll" in str(s.get("code", "")).lower())]
        if hit:
            fcls, ftxt = FIT["ok"]
            why = "; ".join(f'<a class="lnk" href="#{esc(s["id"])}">{esc(s.get("title") or s["id"])} ↓</a>' for s in hit)
        else:
            fcls, ftxt = FIT["no"]
            t_ = str(over.get(key) or auto[key])
            why = md_inline(t_[:1].upper() + t_[1:])
        rows += (f'<tr><td data-l="Структура">{esc(name)}</td><td data-l="Стан"><span class="fit {fcls}">{"взято" if hit else ftxt}</span></td>'
                 f'<td data-l="Чому" class="why">{why}</td></tr>')
    return ('<div class="tw"><table class="stab s13t compact"><thead><tr><th>Структура</th><th>Стан</th><th>Чому</th></tr></thead>'
            f'<tbody>{rows}</tbody></table></div>'
            '<div class="cap">«Взято» — сьогодні є сетап цієї структури (посилання веде до розбору). '
            'Інші структури метод переглянув і відклав з причиною в рядку.</div>')


def claude_panel(data):
    rows, notes = "", []
    for a in ("btc", "eth"):
        x = data.get(a)
        if not isinstance(x, dict):
            continue
        mt = x.get("metrics") or {}
        rows += (f'<tr><td data-l="Актив"><b>{a.upper()}</b></td><td data-l="Режим">{esc(CL_REGIME.get(x.get("regime"), x.get("regime", "")))}'
                 f'<span class="sd">{esc(TREND.get(x.get("trend"), x.get("trend") or ""))}</span></td>'
                 f'<td data-l="IV (DVOL)" class="mono num">{trim(mt.get("dvol"), 1)}</td>'
                 f'<td data-l="Реальна" class="mono num">{trim(mt.get("rv_ref"), 1)}</td>'
                 f'<td data-l="IV − реальна" class="mono num">{fnum(mt.get("vrp"), 1, True) if isnum(mt.get("vrp")) else "—"}</td>'
                 f'<td data-l="Паркінсон" class="mono num">{fnum(mt.get("vrp_pk"), 1, True) if isnum(mt.get("vrp_pk")) else "—"}</td>'
                 f'<td data-l="Експірація" class="mono">{exp_short(x.get("chosen_expiry")) if x.get("chosen_expiry") else "—"}</td></tr>')
        v, vp = mt.get("vrp"), mt.get("vrp_pk")
        if isnum(v):
            if v >= 4 and (not isnum(vp) or vp >= 0):
                t = f"опціони дорожчі за реальний рух на {trim(v, 1)} п. — продавати вигідно"
            elif v <= 0:
                t = f"опціони дешевші за реальний рух на {trim(abs(v), 1)} п. — вигідніше купувати рух"
            else:
                t = f"різниця {fnum(v, 1, True)} п. замала для продажу"
            if x.get("no_trade_reason"):
                t += f", але {x['no_trade_reason']} → пауза"
            notes.append(f"<b>{a.upper()}:</b> {esc(t)}.")
    if not rows:
        return ""
    return ('<div class="tw"><table class="stab cltab"><thead><tr><th>Актив</th><th>Режим</th><th>IV</th><th>Реальна</th>'
            '<th>IV − реальна</th><th>Паркінсон</th><th>Експірація</th></tr></thead>'
            f'<tbody>{rows}</tbody></table></div>' + "".join(f'<div class="mean">{n}</div>' for n in notes))


def method_setups(m, data, C):
    by = setup_by_id(C)
    ids = [x for x in lst(g(data, "setup_ids")) if x in by] if isinstance(data, dict) else []
    if not ids:
        ids = [s.get("id") for s in C["setups"] if s.get("method") == m]
    return [by[i] for i in ids if i in by]


def best_grade(setups):
    gr = [s.get("grade") for s in setups if s.get("status") in ("active", "watch") and s.get("grade") in GRADE_ORDER]
    return min(gr, key=lambda x: GRADE_ORDER[x]) if gr else None


def method_card(m, data, C):
    cap = f'<div class="mcap">{MCAP[m]}</div>'
    how, pb = how_html(m, C)
    tail = msub("Як працює метод", how) + playbook_link(pb) + (claude_evidence_html() if m == "claude" else "")
    if not C["day"]:
        line, meta = "аналіз за методом з'явиться після ранкового запуску", ""
        inner = pending("що бачить метод, сетапи, експірації і чого уникати") + tail
    elif not isinstance(data, dict):
        line, meta = "сьогодні не розраховано (час рутини)", "пропущено"
        inner = ('<div class="cap">Хмарна рутина має обмежений час і пропускає методи в порядку PROMPT 5.0 (спершу опціонну '
                 'частину DOUBLETOP і S13). Пропуск — не «сетапів немає»: метод сьогодні просто не рахувався, тож у '
                 'статистику цей день не йде.</div>' + tail)
    else:
        ss = method_setups(m, data, C)
        bg = best_grade(ss)
        line = data.get("headline") or data.get("summary") or data.get("bias_text") or ""
        mparts = [esc(BIAS.get(data.get("view"), data.get("view") or ""))]
        mparts.append(f'{len(ss)} {uk_plural(len(ss), ("сетап", "сетапи", "сетапів"))}' if ss else "без сетапів")
        if bg:
            mparts.append(f"найкраща {bg}")
        meta = " · ".join(x for x in mparts if x)
        body = mblk("Що бачить метод сьогодні", bullets(data.get("why_today") or ([data["summary"]] if data.get("summary") else [])))
        if ss:
            body += mblk("Сетапи", "".join(pickrow(s, C, score=s.get("pick_score")) for s in ss))
        else:
            body += mblk("Сетапи", f'<p class="none2">{md_inline(data.get("none_reason") or "Сетапів сьогодні немає.")}</p>')
        if lst(data.get("expiries_considered")):
            n = len(lst(data["expiries_considered"]))
            body += mblk(f"Експірації · переглянуто {n}", exp_chips(data["expiries_considered"])
                         + '<div class="cap">Повна драбина з подіями — у розділі <a class="lnk" href="#ladder">Опціони</a>.</div>')
        if m == "s13":
            body += mblk("Шість сетапів S13 сьогодні", s13_table(data, C))
        if m == "doubletop":
            body += mblk("Структури курсу · сьогодні", dt_structures(data, C))
        if m == "claude":
            pnl = claude_panel(data)
            if pnl:
                body += mblk("Ціна опціонів проти реального руху", pnl)
        # у розгортанні
        hy = data.get("hypothesis") or {}
        hyp = ""
        if hy.get("hold") or hy.get("lose"):
            hyp = ('<div class="hyp">' + (f'<div class="hh up"><b>утримаємо:</b> {md_inline(hy.get("hold", ""))}</div>' if hy.get("hold") else "")
                   + (f'<div class="hh down"><b>втратимо:</b> {md_inline(hy.get("lose", ""))}</div>' if hy.get("lose") else "") + "</div>")
        # сценарій, що повторює «утримаємо / втратимо» (та сама умова до «→»), не дублюємо
        def _cond(t):
            return re.sub(r"\W+", " ", str(t).split("→")[0]).strip().lower()
        hconds = {_cond(hy.get(k)) for k in ("hold", "lose") if hy.get(k)}
        scen = [x for x in lst(data.get("scenarios")) if x and _cond(x) not in hconds]
        if scen or hyp:
            body += msub("Що далі / сценарії", hyp + (scen_html(scen) if scen or not hyp else ""))
        if lst(data.get("avoid")):
            body += msub("Чого уникати сьогодні", bullets(data.get("avoid")))
        r = data.get("retro")
        if isinstance(r, dict) and r.get("text"):
            body += msub("Учора", f'<p>{md_inline(r["text"])}</p>')
        elif isinstance(r, str) and r:
            body += msub("Учора", f'<p>{md_inline(r)}</p>')
        spec = ""
        sp_at = g(C, "day", "spot", "at") or g(C, "day", "generated_at")
        dvol_at = f' · {hm(sp_at)} UTC' if parse_ts(sp_at) else ""   # момент виміру: ніч бере DVOL на 06:30, методи — на час рутини
        if m == "savage":
            w = data.get("window") or {}
            wl = [f'відкриття NYSE {esc(w["nyse_open_utc"])} UTC'] if w.get("nyse_open_utc") else []
            if lst(w.get("events")):
                wl.append("події: " + ", ".join(esc(e) for e in w["events"]))
            st_ = str(SAV_STATE.get(data.get("state"), data.get("state") or "")) + (" ≈" if data.get("state_approx") else "")
            spec = (f'<div class="chips2"><span class="c2">стан: <b>{esc(st_)}</b></span>'
                    + "".join(f'<span class="c2">{x}</span>' for x in wl) + "</div>" + zones_html(data.get("zones"), m))
        elif m == "doubletop":
            cx = data.get("context") or {}
            rg = cx.get("range") if isinstance(cx.get("range"), list) and len(cx.get("range")) == 2 else None
            chips_ = [REGIME.get(data.get("regime"), ""), HTF.get(cx.get("htf"), ""),
                      f'рейндж {zone_txt({"lo": rg[0], "hi": rg[1]})}' if rg else "",
                      f'ціна на {fnum(cx.get("range_pos_pct"))}% висоти' if isnum(cx.get("range_pos_pct")) else "",
                      f'DVOL {trim(cx["dvol"], 1)}{dvol_at}' if isnum(cx.get("dvol")) else "",
                      f'IV {DT_IV.get(cx.get("iv_state"), "")}' if cx.get("iv_state") else "", DT_RISK.get(cx.get("risk"), "")]
            spec = '<div class="chips2">' + "".join(f'<span class="c2">{esc(c)}</span>' for c in chips_ if c) + "</div>"
            if data.get("matrix_row"):
                spec += f'<div class="kv"><span class="kl">Рядок матриці опціонів:</span> {md_inline(data["matrix_row"])}</div>'
            fl = data.get("flows") or {}
            if fl:
                spec += (f'<div class="cap">потоки: funding {fval(fl.get("funding_pct"))}% · OI 24 год {pct(fl.get("oi_chg_24h_pct"), 1, True)}'
                         f' · ліквідації: {esc({"long": "лонги", "short": "шорти", "mixed": "обидва боки"}.get(fl.get("liq_side"), "—"))}'
                         f' · {"узгоджено з гіпотезою" if fl.get("aligned") else "проти гіпотези"}</div>')
            spec += zones_html(data.get("zones"), m)
            canc = [c for c in lst(data.get("cancelled")) if isinstance(c, dict)]
            if canc:
                spec += "".join(f'<div class="ftr"><span class="st cancelled">{esc(c.get("id", ""))}</span><span>{md_inline(c.get("why", ""))}</span></div>' for c in canc)
        elif m == "s13":
            iv = data.get("iv") or {}
            spec = (f'<div class="chips2"><span class="c2">{esc(REGIME.get(data.get("regime"), ""))}</span>'
                    + (f'<span class="c2">DVOL {trim(iv.get("dvol"), 1)}{dvol_at} · IV {esc(IV_STATE.get(iv.get("state"), ""))}, {esc(IV_TREND.get(iv.get("trend"), ""))}</span>' if iv else "")
                    + f'<span class="c2">{esc(FUEL.get(data.get("fuel"), "без палива"))}</span></div>')
        elif m == "claude":
            spec = f'<div class="cap">Версія методики {esc(data.get("version", ""))}. Календар, подієвий кондор і батерфляй вимкнені як слабо доведені.</div>'
        if spec:
            body += msub("Специфіка методу", spec)
        inner = body + tail
    return (f'<details class="method {MCLS[m]}" id="m-{m}"><summary>{mpill(m)}<span class="msum"><span class="mline">{md_inline(line)}</span>'
            + (f'<span class="mmeta">{meta}</span>' if meta else "")
            + f'</span><span class="chev" aria-hidden="true"></span></summary><div class="mbody">{cap}{inner}</div></details>')


def wilson(p, n, z=1.96):
    if not n:
        return None
    d = 1 + z * z / n
    c = (p + z * z / (2 * n)) / d
    h = z * math.sqrt(p * (1 - p) / n + z * z / (4 * n * n)) / d
    return [max(0.0, c - h), min(1.0, c + h)]


def frac(v):
    if not isnum(v):
        return None
    return v / 100 if v > 1 else v


def cumr_svg(ledger, W=340):
    """Накопичений R за датою закриття, по лінії на метод — модельна доріжка: кожна закрита угода (і в рахунку, і
    infeasible, яку рахунок $500 не потягнув) по 1R. Ті самі дані, що й у таблиці порівняння (stats.json)."""
    by = {}
    for t in lst(ledger):
        if isinstance(t, dict) and t.get("status") in ("closed", "infeasible") and isnum(t.get("r_multiple")):
            d = (g(t, "exit", "at") or t.get("opened") or "")[:10]
            by.setdefault(t.get("method"), []).append((d, t["r_multiple"]))
    if not by:
        return ""
    dates = sorted({d for v in by.values() for d, _ in v})
    if len(dates) < 2:
        return ""
    series = {}
    for m, v in by.items():
        acc, run, vv = 0.0, [], sorted(v)
        i = 0
        for d in dates:
            while i < len(vv) and vv[i][0] <= d:
                acc += vv[i][1]
                i += 1
            run.append(acc)
        series[m] = run
    allv = [x for r in series.values() for x in r] + [0]
    lo, hi = min(-2, min(allv)) - 0.3, max(2, max(allv)) + 0.3
    H = 180 if W < 500 else 200
    L, R, T, B = 34, W - 8, 10, H - 22

    def Y(v):
        return B - (v - lo) / (hi - lo) * (B - T)

    def X(i):
        return L + i / (len(dates) - 1) * (R - L)
    S = [f'<svg class="eqc" viewBox="0 0 {W} {H}" role="img" aria-label="накопичений R за методами">']
    step = 2 if hi - lo <= 14 else 4
    for v in range(int(math.ceil(lo / step) * step), int(math.floor(hi)) + 1, step):
        if lo <= v <= hi:
            S.append(f'<line x1="{L}" x2="{R}" y1="{Y(v):.1f}" y2="{Y(v):.1f}" stroke="{"var(--mut)" if v == 0 else "var(--line)"}"'
                     f'{DASH43 if v == 0 else ""}/><text x="{L - 5}" y="{Y(v) + 4:.1f}" text-anchor="end" class="ax">{fnum(v, 0, True) if v else "0"}</text>')
    for m in METHODS:
        if m in series:
            pts = " ".join(f"{X(i):.1f},{Y(v):.1f}" for i, v in enumerate(series[m]))
            S.append(f'<polyline points="{pts}" fill="none" stroke="{MCOL[m]}" stroke-width="2" stroke-linejoin="round"/>')
    S.append(f'<text x="{L}" y="{H - 5}" class="ax">{dm(dates[0])}</text><text x="{R}" y="{H - 5}" text-anchor="end" class="ax">{dm(dates[-1])}</text></svg>')
    return "".join(S)


def compare_html(C, anchor=True):
    st = C["stats"]
    if not st:
        why = ("статистика не пройшла перевірку схеми — показуємо, коли файл виправлять" if C.get("stats_invalid")
               else "порівняння чотирьох методів з'явиться, коли stats.py порахує перші закриті угоди")
        return f'<div class="card" id="{"m-compare" if anchor else ""}"><div class="h">Порівняння методів</div>{pending(why)}</div>'
    ms = g(st, "methodologies") or {}
    min_n = g(st, "min_n") or 10

    def wr_cell(x):
        wins, losses = x.get("wins") or 0, x.get("losses") or 0
        n = wins + losses
        wr = frac(x.get("win_rate"))
        if wr is None or n < min_n:
            return f'<span class="muted">замало даних (n = {n})</span>'
        ci = x.get("win_rate_ci") if isinstance(x.get("win_rate_ci"), list) else wilson(wr, n)
        return f'{wr * 100:.0f}%' + (f' <span class="muted">({frac(ci[0]) * 100:.0f}–{frac(ci[1]) * 100:.0f}%)</span>' if ci else "")
    rows_all, rows_t = "", {"linear": "", "options": ""}
    closed_ns = []
    # мобільна версія — транспонована компактна таблиця: метрики рядками, методи стовпцями
    mcols, mrows = [], {"Закрито": [], "Win-rate": [], "Сер. R": [], "Брайер": [], "Просадка R": []}
    mrows_t = {"linear": {"Закрито": [], "Win-rate": [], "Сер. R": []}, "options": {"Закрито": [], "Win-rate": [], "Сер. R": []}}
    mcols_t = {"linear": [], "options": []}

    def wr_short(x):
        wins, losses = x.get("wins") or 0, x.get("losses") or 0
        wr = frac(x.get("win_rate"))
        return f"{wr * 100:.0f}%" if wr is not None and wins + losses >= min_n else '<span class="muted">мало</span>'
    for m in METHODS:
        x = ms.get(m)
        if not isinstance(x, dict):
            continue
        closed_ns.append(x.get("closed") or 0)
        bp = x.get("brier_pop") or {}
        bpt = f'{trim(bp["brier"], 3)} <span class="muted">(n {fnum(bp.get("n"))})</span>' if isnum(bp.get("brier")) else "—"
        l30 = x.get("last_30d") or {}
        # «Сер. R» і «Очікування R» на одних і тих самих закритих угодах — одне число; лишаємо один стовпець
        avg_r = x.get("avg_r") if isnum(x.get("avg_r")) else x.get("expectancy_r")
        dd = fnum(x.get("max_dd_r"), 1, True) if isnum(x.get("max_dd_r")) else "—"
        rows_all += (f'<tr><td data-l="Метод">{mpill(m)}</td><td data-l="Опубл." class="mono num">{fnum(x.get("published"))}</td>'
                     f'<td data-l="Закрито" class="mono num">{fnum(x.get("closed"))}</td>'
                     f'<td data-l="Win-rate (95% ДІ)" class="mono num">{wr_cell(x)}</td>'
                     f'<td data-l="Сер. R" class="mono num">{fnum(avg_r, 2, True)}</td>'
                     f'<td data-l="Брайер P(приб.)" class="mono num">{bpt}</td>'
                     f'<td data-l="Макс. просадка R" class="mono num">{dd}</td>'
                     f'<td data-l="30 днів" class="mono num">n {fnum(l30.get("n"))} · {fnum(l30.get("avg_r"), 2, True)}</td></tr>')
        mcols.append(m)
        mrows["Закрито"].append(fnum(x.get("closed")))
        mrows["Win-rate"].append(wr_short(x))
        mrows["Сер. R"].append(fnum(avg_r, 2, True))
        mrows["Брайер"].append(trim(bp["brier"], 3) if isnum(bp.get("brier")) else "—")
        mrows["Просадка R"].append(dd)
        for t in ("linear", "options"):
            b = g(x, "by_type", t) or {}
            if not isnum(b.get("n")):
                continue
            wr = frac(b.get("win_rate"))
            wrt = (f"{wr * 100:.0f}%" if wr is not None and b["n"] >= min_n else '<span class="muted">замало даних</span>')
            rows_t[t] += (f'<tr><td data-l="Метод">{mpill(m)}</td><td data-l="Закрито" class="mono num">{fnum(b.get("n"))}</td>'
                          f'<td data-l="Win-rate" class="mono num">{wrt}</td>'
                          f'<td data-l="Сер. R" class="mono num">{fnum(b.get("avg_r"), 2, True)}</td></tr>')
            mcols_t[t].append(m)
            mrows_t[t]["Закрито"].append(fnum(b.get("n")))
            mrows_t[t]["Win-rate"].append(f"{wr * 100:.0f}%" if wr is not None and b["n"] >= min_n else '<span class="muted">мало</span>')
            mrows_t[t]["Сер. R"].append(fnum(b.get("avg_r"), 2, True))

    def mtab(cols, rws):
        if not cols:
            return ""
        head = "<thead><tr><th></th>" + "".join(f'<th><span class="mdot" style="background:{MCOL[c]}"></span>{esc(MSHORT[c])}</th>' for c in cols) + "</tr></thead>"
        body = "".join(f'<tr><th scope="row">{esc(k)}</th>' + "".join(f'<td class="mono num">{v}</td>' for v in vals) + "</tr>"
                       for k, vals in rws.items())
        return f'<div class="vn"><div class="tw"><table class="cmpm">{head}<tbody>{body}</tbody></table></div></div>'
    head_all = ('<thead><tr><th>Метод</th><th>Опубл.</th><th>Закрито</th><th>Win-rate (95% ДІ)</th><th>Сер. R</th>'
                '<th>Брайер P(приб.)</th><th>Макс. просадка R</th><th>30 днів</th></tr></thead>')
    head_t = '<thead><tr><th>Метод</th><th>Закрито</th><th>Win-rate</th><th>Сер. R</th></tr></thead>'
    t_all = (mtab(mcols, mrows) + f'<div class="vw"><div class="tw"><table class="stab cmp">{head_all}<tbody>{rows_all}</tbody></table></div></div>')
    t_lin = (mtab(mcols_t["linear"], mrows_t["linear"]) + f'<div class="vw"><div class="tw"><table class="stab cmp">{head_t}<tbody>{rows_t["linear"]}</tbody></table></div></div>')
    t_opt = (mtab(mcols_t["options"], mrows_t["options"]) + f'<div class="vw"><div class="tw"><table class="stab cmp">{head_t}<tbody>{rows_t["options"]}</tbody></table></div></div>')
    small = (not closed_ns) or min(closed_ns) < 30
    warn = ('<div class="small">вибірка мала — порівнювати рано: висновок «метод X кращий» з\'явиться, коли в кожного '
            'методу буде ≥ 30 закритих і інтервали сер. R не перетнуться</div>' if small else "")
    chart = dual(lambda W: cumr_svg(g(C, "portfolio", "ledger"), W))
    legend = ('<div class="smlegend">' + "".join(f'<span class="lgm"><i style="background:{MCOL[m]}"></i>{MNAME[m]}</span>' for m in METHODS) + "</div>")
    chart_html = (f'<div class="h" style="margin-top:14px">Накопичений R · модельна доріжка</div>{legend}{chart}'
                  '<div class="cap">Кожен сетап, що спрацював, по 1R — ті самі угоди, що в таблиці вище (і опціони, яких рахунок '
                  '$500 не потягнув через мінімальний контракт). Сам рахунок $500 — у розділі '
                  '<a class="lnk" href="#paper">500$ → 5M</a>.</div>') if "<svg" in chart else ""
    uid = "cmpa" if anchor else "cmpb"
    return (f'<div class="card cmpc" id="{"m-compare" if anchor else ""}"><div class="h">Порівняння методів · чия методологія працює краще</div>{warn}'
            + tabs(uid, [("усі", "", t_all), ("лише лінійні", "", t_lin), ("лише опціони", "", t_opt)])
            + mean(f"Win-rate показуємо від n = {min_n} (виграші + програші, без беззбиткових); «мало» — ще менше. "
                   "Сер. R — середній результат закритої угоди в ризиках (це й є очікування на угоду). Брайер P(прибутку) — лише для "
                   "опціонів: шанс на момент публікації проти факту «прибуток > 0 на експірацію». Модельна доріжка: кожен активний "
                   "сетап рахується з ризиком 1R, навіть якщо рахунок $500 його не потягне.")
            + chart_html + "</div>")


def render_methods(C):
    meths = g(C, "day", "methodologies") or {}
    if not isinstance(meths, dict):
        meths = {}
    body = "".join(guarded(lambda m=m: method_card(m, meths.get(m), C), f"метод {m}",
                           lambda m=m: method_card(m, None, C)) for m in METHODS)
    body += f'<details class="more box"><summary><span>Порівняння методів</span></summary>{guarded(lambda: compare_html(C), "порівняння методів")}</details>'
    return section("methods", "Методи", body,
                   sub="Чотири способи читати той самий ринок. Натисни, щоб побачити розбір.")


# ============================================================ 8б. Смарт мані (scripts/smc.py)

SMC_DIR = {1: ("вгору", "up"), -1: ("вниз", "down"), 0: ("без напряму", "mut")}


def smc_wait(x):
    """Одне речення: на якому кроці зупинився актив і чого він чекає."""
    if x.get("position"):
        return "Угода відкрита, чекаємо стоп або ціль."
    if x.get("order"):
        return "Сигнал є, чекаємо відкату до ціни входу."
    w, d = g(x, "week", "trend") or 0, g(x, "day", "trend") or 0
    if w != d:
        return f"Тиждень дивиться {SMC_DIR[w][0]}, день {SMC_DIR[d][0]}. Чекаємо, поки збіжаться."
    if not x.get("bias"):
        return "Рух на тижні або дні ще не підтверджений удруге. Чекаємо."
    if x.get("near_ath"):
        return "Ціна біля історичного максимуму. Тут метод не торгує."
    side = "лонг" if x["bias"] > 0 else "шорт"
    if x.get("work"):
        return ["", "Ціна в зоні. Чекаємо, поки знімуть найближчий екстремум на 5m.", "Екстремум знято. Чекаємо першу структуру.",
                "Перша структура є. Чекаємо другу, після неї вхід."][min(x["work"], 3)]
    zs = lst(x.get("zones"))
    if zs:
        z = zs[0]
        return f"Шукаємо {side}. Найближча зона {z['tf']}: {fnum(z['lo'])}–{fnum(z['hi'])}, до неї {pct(z['dist_pct'], 1, True)}."
    return f"Шукаємо {side}, але свіжої зони поруч немає."


def smc_asset(sym, x):
    w, d = g(x, "week", "trend") or 0, g(x, "day", "trend") or 0
    same = w == d and w != 0
    k = x.get("work") or 0
    deal = bool(x.get("order") or x.get("position"))
    steps = [(f'Тиждень {SMC_DIR[w][0]}, день {SMC_DIR[d][0]}', same), ("Рух підтверджено двічі", same and bool(x.get("bias"))),
             ("Ціна дійшла до зони", deal or k >= 1), ("Зняли ліквідність на 5m", deal or k >= 2),
             ("Дві структури, є сигнал", deal)]
    out = (f'<div><div class="chh"><span class="cl {sym.lower()}">{sym}</span><b class="mono">{sum(ok for _, ok in steps)} з 5</b>'
           + ('<span class="muted">дані старі</span>' if x.get("stale") else "") + "</div>"
           + "".join(f'<div class="chk {"on" if ok else ""}"><i>{"✓" if ok else ""}</i>{esc(t)}</div>' for t, ok in steps)
           + mean(smc_wait(x)))
    o = x.get("position") or x.get("order")
    if o:
        r = f' · зараз {fnum(o.get("now_r"), 2, True)}R' if x.get("position") else ""
        out += (f'<div class="cap mono">{"ЛОНГ" if o["side"] == "long" else "ШОРТ"} · вхід {fnum(o["entry"], 1)} · стоп {fnum(o["stop"], 1)} · '
                f'ціль {fnum(o["tp"], 1)} ({esc(o["target"])}) · R/R {trim(o["rr"], 1)}{r}</div>')
    return out + "</div>"


def smc_row(name, st, note=""):
    st = st or {}
    n = st.get("n") or 0
    v = lambda k, f: f(st[k]) if n and isnum(st.get(k)) else "—"  # noqa: E731
    sr = st.get("sum_r")
    if not n:
        return (f'<tr><td data-l="Що"><b>{esc(name)}</b><span class="sd">{esc(note)}</span></td>'
                '<td data-l="Угод" colspan="5" class="muted">ще немає</td></tr>')
    tone = "" if not n or not isnum(sr) else " up" if sr > 0 else " down"
    return (f'<tr><td data-l="Що"><b>{esc(name)}</b>' + (f'<span class="sd">{esc(note)}</span>' if note else "") + "</td>"
            f'<td data-l="Угод" class="num mono">{n}</td><td data-l="У плюс" class="num mono">{v("win_pct", lambda a: fnum(a) + "%")}</td>'
            f'<td data-l="Середня, R" class="num mono">{v("avg_r", lambda a: fnum(a, 2, True))}</td>'
            f'<td data-l="Разом, R" class="num mono{tone}">{v("sum_r", lambda a: fnum(a, 1, True))}</td>'
            f'<td data-l="Просадка, R" class="num mono">{v("max_dd_r", lambda a: fnum(a, 1))}</td></tr>')


def render_smc(C):
    S, B = C.get("smc") or {}, C.get("smc_bt") or {}
    if not S.get("assets"):
        return section("smc", "Смарт мані", empty("Смарт мані (smc.py)"))
    since = f'на папері з {dm(S.get("since"))}, BTC, ETH, NQ, ES'
    rows = smc_row("Наживо, за правилами", g(S, "live", "rules", "all"), since)
    rows += smc_row("Наживо, вільніше", g(S, "live", "wide", "all"), "цілодобово, без згоди тижня")
    for r in lst(B.get("rows")):
        rows += smc_row(r["name"], r["stats"], r.get("note", ""))
    tr = ""
    for t in lst(S.get("trades"))[::-1][:10]:
        tr += (f'<tr><td data-l="Вхід" class="mono">{dmhm(iso_ts(t["t_in"]))}</td><td data-l="Актив"><b>{esc(t["asset"])}</b> {"лонг" if t["side"] == "long" else "шорт"}{", вільніше" if t.get("v") == "wide" else ""}</td>'
               f'<td data-l="Ціна" class="num mono">{fnum(t["entry"], 1)} → {fnum(t["exit"], 1)}</td><td data-l="Вихід">{esc(t["why"])}</td>'
               f'<td data-l="Результат, R" class="num mono {"up" if t["r"] > 0 else "down"}">{fnum(t["r"], 2, True)}</td></tr>')
    trades = (f'<div class="tw"><table class="stab"><thead><tr><th>Вхід</th><th>Актив</th><th>Ціна</th><th>Вихід</th><th>R</th></tr></thead><tbody>{tr}</tbody></table></div>'
              if tr else '<div class="cap">Закритих угод наживо ще немає.</div>')
    A = S["assets"]
    body = (card(f'<div class="kick">Де ми зараз <span class="cap0">{dmhm(S.get("updated"))} UTC</span></div>'
                 f'<div class="chg2">{"".join(smc_asset(k, A[k]) for k in ("BTC", "ETH", "NQ", "ES") if A.get(k))}</div>')
            + card('<div class="kick">Як це відпрацьовує</div><div class="tw"><table class="stab"><thead><tr><th>Що</th><th>Угод</th><th>У плюс</th>'
                   f'<th>Середня, R</th><th>Разом, R</th><th>Просадка, R</th></tr></thead><tbody>{rows}</tbody></table></div>'
                   + mean(B.get("verdict", "") + " 1R — ризик однієї угоди, комісії враховано."))
            + card(f'<div class="kick">Останні угоди наживо</div>{trades}'))
    return section("smc", "Смарт мані", body,
                   sub="Скрипт сам шукає входи за правилами Smart Money на BTC, ETH, NQ та ES і веде рахунок на папері. Угод не відкриває.")


# ============================================================ 9. Прогнози

def frow(o):
    p = o.get("p")
    ptxt = f'<b class="mono" style="color:{prob_color(p)}">{p * 100:.0f}%</b>' if isnum(p) else "—"
    return (f'<tr><td class="mono">{esc(o.get("n", ""))}</td><td>{md_inline(o.get("text", ""))}</td>'
            f'<td class="mono dl">{esc(o.get("deadline", ""))}</td><td>{ptxt}</td></tr>')


UA_FC = [("коснётся", "торкнеться"), ("Свеча", "Свічка"), ("UTC-сутки", "доба UTC"), ("закроется выше", "закриється вище"),
         ("закроется ниже", "закриється нижче"), ("Цена поставки Deribit", "Ціна поставки Deribit"), ("на экспирации", "на експірації"),
         ("между", "між"), (" и ", " і "), ("выше", "вище"), ("ниже", "нижче"), ("Закрытие", "Закриття")]


def ua_fc(t):
    for a, b in UA_FC:
        t = str(t).replace(a, b)
    return t


def render_forecasts(C):
    fc = g(C, "day", "forecasts") or {}
    opens = lst(fc.get("open")) or C["opens"]
    src = "" if lst(fc.get("open")) else ""
    def key(o):
        try:
            return -int(str(o.get("n", 0)))
        except ValueError:
            return 0
    opens = sorted([{**o, "text": ua_fc(o.get("text", ""))} for o in opens if isinstance(o, dict)], key=key)
    head = '<thead><tr><th>№</th><th>Твердження</th><th>Термін</th><th>p</th></tr></thead>'
    if opens:
        body = f'<div class="tw"><table class="ftable">{head}<tbody>{"".join(frow(o) for o in opens[:5])}</tbody></table></div>'
        if len(opens) > 5:
            body += (f'<details class="more"><summary>Ще відкриті · {len(opens) - 5}</summary><div class="tw"><table class="ftable">{head}'
                     f'<tbody>{"".join(frow(o) for o in opens[5:])}</tbody></table></div></details>')
    else:
        body = '<div class="empty">Відкритих прогнозів немає.</div>'
    ct = [x for x in lst(fc.get("closed_today")) if isinstance(x, dict)]
    if ct:
        # «сталося / ні» — нейтрально (●/○); чи був прогноз добрим, показує колір Брайєра (< 0.25 — краще за монетку)
        rows = "".join(f'<div class="ctr"><span class="oc2" title="{"подія сталася" if x.get("outcome") == 1 else "подія не сталася"}">'
                       f'{"● так" if x.get("outcome") == 1 else "○ ні"}</span><span class="mono">#{esc(x.get("n", ""))}</span>'
                       f'<span>{md_inline(ua_fc(x.get("text", "")))}<span class="sigm">p {fnum((x.get("p") or 0) * 100)}% · Брайер '
                       f'<b class="mono" style="color:{brier_color(x.get("brier"))}">{trim(x["brier"], 3) if isnum(x.get("brier")) else "—"}</b>'
                       f'{(" · " + esc(ua_fc(x.get("where")))) if x.get("where") else ""}</span></span></div>' for x in ct)
        body += (f'<div class="h" style="margin-top:14px">Закрито сьогодні</div>{rows}'
                 '<div class="cap">● так / ○ ні — чи сталася подія. Якість прогнозу — колір Брайєра: зелений, коли менше 0.25 '
                 '(краще за монетку).</div>')
    return section("forecasts", "Прогнози", card(body + src), icon="📈",
                   sub="Відсоток — наша імовірність, що подія станеться.")


# ============================================================ 10. Статистика

def journal_calibration(closed):
    """≈ калібрування з журналу: p відновлюємо з Брайера і результату."""
    bins = {}
    for o, b in closed:
        if not isnum(b):
            continue
        p = 1 - math.sqrt(b) if o == 1 else math.sqrt(b)
        k = min(9, int(p * 10))
        bins.setdefault(k, []).append((p, o))
    out = []
    for k in sorted(bins):
        arr = bins[k]
        out.append({"bin": f"{k / 10:.1f}-{(k + 1) / 10:.1f}", "p_mean": sum(p for p, _ in arr) / len(arr),
                    "hit_rate": sum(o for _, o in arr) / len(arr), "n": len(arr)})
    return out


def beta_badge(script):
    """Поки paper.py / stats.py не написані, блоки рахунку і статистики мають бейдж «бета» (вада v2 №21)."""
    return '' if os.path.exists(os.path.join(ROOT, "scripts", script)) else ' <span class="beta">бета</span>'


def render_stats(C):
    st = C["stats"]
    fs = g(st, "forecasts") or {}
    b = fs.get("brier")
    n = fs.get("n")
    if not isnum(b):
        try:
            b = float(C["brier"]["score"])
        except (TypeError, ValueError):
            b = None
        n = C["brier"].get("count")
    skill = fs.get("skill_pct")
    if not isnum(skill) and isnum(b):
        skill = (1 - b / 0.25) * 100
    skill_t = (f'краще за монетку на {fnum(skill, 0)}%' if isnum(skill) and skill > 0
               else f'гірше за монетку на {fnum(abs(skill), 0)}%' if isnum(skill) else "")
    pp = g(st, "paper") or {}
    pwr = frac(pp.get("win_rate"))
    ptile = (f'<b class="mono big">{pwr * 100:.0f}%</b><span class="ks">win-rate · {fnum(pp.get("trades"))} угод</span>' if pwr is not None
             else f'<b class="mono big mut">—</b><span class="ks">win-rate · {"угод: " + fnum(pp.get("trades")) if isnum(pp.get("trades")) else "після запуску"}</span>')
    tiles = (f'<div class="kpi st3"><div class="k"><span class="kk">Брайер</span><b class="mono big" style="color:{brier_color(b)}">{trim(b, 3) if isnum(b) else "—"}</b>'
             f'<span class="ks">за весь час{" · " + skill_t if skill_t else ""}</span><span class="ks">шкала: 0 — ідеально, 0.25 — монетка</span></div>'
             f'<div class="k"><span class="kk">Прогнозів</span><b class="mono big">{esc(n) if n not in (None, "") else "—"}</b>'
             f'<span class="ks">закрито й пораховано</span></div>'
             f'<div class="k"><span class="kk"><a class="lnk" href="#paper">Рахунок $500 →</a></span>{ptile}'
             f'<span class="ks">лише угоди, що пройшли в рахунок $500</span></div></div>')
    curve_vals = [g(x, "brier_roll30") for x in lst(fs.get("curve"))]
    if len([v for v in curve_vals if isnum(v)]) >= 2:
        curve = dual(lambda W: line_curve(curve_vals, note=" (ковзне 30 днів)", W=W))
    else:
        run, s = [], 0.0
        vals = [bb for _, bb in C["closed"] if isnum(bb)]
        for i, v in enumerate(vals):
            s += v
            run.append(s / (i + 1))
        curve = dual(lambda W: line_curve(run, note=" (наростаючий підсумок з журналу)", W=W))
    cal = lst(fs.get("calibration"))
    cal_note = ""
    if not cal:
        cal = journal_calibration(C["closed"])
        cal_note = '<div class="cap">≈ з журналу: p відновлено з Брайера кожного прогнозу.</div>'
    dots = ""
    outs = [(o, bb) for o, bb in C["closed"]]
    if outs:
        hits = sum(o for o, _ in outs)
        ps = [(1 - math.sqrt(bb)) if o == 1 else math.sqrt(bb) for o, bb in outs if isnum(bb)]
        pm = f' · середня наша p ≈ {sum(ps) / len(ps) * 100:.0f}% — частка збулих має бути близькою до неї' if ps else ""
        dots = (f'<div class="histacc"><b class="mono">{hits / len(outs) * 100:.0f}%</b> збулося · {hits}/{len(outs)} у журналі{pm}</div>'
                '<div class="dots">' + "".join(f'<i class="dot {"hit" if o else "miss"}"></i>' for o, _ in outs[-44:]) + "</div>")
    top = card(tiles + f'<div class="h" style="margin-top:14px">Точність у часі</div>{curve}{dots}'
               f'<div class="grid2"><div><div class="h">Калібрування</div>{calib_svg(cal)}{cal_note}'
               f'{mean("Точки на пунктирі = прогнози калібровані: казали 60% — і сталося ≈60%.")}</div>'
               f'<div>{by_type_html(fs)}</div></div>')
    title = "Статистика" + beta_badge("stats.py")
    if not st:
        why = ("stats.json не пройшов перевірку схеми — блок методів сховано, доки файл не виправлять" if C.get("stats_invalid")
               else "win-rate чотирьох методів, середній R, перевірка сигналів №9 і уроки")
        body = top + card('<div class="h">Методи</div>' + pending(why))
        return section("stats", title, body, sub="Як ми помиляємось і що з цього вчимо.")
    min_n = g(st, "min_n") or 10
    ms = g(st, "methodologies") or {}
    nline = ""
    for m in METHODS:
        x = ms.get(m)
        if isinstance(x, dict):
            w_, l_, be = x.get("wins") or 0, x.get("losses") or 0, x.get("breakeven") or 0
            nline += (f'<div class="cap">{mpill(m)} закрито {fnum(x.get("closed"))}: виграшів {fnum(w_)}, програшів {fnum(l_)}, '
                      f'беззбиткових {fnum(be)} → win-rate рахується з n = {w_ + l_}</div>')
    pk = g(st, "picks") or {}
    base = pk.get("baseline") or {}
    pk_t = ""
    if pk:
        pk_t = (f'<div class="cap">Найкращі сетапи дня: n = {fnum(pk.get("n"))}'
                + (f' · win-rate {frac(pk["win_rate"]) * 100:.0f}%' if isnum(pk.get("win_rate")) else "")
                + (f' · сер. R {fnum(pk["avg_r"], 2, True)}' if isnum(pk.get("avg_r")) else "")
                + (f'. Порівняння: «{esc(base.get("name"))}»' + (f' — {frac(base["win_rate"]) * 100:.0f}%' if isnum(base.get("win_rate")) else " — ще немає даних") if base.get("name") else "")
                + ".</div>")
    # порівняння методів і «Накопичений R» — один раз, у розділі «Методи» (не дублюємо)
    meth = card('<div class="h">Порівняння методів</div><p class="cap">Таблиця «чия методологія працює краще» і графік '
                'накопиченого R — <a class="lnk" href="#m-compare">у розділі «Методи» ↑</a>.</p>'
                f'<details class="more"><summary>скільки угод закрито</summary>{nline}{pk_t}</details>')
    names = setup_names(C)
    today_by_id = setup_by_id(C)

    def srow(x):
        sid = x.get("id", "")
        # S13 — назва з довідника; решта — тип і шаблон без сьогоднішніх страйків (n рахує всі дні з цим id)
        nm = x.get("name") or (names.get(sid) if str(sid).startswith("s13-") else None) \
            or setup_label(sid, today_by_id.get(sid))
        code = s13_code(sid) if str(sid).startswith("s13-") else ""
        idt = f'<span class="sd mono">{esc(code)}</span>' if code else ""
        wr = (str(round(frac(x["win_rate"]) * 100)) + "%") if isnum(x.get("win_rate")) and (x.get("n") or 0) >= min_n_s else "—"
        return (f'<tr><td data-l="Метод">{mpill(x.get("method", ""))}</td>'
                f'<td data-l="Сетап">{esc(nm)}{idt}</td><td data-l="n" class="mono num">{fnum(x.get("n"))}</td>'
                + (f'<td data-l="Win-rate" class="mono num">{wr}</td>' if show_wr else "") +
                f'<td data-l="Сер. R" class="mono num">{fnum(x.get("avg_r"), 2, True)}</td>'
                f'<td data-l="Опубл. востаннє" class="mono num">{dm(x.get("last_seen"))}</td></tr>')
    min_n_s = g(st, "min_n") or 10
    show_wr = any(isinstance(x, dict) and isnum(x.get("win_rate")) and (x.get("n") or 0) >= min_n_s for x in lst(g(st, "setups")))
    srows = "".join(srow(x) for x in lst(g(st, "setups")) if isinstance(x, dict))
    det = ""
    if srows:
        det += ('<details class="more box"><summary>По сетапах</summary><div class="tw"><table class="stab cards"><thead><tr><th>Метод</th><th>Сетап</th>'
                f'<th>n</th>{"<th>Win-rate</th>" if show_wr else ""}<th>Сер. R</th><th>Опубл. востаннє</th></tr></thead><tbody>{srows}</tbody></table></div>'
                '<div class="cap">n — закриті угоди сетапу (те саме джерело, що й «закрито» в порівнянні методів).'
                + ("" if show_wr else f" Win-rate з'явиться, коли в сетапу буде ≥ {min_n_s} закритих угод.") + '</div></details>')
    sg = g(st, "signals") or {}
    if lst(sg.get("by_code")):
        rows = ""
        for x in sg["by_code"]:
            if not isinstance(x, dict):
                continue
            nn, cf = x.get("n") or 0, x.get("confirmed") or 0
            rate = (f'{frac(x["rate"]) * 100:.0f}%' if isnum(x.get("rate")) else ("замало даних" if nn < min_n else "—"))
            dts = "".join(f'<i class="dot {"hit" if i < cf else "miss"}"></i>' for i in range(min(nn, 30)))
            rows += (f'<div class="sgr"><span class="code mono">{esc(x.get("code", ""))}</span><span>спрацювало {fnum(cf)} з {fnum(nn)} · {rate}</span>'
                     f'<span class="dots">{dts}</span></div>')
        det += (f'<details class="more box"><summary>Перевірка сигналів №9</summary>{rows}'
                f'<div class="cap">{esc(sg.get("criterion", ""))} (вікно {fnum(sg.get("window_hours"))} год)</div></details>')
    les = ""
    for x in lst(g(st, "lessons")):
        if not isinstance(x, dict):
            continue
        cls, lab = LESSON.get(x.get("status"), ("l-hyp", x.get("status", "")))
        ev = x.get("evidence") or {}
        evt = (f'n = {fnum(ev.get("n"))} · {esc(ev.get("metric", ""))} = {trim(ev["value"], 3) if isnum(ev.get("value")) else "—"}' if ev else "")
        ap = f' · застосовано: {esc(x["applied_to"])}' if x.get("applied_to") else ""
        les += (f'<div class="lesson {cls}"><div class="lh"><span class="ls">{lab}</span><span class="mono muted">{esc(x.get("id", ""))} · {dm(x.get("date"))}</span>'
                f'<span class="fac">{esc(SCOPE.get(x.get("scope"), x.get("scope", "")))}</span></div>'
                f'<div class="lt">{md_inline(x.get("text", ""))}</div><div class="cap">{evt}{ap}</div></div>')
    w = g(st, "weights") or {}
    wt = ""
    if w:
        wt = (f'<div class="wline">Ваги методів цього тижня: '
              + " · ".join(f'{MNAME[m]} <b class="mono">{trim(w[m], 2)}</b>' for m in METHODS if isnum(w.get(m)))
              + (f'<span class="cap"> ({esc(w.get("rule"))})</span>' if w.get("rule") else "") + "</div>")
    lessons = card(f'<div class="h">Уроки · система вчиться видимо</div>{les or "<div class=empty>Уроків поки немає.</div>"}{wt}')
    body = top + meth + det + lessons
    return section("stats", title, body, sub="Як ми помиляємось і що з цього вчимо.")


INSTR_SHORT = {"option_spread": "спред", "option_long": "купівля опціону", "option_multi": "мультинога"}


def setup_label(sid, ref=None, instrument=None):
    """id сетапу → людська назва для статистики й журналу, БЕЗ сьогоднішніх страйків:
    sav-a-btc → «Savage №1 · BTC»; dt-o2-btc → «DOUBLETOP колл-спред · DT-07 · BTC» (тип і шаблон курсу).
    ref — сетап дня з тим самим id (дає тип структури й код шаблону); instrument — з журналу угод."""
    m = re.match(r"^(sav|dt|s13|cl)-(.+?)(?:-(btc|eth))?$", str(sid or ""))
    if not m:
        return str(sid or "")
    meth = {"sav": "Savage", "dt": "DOUBLETOP", "s13": "S13", "cl": "Claude"}[m.group(1)]
    CL = {"debit-vertical": "дебетовий спред", "put-credit": "пут-кредит-спред", "call-credit": "колл-кредит-спред",
          "condor": "залізний кондор"}
    asset = f" · {m.group(3).upper()}" if m.group(3) else ""
    if m.group(1) == "dt" and re.match(r"^o\d+$", m.group(2)):
        ref = ref if isinstance(ref, dict) else {}
        kind = STRUCT_SHORT.get(ref.get("structure")) or INSTR_SHORT.get(instrument) or "опціон"
        tpl = f' · {str(ref["code"]).upper()}' if str(ref.get("code") or "").startswith("dt-") else ""
        return f"{meth} {kind}{tpl}{asset}"
    code = (sav_code(m.group(2)) if m.group(1) == "sav" else m.group(2).upper() if m.group(1) == "dt"
            else CL.get(m.group(2), m.group(2)))
    return f"{meth} {code}{asset}"


def setup_names(C):
    """id сетапу → людська назва: з сетапів дня і довідника S13."""
    out = {}
    for s in C["setups"]:
        if s.get("id") and s.get("title"):
            out[s["id"]] = s["title"]
    for k, v in C["s13ref"].items():
        if isinstance(v, dict) and v.get("name"):
            out[k] = v["name"]
    return out


def by_type_html(fs):
    bt = [x for x in lst(fs.get("by_type")) if isinstance(x, dict)]
    TYPE = {"touch": "дотик", "range": "діапазон", "close": "закриття", "gap": "геп", "other": "інше"}
    if not bt:
        return ""
    rows = "".join(f'<div class="btr"><span>{esc(TYPE.get(x.get("type"), x.get("type", "")))}</span>'
                   f'<b class="mono" style="color:{brier_color(x.get("brier"))}">{trim(x["brier"], 3) if isnum(x.get("brier")) else "—"}</b>'
                   f'<span class="muted mono">n = {fnum(x.get("n"))}</span></div>' for x in bt)
    cv = [x.get("brier_roll30") for x in lst(fs.get("curve")) if isinstance(x, dict) and isnum(x.get("brier_roll30"))]
    b30 = cv[-1] if cv else fs.get("brier_30d")     # одне джерело з лінією «Точність у часі»
    return (f'<div class="h">Брайер за типом · за весь час</div>{rows}'
            + (f'<div class="cap">ковзне 30 днів: <b class="mono">{trim(b30, 3)}</b> (кінець лінії «Точність у часі»)</div>'
               if isnum(b30) else ""))


# ============================================================ 11. 500$ → 5 млн (папір)

def req_pace():
    out = []
    for T in (1, 2, 3, 5, 10):
        out.append({"years": T, "daily_pct": (10000 ** (1 / (365 * T)) - 1) * 100,
                    "monthly_pct": (10000 ** (1 / (12 * T)) - 1) * 100})
    return out


def rules_html(r):
    rp = r.get("risk_per_trade_pct") or {}
    orp = r.get("option_risk_per_trade_pct") or {}
    fees = r.get("fees") or {}
    parts = r.get("partials") or []
    pr = r.get("pause_rule") or {}
    items = [
        f'Ризик на угоду: A {trim(rp.get("A", 0), 2)}%, B {trim(rp.get("B", 0), 2)}%'
        + (f', C {trim(rp.get("C"), 2)}%' if rp.get("C") else "")
        + (f'; опціони A {trim(orp.get("A", 0), 2)}%, B {trim(orp.get("B", 0), 2)}%, C {trim(orp.get("C", 0), 2)}%' if orp else "")
        + f'; максимум {trim(r.get("risk_per_trade_max_pct", 0), 2)}%.',
        f'Денний стоп: −{trim(r.get("daily_loss_stop_pct", 0), 2)}% капіталу → нових угод до наступного дня немає.',
        f'Сумарний відкритий ризик ≤ {trim(r.get("max_open_risk_pct", 0), 2)}%; плече ≤ {fnum(r.get("max_leverage"))}x, ліквідація далі за стоп.',
        f'Лише сетапи дня з оцінкою якості {" або ".join(str(x) for x in lst(r.get("allowed_grades")) if isinstance(x, str)) or "—"} (це не літера сетапу в плейбуку); щонайбільше {fnum(r.get("max_trades_per_day"))} угоди на день.',
        "Інструменти: " + (", ".join(str(INSTR.get(i, i)) for i in lst(r.get("instruments")) if isinstance(i, str)) or "—") +
        ("; голих продажів опціонів немає." if not r.get("naked_short_options") else "."),
        "Часткова фіксація: " + ", ".join(f'{fnum(p.get("close_pct"))}% на {esc(str(p.get("at", "")).upper())}' for p in parts if isinstance(p, dict))
        + f'; беззбиток {esc(r.get("breakeven", ""))}.',
        f'Комісії: перп {trim(fees.get("perp_taker_pct", 0), 3)}% за бік; опціони {trim(fees.get("option_pct_of_underlying", 0), 3)}% базового '
        f'(не більше {trim(fees.get("option_cap_pct_of_premium", 0), 1)}% премії); прослизання {trim(r.get("slippage_pct", 0), 3)}%.',
        "Заповнення: дотик 5-хв свічки Deribit; якщо в одній свічці і стоп, і ціль — рахуємо стоп.",
        f'Пауза: просадка −{fnum(pr.get("drawdown_pct"))}% від піку → {fnum(pr.get("days"))} днів без угод і урок.',
    ]
    return '<ul class="rlist">' + "".join(f"<li>{x}</li>" for x in items) + "</ul>"


OPT_VIEW = {"bull": "погляд угору", "bear": "погляд униз", "neutral": "нейтрально", "long_vol": "на рух",
            "short_vol": "на спокій", "hedge": "хедж"}


def ledger_side(t, sref):
    """Бік угоди словами: лінійна — «лонг BTC»; опціонна — «погляд униз · пут-спред ETH» (не «шорт»)."""
    if t.get("instrument") and t.get("instrument") != "perp":
        lab = (sref.get("structure_label") or "").split(" (")[0].lower()
        view = OPT_VIEW.get(sref.get("view")) or ("погляд угору" if t.get("side") == "long" else "погляд униз")
        return f'{view}{" · " + lab if lab else ""} {t.get("asset", "")}'
    return f'{SIDE.get(t.get("side"), t.get("side", ""))} {t.get("asset", "")}'


OPT_REASON = {"tp1": "+50% від макс.", "tp2": "+50% від макс.", "tp3": "+50% від макс.", "stop": "стоп за премією",
              "time": "час (до експірації < 1 дня)", "expiry": "експірація", "breakeven": "беззбиток", "invalidated": "інвалідація"}


def ledger_premium(t):
    """Опціонна угода: чиста премія на вході (дебет > 0, кредит < 0) і вартість позиції на виході — з ніг плану
    і P&L (вартість = P&L + вхід + комісії). None, якщо ніг з цінами немає."""
    legs = [lg for lg in lst(g(t, "plan", "legs")) if isinstance(lg, dict) and isnum(lg.get("price_usd"))]
    if not legs:
        return None, None
    entry = sum((1 if lg.get("side") == "buy" else -1) * (lg.get("qty") or 1) * lg["price_usd"] for lg in legs)
    pnl, fees = t.get("pnl_usd"), t.get("fees_usd") or 0
    out = (pnl + entry + fees) if isnum(pnl) and t.get("exit") else None
    return entry, out


def prem_txt(v):
    if not isnum(v):
        return "—"
    return ("дебет " if v > 0 else "кредит " if v < 0 else "") + usd(abs(v), 2)


def ledger_html(ledger, C=None):
    rows = ""
    names = setup_names(C) if C else {}
    today = (C or {}).get("date")
    by_id = {x.get("id"): x for x in (C or {}).get("setups") or [] if isinstance(x, dict)}
    mrows = ""
    for t in reversed([x for x in lst(ledger) if isinstance(x, dict)]):
        pl = t.get("plan") or {}
        fill, ex = t.get("fill") or {}, t.get("exit") or {}
        r = t.get("r_multiple")
        pnl = t.get("pnl_usd")
        opt = bool(t.get("instrument")) and t.get("instrument") != "perp"
        model = t.get("status") == "infeasible"
        rcls = "up" if isnum(r) and r > 0.05 else "down" if isnum(r) and r < -0.05 else "mut"
        if ex:
            reason = (OPT_REASON if opt else REASON).get(ex.get("reason"), ex.get("reason", ""))
        else:
            reason = "модель: без входу" if model and t.get("note") and "без входу" in str(t.get("note")) else \
                ("чекає" if model else PT_STATUS.get(t.get("status"), t.get("status", "")))
        # назва — з дня публікації: сьогоднішня назва того ж шаблону (інша зона) для старих угод вводить в оману
        sid = t.get("setup_id")
        nm_ = (names.get(sid) if t.get("opened") == today and names.get(sid)
               else setup_label(sid, by_id.get(sid) if t.get("opened") == today else None, t.get("instrument")))
        sref = (by_id.get(sid) or {}) if t.get("opened") == today else {}
        if opt:
            p_in, p_out = ledger_premium(t)
            v_in, v_out = prem_txt(p_in), (usd(p_out, 2) if isnum(p_out) else "—")
        else:
            v_in = usd(fill.get("price")) if fill else zone_txt(pl.get("entry"))
            v_out = usd(ex.get("price")) if ex else "—"
        acc = ('<span class="acc mdl" title="' + esc(t.get("note") or "рахунок $500 цю угоду не потягнув") + '">лише модель</span>'
               if model else '<span class="acc">у рахунку</span>')
        usd_t = ((("+" if pnl > 0 else "") + usd(pnl, 2)) if isnum(pnl) and not model
                 else '<span class="muted">не в рахунку</span>' if model else "—")
        side_t = ledger_side(t, sref)
        mrows += (f'<li><div class="lm1"><span class="mono muted">{dm(t.get("opened"))}</span> {mpill(t.get("method", ""))} '
                  f'<span title="{esc(sid or "")}">{esc(nm_)}</span> {acc}</div>'
                  f'<div class="lm2 mono">{esc(side_t)} · '
                  f'{"премія " if opt else ""}{v_in} → {v_out} · '
                  f'{esc(reason)} · <span class="{rcls}">{fnum(r, 2, True) + "R" if isnum(r) else "—"}'
                  f'{(" · " + ("+" if pnl > 0 else "") + usd(pnl, 2)) if isnum(pnl) and not model else ""}</span></div></li>')
        rows += (f'<tr><td data-l="Дата" class="mono nw">{dm(t.get("opened"))}</td><td data-l="Метод">{mpill(t.get("method", ""))}</td>'
                 f'<td data-l="Сетап" class="setn" title="{esc(sid or "")}">{esc(nm_)}<div class="lsd">{esc(side_t)}</div></td>'
                 f'<td data-l="Де">{acc}</td>'
                 f'<td data-l="Вхід" class="mono nw">{v_in}</td>'
                 f'<td data-l="Вихід" class="mono nw">{v_out}</td>'
                 f'<td data-l="Причина">{esc(reason)}</td>'
                 f'<td data-l="R" class="mono nw {rcls}">{fnum(r, 2, True) if isnum(r) else "—"}</td>'
                 f'<td data-l="Чисто $" class="mono nw {rcls}">{usd_t}</td></tr>')
    if not rows:
        return '<div class="empty">Угод поки немає.</div>'
    return ('<div class="tw ledger-d"><table class="stab ledger"><thead><tr><th>Дата</th><th>Метод</th><th>Сетап · бік</th><th>Де</th>'
            '<th>Вхід</th><th>Вихід</th><th>Причина</th><th>R</th><th>Чисто $</th></tr></thead>'
            f'<tbody>{rows}</tbody></table></div><ul class="ledger-m">{mrows}</ul>'
            '<div class="cap">«У рахунку» — угода пройшла в рахунок $500 і змінює його капітал. «Лише модель» — рахунок її не '
            'потягнув (мінімальний контракт, ліміт угод на день або сетап поза «найкращими»), тож вона рахується тільки в R '
            'у модельній доріжці методу. Лінійні угоди: вхід і вихід — ціна монети. Опціонні: вхід — чиста премія (дебет — '
            'заплатили, кредит — отримали), вихід — вартість позиції на закритті; «+50% від макс.» — забрали половину '
            'максимального прибутку. R рахується від цін входу й виходу; $ — після комісій і прослизання, тож малий плюс у R '
            'може дати мінус у доларах.</div>')


def trades_needed_html():
    rs, es = (0.5, 1, 2), (0.1, 0.2, 0.3, 0.5)
    head = "".join(f"<th>+{trim(e, 1)}R</th>" for e in es)
    rows = "".join("<tr><td class=mono>" + trim(r, 1) + "%</td>" +
                   "".join(f'<td class="mono">{fnum(math.log(10000) / math.log(1 + r / 100 * e))}</td>' for e in es) + "</tr>"
                   for r in rs)
    return (f'<div class="tw"><table class="wide"><thead><tr><th>Ризик</th>{head}</tr></thead><tbody>{rows}</tbody></table></div>'
            '<div class="cap">Скільки угод треба для ×10 000 при ризику r і очікуванні E: N ≈ ln(10 000) / ln(1 + r·E). '
            'Це оптимістична межа: розкид результатів гальмує геометричний ріст.</div>')


def render_paper(C):
    pf = C["portfolio"]
    start = g(pf, "start_equity") or 500
    target = g(pf, "target_equity") or 5e6
    eq = g(pf, "equity") or {}
    now_e = eq.get("now") if isnum(eq.get("now")) else (start if pf else None)
    # прогрес у лог-шкалі
    if isnum(now_e) and now_e > 0:
        prog = max(0.0, min(1.0, math.log(now_e / start) / math.log(target / start)))
    else:
        prog = 0.0
    ms_reached = {m.get("equity"): m.get("reached") for m in lst(g(pf, "milestones")) if isinstance(m, dict)}
    ticks = ""
    for m, lab in ((5e3, "5k"), (5e4, "50k"), (5e5, "500k"), (5e6, "5M")):
        pos = math.log(m / start) / math.log(target / start) * 100
        rch = ms_reached.get(m) or ms_reached.get(int(m))
        ticks += f'<span class="mt{" on" if rch else ""}" style="left:{pos:.1f}%"><i></i><em>{lab}</em></span>'
    progress = (f'<div class="prog"><div class="pt"><i style="width:{max(prog * 100, 0.6):.2f}%"></i>{ticks}</div></div>'
                f'<div class="cap">пройдено {prog * 100:.2f}% шляху (лог-шкала: кожна віха — ×10)</div>')
    if pf:
        mult = eq.get("multiple") if isnum(eq.get("multiple")) else (now_e / start if isnum(now_e) else None)
        rt = eq.get("return_total_pct")
        rcls = "up" if isnum(rt) and rt >= 0 else "down"
        head = (f'<div class="eqrow"><div><div class="kk">Капітал зараз</div><div class="eqv mono">{usd(now_e, 2)}</div>'
                f'<div class="eqs"><span class="mono {rcls}">{pct(rt, 2, True)}</span> · ×{trim(mult, 4) if isnum(mult) else "—"} від старту {usd(start)}</div></div>'
                f'<div class="eqm"><div><span class="kk">Макс. просадка</span><b class="mono down">{pct(-abs(eq.get("max_drawdown_pct") or 0), 1)}</b></div>'
                f'<div><span class="kk">Зараз від піку</span><b class="mono">{pct(-abs(eq.get("drawdown_now_pct") or 0), 1)}</b></div>'
                f'<div><span class="kk">Відкритий ризик</span><b class="mono">{usd(eq.get("open_risk_usd"), 2)}</b></div></div></div>')
        cur = lst(pf.get("equity_curve"))
        curves = tabs("eq", [("30 днів (% від старту)", "", dual(lambda W: eq_pct_svg(cur, start, W, 170 if W < 500 else 180))),
                             ("Шлях до цілі (лог)", "", dual(lambda W: eq_svg(cur, True, start, target, W)))])
    else:
        head = (f'<div class="eqrow"><div><div class="kk">Капітал зараз</div><div class="eqv mono mut">$500.00</div>'
                f'<div class="eqs">старт рахунку — після першого запуску paper.py</div></div></div>')
        curves = pending("крива капіталу в лог-шкалі з віхами 5k / 50k / 500k / 5M")
    pace = g(pf, "pace") or {}
    req = lst(pace.get("required")) or req_pace()
    act = pace.get("actual_daily_pct")
    prow = "".join(f'<tr><td>{fnum(x.get("years"))} {"рік" if x.get("years") == 1 else "роки" if x.get("years") in (2, 3, 4) else "років"}</td>'
                   f'<td class="mono">{trim(x.get("daily_pct", 0), 2)}%</td><td class="mono">{trim(x.get("monthly_pct", 0), 1)}%</td></tr>'
                   for x in req if isinstance(x, dict))
    act_t = (f'<div class="cap">Фактичний геометричний темп: <b class="mono">{fnum(act, 3, True)}% на день</b>'
             f' за {fnum(pace.get("days_elapsed"))} дн.</div>' if isnum(act) else
             '<div class="cap">Фактичний темп з\'явиться, коли будуть закриті угоди.</div>')
    if isnum(pace.get("expectancy_r")):
        ey = pace.get("eta_years")
        ey_t = ""
        if isnum(ey):
            yt = trim(ey, 1)
            yw = "року" if "." in str(yt) else ("рік" if ey == 1 else "роки" if ey in (2, 3, 4) else "років")
            ey_t = f', ≈{yt} {yw}'
        act_t += (f'<div class="cap">Фактичне очікування {fnum(pace["expectancy_r"], 2, True)}R на угоду при поточному ризику'
                  + (f' → треба ≈{fnum(pace.get("trades_needed"))} угод' if isnum(pace.get("trades_needed")) else "")
                  + ey_t + ".</div>")
    pace_t = (f'<div class="h">Потрібний темп до ×10 000</div><div class="tw"><table class="wide pace"><thead><tr><th>Горизонт</th>'
              f'<th>% на день</th><th>% на місяць</th></tr></thead><tbody>{prow}</tbody></table></div>{act_t}')
    rl = g(pf, "realism") or {}
    vcls, vlab = REAL.get(rl.get("verdict") or "unrealistic")
    mc = rl.get("mc") or {}
    if isnum(mc.get("runs")) and mc["runs"] > 0:
        pr = " · ".join(f'{big_usd(x.get("equity"))}: {frac(x.get("p")) * 100:.1f}%' for x in lst(mc.get("p_reach"))
                        if isinstance(x, dict) and isnum(x.get("p")))
        mct = (f'<div class="cap">Монте-Карло: {fnum(mc["runs"])} прогонів по {fnum(mc.get("trades"))} угод · '
               f'руїна {frac(mc.get("p_ruin")) * 100:.1f}%' + (f' · дійти до {pr}' if pr else "")
               + (f' · медіана ×{trim(mc["median_multiple"], 2)}' if isnum(mc.get("median_multiple")) else "") + "</div>")
    else:
        mct = f'<div class="cap">Монте-Карло: ще не запускали ({esc(mc.get("basis") or "потрібно ≥ 30 закритих угод")}).</div>'
    rtext = rl.get("text") or ("×10 000 — це 13.3 подвоєння. Навіть при ризику 2% і очікуванні +0.3R треба ≈1 540 угод "
                               "(≈6 років щоденної торгівлі) без жодного зламу правил. Поки методи не довели додатне "
                               "очікування на n ≥ 30, оцінка — нереалістично.")
    real = (f'<div class="real {vcls}"><span class="rb">{vlab}</span><div class="rtx">{md_inline(rtext)}</div>{mct}'
            + (f'<div class="cap">{md_inline(rl["min_size_note"])}</div>' if rl.get("min_size_note") else "")
            + "</div>")
    rules = g(pf, "rules") or DEFAULT_RULES
    chg = [x for x in lst(g(pf, "rules_changes")) if isinstance(x, dict)]
    cht = ("".join(f'<div class="cap">{dm(x.get("date"))}: {md_inline(x.get("change") or x.get("text") or x.get("reason") or "")}</div>' for x in chg) if chg else "")
    halts = [x for x in lst(g(pf, "halts")) if isinstance(x, dict)]
    hl = ("".join(f'<div class="cap">⏸ пауза {dm(x.get("from"))}–{dm(x.get("to"))}: {md_inline(x.get("reason", ""))}</div>' for x in halts) if halts else "")
    ledger = ledger_html(g(pf, "ledger"), C) if pf else '<div class="empty">Угод поки немає.</div>'
    n_led = len(lst(g(pf, "ledger")))
    opt_day = [x for x in C["setups"] if x.get("type") == "options" and x.get("status") in ("active", "watch")]
    # Одне правило ризику з поточного капіталу (а не два різні доларові пороги поруч)
    eq_ = now_e or start
    rp = g(pf, "rules", "risk_per_trade_pct") or {"A": 1.0, "B": 0.5}
    r_lo, r_hi = (min(rp.values()), max(rp.values())) if isinstance(rp, dict) and rp else (0.5, 1.0)
    r_max = g(pf, "rules", "risk_per_trade_max_pct") or 2
    cap_r = eq_ * r_max / 100
    # рахунок бере опціони лотом 0.01 BTC / 0.1 ETH: ризик лоту = max_loss × лот / contracts
    lot = {"BTC": 0.01, "ETH": 0.1}
    lot_loss = {id(x): x["max_loss"] * lot.get(x.get("asset"), x["contracts"]) / x["contracts"] for x in opt_day
                if isnum(x.get("max_loss")) and isnum(x.get("contracts")) and x["contracts"] > 0}
    ml = sorted(lot_loss.values())
    opt_rng = (f'{usd(ml[0])}–{usd(ml[-1])}' if len(ml) > 1 else usd(ml[0])) if ml else "$50–170"
    rule = (f'ризик на угоду {trim(r_lo, 1)}–{trim(r_hi, 1)}% ({usd(eq_ * r_lo / 100, 2)}–{usd(eq_ * r_hi / 100, 2)}), '
            f'максимум {trim(r_max, 1)}% ({usd(cap_r, 2)})')
    note = ('<div class="paper-note">Паперовий рахунок: навчальна симуляція на історичних свічках. '
            f'Реальних угод і грошей немає. Правило: {rule}. Опціони рахунок бере лотом 0.01 BTC / 0.1 ETH; такий лот '
            f'сьогоднішніх структур ризикує {opt_rng}. Що не влазить у ліміт, рахується лише в R у '
            '<a class="lnk" href="#m-compare">модельній доріжці методів</a>.</div>')
    if opt_day:
        n_bad = sum(1 for v in lot_loss.values() if v > cap_r)
        head += (f'<div class="cap optrow">Опціонних сетапів сьогодні {len(opt_day)}; ризик найменшого лоту більший '
                 f'за максимум {trim(r_max, 1)}% у {n_bad} — вони в модельній доріжці. Їх результат — у '
                 '<a class="lnk" href="#m-compare">порівнянні методів</a>.</div>')
    if C.get("portfolio_invalid"):
        head = ('<div class="empty">Рахунок: застаріло, перевірка схеми не пройдена — показуємо, коли portfolio.json виправлять.</div>' + head)
    body = (note + card(head + progress) + card(curves) + card(pace_t) + card(f'<div class="h">Чесна оцінка</div>{real}')
            + f'<details class="more box"><summary>Правила ризику{" · змінювались" if chg else ""}</summary>{rules_html(rules)}{cht}{hl}'
            f'<div class="cap">Правила змінюються лише з 1-го числа, із записом причини.</div></details>'
            + f'<details class="more box"><summary>Журнал угод · {n_led}</summary>{ledger}</details>'
            + f'<details class="more box"><summary>Скільки угод треба</summary>{trades_needed_html()}</details>')
    return section("paper", "Паперовий рахунок · 500$ → 5M" + beta_badge("paper.py"), body, icon="📄",
                   sub="Навчальна симуляція, реальних грошей немає. ×10 000 — навчальна ціль, щоб чесно побачити, "
                       "наскільки вона далека, а не обіцянка дохідності.")


# ============================================================ 12–13. Фон і підвал

def archive_summary(C):
    """Архівний звіт v1 (рос.) на табло не переписуємо: лише короткий український переказ і посилання
    (вада v2 №6). У режимі --sample архів не підмішується."""
    if C["sample"] or not C["report_date"]:
        return ""
    d0 = (C["card"] or {}).get("dir")
    word = {"up": "ріст", "down": "тиск", "flat": "рівновага"}.get(d0, "без напряму")
    fl = (C["card"] or {}).get("flow")
    fv = flow_verdict_uk([t for t in (fl.get("trades") or []) if isinstance(t, dict)])[0] if isinstance(fl, dict) else ""
    url = f'{REPO}/blob/main/reports/{esc(C["report_date"])}.md'
    return (f'<div class="h">Архівний звіт · {dm(C["report_date"])}</div>'
            f'<p>Останній звіт денної рутини v1. Напрям у ньому: <b>{word}</b>.{(" " + esc(fv)) if fv else ""} '
            f'Числа звіту могли застаріти й розходитися з табло. <a href="{url}" target="_blank" rel="noopener">Оригінал на GitHub</a> (рос.).</p>')


def render_bg(C):
    if C["sample"]:
        # У прикладі Фон не показуємо: його блоки беруть справжні (і часто вчорашні) файли data/, а не _sample —
        # виходили плашки «застаріло» й числа, що розходяться з прикладом (інший DVOL, інша ціна BTC).
        return ('<section id="bg" class="sec"><h2 class="sh">Фон</h2><div class="card"><p class="cap">У прикладі Фон не '
                'показуємо: деривативи, макро, крос-активи й нахил дня беруться зі справжніх щоденних файлів, а не з '
                'вигаданих даних прикладу, тож змішували б два різні дні. На живому табло тут чотири блоки й архів.</p></div></section>')
    parts = [render_derivs(C["derivs"], C), macro_tiles(C["macro"], C), render_crossasset(C["crossasset"], C),
             render_directions(C["directions"], C), archive_summary(C)]
    inner = "".join(f'<div class="bgc">{p}</div>' for p in parts if p)
    if not inner:
        inner = empty("фонові дані (деривативи, макро, крос-активи)")
    stale = any(is_stale(C, t) for t in (C["derivs"].get("updated"), C["crossasset"].get("updated"),
                                         C["directions"].get("updated")) if t)
    return (f'<section id="bg" class="sec"><h2 class="sh">Фон</h2><details class="more box bgx"><summary><span>Деривативи, макро, крос-активи, нахил дня, архів'
            f'{" <span class=stale>застаріло</span>" if stale else ""}</span></summary>'
            '<div class="cap">Окремі моделі з власних даних; можуть розходитися з вердиктом табло. Час кожного блоку — у підписі.</div>'
            f'{inner}</details></section>')


def render_footer(C):
    arch = ""
    if not C["sample"]:
        links = "".join(f'<a href="{REPO}/blob/main/reports/{esc(d)}.md" target="_blank" rel="noopener">{esc(d)}</a>'
                        for d in all_dates()[:14])
        if links:
            arch = card(f'<div class="h">Архів звітів v1 (рос.)</div><div class="arch">{links}</div>')
    srcs = [s for s in lst(g(C, "day", "sources")) if isinstance(s, dict)]
    if srcs:
        rows = "".join(f'<tr><td data-l="Стан">{"✅" if s.get("ok") else "⚠"}</td><td data-l="Джерело" class="mono">{esc(s.get("key", ""))}</td>'
                       f'<td data-l="Час, UTC" class="mono">{dmhm(s.get("fetched_at"))}</td><td data-l="Примітка">{md_inline(s.get("note") or "")}</td></tr>' for s in srcs)
    else:
        def ts(v):
            if isnum(v):
                return datetime.fromtimestamp(v, timezone.utc).strftime("%d.%m %H:%M")
            return dmhm(v) if isinstance(v, str) else "—"
        legacy = [("звіт дня", C["report_date"] or "—"), ("журнал прогнозів", "journal.md"),
                  ("драбина експірацій", ts(g(C, "ladder", "generated_at"))),
                  ("деривативи", ts(C["derivs"].get("updated"))), ("опціони BTC", ts(C["opt_raw"]["BTC"].get("updated"))),
                  ("макро", ts(C["macro"].get("fetched_at_utc"))), ("крос-активи", ts(C["crossasset"].get("updated"))),
                  ("ціни й свічки", "Deribit, наживо" if not C["offline"] else "без мережі")]
        rows = "".join(f'<tr><td data-l="Стан">{"✅" if v not in ("—", "без мережі") else "⚠"}</td><td data-l="Джерело">{esc(k)}</td>'
                       f'<td data-l="Час, UTC" class="mono">{esc(v)}</td><td data-l="Примітка"></td></tr>' for k, v in legacy)
    bad = ""
    if C.get("portfolio_invalid") or C.get("stats_invalid"):
        errs = (C.get("portfolio_invalid") or []) + (C.get("stats_invalid") or [])
        bad = '<div class="cap">не пройшли перевірку схеми: ' + "; ".join(esc(e) for e in errs[:4]) + "</div>"
    dq = (f'<details class="more box"><summary>Якість даних</summary><div class="tw"><table class="stab cards"><thead><tr><th></th><th>Джерело</th>'
          f'<th>Час, UTC</th><th>Примітка</th></tr></thead><tbody>{rows}</tbody></table></div>'
          + (f'<div class="cap">денний файл: {esc(C["day_file"])}</div>' if C["day_file"] else "") + bad + "</details>")
    return (f'<footer class="foot"><div class="fmore">{arch}{dq}</div>'
            '<div class="disc">Навчальна аналітика, не фінансова порада. Угод не відкриваємо; рішення і ризик — твої. '
            'Паперовий рахунок — симуляція; опціонні структури — розрахунок «що було б», а не рекомендація.</div></footer>')


# ============================================================ стилі і скрипт

CSS = """
:root{--bg:#060611;--card:#0c0e1d;--card2:#13162f;--ink:#f3f4ff;--mut:#9aa0cf;--line:#2b3160;
--btc:#ffb23e;--eth:#b17cff;--up:#2ff4ad;--down:#ff5c8a;--cy:#25e0ff;
--warn:#fbbf5a;--m-sav:#818cf8;--m-dt:#f472b6;--m-s13:#fb923c;--m-cl:#cbd5e1;--g-a:var(--up);--g-b:var(--cy);--g-c:var(--mut);
--paper:#fde68a;--surface-3:#191d3d;--sk-s:var(--up);--sk-l:var(--down);
--mono:"JetBrains Mono",ui-monospace,SFMono-Regular,Menlo,monospace;color-scheme:dark;interpolate-size:allow-keywords}
*{box-sizing:border-box}
html{-webkit-text-size-adjust:100%}
@media(prefers-reduced-motion:no-preference){html{scroll-behavior:smooth}}
body{margin:0;color:var(--ink);font:15px/1.55 -apple-system,BlinkMacSystemFont,"Segoe UI",Roboto,sans-serif;
-webkit-font-smoothing:antialiased;background:var(--bg);overflow-x:hidden}
a{color:var(--cy)}
.mono{font-family:var(--mono);font-feature-settings:"tnum"}
.muted,.mut{color:var(--mut)}.up{color:var(--up)}.down{color:var(--down)}.wn{color:var(--warn)}.cy{color:var(--cy)}
.nc{text-transform:none}.sigl{text-transform:none}.oc2{font-size:12px;white-space:nowrap;color:var(--mut)}
.sr-only{position:absolute;width:1px;height:1px;overflow:hidden;clip:rect(0 0 0 0);white-space:nowrap}
.bgfx{position:fixed;inset:0;z-index:-1;overflow:hidden;pointer-events:none}
.bgfx b{position:absolute;border-radius:50%;filter:blur(85px);opacity:.22;animation:drift 24s ease-in-out infinite}
.bgfx .a{width:420px;height:420px;background:#d946ef;left:-140px;top:-140px}
.bgfx .b{width:360px;height:360px;background:#22d3ee;right:-140px;top:80px;animation-delay:-8s}
.bgfx .c{width:340px;height:340px;background:#8b5cff;left:35%;bottom:-180px;animation-delay:-15s}
@keyframes drift{0%,100%{transform:translate(0,0)}50%{transform:translate(36px,26px)}}
.fade{opacity:0;transform:translateY(10px);animation:up .55s cubic-bezier(.2,.8,.2,1) forwards;animation-delay:var(--d,0s)}
@keyframes up{to{opacity:1;transform:none}}
/* макет: бічне меню + вміст */
body>.app{display:grid;grid-template-columns:220px minmax(0,1fr);min-height:100vh}
.main{width:100%;max-width:1080px;margin:0 auto;padding:24px 32px 60px;min-width:0}
nav.side{position:sticky;top:0;height:100vh;height:100dvh;overflow-y:auto;display:flex;flex-direction:column;padding:10px 10px 14px;
background:rgba(12,14,29,.96);-webkit-backdrop-filter:blur(10px);backdrop-filter:blur(10px);border-right:1px solid var(--line);scrollbar-width:thin}
.sh0{min-height:64px;padding:6px 8px 8px;border-bottom:1px solid var(--line);margin-bottom:6px;flex-shrink:0}
nav.side>.navl,nav.side>.sfoot{flex-shrink:0}
@media(max-height:760px){nav.side .sfoot .lgs{display:none}}
.st0{font-size:16px;font-weight:800;display:flex;align-items:center;gap:6px;flex-wrap:wrap}
.navl{list-style:none;margin:0;padding:0}
.navl>li>a{display:flex;align-items:center;gap:10px;height:36px;padding:0 12px;border-radius:10px;color:var(--mut);text-decoration:none;
font-size:14px;font-weight:600;position:relative}
.navl>li>a:hover{color:var(--ink)}
.navl>li[aria-current]>a{background:var(--surface-3);color:var(--ink)}
.navl>li[aria-current]>a:before{content:"";position:absolute;left:0;top:7px;bottom:7px;width:3px;border-radius:2px;background:var(--cy)}
.ic{flex:none}
.nl{min-width:0;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}.ns{display:none}
.nc{margin-left:auto;font-size:12px;color:var(--mut)}.nc.wn{color:var(--warn)}
.subs{list-style:none;margin:0 0 4px;padding:0;display:none}
.navl>li[aria-current] .subs{display:block}
@media(min-height:860px){nav.side .subs{display:block}}
.subs a{display:flex;align-items:center;height:30px;padding:0 10px 0 36px;font-size:13px;color:var(--mut);text-decoration:none;border-radius:8px}
.subs a:hover{color:var(--ink)}.subs a[aria-current]{color:var(--ink);background:var(--surface-3);font-weight:600}
.sfoot{margin-top:auto;padding:12px 8px 0;border-top:1px solid var(--line)}
.lgs{display:flex;flex-wrap:wrap;gap:4px 10px}
.lg,.lgm{display:inline-flex;align-items:center;gap:5px;font-size:12px;color:#cfd5f5}
table.cmpm{width:100%;border-collapse:collapse;font-size:13px}table.cmpm th,table.cmpm td{padding:6px 6px;border-bottom:1px solid var(--line);text-align:right;white-space:nowrap}
table.cmpm thead th{text-transform:none;letter-spacing:0;font-size:12px;color:var(--ink)}table.cmpm tbody th{text-align:left;color:var(--mut);font-weight:600;font-size:12px;text-transform:none;letter-spacing:0;white-space:normal}
.mdot{display:inline-block;width:7px;height:7px;border-radius:2px;margin-right:4px;vertical-align:middle}
.lg i,.lgm i{width:8px;height:8px;border-radius:2px;display:inline-block}
.disc0{font-size:11px;color:var(--mut);margin-top:8px}
.mtop{display:none}
nav.tabbar{display:none}
.navpop{display:none}
.navpop:popover-open{display:block}
.navlist{display:none}
.samplepill{font-size:11px;font-weight:800;letter-spacing:.8px;text-transform:uppercase;color:var(--warn);border:1px solid #fbbf5a66;border-radius:999px;padding:0 7px}
.fresh{display:inline-flex;align-items:center;gap:7px;color:var(--mut);font:12px var(--mono);white-space:nowrap}
.fresh i{width:8px;height:8px;border-radius:50%;background:var(--mut)}
.fresh.ok i{background:var(--up);box-shadow:0 0 8px #2ff4ad99}.fresh.warn i{background:var(--warn)}.fresh.old i{background:var(--down)}
.banner{margin:0 0 12px;padding:11px 14px;border-radius:14px;font-size:13.5px;line-height:1.5;border:1px solid var(--line);background:var(--card)}
.banner.sample{border-color:#fbbf5a66;color:var(--paper)}
.banner.old{border-color:#ff5c8a77;color:#ffc2d1}
.banner.pend{display:flex;gap:11px;align-items:flex-start;border-style:dashed;border-color:#25e0ff44;color:#cfd5f5}
.banner.small{font-size:12.5px;padding:8px 12px}
.banner code{font-size:12px;background:#ffffff12;padding:0 5px;border-radius:5px}
.pdot{flex:none;width:9px;height:9px;margin-top:6px;border-radius:50%;background:var(--cy);opacity:.8;animation:breath 2.6s ease-in-out infinite}
@keyframes breath{0%,100%{opacity:.35;transform:scale(.85)}50%{opacity:.95;transform:scale(1)}}
.ph,.ph2{display:none!important}
/* розділи */
.sec{margin:32px 0 0;scroll-margin-top:16px}
.sec:first-of-type{margin-top:0}
.sh{font-size:21px;font-weight:800;letter-spacing:-.2px;margin:0 0 6px;display:flex;align-items:center;gap:8px}
.vh0{position:absolute;width:1px;height:1px;overflow:hidden;clip:rect(0 0 0 0)}
.ssub{font-size:13px;color:var(--mut);margin:-2px 0 12px;max-width:760px}
.subsec{scroll-margin-top:16px;margin-top:14px}
.h2{font-size:15px;font-weight:800;margin:0 0 4px}
.card,.coin,.verdict,.best,details.box,details.method,article.setup{background:var(--card);border:1px solid #ffffff1a;
border-radius:18px;box-shadow:0 14px 40px -18px #7c3aed55,inset 0 1px 0 #ffffff10}
.card{padding:16px 18px;margin:12px 0}
.h{font-size:12px;letter-spacing:1.3px;text-transform:uppercase;color:var(--mut);margin-bottom:10px;font-weight:600}
.kick{font-size:12px;letter-spacing:1.3px;text-transform:uppercase;color:var(--mut);font-weight:600;display:flex;justify-content:space-between;align-items:center;gap:8px;margin-bottom:6px}
.mean{font-size:13.5px;color:var(--mut);margin-top:8px;line-height:1.5;padding-left:16px;position:relative}
.mean:before{content:"→";position:absolute;left:0;color:#9aa0cf99}
.cap{font-size:12px;color:var(--mut);margin-top:6px;line-height:1.5}
.empty{font-size:13px;color:var(--mut);padding:10px 12px;border:1px dashed #9aa0cf33;border-radius:12px;background:#ffffff05}
.empty.pend{display:flex;gap:10px;align-items:flex-start;border-color:#25e0ff33}
.empty.pend b{display:block;color:#cfd5f5;font-weight:650;font-size:13.5px}
.empty.pend span{display:block;font-size:12.5px;margin-top:2px}
.lnk{color:var(--cy);text-decoration:none;font-weight:600}
.asof{font:12px var(--mono);color:var(--mut);margin:0 0 8px}
.stale,.beta{display:inline-block;font:700 11px var(--mono);color:#1a1405;background:var(--warn);border-radius:6px;padding:0 6px;margin-left:6px;text-transform:none;letter-spacing:0;vertical-align:middle}
.beta{background:#9aa0cf;color:#0c0e1d}
/* Сьогодні */
.bento{display:grid;gap:12px;grid-template-columns:minmax(0,4fr) minmax(0,6fr);grid-template-areas:"px kpi" "v pick";align-items:stretch}
.bento>*{min-width:0}
.b-v{grid-area:v}.b-px{grid-area:px}.b-pick{grid-area:pick}.b-kpi{grid-area:kpi}
.b-v>.verdict,.b-pick>.best{height:100%}
.px2{display:grid;grid-template-columns:1fr 1fr;gap:10px}
.pxline{display:none}
.coin{position:relative;overflow:hidden;padding:10px 13px 8px}
.coin .nm{font-weight:800;font-size:12px;letter-spacing:1.5px}
.coin.btc .nm{color:var(--btc)}.coin.eth .nm{color:var(--eth)}
.coin.btc{border-color:#ffb23e40}.coin.eth{border-color:#b17cff40}
.prl{display:flex;align-items:baseline;gap:7px;flex-wrap:wrap;margin-top:1px}
.coin .pr{font-size:24px;font-weight:800;letter-spacing:-.5px;font-family:var(--mono);font-feature-settings:"tnum"}
.chg{font-size:12.5px;font-weight:700;font-family:var(--mono)}.chg.up{color:var(--up)}.chg.down{color:var(--down)}
.spark{display:block;width:100%;height:20px;margin-top:4px}
.verdict{padding:14px 16px}
.verdict.mup{border-color:#1f5a45}.verdict.mdn{border-color:#5a2a3b}.verdict.mfl{border-color:#39405a}
.vb{font-size:12px;letter-spacing:0;text-transform:none;font-weight:700;padding:2px 9px;border-radius:999px;border:1px solid;white-space:nowrap}
.vb.up{color:var(--up);border-color:#2ff4ad55}.vb.down{color:var(--down);border-color:#ff5c8a55}.vb.mut{color:#cfd5f5;border-color:#9aa0cf44}
.vh{font-size:19px;font-weight:700;line-height:1.3;margin:2px 0 4px}
.vmood{display:inline-block;font-size:12.5px;color:var(--mut)}
.gwrap{margin-top:10px}.gk{font-size:13px;color:#cfd5f5;margin-bottom:2px}.gk b{font-size:14px}
.gauge{display:block;width:100%;max-width:360px;height:auto}
.gauge .ge{font:600 11.5px -apple-system,sans-serif}.gauge .ge.l{fill:var(--up)}.gauge .ge.s{fill:var(--down)}
.gauge .gl{font:11px var(--mono);fill:var(--ink);font-weight:700}
.prevv{color:#c3c8ee}
.tldr2{margin:10px 0 0;padding:0;list-style:none}.tldr2 li{font-size:14px;padding:6px 0 6px 16px;border-top:1px solid #ffffff10;position:relative}
.tldr2 li:before{content:"▸";position:absolute;left:0;top:6px;color:var(--mut)}
details.tl>summary{padding:6px 0 0;min-height:32px;font-size:13px}
.best{padding:14px 16px}
.best.none{border-style:dashed;box-shadow:none}
.nonep{margin:4px 0;color:#cfd5f5;font-size:14.5px}
.pkl{display:flex;flex-direction:column;gap:2px}
.pickrow{display:grid;grid-template-columns:28px minmax(0,1fr) auto;grid-template-rows:auto auto;column-gap:10px;align-items:center;
min-height:56px;padding:7px 8px;border-radius:12px;text-decoration:none;color:var(--ink);border:1px solid transparent}
.pickrow:hover,.pickrow:focus-visible{background:var(--surface-3);border-color:var(--line)}
.rk{grid-column:1;grid-row:1/3;width:22px;height:22px;border-radius:50%;display:grid;place-items:center;font-size:12.5px;border:1px solid var(--line);color:#cfd5f5}
.pr1{grid-column:2;grid-row:1;display:flex;align-items:center;gap:8px;min-width:0}
.pt1{font-size:15px;font-weight:600;line-height:1.3;display:-webkit-box;-webkit-line-clamp:2;-webkit-box-orient:vertical;overflow:hidden}
.pg{grid-column:3;grid-row:1/3;display:flex;align-items:center;gap:7px}
.ps{font-size:13px;font-weight:700;color:#cfd5f5}
.arr{color:var(--mut)}
.pm1{grid-column:2;grid-row:2;font-size:12.5px;color:var(--mut);white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
.pms{display:none}
.legs-m,.ledger-m{display:none;list-style:none;margin:8px 0 0;padding:0}
.legs-m li{font-size:13.5px;line-height:1.4;padding:6px 0;border-top:1px solid #ffffff10}
.legs-m .lgk{display:block;font-size:11.5px;color:var(--mut)}
.ledger-m li{padding:7px 0;border-top:1px solid #ffffff10;font-size:13px}
.ledger-m .lm1{display:flex;flex-wrap:wrap;gap:6px;align-items:center}.ledger-m .lm2{font-size:12px;color:#cfd5f5;margin-top:2px}
@media(max-width:767px){.legs-d,.ledger-d{display:none}.legs-m,.ledger-m{display:block}}
@media(max-width:480px){.pr1{flex-direction:column;align-items:flex-start;gap:3px}.pickrow .pt1{-webkit-line-clamp:2;font-size:14.5px}
.pml{display:none}.pms{display:inline}.pickrow{grid-template-rows:auto auto}}
.pickrow.nr{grid-template-columns:minmax(0,1fr) auto}.pickrow.nr .pr1,.pickrow.nr .pm1{grid-column:1}.pickrow.nr .pg{grid-column:2}
.pmore{display:inline-block;margin:4px 0 0 8px}
.pwhy{font-size:12.5px;color:var(--mut);margin:-2px 0 6px 34px;line-height:1.35}
.mini{display:block;margin-top:10px;padding-top:10px;border-top:1px solid var(--line);text-decoration:none}
.mini .cap{margin:0 0 4px}
.kpi{display:grid;grid-template-columns:repeat(3,minmax(0,1fr));gap:8px;height:100%}
.kpi .k{display:flex;flex-direction:column;justify-content:center;min-height:56px;background:var(--card2);border:1px solid var(--line);
border-radius:13px;padding:7px 10px;text-decoration:none;color:var(--ink);min-width:0}
.kk{font-size:12px;letter-spacing:.6px;text-transform:uppercase;color:var(--mut)}
.kpi b{font-size:17px;font-weight:800;line-height:1.25;white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
.kpi b.big{font-size:34px}
.ks{font-size:12px;color:var(--mut);white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
.kpi.st3 .k{min-height:84px;justify-content:flex-start}.kpi.st3 .ks{white-space:normal;line-height:1.3}.kpi.st3 .kk{white-space:nowrap}
/* пігулки, бейджі, статуси */
.mpill{display:inline-block;font-size:12px;font-weight:800;letter-spacing:.4px;padding:2px 9px;border-radius:999px;border:1px solid;white-space:nowrap}
.mpill.sav{color:var(--m-sav);border-color:#818cf877;background:#818cf814}
.mpill.dt{color:var(--m-dt);border-color:#f472b677;background:#f472b614}
.mpill.s13{color:var(--m-s13);border-color:#fb923c77;background:#fb923c14}
.mpill.clm{color:var(--m-cl);border-color:var(--m-cl);background:transparent}
.grade{display:inline-flex;align-items:center;justify-content:center;min-width:26px;height:26px;padding:0 6px;border-radius:8px;font:800 15px var(--mono)}
.grade .gl{font:600 10.5px -apple-system,system-ui,sans-serif;font-style:normal;margin-right:3px;opacity:.85}
.pickrow .grade .gl,.mini .grade .gl{display:none}
.grade.A{background:var(--g-a);color:#04140e}.grade.B{background:var(--g-b);color:#04121a}
.grade.C{border:1.5px solid var(--g-c);color:var(--g-c)}.grade.x{border:1px dashed #9aa0cf55;color:var(--mut);font-size:13px}
.grade.ok{border:1.5px solid var(--m-s13);color:var(--m-s13);font-size:12px}
.gscore{font-size:14px;font-weight:800}
.st{display:inline-block;font-size:12px;font-weight:700;padding:1px 8px;border-radius:999px;white-space:nowrap;border:1px solid transparent}
.st.active{background:#2ff4ad26;color:var(--up)}.st.watch{border-color:#25e0ff77;color:var(--cy)}
.st.none{color:var(--mut);background:#9aa0cf14}.st.cancelled{color:var(--down);text-decoration:line-through;border-color:#ff5c8a44}
.fit{display:inline-block;font-size:12px;font-weight:700;padding:1px 8px;border-radius:999px;white-space:nowrap;border:1px solid transparent}
.fit.ok{background:#2ff4ad22;color:var(--up)}.fit.wait{border-color:#fbbf5a77;color:var(--warn)}
.fit.no{background:#9aa0cf14;color:var(--mut)}.fit.nd{border:1px dashed #9aa0cf66;color:var(--mut)}
/* сетапи */
.filt{display:flex;flex-wrap:wrap;gap:6px;margin:0 0 12px}
.filt button{min-height:36px;padding:0 12px;border-radius:999px;border:1px solid var(--line);background:var(--card2);color:var(--mut);font:600 13px -apple-system,sans-serif;cursor:pointer}
.filt button[aria-pressed=true]{color:var(--ink);border-color:#25e0ff77;background:#25e0ff14}
article.setup{padding:16px 18px;margin:12px 0;display:grid;gap:14px 22px;grid-template-columns:minmax(0,1fr);scroll-margin-top:16px}
article.setup.dim{opacity:.6}
article.setup[hidden]{display:none}
article.setup:target{outline:2px solid var(--cy);outline-offset:2px}
@media(prefers-reduced-motion:no-preference){article.setup:target{animation:glow 1.6s ease-out}}
@keyframes glow{0%{box-shadow:0 0 0 6px #25e0ff55,0 0 36px #25e0ff88}100%{box-shadow:0 14px 40px -18px #7c3aed55}}
.shd{display:flex;flex-wrap:wrap;gap:6px 8px;align-items:center;font-size:13px;color:#cfd5f5;margin-bottom:6px}
.sidechip{font-size:12px;font-weight:800;letter-spacing:.5px;padding:2px 8px;border-radius:7px}
.sidechip.long{background:#2ff4ad26;color:var(--up)}.sidechip.short{background:#ff5c8a26;color:var(--down)}
.sidechip.v{background:#25e0ff14;color:#cfd5f5;font-weight:700;letter-spacing:0}
.lst{font-size:12px;font-weight:700;padding:1px 8px;border-radius:999px;border:1px solid}
.lst.watch,.lst.zone{color:var(--cy);border-color:#25e0ff77}.lst.zone{box-shadow:0 0 12px #25e0ff66}
.lst.ran{color:var(--warn);border-color:#fbbf5a77}.lst.dead{color:var(--mut);border-color:#9aa0cf55}
.gcap{font-size:12px;color:var(--mut);margin-bottom:2px}
.sgraph{margin:2px 0}
.vpos,.opsvg{display:block;width:100%;height:auto;overflow:visible}
.vpos{max-width:360px}.vpos.cmp{max-width:240px}.opsvg{max-width:400px}.opsvg.cmp{max-width:260px}
.vpos text,.opsvg text{font:11px var(--mono);fill:var(--mut)}
.vpos .lb,.opsvg .lb{font:700 12px -apple-system,BlinkMacSystemFont,"Segoe UI",sans-serif}
.lb.up{fill:var(--up)}.lb.dn{fill:var(--down)}.lb.ink{fill:var(--ink)}.lb.cy{fill:var(--cy)}
.vpos .lp.cy,.opsvg .lp.cy{fill:var(--cy)}.vpos .lp.wn{fill:var(--warn)}
.vpos .rr{font:700 13px var(--mono);fill:var(--ink)}
.vpos.dead .box{opacity:.45}
.vpos .ez.on{stroke:var(--cy);stroke-width:1.5}
.opsvg .leg{font:600 10.5px -apple-system,BlinkMacSystemFont,"Segoe UI",sans-serif;fill:var(--ink)}
.opsvg .sg{font:10px var(--mono);fill:var(--mut)}.opsvg .sg.up{fill:var(--up)}
.opsvg .ax{font:10.5px var(--mono);fill:var(--mut)}
.osent{font-size:14px;color:#dfe3f7;margin:8px 0 0;line-height:1.5}
.lvline{margin-top:4px}
.stop0{display:flex;flex-wrap:wrap;align-items:center;gap:7px}
.stop0 .code{font-size:12px;color:var(--mut)}
.stitle{font-size:17px;font-weight:750;margin:8px 0 4px;line-height:1.3}
.swhy{font-size:16px;margin:0 0 6px;color:#e4e8fa;line-height:1.5}
.kv{font-size:14px;color:#cfd5f5;padding:6px 0;border-top:1px solid var(--line)}
.kl{color:var(--mut);font-weight:600}
.slinks{display:flex;flex-wrap:wrap;gap:6px 14px;align-items:center;margin-top:10px;font-size:13px}
.agree{color:#cfd5f5}
.ptag{font-size:12px;color:var(--paper);border:1px solid #fde68a44;border-radius:999px;padding:1px 9px}
.ochips{display:flex;flex-wrap:wrap;gap:6px;margin-top:10px}
.oc{font-size:12px;padding:2px 8px;border-radius:8px;background:#ffffff0c;border:1px solid var(--line);color:#dfe3f7}
table.legs{margin-top:10px}
table.legs td,table.legs th{white-space:nowrap}
.plans .prow{display:flex;flex-wrap:wrap;gap:6px 10px;align-items:center;font-size:13px;padding:7px 0;border-top:1px solid #ffffff10}
@media(min-width:1000px){article.setup{grid-template-columns:340px minmax(0,1fr)}}
/* методи */
details.method{margin:10px 0;padding:0;border-left:3px solid var(--mut)}
details.method.sav{border-left-color:var(--m-sav)}details.method.dt{border-left-color:var(--m-dt)}
details.method.s13{border-left-color:var(--m-s13)}details.method.clm{border-left-color:var(--m-cl)}
details.method>summary{display:flex;align-items:center;gap:10px;padding:12px 16px;min-height:56px}
.msum{flex:1;min-width:0;display:flex;align-items:baseline;gap:4px 14px;flex-wrap:wrap;font-size:14px;color:#dfe3f7}
.mline{flex:1 1 300px;min-width:0;white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
.mmeta{font-size:12.5px;color:var(--mut)}
.chev{flex:none}
.mbody{padding:0 16px 14px}
.mcap{font-size:12px;color:var(--mut);font-style:italic;margin-bottom:4px}
.mblk{padding:10px 0;border-top:1px solid var(--line)}
.mbh{font-size:12.5px;letter-spacing:1px;text-transform:uppercase;color:var(--mut);font-weight:700;margin-bottom:6px}
.mblk .pickrow{padding-left:0}
.none2{margin:2px 0;color:#dfe3f7;font-size:14px}
details.msub{border-top:1px solid var(--line)}
details.msub>summary{font-weight:700;font-size:14px;padding:10px 0;min-height:44px;display:flex;align-items:center;justify-content:space-between;gap:8px;color:#dfe3f7}
.msb{padding-bottom:10px;font-size:14px}.msb p{margin:6px 0;color:#d5daf2}
.xchips{display:grid;grid-template-columns:repeat(auto-fill,minmax(170px,1fr));gap:6px}
.xh{display:flex;gap:6px;align-items:baseline}.xc{display:flex;flex-direction:column;font-size:12.5px;padding:4px 9px;border-radius:9px;border:1px solid var(--line);background:#ffffff06;color:#cfd5f5;min-width:0}
.xc .xn{font-size:11px;color:var(--mut);line-height:1.3;margin-top:1px}
.xc.on{border-color:#25e0ff88;background:#25e0ff12;color:var(--ink)}.xc.on b{color:var(--cy)}
.xc.ok{border-color:#2ff4ad55}.xc.ev{border-color:#fbbf5a66}.xc.ev b{color:var(--warn)}.xc.no{opacity:.8}
.ol{font-weight:650;color:var(--ink)!important}
.chips2{display:flex;flex-wrap:wrap;gap:6px;margin:2px 0 6px}
.c2{font-size:12px;padding:2px 8px;border-radius:8px;background:#ffffff0c;border:1px solid var(--line);color:#cfd5f5}
.hyp{display:grid;gap:5px;margin:4px 0 8px}
.hh{font-size:13.5px;padding:6px 10px;border-radius:10px;background:#ffffff07}
.hh.up b{color:var(--up)}.hh.down b{color:var(--down)}
.zrow{display:grid;grid-template-columns:72px 96px 74px minmax(0,1fr);gap:8px;align-items:center;padding:7px 0;border-top:1px solid #ffffff10;font-size:13px}
.zs{font-weight:700}.zs.long{color:var(--up)}.zs.short{color:var(--down)}.zs.tp{color:var(--cy)}
.zw{color:var(--mut);font-size:12px;white-space:nowrap}
.zf{display:flex;flex-wrap:wrap;gap:4px}
.fac{font-size:12px;padding:1px 7px;border-radius:7px;background:#ffffff0c;border:1px solid var(--line);color:#cfd5f5;white-space:nowrap}
.scen{margin:4px 0;padding:0;list-style:none}
.scen li{position:relative;padding:5px 0 5px 18px;font-size:14px;color:#d5daf2}
.scen li:before{content:"→";position:absolute;left:0;color:var(--mut)}
.rlist{margin:4px 0;padding-left:2px;list-style:none}
.rlist li{position:relative;padding:4px 0 4px 17px;color:#d5daf2;font-size:14px}
.rlist li:before{content:"\\25B8";position:absolute;left:0;color:var(--mut)}
.gates{font-size:12px;color:var(--warn);margin-top:4px}
.small{font-size:12.5px;color:var(--mut);background:#9aa0cf12;border-radius:10px;padding:7px 10px;margin:0 0 10px}
/* драбина експірацій */
table.ltab td,table.ltab th{white-space:nowrap;vertical-align:middle}
table.ltab sub{display:block;font-size:10.5px;color:var(--mut);font-family:-apple-system,sans-serif;line-height:1.1}
table.ltab tr.used td:first-child{box-shadow:inset 2px 0 0 var(--cy)}
table.ltab td.ub{white-space:normal;min-width:120px}table.ltab td.ub .udot{display:flex;margin:1px 0}
tr.evsep td{background:#fbbf5a14;color:var(--warn);font-size:12px;text-align:center;font-weight:700;letter-spacing:.3px}
tr.evsep td span{font-weight:500;color:#e8c98a}
.evc{display:inline-block;font:700 11px var(--mono);padding:1px 6px;border-radius:6px;margin:1px 3px 1px 0}
.evc.hi{color:#1a1405;background:var(--warn)}.evc.md{color:#cfd5f5;background:#9aa0cf33}
.udot{display:inline-flex;align-items:center;gap:4px;font-size:11.5px;color:#cfd5f5;text-decoration:none;margin-right:6px;white-space:nowrap}
.udot i{width:9px;height:9px;border-radius:50%;background:var(--mc)}
.lcards{display:flex;flex-direction:column;gap:6px}
.lcard{padding:9px 11px;border:1px solid var(--line);border-radius:12px;background:#ffffff05;min-height:72px}
.lcard.used{box-shadow:inset 3px 0 0 var(--cy)}
.lc1{display:flex;flex-wrap:wrap;align-items:center;gap:4px 8px;font-size:13.5px}
.lcr{margin-left:auto;display:inline-flex;flex-wrap:wrap;gap:2px;align-items:center}
.lc2{font-size:12px;color:var(--mut);margin-top:3px;overflow-wrap:anywhere}
.lcsep{font-size:12px;color:var(--warn);text-align:center;font-weight:700;padding:2px 0}
.lhelp>summary{color:var(--ink)}
.lhp{font-size:14px;color:#d5daf2;line-height:1.6;margin:4px 0 10px}
/* плитки */
.macro{display:grid;grid-template-columns:repeat(5,minmax(0,1fr));gap:9px}
.tile{background:var(--card2);border:1px solid var(--line);border-radius:13px;padding:9px 7px;text-align:center;min-width:0;position:relative}
.macro.dv{grid-template-columns:repeat(auto-fit,minmax(96px,1fr))}
.macro.nmg{display:flex;flex-wrap:wrap}.macro.nmg .tile{flex:1 1 128px}
.macro.dv .tile{border-color:#25e0ff2a}
.macro.two{grid-template-columns:repeat(2,minmax(0,1fr))}
.macro.ca{grid-template-columns:repeat(4,minmax(0,1fr))}
.macro.o3{grid-template-columns:repeat(3,minmax(0,1fr))}
.tl{color:var(--mut);font-size:12px;line-height:1.3}.tv{font-size:16px;font-weight:800;margin:3px 0 1px;overflow-wrap:anywhere}
.tv small{font-size:12px;color:var(--mut);font-weight:600;margin-left:3px;font-family:-apple-system,sans-serif}
.ts{font-size:12px;font-weight:700;font-family:var(--mono)}.ts.up{color:var(--up)}.ts.down{color:var(--down)}.ts.mut{color:var(--mut);font-weight:500}
.thr{font-size:12px;color:var(--mut)}.ndet{font-size:12px;color:#b8bee6;margin-top:3px;line-height:1.3}
.tile.nm.hit{border-color:var(--warn);box-shadow:0 0 16px -5px #fbbf5aaa}
.hitt{display:inline-block;max-width:100%;white-space:normal;margin-top:5px;font-size:12px;font-weight:800;color:#1a1405;background:var(--warn);border-radius:6px;padding:1px 6px}
.blk{margin-top:10px}.sigs{margin-top:14px}
.sig,.ctr{display:flex;gap:10px;align-items:flex-start;padding:8px 0;border-top:1px solid #ffffff10;font-size:14px}
.code{flex:none;font-size:12px;font-weight:800;padding:2px 7px;border-radius:6px;color:var(--warn);border:1px solid #fbbf5a55}
.stop0 .code{border:0;padding:0;font-weight:600}
.sigm{display:block;font-size:12px;color:var(--mut);margin-top:2px}
.nv{margin-top:12px;font-size:14px;display:grid;gap:6px;padding-top:10px;border-top:1px solid #ffffff10}
.skr{display:grid;grid-template-columns:62px 96px 28px minmax(0,1fr);gap:8px;align-items:center;padding:6px 0;font-size:13px}
.skl{font-weight:700}.skd{color:var(--mut);font-size:12px}
.mscale{width:96px;height:12px;display:block}
/* потоки, таблиці */
.flowc{padding:14px 16px;margin:10px 0;border:1px solid #f59e0b44;border-radius:16px;background:linear-gradient(180deg,#1d1733,#120f26)}
.flowc .fh{font-weight:800;font-size:14px;color:#ffd79a;margin-bottom:4px}
.fverdict{font-weight:700;font-size:15px;color:#fff;line-height:1.35}
.fchips{display:flex;gap:7px;flex-wrap:wrap;margin:9px 0 6px}
.fchip{font-size:12px;font-weight:700;padding:3px 9px;border-radius:8px;background:#ffffff10;border:1px solid var(--line);font-family:var(--mono)}
.fchip.hot{background:#2a1710;border-color:#f59e0b55;color:#ffcf8a}
.ftr{display:flex;gap:9px;align-items:center;flex-wrap:wrap;font-size:13.5px;padding:6px 0;border-top:1px solid var(--line)}
.ftag{font-size:12px;font-weight:800;padding:2px 7px;border-radius:6px;white-space:nowrap}
.ftag.sell{background:#2b1221;color:#ff9cb4;border:1px solid #ff5c8a55}
.ftag.buy{background:#0c2b22;color:#5cffc6;border:1px solid #2ff4ad55}
.fnote{font-size:12.5px;color:var(--mut);margin-top:9px}
.walls,.calib,.eqc,.curve{display:block;width:100%;height:auto;margin:0 auto}
.vw{display:none}
.walls .ax,.calib .ax,.eqc .ax,.curve .ax{font:11px var(--mono)}.walls .ax:not([fill]),.calib .ax,.eqc .ax,.curve .ax{fill:var(--mut)}
.walls text,.eqc text{font:12px var(--mono)}.calib{max-width:320px;margin:0}.calib .ax{font:11px var(--mono)}
.walls .ax.wn{fill:var(--warn)}.walls .ax.cy{fill:var(--cy)}.walls .ax.mut{fill:var(--mut)}
.smlegend{display:flex;align-items:center;gap:7px;flex-wrap:wrap;font-size:12px;color:var(--mut);margin-top:8px}
.smd{width:9px;height:9px;border-radius:50%;display:inline-block;margin-left:10px}
.smd.sell{background:var(--down)}.smd.buy{background:var(--up)}.smd.mp{background:var(--warn);border-radius:2px;height:3px}.smd.px{background:var(--cy);border-radius:2px;height:3px}
.lgm{margin-right:10px}
.tw{overflow-x:auto;-webkit-overflow-scrolling:touch;max-width:100%;
/* підказка прокрутки: тінь праворуч/ліворуч, лише коли таблиця ширша за картку */
background:linear-gradient(to right,var(--card) 30%,#0c0e1d00) left/32px 100% no-repeat local,
linear-gradient(to left,var(--card) 30%,#0c0e1d00) right/32px 100% no-repeat local,
radial-gradient(farthest-side at 0 50%,#9aa0cf55,#9aa0cf00) left/14px 100% no-repeat scroll,
radial-gradient(farthest-side at 100% 50%,#9aa0cf55,#9aa0cf00) right/14px 100% no-repeat scroll}
table{border-collapse:collapse;width:100%;font-size:13px}
th,td{border-bottom:1px solid var(--line);padding:7px 8px;text-align:left;vertical-align:top}
th{color:var(--mut);font-weight:600;font-size:12px;letter-spacing:.3px;text-transform:uppercase;white-space:nowrap}
table.wide td,table.wide th{white-space:nowrap}
.ftable td.dl{white-space:nowrap;color:var(--mut);font-size:12px}
.ftable td:first-child{color:var(--mut)}
.ftable td:first-child,.ftable td:last-child,.ftable th:last-child{white-space:nowrap;width:1%}
.stab td.num{white-space:nowrap}
.stab .why{font-size:12.5px;color:#c7cde2;min-width:200px}
.stab .sd{display:block;font-size:12px;color:var(--mut)}
/* вкладки */
.tabs>input{position:absolute;opacity:0;pointer-events:none}
.tabbar0,.tabs>.tabbar{display:flex;gap:6px;margin-bottom:12px;flex-wrap:wrap}
.tabs>.tabbar label{display:inline-flex;align-items:center;min-height:40px;padding:0 14px;border-radius:12px;font-weight:700;font-size:13.5px;color:var(--mut);
cursor:pointer;border:1px solid var(--line);background:var(--card2)}
.tabs .tp{display:none}
.tabs>.t1:checked~.p1,.tabs>.t2:checked~.p2,.tabs>.t3:checked~.p3{display:block}
.tabs>.t1:checked~.tabbar .l1,.tabs>.t2:checked~.tabbar .l2,.tabs>.t3:checked~.tabbar .l3{color:var(--ink);box-shadow:inset 0 -2px 0 var(--cy);border-color:#25e0ff55}
.tabs>.t1:checked~.tabbar .l1.btc{box-shadow:inset 0 -2px 0 var(--btc);border-color:#ffb23e66}
.tabs>.t2:checked~.tabbar .l2.eth{box-shadow:inset 0 -2px 0 var(--eth);border-color:#b17cff66}
.tabs>input:focus-visible~.tabbar label{outline:1px dotted #9aa0cf55}
.ohead{font-size:13px;color:#cfd5f5;margin-bottom:10px}
.sbars{display:grid;grid-template-columns:1fr 1fr;gap:14px;margin-top:14px}
.sbar{display:grid;grid-template-columns:46px minmax(0,1fr) 50px;gap:6px;align-items:center;font-size:12px;padding:3px 0}
.sbar .sb{height:8px;background:#ffffff0a;border-radius:4px;overflow:hidden}
.sbar .sb i{display:block;height:100%;border-radius:4px}
.sbar.call .sb i{background:var(--up);opacity:.75}.sbar.put .sb i{background:var(--down);opacity:.75}
.sbar .so{text-align:right;color:var(--mut)}
/* CME, Polymarket */
.gaph{display:flex;gap:10px;align-items:center;flex-wrap:wrap}.gaph b{font-size:20px}
.gapsvg{display:block;width:100%;max-width:420px;height:auto;margin:6px 0 2px;overflow:visible}
.gapsvg .lx{stroke:var(--line);stroke-width:1.2}
.gapsvg text{font:11px var(--mono);fill:var(--mut)}
.gapsvg .ld{font-family:-apple-system,BlinkMacSystemFont,"Segoe UI",sans-serif;font-weight:600}
.gapsvg .wn{fill:var(--warn)}.gapsvg .cy{fill:var(--cy)}
.ogr{font-size:13px;padding:5px 0;border-top:1px solid #ffffff10}
.pm{padding:10px 0;border-top:1px solid #ffffff10}.pm:first-child{border-top:none;padding-top:0}
.pm.weak{opacity:.55}
.pmt{font-weight:650;font-size:14.5px}.pmt a{color:var(--ink);text-decoration:none}
.wtag{display:inline-block;margin-left:8px;font-size:12px;font-weight:700;color:var(--mut);border:1px dashed #9aa0cf66;border-radius:6px;padding:0 6px}
.pmb{display:grid;grid-template-columns:minmax(0,1fr) 44px 52px;align-items:center;gap:9px;margin-top:6px}
.pmb .chg{text-align:right}
.bar{height:8px;border-radius:4px;background:#ffffff0d;overflow:hidden}.bar i{display:block;height:100%;border-radius:4px;opacity:.85}
.pmm{font-size:12px;color:var(--mut);margin-top:3px}
/* рівні */
.lvgrid{display:grid;grid-template-columns:1fr 1fr;gap:16px}
.lvc{font-weight:800;font-size:13px;letter-spacing:1px;margin-bottom:6px}.lvc.btc{color:var(--btc)}.lvc.eth{color:var(--eth)}
.lvrow{display:grid;grid-template-columns:62px minmax(0,1fr);gap:8px;align-items:start;margin:6px 0}
.lvch{display:flex;flex-wrap:wrap;gap:6px}
.lk{font-size:12px;color:var(--mut);padding-top:4px}
.chip{display:inline-flex;align-items:baseline;gap:5px;font-size:13px;font-weight:700;padding:3px 9px;border-radius:9px}
.chip.sup{background:#0c2b22;color:#5cffc6;border:1px solid #2ff4ad55}
.chip.res{background:#2b1221;color:#ff9cb4;border:1px solid #ff5c8a55}
.chip .src{font-size:12px;font-weight:500;color:#cfd5f5;opacity:.75}
.chip .str{font-size:12px;letter-spacing:-1px}.chip .str .off{opacity:.25}
.chartbox{margin:6px 0 2px}.chartbox+.chartbox{margin-top:16px;padding-top:14px;border-top:1px solid var(--line)}
.chdr{display:flex;justify-content:space-between;align-items:baseline;gap:8px}
.cl{font-weight:800;font-size:13px;letter-spacing:1px}.cl.btc{color:var(--btc)}.cl.eth{color:var(--eth)}
.cl1.btc b{color:var(--btc)}.cl1.eth b{color:var(--eth)}
.cmm{font-size:12px;color:var(--mut);font-family:var(--mono)}
.bigspark{width:100%;height:110px;display:block}
.pcw{display:grid;grid-template-columns:42px minmax(0,1fr);margin-top:6px}
.yaxw{position:relative}.yax{position:absolute;right:6px;transform:translateY(-50%);font:11px var(--mono);color:var(--mut);white-space:nowrap}
.pcin{position:relative;border-left:1px solid var(--line)}
.lvlab{position:absolute;right:2px;transform:translateY(-110%);font:11px var(--mono);padding:0 5px;border-radius:4px;background:#0c0e1dd9;white-space:nowrap}
.lvlab.sup{color:var(--up)}.lvlab.res{color:var(--down)}
/* розгортання */
details>summary{list-style:none;cursor:pointer}
details>summary::-webkit-details-marker{display:none}
details.more>summary{color:var(--eth);font-size:13.5px;font-weight:650;padding:10px 0 6px;min-height:44px;display:flex;align-items:center;gap:8px}
details.more>summary:after,details.method>summary .chev:after,details.msub>summary:after{content:"⌄";display:inline-block;transition:transform .2s;color:var(--mut);font-size:15px;line-height:1}
details[open].more>summary:after,details[open].method>summary .chev:after,details[open].msub>summary:after{transform:rotate(180deg)}
details.box{padding:2px 18px 10px;margin:12px 0}
details.box>summary{color:var(--ink);font-size:14px;justify-content:space-between}
/* статистика */
.grid2{display:grid;gap:16px;grid-template-columns:minmax(0,1.1fr) minmax(0,1fr);margin-top:14px}
.histacc{font-size:13px;color:var(--mut);margin-top:10px}.histacc b{color:var(--ink);font-size:16px}
.dots{display:flex;flex-wrap:wrap;gap:4px;margin-top:6px}
.dot{width:10px;height:10px;border-radius:3px;display:inline-block}
.dot.hit{background:var(--up)}.dot.miss{background:var(--down);opacity:.85}
.btr{display:grid;grid-template-columns:minmax(0,1fr) 60px 62px;gap:8px;font-size:13px;padding:5px 0;border-top:1px solid #ffffff10}
.sgr{display:flex;flex-wrap:wrap;gap:8px;align-items:center;font-size:13px;padding:7px 0;border-top:1px solid #ffffff10}
.lesson{border:1px solid var(--line);border-left:3px solid var(--mut);border-radius:12px;padding:9px 12px;margin:8px 0;background:var(--card2)}
.lesson.l-ok{border-left-color:var(--up)}.lesson.l-rej{border-left-color:var(--down)}.lesson.l-applied{border-left-color:var(--eth)}
.lesson.l-rej .lt{text-decoration:line-through;opacity:.7}
.lh{display:flex;flex-wrap:wrap;gap:8px;align-items:center;font-size:12px}
.ls{font-weight:800;font-size:12px;text-transform:uppercase;letter-spacing:.5px;color:var(--mut)}
.lesson.l-ok .ls{color:var(--up)}.lesson.l-rej .ls{color:var(--down)}.lesson.l-applied .ls{color:var(--eth)}
.lt{font-size:14px;margin-top:4px}
.wline{font-size:13px;margin-top:12px;padding-top:10px;border-top:1px solid #ffffff10}
/* папір */
.paper-note{margin:0 0 12px;padding:10px 14px;border:1px solid #fbbf5a88;border-radius:14px;color:var(--paper);font-size:13.5px;background:#fbbf5a0d}
.eqrow{display:flex;flex-wrap:wrap;gap:14px 26px;align-items:flex-end;justify-content:space-between}
.eqv{font-size:38px;font-weight:800;line-height:1.1}
.eqs{font-size:12.5px;color:var(--mut);margin-top:3px}
.eqm{display:flex;gap:16px;flex-wrap:wrap}.eqm>div{display:flex;flex-direction:column}.eqm b{font-size:15px}
.optrow{margin-top:10px}
.prog{margin:22px 0 4px;padding-bottom:16px}
.pt{position:relative;height:10px;border-radius:5px;background:#ffffff0d}
.pt>i{position:absolute;left:0;top:0;bottom:0;border-radius:5px;background:linear-gradient(90deg,var(--eth),var(--cy))}
.mt{position:absolute;top:-4px;transform:translateX(-50%)}
.mt i{display:block;width:2px;height:18px;margin:0 auto;background:#9aa0cf66}
.mt em{position:absolute;top:19px;left:50%;transform:translateX(-50%);font:11px var(--mono);font-style:normal;color:var(--mut)}
.mt:last-child{transform:translateX(-100%)}.mt:last-child em{left:auto;right:0;transform:none}
.mt.on i{background:var(--up)}.mt.on em{color:var(--up)}
table.pace td,table.pace th{text-align:right}table.pace td:first-child,table.pace th:first-child{text-align:left}
.real{border-radius:14px;padding:12px 14px;border:1px solid var(--line);background:var(--card2)}
.rb{display:inline-block;font-weight:800;font-size:15px;padding:3px 12px;border-radius:999px;border:1px solid}
.real.red .rb{color:var(--down);border-color:#ff5c8a77;background:#ff5c8a14}
.real.amber .rb{color:var(--warn);border-color:#fbbf5a77;background:#fbbf5a14}
.real.green .rb{color:var(--up);border-color:#2ff4ad77;background:#2ff4ad14}
.rtx{font-size:14px;margin-top:8px;color:#d5daf2}
td.up{color:var(--up)}td.down{color:var(--down)}td.mut{color:var(--mut)}
/* фон і підвал */
.bgc{padding:12px 0;border-top:1px solid #ffffff10}.bgc:first-of-type{border-top:none}
.bgc p{font-size:14px;color:#d5daf2}
.radar{margin-top:12px;padding:12px 14px;border:1px solid #8b5cff44;border-radius:14px;background:linear-gradient(180deg,#8b5cff14,#8b5cff06)}
.radk{font-size:12px;letter-spacing:.5px;color:var(--mut);text-transform:uppercase;margin-bottom:8px}
.radrow{display:flex;align-items:center;gap:10px;padding:6px 0;border-top:1px solid #ffffff10}
.radrow:first-of-type{border-top:none}
.rasset{flex:0 0 96px;font-weight:700;font-size:13px}
.rcorr{flex:0 0 52px;font-weight:800;font-size:14px;text-align:right}
.rbias{flex:1;font-size:12.5px;min-width:0}
.rbias.up{color:var(--up)}.rbias.down{color:var(--down)}.rbias.mut{color:var(--mut)}
.rmut{color:var(--mut);font-size:12px;font-weight:400}
.dirrow{padding:11px 0;border-top:1px solid #ffffff10}.dirrow:first-of-type{border-top:none;padding-top:2px}
.dirhead{display:flex;justify-content:space-between;align-items:baseline;gap:8px;flex-wrap:wrap}
.dirn{font-weight:800;font-size:14px}.dirlvl{font-size:13px;color:var(--mut)}
.dirbadge{display:inline-block;margin-top:6px;font-weight:800;font-size:13px;padding:3px 10px;border-radius:999px}
.dirbadge.up{color:var(--up);background:#2ff4ad1a;border:1px solid #2ff4ad44}
.dirbadge.down{color:var(--down);background:#ff5c8a1a;border:1px solid #ff5c8a44}
.dirbadge.mut{color:var(--mut);background:#9aa0cf14;border:1px solid #9aa0cf33}
.dirconf{font-weight:500;opacity:.8;margin-left:4px}
.dirwhy{font-size:12.5px;color:var(--mut);margin-top:6px;line-height:1.5}
.dirnote{font-size:12px;color:var(--mut);margin-top:10px;font-style:italic;opacity:.85}
.foot{margin-top:28px}
.arch{display:flex;flex-wrap:wrap;gap:7px}.arch a{color:var(--eth);text-decoration:none;font-size:12px;
background:var(--card2);border:1px solid var(--line);padding:5px 10px;border-radius:9px;font-family:var(--mono)}
.disc{color:#c3c8ee;font-size:13.5px;text-align:center;margin:22px auto 0;line-height:1.55;max-width:640px;padding:10px 14px;border:1px solid var(--line);border-radius:12px;background:#ffffff06}
p,li,.vh,.mean,.swhy{overflow-wrap:anywhere}td{overflow-wrap:break-word}
td.nw,table.ledger td.nw{white-space:nowrap}table.ledger td.setn{min-width:180px}.lsd{font-size:12px;color:var(--mut);margin-top:1px}
.acc{display:inline-block;font-size:11px;font-weight:700;border:1px solid #34d39955;color:#6ee7b7;border-radius:999px;padding:0 6px;white-space:nowrap}.acc.mdl{border-color:#ffffff30;color:var(--mut)}
/* v4: екрани */
.js .sec{display:none;margin-top:0}.js .sec.on{display:block}
.js .fmore{display:none}.js[data-view=bg] .fmore{display:block}
.seg{display:none;gap:6px;margin:0 0 16px;overflow-x:auto;scrollbar-width:none}.js .seg[aria-current]{display:flex}
.seg a{flex:none;display:inline-flex;align-items:center;min-height:40px;padding:0 14px;border-radius:999px;border:1px solid var(--line);
color:var(--mut);text-decoration:none;font-weight:650;font-size:14px}
.seg a[aria-current]{color:var(--ink);background:var(--surface-3);border-color:#25e0ff66}
.cap0{font-size:12px;color:var(--mut);font-weight:500;letter-spacing:0;text-transform:none;margin-right:auto}
.kick .lnk{font-size:13px;letter-spacing:0;text-transform:none}
.px2{display:grid;grid-template-columns:1fr 1fr;gap:12px}
.coin{display:block;color:var(--ink);text-decoration:none;padding:16px 18px}
.coin .pr{font-size:32px;line-height:1.1}.prl{gap:10px;margin-top:4px;align-items:center;flex-wrap:nowrap}
.spw{flex:1;min-width:40px}.spw .spark{height:34px;margin:0}
.rul{margin-top:14px}.rtr{position:relative;height:6px;border-radius:3px;background:linear-gradient(90deg,#2ff4ad,#2ff4ad22 38%,#ff5c8a22 62%,#ff5c8a)}
.rtr i{position:absolute;top:-5px;width:4px;height:16px;margin-left:-2px;border-radius:2px;background:#fff;box-shadow:0 0 0 3px var(--card)}
.rlb{display:flex;justify-content:space-between;gap:10px;margin-top:9px;font-size:12.5px;color:var(--mut)}
.rlb span{color:var(--mut)}.rlb span b{display:block;font-size:15px}.rlb .up b{color:var(--up)}.rlb .down b{color:var(--down)}.rlb .down{text-align:right}
.t2{display:grid;grid-template-columns:1fr 1fr;gap:12px;margin:12px 0}
.t2>*{padding:16px 18px;min-width:0}.vh{font-size:20px;margin:4px 0}
.oic{margin:0 0 12px}.oig{display:grid;grid-template-columns:minmax(0,340px) minmax(0,1fr);gap:22px;align-items:center}
.plane{display:block;width:100%;height:auto}.plane text{font:12px -apple-system,BlinkMacSystemFont,"Segoe UI",sans-serif;fill:var(--mut)}
.plane .pl.b{font-weight:800;font-size:14px;fill:#dfe3f7}.plane .ps0{font:800 13px var(--mono)}.plane .px0{font-size:11.5px}
.plane .pbg{fill:#ffffff05;stroke:var(--line)}.pq{opacity:.13}.pq.a,.pq.d{fill:var(--up)}.pq.b,.pq.c{fill:var(--down)}.pq.c,.pq.d{opacity:.06}
.oir{padding:12px 0}.oir+.oir{border-top:1px solid var(--line)}
.oih{display:flex;flex-wrap:wrap;align-items:center;gap:6px 10px}.oih b{font-size:17px}
.oit{margin:6px 0 0;font-weight:650;font-size:14.5px}.oid{margin:3px 0 0;font-size:14px;color:#cfd5f5}
.pf{font-weight:700;color:var(--warn)}.pf.ok{color:var(--up)}
.chg2{display:grid;grid-template-columns:1fr 1fr;gap:10px 28px}.chh{display:flex;gap:10px;align-items:baseline;margin-bottom:4px}
.chk{display:flex;align-items:center;gap:9px;padding:5px 0;font-size:14px;color:var(--mut)}.chk.on{color:var(--ink)}
.chk i{flex:none;width:20px;height:20px;border-radius:6px;border:1.5px solid var(--line);display:grid;place-items:center;font-style:normal;font-size:12px;font-weight:800}
.chk.on i{background:var(--up);border-color:var(--up);color:#04140e}
.oitab tr.now{background:#25e0ff0d}
.today .kpi{height:auto}.today .kpi .k{padding:12px 16px}
@media(min-width:780px){.vn{display:none}.vw{display:block}}
/* планшет: іконкова рейка 72 px */
@media(max-width:1099px){
body>.app{grid-template-columns:72px minmax(0,1fr)}
.main{padding:16px 24px 60px}
nav.side{padding:6px 4px}
nav.side .sh0,nav.side .sfoot,nav.side .subs,nav.side .nc{display:none!important}
nav.side .navl>li>a{flex-direction:column;justify-content:center;height:56px;gap:3px;padding:0 2px;font-size:10.5px;text-align:center}
nav.side .navl>li>a .ic{width:20px;height:20px}
nav.side .nl{max-width:64px}
nav.side .navl>li>a:has(.ns) .nl{display:none}nav.side .ns{display:block;max-width:64px;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
nav.side .navl>li[aria-current]>a:before{top:12px;bottom:12px}
.mtop{display:flex;align-items:center;gap:10px;flex-wrap:wrap;min-height:48px;margin:-6px 0 6px}
.mtop h1{font-size:17px;margin:0;font-weight:800}
}
/* телефон: нижня панель */
@media(max-width:767px){
body>.app{display:block}
.main{padding:0 16px calc(72px + env(safe-area-inset-bottom))}
nav.side{display:none}
.dk,.dk2{display:none!important}.ph{display:block!important}.ph2{display:flex!important}
.mtop{margin:0;min-height:48px}
.banner.sample{padding:6px 12px;min-height:32px;font-size:12.5px}
.banner.sample .ph{display:inline!important}
nav.tabbar{display:grid;grid-template-columns:repeat(6,minmax(0,1fr));position:fixed;left:0;right:0;bottom:0;z-index:30;
height:calc(56px + env(safe-area-inset-bottom));padding-bottom:env(safe-area-inset-bottom);
background:rgba(12,14,29,.96);-webkit-backdrop-filter:blur(10px);backdrop-filter:blur(10px);border-top:1px solid var(--line)}
nav.tabbar a{display:flex;flex-direction:column;align-items:center;justify-content:center;gap:2px;min-height:56px;color:var(--mut);
text-decoration:none;font-size:11px;font-weight:600;position:relative}
nav.tabbar a[aria-current]{color:var(--cy)}
nav.tabbar a b{position:absolute;top:5px;left:calc(50% + 8px);font-size:10px;background:var(--surface-3);color:var(--ink);border-radius:999px;padding:0 5px}
.navpop{position:fixed;inset:auto 0 0 0;margin:0;width:100%;max-width:none;max-height:80vh;overflow:auto;border:0;border-top:1px solid var(--line);
border-radius:16px 16px 0 0;background:var(--card);color:var(--ink);padding:10px 12px calc(68px + env(safe-area-inset-bottom))}
.navpop::backdrop{background:#000a}
.nph{font-size:12px;letter-spacing:1px;text-transform:uppercase;color:var(--mut);padding:4px 8px 8px;display:flex;align-items:center;justify-content:space-between}
.npx{width:40px;height:40px;border-radius:10px;border:1px solid var(--line);background:var(--card);color:var(--ink);font-size:22px;line-height:1;cursor:pointer}
.navpop .subs{display:block}.navpop .subs a{height:36px}
.navl.big>li>a{height:48px;font-size:15px}
.navlist{display:block;margin-top:24px}
.sec{margin-top:24px}
.sh{font-size:19px}
.bento{gap:12px}
.pxline{display:flex;flex-wrap:wrap;align-items:center;gap:4px 8px;min-height:40px;font-size:15px}
.pxline .sep{color:var(--mut)}
.verdict{padding:12px 14px}
.vh{font-size:18px}
.oic>.kick .cap0{display:none}
.px2,.t2,.oig,.chg2{grid-template-columns:minmax(0,1fr)}.oig{gap:6px}
.coin,.t2>*{padding:14px}.coin .pr{font-size:27px}.rul{margin-top:12px}
.plane{max-width:400px;margin:0 auto}
.seg{margin:0 -16px 12px;padding:0 16px}
.best{padding:10px 8px 10px 10px}
.pkw.xtra{display:none}.best.allp .pkw.xtra{display:block}
.verdict .gwrap{margin-top:6px}
.verdict details.tl>summary{min-height:28px;padding-top:2px}
.best .kick{margin-bottom:2px}
.pickrow{min-height:64px;padding:6px 4px}
.pt1{-webkit-line-clamp:1;font-size:14.5px}
.kpi .k{min-height:44px;padding:5px 8px}.kpi b{font-size:15px}.ks{display:none}
.kpi.st3 .ks{display:block}
article.setup{padding:14px 14px}
.macro{grid-template-columns:repeat(3,minmax(0,1fr))}
.macro.o3 .tv{font-size:14px}
.macro.ca{grid-template-columns:repeat(2,minmax(0,1fr))}
.macro.nmg .tile:last-child:nth-child(odd){flex:0 1 calc(50% - 5px)}
.lvgrid{grid-template-columns:1fr}
.sbars{grid-template-columns:1fr}
.grid2{grid-template-columns:minmax(0,1fr)}
.skr{grid-template-columns:54px 80px 26px minmax(0,1fr)}.mscale{width:80px}
.skd{grid-column:1/-1;margin-top:-4px}
.zrow{grid-template-columns:64px minmax(0,1fr) 72px}.zf{grid-column:1/-1}
.msum{flex-direction:column;gap:2px}.mline{white-space:normal;display:-webkit-box;-webkit-line-clamp:2;-webkit-box-orient:vertical;flex:none}
table.stab,table.stab tbody,table.stab tr,table.stab td{display:block;width:100%}
table.stab thead{display:none}
table.stab tr{border:1px solid var(--line);border-radius:12px;padding:6px 10px;margin:8px 0;background:#ffffff05}
table.stab td{border:0;padding:4px 0;position:relative;min-height:0}
table.stab td+td{margin-top:2px}
table.stab td:before{content:attr(data-l);display:block;position:static;width:auto;margin-bottom:1px;font-size:11px;color:var(--mut);text-transform:uppercase;letter-spacing:.3px;line-height:1.25}
table.stab .why{min-width:0;width:auto}
table.stab.compact tr{display:grid;grid-template-columns:minmax(0,1fr) auto;align-items:center;gap:3px 10px;padding:7px 10px;margin:6px 0}
table.stab.compact.lr tr{grid-template-columns:auto minmax(0,1fr)}
table.stab.compact td{padding:0}table.stab.compact td+td{margin-top:0}
table.stab.compact td:before{display:none}
table.stab.compact td.why,table.stab.compact td.sub{grid-column:1/-1;font-size:12.5px;color:var(--mut);line-height:1.35}
.xchips{grid-template-columns:minmax(0,1fr)}
table.oitab tr{display:grid;grid-template-columns:repeat(4,minmax(0,1fr));gap:4px 8px}
table.oitab td:nth-child(1),table.oitab td:nth-child(2){grid-column:1/-1}
table.oitab td:nth-child(-n+2):before{display:none}
table.oitab td{margin:0;font-size:13px}table.oitab td:before{text-transform:none!important}
table.legs,table.legs tbody{display:block}table.legs thead{display:none}
table.legs tr{display:grid;grid-template-columns:1fr 1fr;gap:4px 10px;border:1px solid var(--line);border-radius:12px;padding:8px 10px;margin:8px 0}
table.legs td{border:0;padding:0;white-space:normal}
table.legs td:before{content:attr(data-l);display:block;font-size:11px;color:var(--mut);text-transform:uppercase;letter-spacing:.3px}
table.ledger tr{display:grid;grid-template-columns:minmax(0,1fr) minmax(0,1fr);gap:2px 12px}
table.ledger td{padding-left:0;min-width:0;overflow-wrap:anywhere}
table.ledger td:before{position:static;display:block;width:auto;margin-bottom:1px}
table.ledger td[data-l="Чисто $"]{grid-column:1/-1}
.tw:has(table.stab){overflow:visible}
.ftable th:nth-child(3),.ftable td:nth-child(3){display:none}

.eqv{font-size:30px}
.kpi.st3 b.big{font-size:clamp(20px,6.4vw,28px)}.kpi.st3 .k{padding:8px 9px;min-width:0}
.kpi.st3{grid-template-columns:repeat(2,minmax(0,1fr))}.kpi.st3 .k:last-child{grid-column:1/-1}
.kpi.st3 .kk{white-space:normal;overflow-wrap:break-word}
}
@media(max-width:340px){.vpos .l-tp3{display:none}}
@media(prefers-reduced-motion:reduce){
.fade,.bgfx b,.pdot{animation:none;opacity:1;transform:none}
details>summary:after,.chev:after{transition:none}
}
"""

JS = """
(function(){
function pad(n){return String(n).padStart(2,'0')}
function nextForecast(){var n=new Date();var t=new Date(Date.UTC(n.getUTCFullYear(),n.getUTCMonth(),n.getUTCDate(),12,0,0));
if(t<=n)t=new Date(t.getTime()+864e5);return t.getTime()}
function fmt(ms){if(ms<0)ms=0;var s=Math.floor(ms/1000);var d=Math.floor(s/86400);s-=d*86400;
var h=Math.floor(s/3600);s-=h*3600;var m=Math.floor(s/60);s-=m*60;
return (d>0?d+'д ':'')+pad(h)+':'+pad(m)+(d>0?'':':'+pad(s))}
var cds=[].slice.call(document.querySelectorAll('.cd'));
if(cds.length){var tick=function(){var now=Date.now();cds.forEach(function(el){el.textContent=fmt(nextForecast()-now)})};setInterval(tick,1000);tick()}
/* один розділ = один екран */
var root=document.documentElement,G=__GROUPS__;
function secOf(h){var el=h&&document.getElementById(h);var s=el&&el.closest('section.sec');return s?s.id:'today'}
function show(h,first){var id=secOf(h),gr=G[id]||'today';
[].forEach.call(document.querySelectorAll('section.sec'),function(x){x.classList.toggle('on',x.id===id)});
[].forEach.call(document.querySelectorAll('[data-g]'),function(x){if(x.getAttribute('data-g')===gr)x.setAttribute('aria-current','true');else x.removeAttribute('aria-current')});
[].forEach.call(document.querySelectorAll('[data-s]'),function(x){if(x.getAttribute('data-s')===id)x.setAttribute('aria-current','true');else x.removeAttribute('aria-current')});
root.setAttribute('data-view',id);
if(h&&h!==id){var t=document.getElementById(h);if(t)t.scrollIntoView()}else if(!first)window.scrollTo(0,0)}
/* фільтр сетапів */
var filt=document.querySelector('.filt');
if(filt){filt.hidden=false;var cards=[].slice.call(document.querySelectorAll('article.setup'));
filt.addEventListener('click',function(ev){var b=ev.target.closest('button');if(!b)return;var f=b.getAttribute('data-f');
[].forEach.call(filt.querySelectorAll('button'),function(x){x.setAttribute('aria-pressed',x===b?'true':'false')});
cards.forEach(function(c){var ok=f==='all'||c.getAttribute('data-type')===f||c.getAttribute('data-asset')===f;c.hidden=!ok})})}
/* стан карток методів і довідки драбини */
var KEY='desk.open.v3',st={};
try{st=JSON.parse(localStorage.getItem(KEY)||'{}')||{}}catch(_){st={}}
function save(){try{localStorage.setItem(KEY,JSON.stringify(st))}catch(_){}}
[].forEach.call(document.querySelectorAll('details.method[id]'),function(d){
if(st[d.id])d.open=true;d.addEventListener('toggle',function(){st[d.id]=d.open;save()})});
var lh=document.getElementById('ladder-help');
if(lh){if(st.ladderSeen)lh.open=false;st.ladderSeen=true;save()}
/* перехід за якорем: відкрити згорнуте і показати світіння картки */
var firstRun=true;function openHash(){var h=decodeURIComponent(location.hash.slice(1));show(h,firstRun);firstRun=false;if(!h)return;var el=document.getElementById(h);if(!el)return;
if(el.hidden){el.hidden=false}
if(el.tagName==='SECTION')return;if(el.tagName==='DETAILS')el.open=true;
var p=el.parentElement&&el.parentElement.closest('details');while(p){p.open=true;p=p.parentElement&&p.parentElement.closest('details')}
if(el.tagName==='DETAILS'||el.tagName==='ARTICLE'){el.style.animation='none';void el.offsetWidth;el.style.animation=''}}
window.addEventListener('hashchange',openHash);if('scrollRestoration' in history)history.scrollRestoration='manual';openHash();
})();
"""


def page(C, nav, body):
    title = f'Табло BTC/ETH · {dm(C["date"])}' + (" · приклад" if C["sample"] else "")
    return f"""<!doctype html>
<html lang="uk"><head><script>document.documentElement.className="js"</script>
<meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1, viewport-fit=cover">
<meta name="robots" content="noindex"><meta name="color-scheme" content="dark"><meta name="theme-color" content="#060611">
<title>{esc(title)}</title>
<link rel="preconnect" href="https://fonts.googleapis.com">
<link rel="preconnect" href="https://fonts.gstatic.com" crossorigin>
<link href="https://fonts.googleapis.com/css2?family=JetBrains+Mono:wght@500;700;800&display=swap" rel="stylesheet">
<style>{CSS}</style></head>
<body><div class="bgfx" aria-hidden="true"><b class="a"></b><b class="b"></b><b class="c"></b></div>
<div class="app">{nav}<main class="main" id="main">
{body}
</main></div><script>{JS.replace("__GROUPS__", json.dumps(GROUP_OF))}</script></body></html>"""


# ============================================================ збірка

def build(args):
    sample = bool(args.sample)
    offline = bool(args.offline) or sample
    desk_dir = args.desk_dir or (os.path.join(DESK, "_sample") if sample else DESK)
    built = datetime.now(timezone.utc)
    today = built.strftime("%Y-%m-%d")
    D = load_desk(desk_dir, sample, today)
    day = D["day"]
    now = built
    if sample and day and parse_ts(day.get("generated_at")):
        now = parse_ts(day["generated_at"]) + timedelta(minutes=30)
        today = day.get("date") or today

    rep_name, md = latest_report()
    report_date = (rep_name or "").replace(".md", "")
    card_, body = extract_card(md)
    lv = parse_levels(body)
    for k in ("btc_sup", "btc_res", "eth_sup", "eth_res"):
        if card_.get(k):
            lv[k] = card_[k]
    brier, opens, closed = parse_journal()

    opt_raw = {"BTC": load_json("options_BTC.json"), "ETH": load_json("options_ETH.json")}
    if sample:
        opt_raw = {"BTC": {}, "ETH": {}}   # у прикладі не підмішуємо реальні файли
    derivs = load_json("derivs.json")
    dvol = None
    if isnum(g(day, "methodologies", "s13", "iv", "dvol")):
        dvol = g(day, "methodologies", "s13", "iv", "dvol")
    else:
        m = re.search(r"[\d.]+", str(derivs.get("dvol") or ""))
        dvol = float(m.group(0)) if m else None

    if offline:
        prices, cs = {}, {}
        for sym in ("BTC", "ETH"):
            spot = g(day, "spot", sym.lower())
            if not isnum(spot):
                spot = g(day, "options", "spot") if sym == "BTC" else g(day, "options", "eth", "spot")
            if not isnum(spot):
                spot = opt_raw[sym].get("spot")
            if not (isnum(spot) and spot > 0):
                spot = None
            if sample and spot:
                vals = synth_candles(sym, spot)
                prices[sym] = {"price": spot, "chg": (vals[-1] / vals[-25] - 1) * 100}
                cs[sym] = vals
            else:
                prices[sym] = {"price": spot, "chg": None} if isnum(spot) else None
                cs[sym] = []
    else:
        prices = live_prices()
        cs = {"BTC": candles("BTC"), "ETH": candles("ETH")}

    setups, picks = day_v3(day)
    C = {"sample": sample, "offline": offline, "now": now, "built": built, "today": today,
         "day": day, "day_file": D["day_file"], "portfolio": D["portfolio"], "stats": D["stats"],
         "portfolio_invalid": D.get("portfolio_invalid"), "stats_invalid": D.get("stats_invalid"),
         "methods": D["methods"], "s13ref": load_s13_ref(), "setups": setups, "picks": picks,
         "card": card_, "report_body": body, "report_date": report_date, "lv": lv,
         "brier": brier, "opens": opens, "closed": closed,
         "prices": prices, "candles": {"BTC": cs.get("BTC") or [], "ETH": cs.get("ETH") or []},
         "opt_raw": opt_raw, "derivs": derivs, "macro": load_json("macro.json"),
         "crossasset": load_json("crossasset.json"), "directions": load_json("directions.json"),
         "liqmap": load_json("liqmap.json"), "dvol": dvol,
         "oi": {} if sample else load_json("oi_funding.json"), "ta": {} if sample else load_json("ta_levels.json"),
         "smc": {} if sample else load_json("smc.json"), "smc_bt": {} if sample else load_json("smc_backtest.json"),
         "date": (day or {}).get("date") or today}
    C["ladder"], C["ladder_note"] = build_ladder(day, now, sample)
    # Єдина «ціна зараз» для всієї сторінки: hero, позиції сетапів, опціони, геп CME.
    C["spot"] = {sym: g(prices, sym, "price") for sym in ("BTC", "ETH")}
    for sym in ("BTC", "ETH"):
        if not isnum(C["spot"][sym]) and isnum(g(day, "spot", sym.lower())):
            C["spot"][sym] = g(day, "spot", sym.lower())
    # Запасні блоки зі скриптів беремо ПО КОЖНОМУ блоку: null у денному файлі не ховає свіжі дані скрипта.
    fb, fb_src = fallback_blocks(now) if not sample else ({}, {})
    C["blk"], C["blk_src"] = {}, {}
    for k in ("night_monitor", "skew_index", "cme_gap", "polymarket"):
        v = day.get(k) if day else None
        if v in (None, []) and fb.get(k) not in (None, []):
            C["blk"][k], C["blk_src"][k] = fb[k], fb_src[k]
        else:
            C["blk"][k] = v
    C["fresh"] = freshness(C)

    blocks = [(render_mtop, None, "шапка"), (render_seg, None, "перемикач"), (render_banners, None, "банери"),
              (render_today, "today", "Сьогодні"), (render_levels, "levels", "Рівні"),
              (render_setups, "setups", "Сетапи"),
              (render_methods, "methods", "Методи"), (render_smc, "smc", "Смарт мані"), (render_options, "options", "Опціони"),
              (render_oi, "oi", "OI і фандинг"), (render_night, "night", "Ніч"), (render_cme, "cme", "Геп CME"), (render_pm, "pm", "Polymarket"),
              (render_forecasts, "forecasts", "Прогнози"),
              (render_stats, "stats", "Статистика"), (render_paper, "paper", "500$ → 5M · папір"),
              (render_bg, "bg", "Фон"), (render_footer, None, "підвал"), (render_navlist, None, "список розділів")]
    parts = []
    for fn, sid, title in blocks:
        html_part = guarded(lambda fn=fn: fn(C), title)
        if sid and f'id="{sid}"' not in html_part:
            html_part = section(sid, title, html_part)
        parts.append(html_part)
    nav = guarded(lambda: render_nav(C), "меню")
    return page(C, nav, "\n".join(parts)), D


def main():
    ap = argparse.ArgumentParser(description="Збірка табло v3 (site/index.html)")
    ap.add_argument("--sample", action="store_true", help="прикладові дані з data/desk/_sample (без мережі)")
    ap.add_argument("--offline", action="store_true", help="без запитів до Deribit")
    ap.add_argument("--desk-dir", help="інша тека з денними файлами (для тестів)")
    ap.add_argument("--out", help="куди писати HTML (за замовчуванням site/index.html)")
    args = ap.parse_args()
    out = args.out or os.path.join(ROOT, "site", "index.html")
    os.makedirs(os.path.dirname(os.path.abspath(out)), exist_ok=True)
    html_, D = build(args)
    with open(out, "w", encoding="utf-8") as f:
        f.write(html_)
    mode = "приклад" if args.sample else "реальні дані"
    got = ", ".join(k for k in ("day", "portfolio", "stats", "methods") if D.get(k)) or "немає (заглушки)"
    shown = os.path.relpath(out, ROOT) if os.path.abspath(out).startswith(ROOT) else out
    print(f"{shown} готовий ({os.path.getsize(out)} байт) · {mode} · data/desk: {got}")
    if D.get("skipped"):
        print("пропущено файли: " + ", ".join(D["skipped"]))
    for w in WARNINGS:
        print("попередження: " + w)


if __name__ == "__main__":
    main()
