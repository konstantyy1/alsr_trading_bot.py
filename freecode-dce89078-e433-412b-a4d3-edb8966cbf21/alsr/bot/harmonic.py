"""Harmonic & Chart Patterns (ZigZag) on M5 - port of the TradingView indicator.

Source: "Harmonic & Chart Patterns [AI-AlgoCode]" (© EA Quantum Lab, Pine v6).
The ZigZag (Depth 5, no minimum swing), the 38 pattern rules with their Fibonacci
ratio windows and the trade plan are copied 1:1 from that script, so a pattern the
indicator marks as confirmed is confirmed here on the same bar. The only difference
is the candle feed: the bot uses the Yahoo M5 candles it already loads, not
TradingView's.

Confirmed patterns only. The indicator also draws a dashed "forming" pattern that is
recalculated on the last bar and can change or disappear - it repaints, so it is never
sent here.

When a pattern is "confirmed": on the bar where the NEXT ZigZag swing appears. From
that moment point D is fixed and never moves. Every scan replays the ZigZag over the
closed M5 candles and looks at confirmation events of the last few bars only, so a
stale pattern is never sent late. Each alert is claimed in the `messages` table by
(pattern, D bar time): a restart or a re-scan cannot send it twice.

These alerts are NOT ALSR setups: they do not open a journal trade, do not spend a
daily signal slot and do not change /stats.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone

import notify
from markettime import warsaw_str

PIP = 0.0001
DEPTH = 5                      # indicator input "Depth"
DEV_PCT = 0.0                  # indicator input "Minimum swing, %"
MAX_PIVOTS = 60

# Trade plan inputs of the indicator.
SL_K, TP1_K, TP2_K = 0.13, 0.382, 0.618        # harmonic: x AD from point D
CSL_K, CTP1_K, CTP2_K = 0.5, 1.0, 1.618        # chart patterns: x height

# How many closed M5 bars back a confirmation event is still worth an alert.
MAX_AGE_BARS = 3
MIN_BARS = 120                 # fewer closed M5 candles than this - nothing to judge
MIN_PIVOTS = 12                # the indicator needs 12 swings (D + 11) to confirm

NAMES = [
    "Bear Bat", "Bear ALT Bat", "Bear Butterfly", "Bear Crab", "Bear Gartley", "Bear Deep Crab",
    "Bear Shark", "Bear AB=CD", "Bear ALT AB=CD", "Bear 5-0", "Bear Three Drives",
    "Bull Bat", "Bull ALT Bat", "Bull Butterfly", "Bull Crab", "Bull Gartley", "Bull Deep Crab",
    "Bull Shark", "Bull AB=CD", "Bull ALT AB=CD", "Bull 5-0", "Bull Three Drives",
    "Double Top", "Double Bottom", "Head & Shoulders", "Inv. Head & Shoulders", "Triple Top", "Triple Bottom",
    "Rising Wedge", "Bull Rising Wedge", "Bear Expanding Triangle", "Bull Expanding Triangle",
    "Bull Pennant", "Bear Pennant", "Bull Falling Wedge", "Bear Rising Wedge", "Bull Flag", "Bear Flag",
]

# Harmonic ratio windows: (XB0, XB1, AC0, AC1, BD0, BD1, XD0, XD1), exactly as in the
# indicator's generated ratios block. Shark, AB=CD, 5-0 and Three Drives have their
# own rules below.
RATIOS = {
    0:  (0.382, 0.70,  0.382, 1.886, 0.618, 2.618, 0.3,   1.8),    # Bear Bat
    1:  (0.182, 0.50,  0.282, 0.986, 1.0,   3.168, 1.0,   3.0),    # Bear ALT Bat
    2:  (0.3,   0.786, 0.182, 0.986, 1.0,   2.24,  1.0,   2.41),   # Bear Butterfly
    3:  (0.282, 0.818, 0.482, 0.986, 1.618, 3.618, 1.118, 3.618),  # Bear Crab
    4:  (0.382, 0.618, 0.382, 0.886, 2.618, 3.618, 1.618, 2.618),  # Bear Gartley
    5:  (0.282, 0.818, 0.282, 0.886, 1.618, 3.618, 0.618, 2.618),  # Bear Deep Crab
    11: (0.282, 0.70,  0.282, 1.886, 0.618, 2.618, 0.5,   2.5),    # Bull Bat
    12: (0.182, 0.50,  0.282, 1.386, 0.618, 2.018, 0.2,   2.5),    # Bull ALT Bat
    13: (0.382, 0.70,  0.282, 1.886, 1.0,   2.018, 0.2,   3.5),    # Bull Butterfly
    14: (0.482, 0.80,  0.282, 2.886, 1.5,   2.5,   0.2,   2.5),    # Bull Crab
    15: (0.182, 0.50,  0.282, 2.286, 1.2,   2.7,   0.2,   2.5),    # Bull Gartley
    16: (0.382, 0.70,  0.282, 1.286, 1.5,   3.7,   0.6,   2.5),    # Bull Deep Crab
}

# Points per pattern (the indicator's ptsOf).
_POINTS = {
    7: 4, 8: 4, 18: 4, 19: 4,
    9: 6, 20: 6,
    24: 7, 25: 7, 26: 7, 27: 7,
    28: 9, 29: 9, 30: 9, 31: 9,
    32: 8, 33: 8, 34: 8, 35: 8, 36: 8, 37: 8,
}


def direction(pid: int) -> int:
    """+1 for a bullish pattern, -1 for a bearish one (the indicator's dirOf)."""
    if pid <= 10:
        return -1
    if pid <= 21:
        return 1
    if pid in (22, 24, 26, 28, 30, 33, 35, 37):
        return -1
    return 1


def points(pid: int) -> int:
    return _POINTS.get(pid, 5)


def _in_r(bear: bool, a: float, b: float, mn: float, mx: float, d: float) -> bool:
    """The indicator's inR(): is `d` inside the [mn, mx] ratio window from a to b."""
    if bear:
        return (a - b) * mx + b > d > (a - b) * mn + b
    return b - (b - a) * mn > d > b - (b - a) * mx


def _shark(p: list[float], bear: bool) -> bool:
    p0, p1, p2, p3, p4 = p[:5]
    ac0, ac1, bd0, bd1, xd0, xd1 = 1.0, 3.618, 1.0, 3.24, 0.886, 2.13
    if bear:
        return (_in_r(False, p3, p2, ac0, ac1, p1) and _in_r(True, p2, p1, bd0, bd1, p0)
                and _in_r(True, p4, p3, xd0, xd1, p0) and p4 > p3 and p4 > p2)
    return (_in_r(True, p3, p2, ac0, ac1, p1) and _in_r(False, p2, p1, bd0, bd1, p0)
            and _in_r(False, p4, p3, xd0, xd1, p0) and p4 < p3 and p4 < p2)


def _five_o(p: list[float], bear: bool) -> bool:
    p0, p1, p2, p3, p4, p5 = p[:6]
    ac0, ac1, bd0, bd1, ce0, ce1 = 1.0, 3.618, 1.0, 3.24, 0.886, 2.13
    if bear:
        return (_in_r(True, p4, p3, ac0, ac1, p2) and _in_r(False, p3, p2, bd0, bd1, p1)
                and _in_r(True, p2, p1, ce0, ce1, p0) and p5 < p4 and p5 < p3)
    return (_in_r(False, p4, p3, ac0, ac1, p2) and _in_r(True, p3, p2, bd0, bd1, p1)
            and _in_r(False, p2, p1, ce0, ce1, p0) and p5 > p4 and p5 > p3)


def _chart(p: list[float], pid: int, c0: float) -> bool:
    """The 16 chart patterns (Double Top/Bottom ... Flags). p[0] = D, c0 = D bar close."""
    p1, p2, p3, p4 = p[1], p[2], p[3], p[4]
    if pid == 22:      # Double Top
        return (p3 - p4) / 2 > p3 - p2 and _in_r(True, p3, p2, 0.8, 1.2, p1) and p4 < p2 and p2 < p1 and c0 < p2
    if pid == 23:      # Double Bottom
        return (p4 - p3) / 2 > p2 - p3 and _in_r(False, p3, p2, 0.8, 1.2, p1) and p4 > p2 and p2 > p1 and c0 > p2
    if pid == 24:      # Head & Shoulders
        p5, p6 = p[5], p[6]
        return ((p5 - p6) / 2 > p5 - p4 and p1 < p3 and _in_r(True, p5, p4, 1.2, 2.5, p3)
                and _in_r(False, p4, p3, 0.8, 1.2, p2) and c0 < p2)
    if pid == 25:      # Inverse Head & Shoulders
        p5, p6 = p[5], p[6]
        return ((p6 - p5) / 2 > p4 - p5 and p1 > p3 and _in_r(False, p5, p4, 1.2, 2.5, p3)
                and _in_r(True, p4, p3, 0.8, 1.2, p2) and c0 > p2)
    if pid == 26:      # Triple Top
        p5, p6 = p[5], p[6]
        return ((p5 - p6) / 1.5 > p5 - p4 and p1 < p3 and _in_r(True, p5, p4, 0.8, 1.2, p3)
                and _in_r(False, p4, p3, 0.8, 1.2, p2) and c0 < p2)
    if pid == 27:      # Triple Bottom
        p5, p6 = p[5], p[6]
        return ((p6 - p5) / 1.5 > p4 - p5 and p1 > p3 and _in_r(False, p5, p4, 0.8, 1.2, p3)
                and _in_r(True, p4, p3, 0.8, 1.2, p2) and c0 > p2)
    if pid == 28:      # Rising Wedge (bearish)
        p5, p6, p7, p8 = p[5], p[6], p[7], p[8]
        return (p8 < p6 < p4 < p2 and p7 < p5 < p3 < p1
                and p7 - p6 > p5 - p4 > p3 - p2 and c0 < p2)
    if pid == 29:      # Bull Rising Wedge
        p5, p6, p7, p8 = p[5], p[6], p[7], p[8]
        return (p8 > p6 > p4 > p2 and p7 > p5 > p3 > p1
                and p6 - p7 > p4 - p5 > p2 - p3 and c0 > p2)
    if pid == 30:      # Bear Expanding Triangle
        p5, p6, p7, p8 = p[5], p[6], p[7], p[8]
        return (p8 < p6 < p4 < p2 and p7 < p5 < p3 < p1
                and p7 - p6 < p5 - p4 < p3 - p2 and c0 < p2)
    if pid == 31:      # Bull Expanding Triangle
        p5, p6, p7, p8 = p[5], p[6], p[7], p[8]
        return (p8 > p6 > p4 > p2 and p7 > p5 > p3 > p1
                and p6 - p7 < p4 - p5 < p2 - p3 and c0 > p2)
    if pid == 32:      # Bull Pennant
        p5, p6, p7 = p[5], p[6], p[7]
        return ((p6 - p7) / 1.2 > p6 - p5 and p6 > p4 and p4 > p2 and p5 < p3 and p3 < p1 and c0 > p2)
    if pid == 33:      # Bear Pennant
        p5, p6, p7 = p[5], p[6], p[7]
        return ((p7 - p6) / 1.2 > p5 - p6 and p6 < p4 and p4 < p2 and p5 > p3 and p3 > p1 and c0 < p2)
    if pid == 34:      # Bull Falling Wedge
        p5, p6, p7 = p[5], p[6], p[7]
        return ((p6 - p7) / 1.2 > p6 - p5 and p6 > p5 and p2 > p5 and p6 > p4 and p4 > p2
                and p5 > p3 and p3 > p1 and (p6 - p5) / 1.7 > p2 - p1 and c0 > p2)
    if pid == 35:      # Bear Rising Wedge (continuation)
        p5, p6, p7 = p[5], p[6], p[7]
        return ((p7 - p6) / 1.2 > p5 - p6 and p6 < p5 and p2 < p5 and p6 < p4 and p4 < p2
                and p5 < p3 and p3 < p1 and (p5 - p6) / 1.7 > p1 - p2 and c0 < p2)
    if pid == 36:      # Bull Flag
        p5, p6, p7 = p[5], p[6], p[7]
        return ((p6 - p7) / 1.2 > p6 - p5 and p6 > p5 and p2 > p5 and p6 > p4 and p4 > p2
                and p5 > p3 and p3 > p1 and (p6 - p5) * 0.8 < p2 - p1 < (p6 - p5) * 1.2 and c0 > p2)
    if pid == 37:      # Bear Flag
        p5, p6, p7 = p[5], p[6], p[7]
        return ((p7 - p6) / 1.2 > p5 - p6 and p6 < p5 and p2 < p5 and p6 < p4 and p4 < p2
                and p5 < p3 and p3 < p1 and (p5 - p6) * 0.8 < p1 - p2 < (p5 - p6) * 1.2 and c0 < p2)
    return False


def check(pid: int, p: list[float], c0: float) -> bool:
    """Does pattern `pid` match the swings p (p[0] = point D, p[1] = C, ...)?"""
    if pid in RATIOS:
        xb0, xb1, ac0, ac1, bd0, bd1, xd0, xd1 = RATIOS[pid]
        bear = pid <= 10
        return (_in_r(bear, p[4], p[3], xb0, xb1, p[2])
                and _in_r(bear, p[2], p[3], ac0, ac1, p[1])
                and _in_r(bear, p[2], p[1], bd0, bd1, p[0])
                and _in_r(bear, p[4], p[3], xd0, xd1, p[0]))
    if pid in (6, 17):
        return _shark(p, pid == 6)
    if pid in (7, 8, 18, 19):          # AB=CD (AC 0.382-0.886; BD alt window for Bear ALT)
        bear = pid in (7, 8)
        bd0, bd1 = (1.27, 1.618) if pid == 8 else (1.13, 2.618)
        return _in_r(bear, p[2], p[3], 0.382, 0.886, p[1]) and _in_r(bear, p[2], p[1], bd0, bd1, p[0])
    if pid in (9, 20):
        return _five_o(p, pid == 9)
    if pid in (10, 21):                # Three Drives (CE uses the BD window)
        bear = pid == 10
        ac0, ac1, ce0, ce1 = (1.0, 2.5, 1.5, 3.5) if bear else (1.0, 1.5, 1.5, 2.5)
        return _in_r(bear, p[4], p[3], ac0, ac1, p[2]) and _in_r(bear, p[2], p[1], ce0, ce1, p[0])
    return _chart(p, pid, c0)


def detect(q: list[float], c0: float, enabled: set[int] | None = None) -> list[int]:
    """All matching patterns for the swings q, in registry order (first = the one drawn)."""
    return [pid for pid in range(38) if (enabled is None or pid in enabled) and check(pid, q, c0)]


def plan_levels(pid: int, q: list[float]) -> tuple[float, float, float, float] | None:
    """Entry, stop, TP1, TP2 exactly as the indicator's planLevels()."""
    d = direction(pid)
    if pid <= 21:
        ad = abs(q[3] - q[0])
        if ad <= 0:
            return None
        e = q[0]
        return (e, e - d * SL_K * ad, e + d * TP1_K * ad, e + d * TP2_K * ad)
    h = abs(q[1] - q[2])
    if h <= 0:
        return None
    e = q[2]
    return (e, e - d * CSL_K * h, e + d * CTP1_K * h, e + d * CTP2_K * h)


# --------------------------------------------------------------------------- ZigZag
@dataclass
class Pivot:
    price: float
    bar: int        # index in the candle list
    close: float    # close of the pivot bar


@dataclass
class Event:
    bar: int            # the bar on which the pattern was confirmed
    at: int             # that bar's open time (unix seconds)
    pid: int
    name: str
    side: str           # BUY | SELL
    kind: str           # harmonic | chart
    entry: float
    stop: float
    tp1: float
    tp2: float
    d_price: float
    d_time: int         # D bar open time (unix seconds)
    d_bar: int
    hits: list[int]
    price: float        # close of the confirming bar


def zigzag(candles, depth: int = DEPTH, dev_pct: float = DEV_PCT):
    """Replay the indicator's ZigZag bar by bar over closed candles.

    Yields (bar_index, pivots) for every bar where a new swing appeared (`added` in
    the Pine code), pivots newest first. Same rules as the script: in a rising swing
    only a higher high moves the pivot, in a falling one only a lower low, and a bar
    that made the pivot high cannot also make the pivot low.
    """
    highs = [float(c.h) for c in candles]
    lows = [float(c.l) for c in candles]
    closes = [float(c.c) for c in candles]
    pivots: list[Pivot] = []
    zdir = 0
    events: list[tuple[int, list[Pivot]]] = []
    for i in range(len(candles)):
        lo_i = max(0, i - depth + 1)
        # ta.highestbars(high, depth) == 0 / ta.lowestbars(low, depth) == 0
        is_hi = highs[i] >= max(highs[lo_i:i + 1])
        is_lo = lows[i] <= min(lows[lo_i:i + 1])
        added = False
        if is_hi:
            if zdir == 1:
                if highs[i] > pivots[0].price:
                    pivots[0] = Pivot(highs[i], i, closes[i])
            elif not pivots or abs(highs[i] - pivots[0].price) >= pivots[0].price * dev_pct / 100:
                pivots.insert(0, Pivot(highs[i], i, closes[i]))
                zdir = 1
                added = True
        if is_lo:
            if zdir == -1:
                if lows[i] < pivots[0].price:
                    pivots[0] = Pivot(lows[i], i, closes[i])
            elif not pivots or pivots[0].bar != i:
                if not pivots or abs(pivots[0].price - lows[i]) >= pivots[0].price * dev_pct / 100:
                    pivots.insert(0, Pivot(lows[i], i, closes[i]))
                    zdir = -1
                    added = True
        if len(pivots) > MAX_PIVOTS:
            pivots.pop()
        if added:
            events.append((i, list(pivots)))
    return events


def scan_confirmed(candles, depth: int = DEPTH) -> list[Event]:
    """Every confirmed pattern in the candle list, oldest first."""
    out: list[Event] = []
    for i, pivots in zigzag(candles, depth=depth):
        if len(pivots) < MIN_PIVOTS:
            continue
        q = [p.price for p in pivots[1:12]]
        hits = detect(q, pivots[1].close)
        if not hits:
            continue
        pid = hits[0]
        lv = plan_levels(pid, q)
        if lv is None:
            continue
        d = pivots[1]
        out.append(Event(
            bar=i, at=int(candles[i].t), pid=pid, name=NAMES[pid],
            side="BUY" if direction(pid) > 0 else "SELL",
            kind="harmonic" if pid <= 21 else "chart",
            entry=lv[0], stop=lv[1], tp1=lv[2], tp2=lv[3],
            d_price=d.price, d_time=int(candles[d.bar].t), d_bar=d.bar,
            hits=hits, price=float(candles[i].c),
        ))
    return out


# --------------------------------------------------------------------------- alerts
def _utc(ts: int) -> datetime:
    return datetime.fromtimestamp(int(ts), tz=timezone.utc)


def format_alert(ev: Event, symbol: str, risk, price_now: float | None = None) -> str:
    """The Telegram card for one confirmed pattern (HTML, like the ALSR cards)."""
    pair = notify._pair(symbol)
    side = "🟢 BUY" if ev.side == "BUY" else "🔴 SELL"
    kind = "гармоніка" if ev.kind == "harmonic" else "графічна фігура"
    risk_pips = abs(ev.entry - ev.stop) / PIP
    r1 = abs(ev.tp1 - ev.entry) / PIP / risk_pips if risk_pips > 0 else 0.0
    r2 = abs(ev.tp2 - ev.entry) / PIP / risk_pips if risk_pips > 0 else 0.0
    amount = float(risk.account_equity) * float(risk.risk_percent) / 100.0
    lots = amount / (risk_pips * 10.0) if risk_pips > 0 else 0.0
    lines = [
        f"<b>{notify._esc(pair)} · M5 · індикатор Harmonic</b>",
        f"{side} — <b>{notify._esc(ev.name)}</b> ({kind}, підтверджена)",
        "",
        f"<b>Вхід {notify._f5(ev.entry)}</b>" + (f" · ціна зараз {notify._f5(price_now)}"
                                                 if price_now else ""),
        f"Стоп <b>{notify._f5(ev.stop)}</b> (−{risk_pips:.1f} pips)",
        f"TP1 {notify._f5(ev.tp1)} (+{r1:.1f}R) · TP2 {notify._f5(ev.tp2)} (+{r2:.1f}R)",
        "",
        f"Ризик {float(risk.risk_percent):g}% = {amount:.2f} USD → ≈{lots:.2f} лота "
        f"(10 USD/pip за лот)",
        f"D {notify._f5(ev.d_price)} · {warsaw_str(_utc(ev.d_time))} за Варшавою · "
        f"підтверджено {warsaw_str(_utc(ev.at))}",
        "",
        "<i>Це сигнал індикатора, а не сетап ALSR: у журнал, ліміти й статистику бота "
        "не входить.</i>",
    ]
    return "\n".join(lines)


def alert_key(symbol: str, ev: Event) -> str:
    """One alert per pattern and fixed point D."""
    return f"harmonic:{str(symbol).upper()}:{ev.pid}:{ev.d_time}"


def live_still_valid(ev: Event, live) -> bool:
    """Is a pattern confirmed by the FORMING candle still valid right now?

    The indicator confirms a pattern on the bar where the next ZigZag swing appears,
    and that can happen inside an M5 candle - waiting for its close costs up to five
    minutes. So the forming candle is evaluated too, under one rule per direction.

    Bullish (BUY, point D is a low): the confirming bar adds a new 5-bar HIGH pivot.
    The ZigZag checks the high before the low and refuses to take both from one bar,
    a high only grows during the candle, and D is a closed bar's low - so nothing the
    candle does afterwards can take this confirmation back. Always valid.

    Bearish (SELL, point D is a high): the confirming bar adds a new 5-bar LOW pivot
    while the previous swing was up to D. If the same candle then climbs back above
    D, the close replay updates the high pivot to this bar instead, no low pivot is
    added, and the confirmation disappears. So a bearish live confirmation is sent
    only while the candle's high is still at or below D.
    """
    eps = 1e-6
    if ev.side == "BUY":
        return True
    return float(live.h) <= ev.d_price + eps


def notify_confirmed(store, symbol: str, snap, now, risk, *, send: bool = True,
                     sender=None, depth: int = DEPTH) -> list[str]:
    """Send a card for every pattern confirmed recently, including on the live candle.

    Closed M5 candles come first; the still-forming candle is appended as a
    provisional bar so a confirmation is reported on the next scan instead of after
    the candle closes. Such a live confirmation is reported only while price has not
    gone back past D (see live_still_valid). The alert key is (pattern, D bar time),
    so the live alert and the later closed-candle replay of the same pattern is one
    message, never two.

    `sender(key, kind, text)` is the bot's delivery guard (claim + send + outbox);
    without it (or with send=False) nothing is sent and the summaries are returned,
    which is what the tests and a dry run use.
    """
    raw = list(snap.candles.get("M5") or [])
    live = raw[-1] if raw and not getattr(raw[-1], "complete", True) else None
    closed = [c for c in raw if getattr(c, "complete", True)]
    if len(closed) < MIN_BARS:
        return []
    bars = closed + ([live] if live is not None else [])
    events = scan_confirmed(bars, depth=depth)
    last = len(bars) - 1
    fresh = [e for e in events if 0 <= last - e.bar <= MAX_AGE_BARS]
    if live is not None:
        fresh = [e for e in fresh if e.bar != last or live_still_valid(e, live)]
    if not fresh:
        return []
    quote = getattr(snap, "quote", None)
    price_now = float(quote.mid) if quote is not None else float(bars[-1].c)
    notes: list[str] = []
    for ev in fresh:
        summary = (f"Гармоніка: {ev.name} ({ev.side}), вхід {ev.entry:.5f}, "
                   f"стоп {ev.stop:.5f}, D {ev.d_price:.5f}")
        if not send or sender is None:
            notes.append(summary)
            continue
        text = format_alert(ev, symbol, risk, price_now)
        try:
            outcome, err = sender(alert_key(symbol, ev), "harmonic", text)
        except Exception as exc:  # noqa: BLE001 - one alert must not break the scan
            outcome, err = "error", str(exc)
        if outcome == "sent":
            store.log("info", "harmonic", summary)
            notes.append(summary)
        elif outcome == "error":
            store.log("error", "harmonic", f"{summary}: {err}")
    return notes
