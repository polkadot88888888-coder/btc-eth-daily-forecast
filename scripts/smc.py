#!/usr/bin/env python3
"""Метод «Смарт мані» механічними правилами на свічках Deribit і Yahoo → data/smc.json (BTC, ETH, NQ, ES).

Без Claude і без ключів: контекст 1W → 1D, зони 1H/4H, вхід на 5m після зняття ліквідності і двох структур,
стоп за екстремумом зняття, ціль — найближча незнята ліквідність. Правила своїми словами і те, що довелось
уточнити під крипту, — research/methodologies/smc.md. Той самий рушій рахує історію і живу статистику,
тому цифри порівнянні. Паперовий облік у R (1R = ризик однієї угоди), угод не відкриває, не фінпорада.

Usage: python3 scripts/smc.py        # ≈15 с, лише публічні API Deribit і Yahoo (NQ, ES — із затримкою 10–15 хв)
"""
import os
import sys
from bisect import insort
from collections import deque
from datetime import datetime, timedelta, timezone

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from desk_common import DATA, cet_offset_h, iso, now_ts, read_json, short_err, write_json  # noqa: E402

OUT = os.path.join(DATA, "smc.json")
BT = os.path.join(DATA, "smc_backtest.json")
M5, M15, H1, H4, D1, W1 = 300, 900, 3600, 14400, 86400, 604800
MON = 345600                       # понеділок 05.01.1970: межа тижневих свічок
P = {                              # базові параметри (v1). Зафіксовані ДО бектесту.
    "need_week": True,             # 1W і 1D мають дивитись в один бік
    "stairs": 2,                   # дві сходинки order flow на 1D
    "week_stairs": 2,              # і на 1W
    "zone_tfs": (H1, H4),          # POI на 4H–1H, вхід на 5m
    "discount": True,              # лонг лише з discount, шорт — з premium
    "structures": 2,               # дві структури в бік HTF
    "min_fta_r": 1.0,              # перша перешкода 15m не ближче 1R
    "min_rr": 1.0,                 # ціль — найближча незнята ліквідність; ближче 1R → без угоди
    "ath_pct": 2.0,                # біля історичного максимуму не торгуємо
    "sessions": True,              # лише Лондон 10–12 і Нью-Йорк; без ланчу, Азії і новин 8:25–8:45 за Нью-Йорком
    "weekend": False,              # вихідні: сесій немає
    "asia": True,                  # фільтр Азії
    "work_h": 24, "order_h": 4, "hold_d": 5,
    "maker": 0.0002, "taker": 0.0007,   # комісія лімітного / ринкового виходу з прослизанням
}


# ─── час: Київ і Нью-Йорк без tzdata ─────────────────────────────────────
def ny_offset_h(ts):
    y = datetime.fromtimestamp(ts, timezone.utc).year
    a = datetime(y, 3, 8, 7, tzinfo=timezone.utc)
    a += timedelta(days=(6 - a.weekday()) % 7)
    z = datetime(y, 11, 1, 6, tzinfo=timezone.utc)
    z += timedelta(days=(6 - z.weekday()) % 7)
    return -4 if a.timestamp() <= ts < z.timestamp() else -5


class Clock:
    """Години сесій: Європа за Києвом стала, американські події — за Нью-Йорком."""

    def __init__(self):
        self.h, self.k, self.n = None, 0, 0

    def at(self, ts):
        if ts // H1 != self.h:
            self.h, self.k, self.n = ts // H1, cet_offset_h(ts) + 1, ny_offset_h(ts)
        return (ts + self.k * H1) % D1 // 60, (ts + self.n * H1) % D1 // 60, (ts + self.k * H1) // D1

    def session(self, ts):
        kyiv, ny, day = self.at(ts)
        if (day + 3) % 7 >= 5:
            return "weekend"
        if 505 <= ny < 525:
            return "news"
        if 480 <= ny < 960:
            return "ny"
        if 600 <= kyiv < 720:
            return "london"
        return "lunch" if 720 <= kyiv < 840 else "asia" if 120 <= kyiv < 540 else "off"


def allowed(ses, p):
    return ses != "weekend" or p["weekend"] if not p["sessions"] else ses in ("london", "ny") or (
        ses == "weekend" and p["weekend"])


def week_off(d1):
    """Тиждень починається з тієї ж години, що й денна свічка (Deribit — 08:00 UTC), інакше він бачить майбутнє."""
    off = d1[-1]["t"] % D1 if d1 else 0
    return MON + off - (D1 if off > D1 // 2 else 0)


def resample(bars, sec, off=0):
    out = []
    for b in bars:
        k = (b["t"] - off) // sec * sec + off
        if out and out[-1]["t"] == k:
            x = out[-1]
            x["h"], x["l"], x["c"] = max(x["h"], b["h"]), min(x["l"], b["l"]), b["c"]
        else:
            out.append({"t": k, "o": b["o"], "h": b["h"], "l": b["l"], "c": b["c"]})
    return out


# ─── структура: фрактали з 3 свічок, злам за закриттям ───────────────────
class Struct:
    def __init__(self, sec):
        self.sec, self.b, self.trend, self.stairs = sec, [], 0, 0
        self.key = self.hi = self.lo = None        # (ціна, індекс)
        self.fh, self.fl, self.event = [], [], None

    def push(self, bar):
        """Додає ЗАКРИТУ свічку. self.event = ('BOS'|'CHoCH', бік, індекс початку імпульсу) або None."""
        b, self.event = self.b, None
        b.append(bar)
        n = len(b) - 1
        if n < 2:
            return
        p = b[n - 1]
        if p["h"] > b[n - 2]["h"] and p["h"] > bar["h"]:
            self.fh.append((p["h"], n - 1))
            if self.hi is None or p["h"] > self.hi[0]:
                self.hi = self.fh[-1]
        if p["l"] < b[n - 2]["l"] and p["l"] < bar["l"]:
            self.fl.append((p["l"], n - 1))
            if self.lo is None or p["l"] < self.lo[0]:
                self.lo = self.fl[-1]
        c = bar["c"]
        if self.trend >= 0 and self.hi and c > self.hi[0]:
            self._brk(1, "BOS", self.hi[1], n)
        elif self.trend <= 0 and self.lo and c < self.lo[0]:
            self._brk(-1, "BOS", self.lo[1], n)
        elif self.trend > 0 and c < self.key[0]:
            self._brk(-1, "CHoCH", self.key[1], n)
        elif self.trend < 0 and c > self.key[0]:
            self._brk(1, "CHoCH", self.key[1], n)

    def _brk(self, d, kind, i0, n):
        rng = range(i0, n + 1)
        o = min(rng, key=lambda i: self.b[i]["l"]) if d > 0 else max(rng, key=lambda i: self.b[i]["h"])
        self.stairs = self.stairs + 1 if self.trend == d else 1
        self.trend, self.key = d, (self.b[o]["l"] if d > 0 else self.b[o]["h"], o)
        self.hi = self.lo = None
        self.event = (kind, d, o)


def zones_from(st, d, o, brk):
    """POI імпульсу [o..brk+1], яких ціна ще НЕ торкалась: FVG і order block. Плюс чи знімав початок ліквідність."""
    b, z, imb = st.b, [], False
    near = lambda x, lo, hi: x["l"] <= hi if d > 0 else x["h"] >= lo  # noqa: E731
    for i in range(max(o, 1), min(brk, len(b) - 2) + 1):
        a, c = b[i - 1], b[i + 1]
        lo, hi = (a["h"], c["l"]) if d > 0 else (c["h"], a["l"])
        if hi > lo:
            imb = True
            if not any(near(x, lo, hi) for x in b[i + 2:]):
                z.append(("FVG", lo, hi))
    if imb:                                        # OB без імбалансу в імпульсі не беремо
        for j in range(o, max(o - 4, -1), -1):
            if (b[j]["c"] - b[j]["o"]) * d < 0:
                lo, hi = b[j]["l"], b[j]["h"]
                rest = [near(x, lo, hi) for x in b[j + 1:]]
                if False in rest and True not in rest[rest.index(False):]:   # вийшли із зони і не повертались
                    z.append(("OB", lo, hi))
                break
    swept, e = False, b[o]
    for pr, i in reversed((st.fl if d > 0 else st.fh)[-40:]):
        if i >= o:
            continue
        if (e["l"] < pr < e["c"]) if d > 0 else (e["h"] > pr > e["c"]):
            swept = True
            break
    return z, swept


class Engine:
    """Один актив. feed(bar5) лише закритими 5m; старші ТФ подаються, коли їхня свічка закрита."""

    def __init__(self, asset, d1, h1, p=None, start=0):
        self.a, self.p, self.start = asset, {**P, **(p or {})}, start
        self.q = {D1: deque(d1), W1: deque(resample(d1, W1, week_off(d1))), H1: deque(h1), H4: deque(resample(h1, H4))}
        self.st = {k: Struct(k) for k in self.q}
        self.m5, self.m15 = Struct(M5), []
        self.pend, self.zones, self.works = [], [], []
        self.pool = {1: [], -1: []}                # незнята ліквідність: [ціна, назва, t]
        self.fta = {1: [], -1: []}                 # перешкоди 15m
        self.f5 = {1: [], -1: []}                  # незняті фрактали 5m: (ціна, індекс)
        self.ath, self.clock, self.day, self.ses = 0.0, Clock(), None, {}
        self.asia, self.order, self.pos = 0, None, None
        self.trades, self.skips, self.fun = [], {}, {}

    # — старші таймфрейми —
    def _htf(self, now):
        for tf in (W1, D1, H4, H1):
            q, st = self.q[tf], self.st[tf]
            while q and q[0]["t"] + tf <= now:
                b = q.popleft()
                st.push(b)
                if tf == D1:
                    self.ath = max(self.ath, b["h"])
                    self._lvl(b["h"], "PDH", 1, b["t"] + tf), self._lvl(b["l"], "PDL", -1, b["t"] + tf)
                if tf == W1:
                    self._lvl(b["h"], "PWH", 1, b["t"] + tf), self._lvl(b["l"], "PWL", -1, b["t"] + tf)
                if tf in (H1, H4):
                    nm, i = "1H" if tf == H1 else "4H", len(st.b) - 2
                    if st.fh and st.fh[-1][1] == i:
                        self._lvl(st.fh[-1][0], f"фрактал {nm}", 1, b["t"])
                    if st.fl and st.fl[-1][1] == i:
                        self._lvl(st.fl[-1][0], f"фрактал {nm}", -1, b["t"])
                if tf in self.p["zone_tfs"]:
                    self._zones(tf, st, b, b["t"] + tf)

    def _warm(self):
        """Прогрів: рівні з історії, які ціна вже зняла до першої 5m-свічки, прибираємо з цілей."""
        h1, d1 = self.st[H1].b, self.st[D1].b
        for side, f, key in ((1, max, "h"), (-1, min, "l")):
            ext = {}
            for src in (d1, h1):
                run, arr = None, []
                for x in reversed(src):
                    run = x[key] if run is None else f(run, x[key])
                    arr.append((x["t"], run))
                ext[id(src)] = arr[::-1]

            def later(t):
                src = h1 if h1 and t >= h1[0]["t"] else d1
                arr = ext[id(src)]
                lo, hi = 0, len(arr)
                while lo < hi:
                    mid = (lo + hi) // 2
                    lo, hi = (mid + 1, hi) if arr[mid][0] < t else (lo, mid)
                return arr[lo][1] if lo < len(arr) else None
            keep = []
            for lv in self.pool[side]:
                x = later(lv[2])
                if x is None or (x <= lv[0] if side > 0 else x >= lv[0]):
                    keep.append(lv)
            self.pool[side] = keep
        clean = []                                 # зони, яких ціна торкалась до першої 5m, уже не свіжі
        for z in self.zones:
            after = [x for x in h1 if x["t"] >= z["t"]]
            if any(x["l"] <= z["hi"] if z["d"] > 0 else x["h"] >= z["lo"] for x in after):
                continue
            for x in after:
                z["ext"] = max(z["ext"], x["h"]) if z["d"] > 0 else min(z["ext"], x["l"])
            clean.append(z)
        self.zones = clean

    def _lvl(self, price, name, side, t):
        insort(self.pool[side], (price, name, t))  # за ціною: зняті рівні лежать з краю

    def _zones(self, tf, st, b, now):
        for d, o, n in [x[1:] for x in self.pend if x[0] == tf]:
            zs, sw = zones_from(st, d, o, n)
            org = st.b[o]["l"] if d > 0 else st.b[o]["h"]
            ext = (max if d > 0 else min)(x["h" if d > 0 else "l"] for x in st.b[o:])
            for kind, lo, hi in zs:
                self.zones.append({"tf": tf, "d": d, "kind": kind, "lo": lo, "hi": hi, "org": org, "ext": ext,
                                   "sweep": sw, "t": now, "fvg": any(k == "FVG" and l0 < hi and lo < h0 and
                                                                     (k, l0, h0) != (kind, lo, hi) for k, l0, h0 in zs)})
        self.pend = [x for x in self.pend if x[0] != tf]
        if st.event:
            self.pend.append((tf, st.event[1], st.event[2], len(st.b) - 1))
        life = 20 * D1 if tf == H1 else 60 * D1
        c = b["c"]
        bad = lambda z: z["tf"] == tf and (now - z["t"] > life or (c < z["lo"] if z["d"] > 0 else c > z["hi"]))  # noqa: E731
        self.zones = [z for z in self.zones if not bad(z)]
        if tf == H1:                               # закриття 1H за протилежним краєм ламає зону в роботі
            broken = lambda q, d: c < q["lo"] if d > 0 else c > q["hi"]  # noqa: E731
            self.works = [w for w in self.works if not broken(w["z"], w["z"]["d"])]
            if self.order and broken(self.order["zone"], self.order["d"]):
                self.order = None
                self._skip("зону зламано до входу", True)

    def bias(self):
        w, d = self.st[W1], self.st[D1]
        if not d.trend or d.stairs < self.p["stairs"]:
            return 0
        return d.trend if not self.p["need_week"] or (w.trend == d.trend and w.stairs >= self.p["week_stairs"]) else 0

    # — 5m —
    def feed(self, b):
        now, p = b["t"] + M5, self.p
        self._htf(b["t"])                          # усе, що закрилось ДО початку цієї свічки
        if not self.m5.b:
            self._warm()
        ses = self.clock.session(b["t"])
        self._sessions(b, ses)
        live = b["t"] >= self.start
        if self.pos:
            self._manage(b, now)
        if self.order:
            self._fill(b, now, ses)
        self.m5.push(b)
        i = len(self.m5.b) - 1
        # перешкоди й фрактали
        up, dn = self.pool[1], self.pool[-1]
        while up and up[0][0] < b["h"]:
            up.pop(0)
        while dn and dn[-1][0] > b["l"]:
            dn.pop()
        swept = {d: [f for f in self.f5[d] if (b["l"] < f[0] if d > 0 else b["h"] > f[0])] for d in (1, -1)}
        for d in (1, -1):
            if swept[d]:
                self.f5[d] = [f for f in self.f5[d] if f not in swept[d]]
            self.f5[d] = [f for f in self.f5[d] if i - f[1] <= 72]
        if self.m5.fl and self.m5.fl[-1][1] == i - 1:
            self.f5[1].append(self.m5.fl[-1])
        if self.m5.fh and self.m5.fh[-1][1] == i - 1:
            self.f5[-1].append(self.m5.fh[-1])
        self._m15(b, now)
        # зони: імпульс продовжується / перший тест
        keep, bias = [], self.bias()
        for z in self.zones:
            d = z["d"]
            if (b["l"] <= z["hi"]) if d > 0 else (b["h"] >= z["lo"]):
                mid = (z["org"] + z["ext"]) / 2
                in_disc = z["hi"] <= mid if d > 0 else z["lo"] >= mid
                if d == bias and (in_disc or not p["discount"]):
                    self.works.append({"z": z, "t": now, "s": 0})
                self._cnt("тест зони", live)
                self._cnt("…за контекстом", live and d == bias)
                self._cnt("…і в discount/premium", live and d == bias and in_disc)
            else:
                z["ext"] = max(z["ext"], b["h"]) if d > 0 else min(z["ext"], b["l"])
                keep.append(z)
        self.zones = keep
        self.works = [w for w in self.works if now - w["t"] <= p["work_h"] * H1 and w["z"]["d"] == bias
                      and self._step(w, b, i, swept, now, ses, live)]

    def _sessions(self, b, ses):
        kyiv, _, day = self.clock.at(b["t"])
        if day != self.day:
            self.day, self.ses, self.asia = day, {}, 0
        nm = "Азія" if 120 <= kyiv < 540 else "Лондон" if 600 <= kyiv < 720 else None
        if ses == "weekend":
            nm = None
        for k in ("Азія", "Лондон"):
            x = self.ses.get(k)
            if x and k != nm and not x.get("done"):
                x["done"] = True
                self._lvl(x["h"], f"максимум: {k}", 1, b["t"]), self._lvl(x["l"], f"мінімум: {k}", -1, b["t"])
                if k == "Азія" and x["h"] > x["l"]:
                    r = x["h"] - x["l"]
                    if abs(x["c"] - x["o"]) >= 0.6 * r:
                        self.asia = 1 if x["c"] > x["o"] else -1
        if nm:
            x = self.ses.setdefault(nm, dict(b))
            x["h"], x["l"], x["c"] = max(x["h"], b["h"]), min(x["l"], b["l"]), b["c"]

    def _m15(self, b, now):
        m = self.m15
        if m and m[-1]["t"] == b["t"] // M15 * M15:
            x = m[-1]
            x["h"], x["l"], x["c"] = max(x["h"], b["h"]), min(x["l"], b["l"]), b["c"]
        else:
            m.append(dict(b, t=b["t"] // M15 * M15))
        for side in (1, -1):                       # закриття тілом за перешкодою / зняття фрактала прибирає її
            self.fta[side] = [f for f in self.fta[side] if now - f[2] < 3 * D1 and
                              ((b["h"] <= f[0] if f[1] == "фрактал 15m" else b["c"] <= f[3]) if side > 0 else
                               (b["l"] >= f[0] if f[1] == "фрактал 15m" else b["c"] >= f[3]))]
        if now % M15 or len(m) < 3:
            return
        x, y, z = m[-3:]
        if y["h"] > x["h"] and y["h"] > z["h"]:
            self.fta[1].append((y["h"], "фрактал 15m", now, 0))
        if y["l"] < x["l"] and y["l"] < z["l"]:
            self.fta[-1].append((y["l"], "фрактал 15m", now, 0))
        if z["h"] < x["l"]:
            self.fta[1].append((z["h"], "FVG 15m", now, x["l"]))
        if z["l"] > x["h"]:
            self.fta[-1].append((z["l"], "FVG 15m", now, x["h"]))
        del m[:-3]

    def _step(self, w, b, i, swept, now, ses, live):
        """Машина станів входу: 0 чекаємо зняття → 1 перша структура → 2 друга → заявка. False = зона відпрацьована."""
        z, d, m = w["z"], w["z"]["d"], self.m5.b
        ex, body = (b["l"], min(b["o"], b["c"])) if d > 0 else (b["h"], max(b["o"], b["c"]))
        beyond = lambda x, y: x > y if d > 0 else x < y  # noqa: E731
        if w["s"] == 0:
            hit = [f for f in swept[d] if beyond(b["c"], f[0])]
            if hit and not beyond(ex, z["hi"] if d > 0 else z["lo"]):
                f = max(hit, key=lambda q: q[1])
                self._cnt("зняття на 5m", live)
                w.update(s=1, sw=ex, isw=i, ref=self._ref(d, f[1], i))
            return True
        if beyond(w["sw"], b["c"]):
            return False                           # закриття за мінімумом зняття: ідея зламана
        if beyond(w["sw"], ex):                    # resweep: відлік структур спочатку
            w.update(s=1, sw=ex, isw=i, ref=self._ref(d, w["isw"], i))
            return True
        if w["s"] == 1:
            if beyond(body, w["ref"]):
                if self.p["structures"] == 1:
                    return self._signal(w, b, i, i, now, ses, live)
                w.update(s=2, i1=i)
                self._cnt("перша структура", live)
            return True
        fr = [f for f in (self.m5.fh if d > 0 else self.m5.fl)[-30:] if f[1] >= w["i1"]]
        if fr:
            top = (max if d > 0 else min)(fr)
            if beyond(body, top[0]):
                return self._signal(w, b, i, top[1], now, ses, live)
        return True

    def _ref(self, d, i0, i):
        """Екстремум, з якого почався рух до нового зняття: за ним і чекаємо першу структуру."""
        q = self.m5.b[i0:i + 1]
        return max(x["h"] for x in q) if d > 0 else min(x["l"] for x in q)

    def _cnt(self, k, ok):
        self.fun[k] = self.fun.get(k, 0) + bool(ok)

    def _skip(self, why, live):
        if live:
            self.skips[why] = self.skips.get(why, 0) + 1
        return False

    def _signal(self, w, b, i, i0, now, ses, live):
        z, d, m, p = w["z"], w["z"]["d"], self.m5.b, self.p
        self._cnt("сигнал: дві структури", live)
        if not live or self.order or self.pos:
            return self._skip("вже є угода", live)
        if not allowed(ses, p):
            return self._skip("не той час сесії", live)
        if p["asia"] and self.asia == -d:
            return self._skip("Азія відкрилась проти", live)
        if b["c"] > self.ath * (1 - p["ath_pct"] / 100):
            return self._skip("біля ATH", live)
        if p["structures"] == 1:
            pull = w["sw"]
        else:
            pull = (min(q["l"] for q in m[i0:i + 1]) if d > 0 else max(q["h"] for q in m[i0:i + 1]))
        top = max(q["h"] for q in m[i0:i + 1]) if d > 0 else min(q["l"] for q in m[i0:i + 1])
        entry, stop = (pull + top) / 2, w["sw"] * (1 - d * 0.0002)
        risk = (entry - stop) * d
        if risk <= 0:
            return False
        ahead = lambda xs: sorted((l for l in xs if (l[0] - entry) * d > 0 and (l[0] - b["c"]) * d > 0),  # noqa: E731
                                  key=lambda l: l[0] * d)
        fta = ahead([f for f in self.fta[d] if f[2] <= w["t"]])     # перешкоди, які залишив рух ДО зони
        if fta and (fta[0][0] - entry) * d < p["min_fta_r"] * risk:
            return self._skip("перешкода ближче 1R", live)
        tg = ahead(self.pool[d])
        if not tg:
            return self._skip("немає цілі", live)
        if (tg[0][0] - entry) * d < p["min_rr"] * risk:
            return self._skip("ціль ближче мінімуму", live)
        self.order = {"asset": self.a, "side": "long" if d > 0 else "short", "d": d, "t_signal": now,
                      "entry": entry, "stop": stop, "tp": tg[0][0], "target": tg[0][1],
                      "rr": (tg[0][0] - entry) * d / risk, "ses": ses,
                      "zone": {"tf": "1H" if z["tf"] == H1 else "4H", "kind": z["kind"], "lo": z["lo"], "hi": z["hi"]},
                      "grade": "A" if z["sweep"] and z["fvg"] else "B" if z["sweep"] or z["fvg"] else "C"}
        return False

    def _fill(self, b, now, ses):
        o, d = self.order, self.order["d"]
        if now - o["t_signal"] > self.p["order_h"] * H1 or ((b["h"] >= o["tp"]) if d > 0 else (b["l"] <= o["tp"])):
            self.order = None
            return self._skip("ціна не дала відкату", True)
        if not allowed(ses, self.p):
            if (b["l"] <= o["stop"]) if d > 0 else (b["h"] >= o["stop"]):
                self.order = None
                return self._skip("стоп пробито до входу", True)
            return None
        if ((b["l"] <= o["entry"]) if d > 0 else (b["h"] >= o["entry"])):
            self.pos, self.order = dict(o, t_in=b["t"]), None
            if (b["l"] <= o["stop"]) if d > 0 else (b["h"] >= o["stop"]):
                self._close(o["stop"], "стоп", now)

    def _manage(self, b, now):
        o, d = self.pos, self.pos["d"]
        if (b["l"] <= o["stop"]) if d > 0 else (b["h"] >= o["stop"]):       # стоп перший, якщо обидва в одній свічці
            self._close(o["stop"] if (b["o"] - o["stop"]) * d > 0 else b["o"], "стоп", now)
        elif (b["h"] >= o["tp"]) if d > 0 else (b["l"] <= o["tp"]):
            self._close(o["tp"], "ціль", now)
        elif now - o["t_in"] > self.p["hold_d"] * D1:
            self._close(b["c"], "час", now)

    def _close(self, px, why, now):
        o, p = self.pos, self.p
        risk = abs(o["entry"] - o["stop"])
        cost = (o["entry"] * p["maker"] + px * (p["maker"] if why == "ціль" else p["taker"])) / risk
        gross = (px - o["entry"]) * o["d"] / risk
        self.trades.append(dict(o, t_out=now, exit=px, why=why, r_gross=gross, r=gross - cost))
        self.pos = None


def summary(ts):
    n = len(ts)
    if not n:
        return {"n": 0}
    r, eq, peak, dd = [t["r"] for t in ts], 0.0, 0.0, 0.0
    for x in r:
        eq += x
        peak = max(peak, eq)
        dd = max(dd, peak - eq)
    w, l = sum(x for x in r if x > 0), -sum(x for x in r if x < 0)
    return {"n": n, "win_pct": round(sum(x > 0 for x in r) / n * 100, 1), "sum_r": round(sum(r), 1),
            "avg_r": round(sum(r) / n, 3), "avg_gross_r": round(sum(t["r_gross"] for t in ts) / n, 3),
            "pf": round(w / l, 2) if l else None, "max_dd_r": round(dd, 1),
            "avg_rr": round(sum(t["rr"] for t in ts) / n, 2)}


# ─── живий прогін ────────────────────────────────────────────────────────
SINCE = 1798243200                 # 2026-12-26 00:00 UTC: з цього моменту рахуємо наживо
WARM_D, H1_D, LIVE_D = 75, 220, 15  # 5m і 1H історія; у рахунок ідуть лише останні 15 днів, решта — прогрів


ASSETS = ("BTC", "ETH", "NQ", "ES")
FUT = {"maker": 0.00001, "taker": 0.00003}      # комісія ф'ючерсів NQ/ES, частка ціни
FUT_DAY = 22 * H1                                # ф'ючерсна доба: 18:00–17:00 за Нью-Йорком, межа 22:00 UTC
# Обидва варіанти зафіксовано 25.12.2026, до першої живої угоди. Міняти чи прибирати заднім числом не можна:
# інакше «живий» рахунок перетвориться на ту саму підгонку, що й перебір історії.
VARIANTS = {"rules": {}, "wide": {"sessions": False, "weekend": True, "need_week": False}}


def load_fut(asset, now):
    """NQ/ES (ф'ючерси CME) з Yahoo: 5m за 60 днів, 1H за 2 роки, 1D за 10 років. Лише закриті свічки."""
    from desk_common import get_json
    lag, out = now - 1200, []                    # котирування із затримкою: останні 20 хв можуть бути неповні
    for iv, rng, sec in (("1d", "10y", D1), ("60m", "730d", H1), ("5m", "60d", M5)):
        d = get_json(f"https://query1.finance.yahoo.com/v8/finance/chart/{asset}=F?interval={iv}&range={rng}", timeout=40)
        d = d["chart"]["result"][0]
        q, seen = d["indicators"]["quote"][0], {}
        for t, o, h, l, c in zip(d["timestamp"], q["open"], q["high"], q["low"], q["close"]):
            if None in (o, h, l, c):
                continue
            t = t // D1 * D1 - D1 + FUT_DAY if sec == D1 else t // sec * sec
            if t + sec <= lag:
                seen[t] = {"t": t, "o": o, "h": h, "l": l, "c": c}
        xs = [seen[t] for t in sorted(seen)]
        if len(xs) < {D1: 2000, H1: 8000, M5: 9000}[sec] or now - xs[-1]["t"] > 5 * D1:
            raise RuntimeError(f"{iv} {asset}: неповні або старі дані ({len(xs)})")
        out.append(xs)
    d1, h1, m5 = out                             # свіжі 1H і 1D складаємо з тих самих 5m: у дні ролу й свят у Yahoo вони інші
    for xs, sec, off in ((h1, H1, 0), (d1, D1, FUT_DAY)):
        cut = (m5[0]["t"] - off) // sec * sec + off + sec
        # доба чи година, що ще триває, лишається: рушій бере старшу свічку лише після її закриття
        xs[:] = [b for b in xs if b["t"] < cut] + [b for b in resample(m5, sec, off) if b["t"] >= cut]
    return d1, h1, m5


def load(asset, now):
    """1D за всю історію, 1H за H1_D днів, 5m за WARM_D днів. Лише закриті свічки, без дублів."""
    if asset in ("NQ", "ES"):
        return load_fut(asset, now)
    from ta_levels import fetch

    def series(res, sec, days, step):
        seen, end, left = {}, now * 1000, days
        while left > 0:
            for b in fetch(asset, res, min(step, left), end):
                if b["t"] + sec <= now:
                    seen[b["t"]] = b
            end, left = end - step * D1 * 1000, left - step
        return [seen[t] for t in sorted(seen)]
    m5 = series("5", M5, WARM_D, 16)
    if len(m5) < WARM_D * 288 * 0.98 or now - m5[-1]["t"] > 1800:
        raise RuntimeError(f"5m {asset}: неповні дані ({len(m5)} свічок)")
    d1, h1 = series("1D", D1, 3000, 3000), series("60", H1, H1_D, 200)
    for name, xs, sec in (("5m", m5, M5), ("1H", h1, H1), ("1D", d1, D1)):
        gap = max((y["t"] - x["t"] for x, y in zip(xs, xs[1:])), default=0)
        if not xs or now - xs[-1]["t"] > 2 * sec + 1800 or gap > max(3 * sec, 7200):
            raise RuntimeError(f"{name} {asset}: діра або старі дані (розрив {gap // 60} хв)")
    return d1, h1, m5


def tf_view(st):
    return {"trend": st.trend, "stairs": st.stairs, "key": st.key[0] if st.key else None}


def state(e, now):
    """Знімок для табло: контекст, зони в бік контексту, що вже зроблено в зоні, заявка, позиція."""
    last, bias = e.m5.b[-1]["c"], e.bias()
    zs = []
    for z in e.zones:
        mid = (z["org"] + z["ext"]) / 2
        edge = z["hi"] if z["d"] > 0 else z["lo"]
        ok = not e.p["discount"] or (z["hi"] <= mid if z["d"] > 0 else z["lo"] >= mid)
        if z["d"] == bias and ok and abs(edge / last - 1) < 0.15:
            zs.append({"tf": "1H" if z["tf"] == H1 else "4H", "kind": z["kind"], "lo": z["lo"], "hi": z["hi"],
                       "dist_pct": round((edge / last - 1) * 100, 2)})
    zs.sort(key=lambda z: abs(z["dist_pct"]))
    keys = ("side", "entry", "stop", "tp", "target", "rr", "grade", "zone")
    pick = lambda o, *more: {k: o[k] for k in keys + more} if o else None  # noqa: E731
    order, pos = pick(e.order, "t_signal"), pick(e.pos, "t_signal", "t_in")
    for o, k in ((order, "t_signal"), (pos, "t_in")):
        if o:
            o["at"] = iso(o[k])
    if pos:
        pos["now_r"] = round((last - pos["entry"]) * e.pos["d"] / abs(pos["entry"] - pos["stop"]), 2)
    return {"price": last, "week": tf_view(e.st[W1]), "day": tf_view(e.st[D1]), "h4": tf_view(e.st[H4]),
            "h1": tf_view(e.st[H1]), "bias": bias, "ath": e.ath, "near_ath": last > e.ath * (1 - e.p["ath_pct"] / 100),
            "session": e.clock.session(now), "asia": e.asia, "zones": zs[:3], "zones_n": len(zs),
            "work": max((w["s"] + 1 for w in e.works), default=0), "order": order, "position": pos}


def merge(old, new):
    """Закриті угоди лише додаємо: перерахунок історії не може змінити чи прибрати вже записану."""
    seen = {(t["asset"], t["t_signal"]) for t in old}
    until = {}
    for t in old:
        until[t["asset"]] = max(until.get(t["asset"], 0), t["t_out"])
    add = [t for t in new if (t["asset"], t["t_signal"]) not in seen and t["t_in"] >= until.get(t["asset"], 0)]
    return sorted(old + add, key=lambda t: t["t_out"])


def main():
    now = now_ts() // M5 * M5
    prev = read_json(OUT)
    if prev is None and os.path.exists(OUT):
        raise SystemExit("data/smc.json не читається: не перезаписую, щоб не втратити угоди")
    prev = prev or {}
    prev_a, trades, assets, errors = prev.get("assets") or {}, prev.get("trades") or [], {}, []
    for a in ASSETS:
        try:
            d1, h1, m5 = load(a, now)
            for v, p in VARIANTS.items():
                e = Engine(a, d1, h1, {**p, **(FUT if a in ("NQ", "ES") else {})}, start=max(SINCE, m5[-1]["t"] - LIVE_D * D1))
                for b in m5:
                    e.feed(b)
                new = [dict({k: x for k, x in t.items() if k != "d"}, v=v) for t in e.trades]
                trades = [t for t in trades if t["v"] != v] + merge([t for t in trades if t["v"] == v], new)
                if v == "rules":
                    assets[a] = state(e, now)
        except Exception as x:  # noqa: BLE001 — один актив не має валити другий
            errors.append(f"{a}: {short_err(x)}")
            if prev_a.get(a):
                assets[a] = dict(prev_a[a], stale=True)
    if not assets:
        raise SystemExit("; ".join(errors))
    trades.sort(key=lambda t: t["t_out"])
    live = {v: {"all": summary([t for t in trades if t["v"] == v]),
                **{a: summary([t for t in trades if t["v"] == v and t["asset"] == a]) for a in ASSETS}} for v in VARIANTS}
    write_json(OUT, {"updated": iso(now), "since": iso(SINCE), "errors": errors, "assets": assets, "live": live, "trades": trades})
    for a, x in assets.items():
        print(a, {k: x[k] for k in ("price", "bias", "week", "day", "zones_n", "work", "session")})
    print("угод наживо:", len(trades), "; ".join(errors))


if __name__ == "__main__":
    main()
