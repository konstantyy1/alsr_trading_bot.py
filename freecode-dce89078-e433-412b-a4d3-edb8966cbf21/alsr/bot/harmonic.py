"""Harmonic & Chart Patterns (ZigZag) on M5 - port of the TradingView indicator.

Source: "Harmonic & Chart Patterns [AI-AlgoCode]" (© EA Quantum Lab, Pine v6).
The ZigZag (Depth 5, no minimum swing) and the 38 pattern rules with their Fibonacci
ratio windows are copied 1:1 from that script, so a pattern the indicator marks as
confirmed is confirmed here on the same bar. The only difference in detection is the
candle feed: the bot uses the Yahoo M5 candles it already loads, not TradingView's.
The Telegram card does NOT show the indicator's own trade plan (limit at D, 0.13*AD
stop) - it shows the bot's plan from trade_plan() below, which backtests positive
after spread where the indicator plan lost (see MIN_STOP_PIPS / TP1_R).

Confirmed patterns only. The indicator also draws a dashed "forming" pattern that is
recalculated on the last bar and can change or disappear - it repaints, so it is never
sent here.

When a pattern is "confirmed": on the bar where the NEXT ZigZag swing appears. From
that moment point D is fixed and never moves. Every scan replays the ZigZag over the
CLOSED M5 candles only and looks at confirmation events of the last few bars, so a
stale pattern is never sent late and a forming candle can never produce a card that
later disappears. Each alert is claimed in the `messages` table by
(pattern, D bar time): a restart or a re-scan cannot send it twice.

Since 2.8.28 the bot also TRACKS each confirmed pattern like an ALSR trade: the trade
is stored in `harmonic_trades`, only one open trade per pair at a time (a new pattern
is skipped while one is open), and the bot sends updates on TP1 (close half, stop to
break-even) and on the close (stop / break-even / 48 hours). These trades are still
NOT ALSR setups: they spend no daily signal slot, block no ALSR entry, and are counted
only in their own block of /stats and the dashboard (see summary()).
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta, timezone

import notify
from markettime import warsaw_str

PIP = 0.0001
DEPTH = 5                      # indicator input "Depth"
DEV_PCT = 0.0                  # indicator input "Minimum swing, %"
MAX_PIVOTS = 60

# Trade plan inputs of the indicator.
SL_K, TP1_K, TP2_K = 0.13, 0.382, 0.618        # harmonic: x AD from point D
CSL_K, CTP1_K, CTP2_K = 0.5, 1.0, 1.618        # chart patterns: x height

# Bot trade plan for a confirmed pattern (the indicator's own planLevels stays in
# Event.entry/stop/tp1/tp2, the card shows THIS plan instead). Backtest on 60 days
# of Yahoo M5 (EUR/USD + GBP/USD, H4/H1 trend filter, spread 1.2 pips per trade):
# the indicator plan (limit at D, stop 0.13*AD = 1-3 pips, TP 0.382/0.618*AD) lost
# after spread in every slice, because 1.2 pips cost 0.4-0.9R of a 1.4-pip stop.
# This plan was positive in all four slices (avg +0.11..+0.23R per signal):
#   * enter at market at the confirmation price (no limit order at D);
#   * stop = max(indicator stop, MIN_STOP_PIPS) from the entry, so the spread is
#     about 0.2R, not 0.9R;
#   * TP1 = 1.5R: close half, move the stop to break-even;
#   * the other half runs to the break-even stop or RUNNER_HOURS, then close.
# Caveat from the same backtest: the 60-day window was a falling market (EUR/USD
# -5.8%, GBP/USD -3.6%), so the edge came mostly from SELL signals and the long
# runners; BUY signals lost in that sample. Trend-following, not a guarantee.
MIN_STOP_PIPS = 6.0
TP1_R = 1.5
# Take-profit ladder (2.9.3). TP1 stays the backtested 1.5R (close half, stop to
# break-even). TP2/TP3 are structural targets with R floors, so they are never
# inside noise or behind TP1:
#   * geometry target: harmonic 0.618*AD from D (indicator TP2), chart 1.618*height;
#   * measured move:   harmonic 1.0*AD from D, chart 2.618*height;
#   * TP2 = max(TP2_MIN_R, geometry), TP3 = max(TP3_MIN_R, TP2 + TP3_GAP_R, measured).
# On TP2 close 25% of the original position (half of what is left) and move the stop
# to TP1; on TP3 close the rest. If price returns to the stop after TP2 the last
# quarter still exits at TP1 (kind LOCK), so a TP2 fill locks >= +1.75R gross vs
# +0.75R before. NOTE: TP2/TP3 are NOT backtested yet; TP1 and the 48h time exit
# keep the measured behaviour. Old stored trades without tp2/tp3 keep the runner.
TP2_MIN_R = 2.5
TP3_MIN_R = 4.0
TP3_GAP_R = 1.5
CHART_TP3_K = 2.618
RUNNER_HOURS = 48

# Entry window (2.9.1). The card is sent at confirmation with the MARKET entry. If
# the owner reads it after price has already left that entry ("price was already
# lower and the limit was not filled"), a limit order at the planned entry never
# fills and the move to TP1 is missed. So while the trade is still ACTIVE the bot
# watches for price to first move ENTRY_CHASE_PIPS away from the entry (either
# direction) and then to touch the entry again within ENTRY_WINDOW_HOURS of the card;
# it then sends ONE "entry open again" ping per trade (key ...:ENTRY). This never
# changes the plan or the trade status - it only says the planned price is back.
ENTRY_CHASE_PIPS = 2.0
ENTRY_WINDOW_HOURS = 12.0

# Trade tracking (2.8.28). One M5 bar is 300 s; the entry is the close of the
# confirming bar, so only bars starting at or after bar_after can act on the trade.
BAR_SEC = 300
OPEN_STATES = ("ACTIVE", "TP1_HIT", "TP2_HIT")
# How long (hours) an update of an already CLOSED trade is still delivered when it
# was never sent. 24h was too short for a free instance: a cron outage over a weekend
# meant TP1/CLOSED notices for Friday's trades were skipped on Monday even though the
# keys are idempotent and the owner had never seen them. 7 days covers a realistic
# outage without resurrecting trades from months ago.
DELIVERY_GUARD_HOURS = 168
# Circuit breaker (2.8.29): after this many consecutive FULL stops (-1.00R) the
# harmonic book stops announcing new cards for PAUSE_HOURS hours. The trade that
# made the streak is already closed, so its updates (BE/TP1) are not affected - only
# NEW cards are paused. A winning trade resets the streak; a break-even/partial
# close neither adds to it nor resets it. On the 60-day EUR/USD M5 book this cut the
# worst stop streak from 9 to 6 and the drawdown from -12.6R to -7.5R while keeping
# the total positive (+30.7R vs +27.4R). Set PAUSE_AFTER_STOPS=0 to switch it off.
PAUSE_AFTER_STOPS = 2
PAUSE_HOURS = 12
_EPS = 1e-9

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


_TREND_UA = {"bull": "бичачий", "bear": "ведмежий", "range": "діапазон"}


def trend_side(frames, tfs=("H4", "H1")) -> str:
    """Higher-timeframe trend used to filter harmonic alerts: 'bull', 'bear' or 'range'.

    Same structure the ALSR setups already read (analysis.analyse: swing structure
    plus BOS). The first timeframe in `tfs` with a direction decides; if H4 has no
    direction, H1 is consulted; if both are flat, there is no trend ('range').
    """
    for tf in tfs:
        fr = (frames or {}).get(tf)
        structure = getattr(fr, "structure", "range") if fr is not None else "range"
        if structure in ("bull", "bear"):
            return structure
    return "range"


def _trend_label(frames, tfs) -> str:
    parts = []
    for tf in tfs:
        fr = (frames or {}).get(tf)
        structure = getattr(fr, "structure", "range") if fr is not None else "range"
        parts.append(f"{tf} {_TREND_UA.get(structure, 'діапазон')}")
    return ", ".join(parts)


def trade_plan(ev: Event, entry_price: float | None = None) -> dict:
    """The bot's plan for a confirmed pattern (see MIN_STOP_PIPS / TP1_R above).

    Entry is the market price at confirmation (entry_price, default: close of the
    confirming bar). The stop is the indicator's stop distance (0.13*AD for harmonic,
    0.5*height for chart patterns) but never tighter than MIN_STOP_PIPS. TP1 sits at
    TP1_R times that stop; half is closed there and the stop moves to break-even.
    """
    d = 1 if ev.side == "BUY" else -1
    entry = float(entry_price if entry_price is not None else ev.price)
    risk_pips = max(abs(ev.entry - ev.stop) / PIP, MIN_STOP_PIPS)
    s = risk_pips * PIP
    # 2.9.3 targets from the pattern itself. ev.entry is D (harmonic) or the
    # breakout/neckline level (chart), so the leg base is recovered from the
    # indicator stop distance: harmonic 0.13*AD, chart 0.5*height.
    if ev.kind == "harmonic":
        leg, meas_k = abs(ev.entry - ev.stop) / SL_K, 1.0
    else:
        leg, meas_k = abs(ev.entry - ev.stop) / CSL_K, CHART_TP3_K
    r_at = lambda px: ((float(px) - entry) * d) / s if s > 0 else 0.0  # noqa: E731
    geom_r2 = r_at(ev.tp2)
    meas_r = r_at(ev.entry + d * meas_k * leg) if leg > 0 else 0.0
    r2 = max(TP2_MIN_R, geom_r2)
    r3 = max(TP3_MIN_R, r2 + TP3_GAP_R, meas_r)
    return {"entry": entry, "stop": entry - d * s, "tp1": entry + d * TP1_R * s,
            "tp2": entry + d * r2 * s, "tp3": entry + d * r3 * s,
            "risk_pips": risk_pips, "r1": TP1_R, "r2": r2, "r3": r3,
            "runner_hours": RUNNER_HOURS}


def format_alert(ev: Event, symbol: str, risk, price_now: float | None = None,
                 trend_note: str | None = None) -> str:
    """The Telegram card for one confirmed pattern (HTML, like the ALSR cards)."""
    pair = notify._pair(symbol)
    side = "🟢 BUY" if ev.side == "BUY" else "🔴 SELL"
    kind = "гармоніка" if ev.kind == "harmonic" else "графічна фігура"
    plan = trade_plan(ev, price_now)
    risk_pips = plan["risk_pips"]
    r1 = plan["r1"]
    amount = float(risk.account_equity) * float(risk.risk_percent) / 100.0
    lots = amount / (risk_pips * 10.0) if risk_pips > 0 else 0.0
    lines = [
        f"<b>{notify._esc(pair)} · M5 · індикатор Harmonic</b>",
        f"{side} — <b>{notify._esc(ev.name)}</b> ({kind}, підтверджена)",
    ]
    if trend_note:
        lines.append(f"Тренд: {notify._esc(trend_note)}")
    lines += [
        "",
        f"<b>Вхід по ринку ≈ {notify._f5(plan['entry'])}</b>",
        f"Стоп <b>{notify._f5(plan['stop'])}</b> (−{risk_pips:.1f} pips)",
        f"TP1 <b>{notify._f5(plan['tp1'])}</b> (+{r1:.1f}R) — закрити половину, стоп у беззбиток",
        f"TP2 <b>{notify._f5(plan['tp2'])}</b> (+{plan['r2']:.1f}R) — закрити ще 25%, стоп на TP1",
        f"TP3 <b>{notify._f5(plan['tp3'])}</b> (+{plan['r3']:.1f}R) — закрити решту 25%",
        f"План: на TP1 закрити половину, стоп у беззбиток; на TP2 — ще чверть і стоп на TP1; "
        f"на TP3 — закрити решту. Якщо цілі не взяті — тримати до "
        f"{plan['runner_hours']} год: вихід по стопу або по ринку",
        f"Вікно входу: якщо ціна відійде на ≥{ENTRY_CHASE_PIPS:g} pips від входу і повернеться "
        f"до нього протягом {ENTRY_WINDOW_HOURS:g} год (поки угода активна) — бот напише ще раз, "
        f"щоб лімітка на вході не залишилась невиконаною",
        "",
        f"Ризик {float(risk.risk_percent):g}% = {amount:.2f} USD → ≈{lots:.2f} лота "
        f"(10 USD/pip за лот)",
        f"D {notify._f5(ev.d_price)} · {warsaw_str(_utc(ev.d_time))} за Варшавою · "
        f"підтверджено {warsaw_str(_utc(ev.at))}",
        "",
        "<i>Бот веде цю угоду окремо від ALSR: напише на TP1, беззбитку й закритті. "
        "У ліміти, журнал і статистику ALSR вона не входить.</i>",
    ]
    return "\n".join(lines)


def stop_streak(store) -> int:
    """Consecutive full stops of the harmonic book since the last win / pause."""
    try:
        return int(float(store.get_setting("harmonic_stop_streak", "0") or 0))
    except Exception:  # noqa: BLE001 - a broken setting must not stop the book
        return 0


def pause_until(store) -> datetime | None:
    """End of the current post-stop pause, or None when the book is active."""
    try:
        return _parse_dt(store.get_setting("harmonic_pause_until", "") or None)
    except Exception:  # noqa: BLE001
        return None


def is_full_stop(trade: dict) -> bool:
    """A trade closed at the full stop (-1.00R), not a break-even or time exit."""
    r = trade.get("r_result")
    if r is None:
        return False
    return trade.get("exit_kind") == "SL" or float(r) <= -0.99


def note_closed(store, trade: dict, now: datetime) -> str | None:
    """Update the stop streak after a tracked trade closes (2.8.29).

    Returns a log line when this close starts a pause, else None. Called from
    advance_open() on the OPEN_STATES -> CLOSED transition, so it runs once per trade.
    """
    if PAUSE_AFTER_STOPS <= 0 or trade.get("status") != "CLOSED":
        return None
    r = trade.get("r_result")
    if r is None:
        return None
    streak = stop_streak(store)
    if is_full_stop(trade):
        streak += 1
        if streak >= PAUSE_AFTER_STOPS:
            closed_at = _parse_dt(trade.get("closed_at")) or now
            until = closed_at + timedelta(hours=PAUSE_HOURS)
            store.set_setting("harmonic_pause_until", until.isoformat())
            store.set_setting("harmonic_stop_streak", "0")
            return (f"Гармоніка: {streak} стопи підряд — пауза нових карток "
                    f"до {until:%d.%m %H:%M} UTC")
        store.set_setting("harmonic_stop_streak", str(streak))
    elif float(r) > 0 and streak:
        store.set_setting("harmonic_stop_streak", "0")
    return None


def pattern_allowed(name: str, patterns) -> bool:
    """2.8.30: is this pattern name in the allowed families?

    Substring match, case-insensitive: "Bat" matches Bear Bat, Bull Bat and the
    ALT Bat variants; "5-0" matches Bear/Bull 5-0. No list, "*" or "all" = every
    pattern is allowed (the pre-2.8.30 behaviour).
    """
    pats = [str(p).strip().lower() for p in (patterns or ()) if str(p).strip()]
    if not pats or "*" in pats or "all" in pats:
        return True
    low = str(name).lower()
    return any(p in low for p in pats)


def alert_key(symbol: str, ev: Event) -> str:
    """One alert per pattern and fixed point D."""
    return f"harmonic:{str(symbol).upper()}:{ev.pid}:{ev.d_time}"


def notify_confirmed(store, symbol: str, snap, now, risk, *, send: bool = True,
                     sender=None, depth: int = DEPTH, frames=None,
                     trend_tfs=("H4", "H1"), require_trend: bool = True,
                     open_trade: dict | None = None,
                     spread_pips: float | None = None,
                     patterns=None) -> list[str]:
    """Send a card for every pattern confirmed on a CLOSED M5 candle recently.

    Closed candles only (2.8.28): the forming candle is not evaluated. Before, a
    confirmation seen on the live candle was sent at once, and a bearish one could
    vanish when that candle closed with a new high - the replay then produced a
    second "confirmed" card on the next candle (the two AB=CD cards the owner saw
    40 minutes apart). Now a pattern is reported only on the bar that closed with the
    next ZigZag swing, so a card can never be taken back and the same ZigZag swing
    cannot confirm two bars in a row for the same pattern (the alert key is still
    (pattern, D bar time) in the `messages` table, so a restart or a re-scan cannot
    send it twice).

    Trend filter: with require_trend (the default) only patterns that trade WITH the
    higher-timeframe trend are sent - BUY in a bullish trend, SELL in a bearish one,
    the trend taken from `frames` by trend_side() (H4, falling back to H1). A pattern
    against the trend - or a market with no direction at all - is dropped and logged
    once per pattern; require_trend=False turns the filter off (HARMONIC_TREND=false).

    One trade at a time per pair: when `open_trade` is given (the pair already has a
    tracked harmonic trade in ACTIVE or TP1_HIT), new cards are skipped and the skip is
    logged once - "trade inside a trade" is exactly the spam this prevents.

    Post-stop pause (2.8.29): after PAUSE_AFTER_STOPS consecutive full stops the book
    takes no new cards until PAUSE_HOURS after the last one (state in settings, set by
    note_closed() from advance_open()); the skip is logged once per pause.

    Reliable patterns only (2.8.30): when `patterns` is given, a confirmed pattern
    whose name does not match any of the allowed families (substring, see
    pattern_allowed) is dropped and logged once - the card is not sent and no trade
    is tracked. None = all patterns (the old behaviour).

    A card that is actually sent creates the tracked trade (new_trade) in the same
    store; the bot then follows it in advance_open().

    `sender(key, kind, text)` is the bot's delivery guard (claim + send + outbox);
    without it (or with send=False) nothing is sent and the summaries are returned,
    which is what the tests and a dry run use.
    """
    tfs = tuple(str(t).strip().upper() for t in (trend_tfs or ()) if str(t).strip())
    raw = list(snap.candles.get("M5") or [])
    bars = [c for c in raw if getattr(c, "complete", True)]
    if len(bars) < MIN_BARS:
        return []
    events = scan_confirmed(bars, depth=depth)
    last = len(bars) - 1
    fresh = [e for e in events if 0 <= last - e.bar <= MAX_AGE_BARS]
    notes: list[str] = []
    trend = trend_side(frames, tfs)
    if require_trend:
        want = {"BUY": "bull", "SELL": "bear"}
        blocked = [e for e in fresh if trend != want.get(e.side)]
        fresh = [e for e in fresh if trend == want.get(e.side)]
        if blocked:
            names = ", ".join(f"{e.name} ({e.side})" for e in blocked[:3])
            note = f"Гармоніка: пропущено проти тренду ({trend}): {names}"
            notes.append(note)
            if send:
                skip_key = f"{symbol}:{blocked[0].pid}:{blocked[0].d_time}"
                try:
                    if store.get_setting("harmonic_skip_last", "") != skip_key:
                        store.set_setting("harmonic_skip_last", skip_key)
                        store.log("info", "harmonic", note)
                except Exception:  # noqa: BLE001 - logging must never stop the scan
                    pass
    if patterns:
        allowed = [e for e in fresh if pattern_allowed(e.name, patterns)]
        dropped = [e for e in fresh if not pattern_allowed(e.name, patterns)]
        if dropped:
            names = ", ".join(f"{e.name} ({e.side})" for e in dropped[:3])
            listed = ", ".join(str(p).strip() for p in patterns if str(p).strip())
            note = f"Гармоніка: пропущено — фігура не зі списку надійних ({listed}): {names}"
            notes.append(note)
            if send:
                skip_key = f"{symbol}:{dropped[0].pid}:{dropped[0].d_time}"
                try:
                    if store.get_setting("harmonic_skip_pattern_last", "") != skip_key:
                        store.set_setting("harmonic_skip_pattern_last", skip_key)
                        store.log("info", "harmonic", note)
                except Exception:  # noqa: BLE001 - logging must never stop the scan
                    pass
        fresh = allowed
    if not fresh:
        return notes
    if PAUSE_AFTER_STOPS > 0:
        now_dt = _parse_dt(now) or datetime.now(timezone.utc)
        until = pause_until(store)
        if until is not None and now_dt < until:
            names = ", ".join(f"{e.name} ({e.side})" for e in fresh[:3])
            note = (f"Гармоніка: пауза після {PAUSE_AFTER_STOPS} стопів підряд "
                    f"до {until:%d.%m %H:%M} UTC — пропущено: {names}")
            notes.append(note)
            if send:
                pause_key = until.isoformat()
                try:
                    if store.get_setting("harmonic_pause_last", "") != pause_key:
                        store.set_setting("harmonic_pause_last", pause_key)
                        store.log("info", "harmonic", note)
                except Exception:  # noqa: BLE001 - logging must never stop the scan
                    pass
            return notes
    if open_trade is not None:
        # Trade inside a trade: the pair already has a harmonic trade being tracked.
        # A second pattern on the same move is the same bet, so it is not announced.
        names = ", ".join(f"{e.name} ({e.side})" for e in fresh[:3])
        note = (f"Гармоніка: пропущено — вже є відкрита угода "
                f"{open_trade.get('name')} ({open_trade.get('side')}) "
                f"{open_trade.get('id')}: {names}")
        notes.append(note)
        if send:
            skip_key = f"open:{open_trade.get('id')}:{fresh[0].pid}:{fresh[0].d_time}"
            try:
                if store.get_setting("harmonic_skip_open_last", "") != skip_key:
                    store.set_setting("harmonic_skip_open_last", skip_key)
                    store.log("info", "harmonic", note)
            except Exception:  # noqa: BLE001
                pass
        return notes
    quote = getattr(snap, "quote", None)
    price_now = float(quote.mid) if quote is not None else float(bars[-1].c)
    trend_note = _trend_label(frames, tfs) if require_trend else None
    if spread_pips is None:
        try:
            from config import ENV
            spread_pips = float(ENV.data.assumed_spread_pips)
        except Exception:  # noqa: BLE001
            spread_pips = 0.0
    for ev in fresh:
        plan = trade_plan(ev, price_now)
        summary = (f"Гармоніка: {ev.name} ({ev.side}), вхід {plan['entry']:.5f}, "
                   f"стоп {plan['stop']:.5f}, TP1 {plan['tp1']:.5f}, D {ev.d_price:.5f}")
        if not send or sender is None:
            notes.append(summary)
            continue
        text = format_alert(ev, symbol, risk, price_now, trend_note=trend_note)
        key = alert_key(symbol, ev)
        try:
            outcome, err = sender(key, "harmonic", text)
        except Exception as exc:  # noqa: BLE001 - one alert must not break the scan
            outcome, err = "error", str(exc)
        # A card that failed to send right now is kept in the outbox and retried
        # later; the trade must be saved from that moment too, otherwise the retried
        # card is the last message the owner ever gets for it (no TP1, no close).
        # A failure BEFORE queueing (claim/storage error) leaves no trade: the next
        # scan re-evaluates the still-fresh pattern and tries the card again.
        queued = False
        if outcome == "error":
            try:
                queued = bool(store.outbox_exists(key))
            except Exception:  # noqa: BLE001 - a broken store must not break the scan
                queued = False
        if outcome == "sent" or queued:
            trade = new_trade(symbol, ev, plan, now, spread_pips=spread_pips,
                              trend_note=trend_note, entry=price_now)
            try:
                if store.get_harmonic_trade(trade["id"]) is None:
                    store.save_harmonic_trade(trade)
            except Exception as exc:  # noqa: BLE001 - a card went out; log the rest
                store.log("warn", "harmonic", f"угоду {trade['id']} не збережено: {exc}")
            if outcome == "sent":
                store.log("info", "harmonic", summary)
            else:
                store.log("warn", "harmonic",
                          f"{summary}: картку відправлено в чергу ({err}), угоду взято на супровід")
            notes.append(summary)
        elif outcome == "error":
            store.log("error", "harmonic", f"{summary}: {err}")
    return notes


# ------------------------------------------------------------ trade tracking (2.8.28)
def _parse_dt(value) -> datetime | None:
    if isinstance(value, datetime):
        return value if value.tzinfo else value.replace(tzinfo=timezone.utc)
    if not value:
        return None
    try:
        dt = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except (TypeError, ValueError):
        return None
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def _iso_ts(ts: int) -> str:
    return datetime.fromtimestamp(int(ts), tz=timezone.utc).isoformat()


def _duration(opened_at, closed_at) -> str:
    a, b = _parse_dt(opened_at), _parse_dt(closed_at)
    if a is None or b is None:
        return ""
    mins = max(0, int((b - a).total_seconds() // 60))
    h, m = divmod(mins, 60)
    if h >= 24:
        d, h = divmod(h, 24)
        return f"{d} д {h} год"
    return f"{h} год {m:02d} хв" if h else f"{m} хв"


def trade_id(symbol: str, ev: Event) -> str:
    return f"H-{str(symbol).upper()}:{ev.pid}:{ev.d_time}"


def new_trade(symbol: str, ev: Event, plan: dict, now: datetime,
              spread_pips: float = 0.0, trend_note: str | None = None,
              entry: float | None = None) -> dict:
    """The tracked trade created when a confirmed card is actually sent.

    Entry is the price the card was built with (quote mid at confirmation, or the
    confirming close); stop/tp1 come from the same plan. Only bars after the
    confirming bar act on the trade (bar_after), because the entry is its close.
    """
    r5 = lambda v: round(float(v), 5)  # noqa: E731
    now_dt = _parse_dt(now) or datetime.now(timezone.utc)
    entry_px = float(entry if entry is not None else plan["entry"])
    stop_px = float(plan["stop"])
    risk_pips = float(plan["risk_pips"])
    return {
        "id": trade_id(symbol, ev),
        "symbol": str(symbol).upper(),
        "side": ev.side,
        "name": ev.name,
        "pid": int(ev.pid),
        "kind": ev.kind,
        "status": "ACTIVE",
        "opened_at": now_dt.isoformat(),
        "confirm_bar": int(ev.at),
        "bar_after": int(ev.at) + BAR_SEC,
        "entry": r5(entry_px),
        "stop": r5(stop_px),
        "tp1": r5(plan["tp1"]),
        "tp2": r5(plan["tp2"]) if plan.get("tp2") is not None else None,
        "tp3": r5(plan["tp3"]) if plan.get("tp3") is not None else None,
        "risk_pips": round(risk_pips, 2),
        "r1": float(plan.get("r1", TP1_R)),
        "r2": float(plan.get("r2", TP2_MIN_R)),
        "r3": float(plan.get("r3", TP3_MIN_R)),
        "runner_hours": int(plan.get("runner_hours", RUNNER_HOURS)),
        "spread_pips": round(float(spread_pips or 0.0), 2),
        "d_price": r5(ev.d_price),
        "trend_note": trend_note or "",
        "half_done": False,
        "tp2_done": False,
        "best_r": 0.0,
        "entry_far": False,
        "entry_far_at": None,
        "entry_reopen": False,
        "entry_reopen_at": None,
        "tp1_hit_at": None,
        "tp2_hit_at": None,
        "exit_price": None,
        "exit_kind": None,
        "closed_at": None,
        "r_gross": None,
        "r_result": None,
        "updated_at": now_dt.isoformat(),
    }


def net_result(gross: float, spread_pips: float, risk_pips: float) -> float:
    """Net R booked like ALSR (lifecycle.net_r): losses exact, wins pay the spread."""
    gross = round(float(gross), 4)
    if gross <= 0:
        return round(gross, 2)
    if risk_pips <= 0 or spread_pips <= 0:
        return round(gross, 2)
    return round(gross - float(spread_pips) / float(risk_pips), 2)


def _finish(t: dict, exit_price: float, exit_kind: str, gross: float, close_ts: int,
            half: bool, best_r: float, now: datetime) -> dict:
    t["status"] = "CLOSED"
    t["half_done"] = bool(half)
    t["exit_price"] = round(float(exit_price), 5)
    t["exit_kind"] = exit_kind
    t["closed_at"] = _iso_ts(close_ts)
    t["r_gross"] = round(float(gross), 4)
    t["r_result"] = net_result(gross, float(t.get("spread_pips") or 0.0),
                               float(t.get("risk_pips") or 0.0))
    t["best_r"] = round(float(best_r), 2)
    t["updated_at"] = now.isoformat()
    return t


def advance_trade(trade: dict, m5, now: datetime,
                  chase_pips: float = ENTRY_CHASE_PIPS,
                  window_hours: float = ENTRY_WINDOW_HOURS) -> dict:
    """Advance one harmonic trade with closed M5 candles. Pure: returns a copy.

    Same rules as the card plan and the backtest:
      * only complete bars starting at or after bar_after (the confirming bar's
        close is the entry) act on the trade, and only before the time limit;
      * before TP1 the stop is checked first: stop -> closed at -1.00R (SL);
      * TP1 hit -> half closed at +r1 R, stop moves to entry (status TP1_HIT, stop
        saved as the entry); if the same bar also trades back to the entry, the
        rest closes at break-even right away;
      * after TP1 the rest closes when price returns to the entry (BE, gross
        0.5*r1) or at the first scan after runner_hours, at the close of the last
        bar before the limit (TIME, gross 0.5*r1 + 0.5*runner or just the runner);
      * spread is charged on a winning trade only (net_result), like ALSR;
      * entry window (2.9.1, ACTIVE trades only): if an earlier bar had left the
        entry by chase_pips (either direction) and a later bar touches the entry
        again within window_hours of the card, entry_reopen becomes True (one
        "entry open again" ping, see required_messages). Never changes the plan.
    """
    t = dict(trade)
    if t.get("status") not in OPEN_STATES:
        return t
    now = _parse_dt(now) or datetime.now(timezone.utc)
    is_buy = t.get("side") == "BUY"
    entry = float(t["entry"])
    stop = float(t["stop"])
    tp1 = float(t["tp1"])
    # 1R is the ORIGINAL risk. The saved stop moves to the entry after TP1, so
    # abs(entry - stop) would be zero from then on and the runner would book 0R.
    risk = float(t.get("risk_pips") or 0.0) * PIP or abs(entry - stop)
    r1 = float(t.get("r1", TP1_R))
    hours = int(t.get("runner_hours", RUNNER_HOURS))
    opened = _parse_dt(t.get("opened_at")) or now
    deadline = opened + timedelta(hours=hours)
    dl_ts = int(deadline.timestamp())
    bar_after = int(t.get("bar_after") or (int(t.get("confirm_bar") or 0) + BAR_SEC))
    bars = sorted((c for c in (m5 or [])
                   if getattr(c, "complete", True)
                   and int(c.t) >= bar_after and int(c.t) < dl_ts),
                  key=lambda c: int(c.t))
    orig_status = t.get("status")
    half = bool(t.get("half_done"))
    q2 = bool(t.get("tp2_done"))
    tp2 = float(t["tp2"]) if t.get("tp2") is not None else None
    tp3 = float(t["tp3"]) if t.get("tp3") is not None else None
    r2 = float(t.get("r2", TP2_MIN_R))
    r3 = float(t.get("r3", TP3_MIN_R))
    ladder = tp2 is not None
    locked_gross = 0.5 * r1 + 0.25 * r2 + 0.25 * r1
    full_gross = 0.5 * r1 + 0.25 * r2 + 0.25 * r3
    best_r = float(t.get("best_r") or 0.0)
    last_price = entry
    moved = False
    # Entry window (2.9.1): informational state only - stop, tp1 and status are
    # untouched; it just lets the bot ping once that the planned entry is available.
    chase = max(0.0, float(chase_pips)) * PIP
    window_sec = max(0.0, float(window_hours)) * 3600.0
    entry_far = bool(t.get("entry_far"))
    entry_reopen = bool(t.get("entry_reopen"))
    entry_reopen_at = t.get("entry_reopen_at")
    # Close time of the bar that first went `chase` away, so a replay of that same
    # bar (advance_trade always replays from bar_after) is never mistaken for a return.
    far_dt = _parse_dt(t.get("entry_far_at"))
    far_ts = int(far_dt.timestamp()) if far_dt is not None else None
    # The window is measured by the returning bar's close, not by scan time, so a
    # scan that ran late (instance asleep) still reports a return inside the window.
    opened_ts = int(opened.timestamp())

    for c in bars:
        ts = int(c.t)
        close_ts = ts + BAR_SEC
        hi, lo = float(c.h), float(c.l)
        if is_buy:
            adverse = lo <= stop + _EPS
            target = hi >= tp1 - _EPS
            back = lo <= entry + _EPS
            ret1 = lo <= tp1 + _EPS
            hit2 = tp2 is not None and hi >= tp2 - _EPS
            hit3 = tp3 is not None and hi >= tp3 - _EPS
            fav = (hi - entry) / risk if risk > 0 else 0.0
        else:
            adverse = hi >= stop - _EPS
            target = lo <= tp1 + _EPS
            back = hi >= entry - _EPS
            ret1 = hi >= tp1 - _EPS
            hit2 = tp2 is not None and lo <= tp2 + _EPS
            hit3 = tp3 is not None and lo <= tp3 + _EPS
            fav = (entry - lo) / risk if risk > 0 else 0.0
        last_price = float(c.c)
        if risk > 0 and fav > best_r + _EPS:
            best_r = round(fav, 2)
            moved = True
        # Stop is checked first on every bar (intrabar order is unknowable).
        if adverse:
            if not half:
                return _finish(t, stop, "SL", -1.0, close_ts, False, best_r, now)
            if q2:
                return _finish(t, tp1, "LOCK", locked_gross, close_ts, True, best_r, now)
            return _finish(t, entry, "BE", 0.5 * r1, close_ts, True, best_r, now)
        if not half:
            if ladder and hit3:
                t["half_done"] = True
                t["tp2_done"] = True
                t["tp1_hit_at"] = _iso_ts(close_ts)
                t["tp2_hit_at"] = _iso_ts(close_ts)
                return _finish(t, tp3, "TP3", full_gross, close_ts, True, best_r, now)
            if ladder and hit2:
                half = True
                q2 = True
                stop = tp1
                t["stop"] = round(tp1, 5)
                t["half_done"] = True
                t["tp2_done"] = True
                t["status"] = "TP2_HIT"
                t["tp1_hit_at"] = _iso_ts(close_ts)
                t["tp2_hit_at"] = _iso_ts(close_ts)
                moved = True
                if ret1:
                    return _finish(t, tp1, "LOCK", locked_gross, close_ts, True, best_r, now)
            elif target:
                half = True
                stop = entry
                t["stop"] = round(entry, 5)
                t["half_done"] = True
                t["status"] = "TP1_HIT"
                t["tp1_hit_at"] = _iso_ts(close_ts)
                moved = True
                if back:
                    return _finish(t, entry, "BE", 0.5 * r1, close_ts, True, best_r, now)
        elif not q2:
            if ladder and hit3:
                t["tp2_done"] = True
                t["tp2_hit_at"] = _iso_ts(close_ts)
                return _finish(t, tp3, "TP3", full_gross, close_ts, True, best_r, now)
            if ladder and hit2:
                q2 = True
                stop = tp1
                t["stop"] = round(tp1, 5)
                t["tp2_done"] = True
                t["status"] = "TP2_HIT"
                t["tp2_hit_at"] = _iso_ts(close_ts)
                moved = True
                if ret1:
                    return _finish(t, tp1, "LOCK", locked_gross, close_ts, True, best_r, now)
        else:
            if ladder and hit3:
                return _finish(t, tp3, "TP3", full_gross, close_ts, True, best_r, now)

        if not half and entry_reopen_at is None:
            # `back` = this bar touches the entry. It counts as a RETURN only if an
            # EARLIER bar (ts >= far_ts) had left the entry by `chase`; a bar that
            # both leaves and touches (or touches right after the card) is not one.
            if (back and entry_far and not entry_reopen and far_ts is not None
                    and ts >= far_ts and close_ts <= opened_ts + window_sec):
                entry_reopen = True
                entry_reopen_at = _iso_ts(close_ts)
                moved = True
            if chase > 0 and (hi >= entry + chase - _EPS or lo <= entry - chase + _EPS):
                if not entry_far:
                    entry_far = True
                    moved = True
                if far_ts is None:
                    far_ts = close_ts
                    moved = True

    if now >= deadline:
        if risk > 0:
            runner = ((last_price - entry) if is_buy else (entry - last_price)) / risk
        else:
            runner = 0.0
        if half and q2:
            gross = 0.5 * r1 + 0.25 * r2 + 0.25 * runner
        elif half:
            gross = 0.5 * r1 + 0.5 * runner
        else:
            gross = runner
        return _finish(t, last_price, "TIME", gross, dl_ts, half, best_r, now)

    if moved or t.get("status") != orig_status or t.get("tp2_done") != trade.get("tp2_done"):
        t["tp2_done"] = q2
        t["best_r"] = round(best_r, 2)
        t["entry_far"] = entry_far
        t["entry_far_at"] = _iso_ts(far_ts) if far_ts is not None else None
        t["entry_reopen"] = entry_reopen
        t["entry_reopen_at"] = entry_reopen_at
        t["updated_at"] = now.isoformat()
    return t


def _r_txt(r) -> str:
    try:
        return f"{float(r):+.2f}R"
    except (TypeError, ValueError):
        return "—"


def format_trade_update(trade: dict, kind: str) -> str:
    """Telegram message for a tracked harmonic trade's state change.

    kind "TP1": the first target is hit - close half, move the stop to break-even.
    kind "TP2": the second target is hit - close a quarter more, stop to TP1.
    kind "CLOSED": the trade is over; exit_kind says how (SL / BE / LOCK / TP3 / TIME).
    """
    pair = notify._pair(str(trade.get("symbol", "")))
    side = "🟢 BUY" if trade.get("side") == "BUY" else "🔴 SELL"
    name = notify._esc(str(trade.get("name") or "фігура"))
    entry = notify._f5(trade.get("entry"))
    stop = notify._f5(trade.get("stop"))
    r1 = float(trade.get("r1", TP1_R))
    hours = int(trade.get("runner_hours", RUNNER_HOURS))
    dur = _duration(trade.get("opened_at"), trade.get("closed_at") or trade.get("updated_at"))
    lines = [
        f"<b>{notify._esc(pair)} {side} · {name}</b>",
        "<i>Гармоніка · бот веде цю угоду окремо від ALSR</i>",
        "",
    ]
    if kind == "TP1":
        lines += [
            f"✅ <b>TP1 {notify._f5(trade.get('tp1'))} — +{r1:.1f}R</b>",
            "",
            f"Закрийте половину позиції і перенесіть стоп на вхід {entry} (беззбиток).",
            f"Зафіксовано +{r1 / 2:.2f}R; решта йде до беззбитку або {hours} год, потім по ринку.",
        ]
        tail = " · ".join(x for x in (f"Вхід {entry}", f"тривалість {dur}" if dur else "") if x)
    elif kind == "TP2":
        r2 = float(trade.get("r2", TP2_MIN_R))
        tp2 = notify._f5(trade.get("tp2"))
        tp3 = notify._f5(trade.get("tp3")) if trade.get("tp3") is not None else "—"
        lines += [
            f"✅ <b>TP2 {tp2} — +{r2:.1f}R</b>",
            "",
            f"Закрийте ще 25% позиції (половину залишку) і перенесіть стоп на TP1 "
            f"{notify._f5(trade.get('tp1'))}.",
            f"Зафіксовано +{0.5 * r1 + 0.25 * r2:.2f}R; останні 25% йдуть до TP3 {tp3}, "
            f"стопу на TP1 або {hours} год.",
        ]
        tail = " · ".join(x for x in (f"Вхід {entry}", f"тривалість {dur}" if dur else "") if x)
    else:
        ek = str(trade.get("exit_kind") or "")
        px = notify._f5(trade.get("exit_price"))
        r_txt = _r_txt(trade.get("r_result"))
        if ek == "SL":
            lines += [
                f"🛑 <b>Стоп {px} — угоду закрито</b>",
                "",
                f"Ціна зачепила стоп. Результат: <b>{r_txt}</b>.",
                f"Вхід {entry} · стоп {stop} · ризик {float(trade.get('risk_pips') or 0):.1f} pips.",
            ]
        elif ek == "BE":
            lines += [
                "➖ <b>Беззбиток — угоду закрито</b>",
                "",
                f"Після TP1 стоп стояв на вході {entry}; ціна повернулась і закрила решту позиції.",
                f"Результат: <b>{r_txt}</b> (+{r1 / 2:.2f}R зафіксовано на TP1).",
            ]
        elif ek == "TP3":
            r2 = float(trade.get("r2", TP2_MIN_R))
            r3 = float(trade.get("r3", TP3_MIN_R))
            lines += [
                f"🎯 <b>TP3 {px} — угоду закрито</b>",
                "",
                "Усі три цілі взято, позицію закрито повністю.",
                f"Результат: <b>{r_txt}</b> (TP1 +{r1:.1f}R × 50% · TP2 +{r2:.1f}R × 25% · "
                f"TP3 +{r3:.1f}R × 25%).",
            ]
        elif ek == "LOCK":
            r2 = float(trade.get("r2", TP2_MIN_R))
            lines += [
                "🔒 <b>Стоп на TP1 — угоду закрито</b>",
                "",
                f"Після TP2 стоп стояв на TP1 {notify._f5(trade.get('tp1'))}; ціна повернулась "
                f"і закрила останні 25%.",
                f"Результат: <b>{r_txt}</b> (TP1 +{r1 / 2:.2f}R · TP2 +{r2 / 4:.2f}R · "
                f"решта на TP1 +{r1 / 4:.2f}R).",
            ]
        else:  # TIME
            fixed = ((f"TP1 +{r1 / 2:.2f}R, TP2 +{float(trade.get('r2', TP2_MIN_R)) / 4:.2f}R "
                      f"зафіксовано") if trade.get("tp2_done")
                     else (f"+{r1 / 2:.2f}R зафіксовано на TP1" if trade.get("half_done") else ""))
            lines += [
                f"⌛ <b>{hours} год — угоду закрито по ринку</b>",
                "",
                f"Час вийшов, решту закрито за ціною {px}.",
                f"Результат: <b>{r_txt}</b>" + (f" ({fixed})." if fixed else "."),
            ]
        tail = " · ".join(x for x in (f"Вхід {entry}", f"тривалість {dur}" if dur else "") if x)
    if tail:
        lines += ["", f"<i>{notify._esc(tail)} · {notify._esc(str(trade.get('id') or ''))}</i>"]
    return "\n".join(lines)


def format_entry_open(trade: dict) -> str:
    """2.9.1: the one-time ping when the planned entry is available again.

    Sent while the trade is still ACTIVE, after price had moved ENTRY_CHASE_PIPS
    away from the entry and a later closed M5 bar touched the entry again within
    ENTRY_WINDOW_HOURS. The plan does not change: the message only says a limit
    order at the entry would have been filled on that bar, so the move to TP1 is
    not missed when the card was read too late.
    """
    pair = notify._pair(str(trade.get("symbol", "")))
    side = "🟢 BUY" if trade.get("side") == "BUY" else "🔴 SELL"
    name = notify._esc(str(trade.get("name") or "фігура"))
    entry = notify._f5(trade.get("entry"))
    stop = notify._f5(trade.get("stop"))
    tp1 = notify._f5(trade.get("tp1"))
    risk_pips = float(trade.get("risk_pips") or 0.0)
    r1 = float(trade.get("r1", TP1_R))
    at = _parse_dt(trade.get("entry_reopen_at"))
    at_txt = f" ({warsaw_str(at)} за Варшавою)" if at else ""
    lines = [
        f"<b>{notify._esc(pair)} {side} · {name}</b>",
        "<i>Гармоніка · бот веде цю угоду окремо від ALSR</i>",
        "",
        f"↩️ <b>Ціна повернулась до входу {entry}{notify._esc(at_txt)} — "
        f"вікно входу знову відкрите</b>",
        "",
        f"Вхід: {entry} · стоп {stop} (−{risk_pips:.1f} pips) · TP1 {tp1} (+{r1:.1f}R)",
        "Бар M5 знову торкнувся запланованого входу, поки угода активна: лімітка на цьому "
        "рівні була б виконана. Якщо ціна досі біля входу — план той самий: на TP1 закрити "
        "половину, стоп у беззбиток.",
        "",
        f"<i>Повідомлення лише про цю угоду · {notify._esc(str(trade.get('id') or ''))}</i>",
    ]
    return "\n".join(lines)


def required_messages(trade: dict) -> list[tuple[str, str, str]]:
    """Every update this trade's saved state requires, as (key, kind, text).

    Derived from the state, not from the event that happened this scan, so a scan
    that never ran (free instance asleep) or a Telegram failure does not lose the
    message: the next scan sees the gap and sends it. Keys are idempotent, so a
    message already delivered is never repeated.
    """
    tid = str(trade.get("id") or "")
    out: list[tuple[str, str, str]] = []
    if trade.get("half_done"):
        out.append((f"harmonic-update:{tid}:TP1", "TP1", format_trade_update(trade, "TP1")))
    if trade.get("tp2_done"):
        out.append((f"harmonic-update:{tid}:TP2", "TP2", format_trade_update(trade, "TP2")))
    if trade.get("status") == "CLOSED":
        out.append((f"harmonic-update:{tid}:CLOSED", "CLOSED", format_trade_update(trade, "CLOSED")))
    if trade.get("status") == "ACTIVE" and trade.get("entry_reopen"):
        out.append((f"harmonic-update:{tid}:ENTRY", "ENTRY", format_entry_open(trade)))
    return out


def open_trade_for(store, symbol: str) -> dict | None:
    """The tracked harmonic trade currently open on this pair, if any."""
    try:
        rows = store.list_harmonic_trades(statuses=list(OPEN_STATES), limit=20)
    except Exception:  # noqa: BLE001 - a broken store must not stop the scan
        return None
    sym = str(symbol).upper()
    for t in rows:
        if str(t.get("symbol", "")).upper() == sym:
            return t
    return None


def trade_summary_line(trade: dict) -> str:
    """One log line for a state change of a tracked harmonic trade."""
    tid = trade.get("id")
    head = f"Гармоніка: {trade.get('name')} ({trade.get('side')}) {tid}"
    status = trade.get("status")
    if status == "TP1_HIT":
        return f"{head} — TP1 {float(trade.get('tp1', 0)):.5f}, половину закрито, стоп на вхід"
    if status == "TP2_HIT":
        return (f"{head} — TP2 {float(trade.get('tp2') or 0):.5f}, ще 25% закрито, "
                f"стоп на TP1 {float(trade.get('tp1', 0)):.5f}")
    if status == "CLOSED":
        return (f"{head} — закрито ({trade.get('exit_kind')}) по {float(trade.get('exit_price') or 0):.5f}, "
                f"результат {_r_txt(trade.get('r_result'))}")
    if status == "ACTIVE" and trade.get("entry_reopen"):
        return (f"{head} — ціна повернулась до входу {float(trade.get('entry') or 0):.5f}, "
                f"вікно входу відкрите знову")
    return f"{head} — {status}"


def advance_open(store, symbol: str, snap, now: datetime, send: bool = True,
                 sender=None, chase_pips: float | None = None,
                 window_hours: float | None = None) -> list[str]:
    """Advance this pair's tracked harmonic trades and send the missing updates.

    Returns short notes for the scan details. It must never raise into the ALSR
    cycle; the caller also wraps it, and storage errors are caught here and logged.
    chase_pips / window_hours override the entry window (2.9.1); None = module default.
    """
    notes: list[str] = []
    # A missing snapshot must NOT stop pending updates: TP1/CLOSED texts are derived
    # from the saved trade state, not from the bars of this scan. Only the state
    # advancement needs M5; the delivery loop below runs even when the feed is down.
    m5 = list((getattr(snap, "candles", None) or {}).get("M5") or []) if snap is not None else []
    now_dt = _parse_dt(now) or datetime.now(timezone.utc)
    sym = str(symbol).upper()
    chase = ENTRY_CHASE_PIPS if chase_pips is None else float(chase_pips)
    win = ENTRY_WINDOW_HOURS if window_hours is None else float(window_hours)
    try:
        rows = store.list_harmonic_trades(limit=60)
    except Exception as exc:  # noqa: BLE001
        store.log("warn", "harmonic", f"журнал гармоніки недоступний: {exc}")
        return notes
    mine: list[dict] = []
    for old in rows:
        if str(old.get("symbol", "")).upper() != sym:
            continue
        # Without M5 bars nothing may advance the trade: advance_trade([]) would still
        # apply the 48h time exit at the entry price and corrupt the result.
        if not m5:
            mine.append(old)
            continue
        t = advance_trade(old, m5, now_dt, chase_pips=chase, window_hours=win)
        if t != old:
            try:
                store.save_harmonic_trade(t)
            except Exception as exc:  # noqa: BLE001
                store.log("error", "harmonic", f"угоду {t.get('id')} не збережено: {exc}")
                continue
            if (t.get("status") != old.get("status") or t.get("half_done") != old.get("half_done")
                    or t.get("tp2_done") != old.get("tp2_done")
                    or t.get("entry_reopen") != old.get("entry_reopen")):
                line = trade_summary_line(t)
                store.log("info", "harmonic", line)
                notes.append(line)
            if old.get("status") in OPEN_STATES and t.get("status") == "CLOSED":
                try:
                    pause_line = note_closed(store, t, now_dt)
                except Exception as exc:  # noqa: BLE001 - counter must not stop the scan
                    pause_line = None
                    store.log("warn", "harmonic", f"лічильник стопів: {exc}")
                if pause_line:
                    store.log("info", "harmonic", pause_line)
                    notes.append(pause_line)
        mine.append(t)

    # Delivery guard: open trades, plus trades closed in the last DELIVERY_GUARD_HOURS
    # so a message lost to a sleeping instance or a Telegram error can still be
    # recovered after a long outage.
    cutoff = now_dt - timedelta(hours=DELIVERY_GUARD_HOURS)
    for t in sorted(mine, key=lambda x: str(x.get("opened_at") or "")):
        status = t.get("status")
        if status not in OPEN_STATES:
            stamp = _parse_dt(t.get("closed_at") or t.get("updated_at"))
            if status != "CLOSED" or stamp is None or stamp < cutoff:
                continue
        for key, kind, text in required_messages(t):
            if not send or sender is None:
                continue
            try:
                if store.message_exists(key) or store.outbox_exists(key):
                    continue
            except Exception as exc:  # noqa: BLE001
                store.log("warn", "telegram", f"Перевірка доставки {t.get('id')}: {exc}")
                break
            try:
                outcome, err = sender(key, "harmonic_update", text)
            except Exception as exc:  # noqa: BLE001
                outcome, err = "error", str(exc)
            if outcome == "sent":
                line = f"Гармоніка: оновлення {t.get('name')} ({kind}) надіслано"
                store.log("info", "harmonic", line)
                notes.append(line)
            elif outcome == "error":
                store.log("error", "harmonic", f"оновлення {t.get('id')} ({kind}): {err}")
    return notes


def summary(trades: list[dict]) -> dict:
    """Stats for the harmonic book only (never mixed with the ALSR journal)."""
    closed = [t for t in trades if t.get("status") == "CLOSED" and t.get("r_result") is not None]
    closed.sort(key=lambda t: str(t.get("closed_at") or ""))
    open_now = [t for t in trades if t.get("status") in OPEN_STATES]
    wins = [t for t in closed if float(t["r_result"]) > 0]
    losses = [t for t in closed if float(t["r_result"]) < 0]
    flat = [t for t in closed if float(t["r_result"]) == 0]
    total_r = sum(float(t["r_result"]) for t in closed)
    decided = len(wins) + len(losses)
    by_exit: dict[str, list[float]] = {}
    for t in closed:
        by_exit.setdefault(str(t.get("exit_kind") or "—"), []).append(float(t["r_result"]))
    return {
        "open": len(open_now),
        "closed": len(closed),
        "wins": len(wins),
        "losses": len(losses),
        "flat": len(flat),
        "win_rate_pct": round(len(wins) / decided * 100, 1) if decided else None,
        "total_r": round(total_r, 2),
        "expectancy_r": round(total_r / len(closed), 2) if closed else None,
        "by_exit": [
            {"key": k, "count": len(v), "total_r": round(sum(v), 2)}
            for k, v in sorted(by_exit.items(), key=lambda kv: -len(kv[1]))
        ],
    }


def format_summary(summary_now: dict, open_trades: list[dict] | None = None) -> str:
    """Short Telegram block for /stats: the harmonic book, separate from ALSR."""
    s = summary_now
    lines = [
        "",
        "<b>Гармоніка (окремо від ALSR, у ліміти й статистику ALSR не входить)</b>",
    ]
    for t in (open_trades or [])[:3]:
        r = t.get("r_result")
        head = ("✅ TP2, решта відкрита" if t.get("tp2_done")
                else ("✅ TP1, решта відкрита" if t.get("half_done") else "🔵 відкрита"))
        lines.append(
            f"• {notify._esc(notify._pair(str(t.get('symbol', ''))))} "
            f"{'🟢 BUY' if t.get('side') == 'BUY' else '🔴 SELL'} {notify._esc(str(t.get('name') or ''))} — "
            f"{head} · вхід {notify._f5(t.get('entry'))}, стоп {notify._f5(t.get('stop'))}, "
            f"TP1 {notify._f5(t.get('tp1'))}"
        )
    if not s.get("closed"):
        lines.append(f"Закритих угод ще немає. Відкрито: {s.get('open', 0)}.")
        return "\n".join(lines)
    wr = s.get("win_rate_pct")
    lines += [
        f"Угод: {s['closed']} · у плюс {s['wins']} / у мінус {s['losses']} / нуль {s['flat']}",
        f"Win rate: {f'{wr:.1f}%' if wr is not None else '—'} · "
        f"сумарно {_r_txt(s['total_r'])} · очікування {_r_txt(s['expectancy_r'])} на угоду",
    ]
    if s.get("closed", 0) < 30:
        lines.append(f"<i>Угод: {s['closed']} — це ще шум, не висновок.</i>")
    return "\n".join(lines)
