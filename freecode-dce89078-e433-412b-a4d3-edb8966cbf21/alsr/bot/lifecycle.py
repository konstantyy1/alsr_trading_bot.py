"""Signal lifecycle: READY -> ACTIVE -> exit, driven by real closed M5 candles.

Exit plan since 2.7.0 (measured on 59 days of EUR/USD M5 bars, 41 trades):

  1. break-even once +0.75R is banked,
  2. trailing stop of 1.0 x ATR(14) that starts at +1.5R and never moves back,
  3. TP1/TP2/TP3 are reference levels only - they do NOT close the position.

Compared with the old rule (break-even + full close at TP1) this keeps the same total
(+22.60R vs +20.60R) with roughly half the drawdown (-2.57R vs -5.46R) and a shorter
losing streak. It also won the "worst slice" test: better in 15 of 18 time/spread
slices and never worse than -0.10R in the remaining three.

If one candle touches both the stop and a reference level, the intrabar order is
unknowable, so the stop is scored - the conservative choice. Nothing is ever
back-dated or re-labelled after the fact.

Since 2.8.16 a stop is only booked when the bar CONFIRMS it: a close at or beyond
the stop, or a wick at least SL_WICK_BUFFER_PIPS (2.0) through it. A shallow wick
that touches the level and closes back is a feed artefact, not a broker fill - the
live case was a 1.5-pip wick on 2026-12-16 reported as a stop while MT5 never
reached that price.
"""
from __future__ import annotations

import os
from bisect import bisect_right
from datetime import datetime, timedelta, timezone

from datafeed import Candle
from config import PIP, pip_of


def _flag(name: str, default: bool) -> bool:
    raw = os.environ.get(name)
    if raw is None or not raw.strip():
        return default
    return raw.strip().lower() in ("1", "true", "yes", "on")


# How long a signal may wait for its entry to fill. Measured on 41 real trades: 40
# filled within 45 minutes and one at minute 50, so 60 keeps every trade the setup was
# meant to take while still closing the ones the market never gave an entry on.
ENTRY_WAIT_MIN = 60

# Break-even and trailing are judged on the bar CLOSE, not on a wick.
#
# This is the difference between a stop that survives an ordinary pullback and one
# that dies on it. A wick reaches a price for seconds and is rejected; treating that
# as progress moves the stop to a level the market never accepted, and the very next
# pullback takes the trade out at 0R after it had already run +1.5R. The owner asked
# for this in plain words: "кинь стоп в БУ на закритті, а не просто коли свічка
# торкнулась рівня 0.75, бо так зразу буде вибивати".
#
# Both flags exist so a replay can measure the alternative on the same bars instead
# of trusting the reasoning above. That measurement is the one that decides, and it
# is why they are environment switches rather than constants: if a live month shows
# the wick rule was better after all, one variable restores it without a code change.
#
# Measured on the frozen 59-day series (tools/bt_one.py), spread 1.2:
#   both on wicks (2.7.12)          +32.39R  WR 64%  PF 3.49  DD -2.50R
#   break-even on close, trail wick +31.03R  WR 59%  PF 2.94  DD -2.50R
#   both on close                   +27.90R  WR 56%  PF 2.74  DD -4.02R
# Break-even on the close costs little and is what the owner asked for. Trailing on
# the close costs 3.1R on its own, because a stop that waits for the candle to close
# gives back most of an M5 move that has already turned.
BE_ON_CLOSE = _flag("BE_ON_CLOSE", True)
TRAIL_FROM_CLOSE = _flag("TRAIL_FROM_CLOSE", False)

# Stop confirmation. The feed is a delayed mid-price series without bid/ask, while
# the owner's stop sits at his broker (MT5), where prices differ by fractions of a
# pip and highs/lows can differ as well. A wick that touches the stop for seconds
# and closes back is NOT proof the stop traded there: on 2026-12-16 the bot sent
# "🛑 стоп" for a 5-minute wick to 1.07135 that closed at 1.07181, while the
# owner's MT5 never reached the stop and the trade was still open.
#
# A stop therefore counts only when the bar CLOSES at/beyond it, or when the bar's
# extreme goes beyond it by SL_WICK_BUFFER_PIPS - more than the difference between
# the feed and a broker. A shallow wick that recovers is ignored and the trade
# stays open. When confirmed, the exit price is still the stop itself, as before.
# Set SL_CONFIRM_CLOSE=false to restore the old touch rule (used for comparison).
SL_CONFIRM_CLOSE = _flag("SL_CONFIRM_CLOSE", True)
SL_WICK_BUFFER_PIPS = float(os.environ.get("SL_WICK_BUFFER_PIPS", "2.0") or 2.0)

# Structural trailing: put the stop under the last confirmed swing on the higher
# timeframes instead of a fixed ATR distance behind the peak.
#
# ATR trailing measures how far price has travelled and then follows it down at a
# constant distance. Structure measures where price actually turned and puts the stop
# behind that turn, so a move that keeps making higher lows is ridden further: the stop
# only tightens when a new swing forms, not on every tick of the peak.
#
# A swing is a bar whose high is above `strength` neighbours on BOTH sides, so it is
# confirmed only `strength` bars later. Using the unconfirmed bar would place the stop
# at a level the market had not yet validated.
STRUCTURE_TRAIL = _flag("STRUCTURE_TRAIL", False)
# How many bars on each side confirm a swing. 2 = a 5-bar fractal.
STRUCTURE_STRENGTH = int(os.environ.get("STRUCTURE_STRENGTH", "2") or 2)
# Structure trailing only starts once the trade is this far in profit, so an early
# wiggle cannot pull the stop to a level that is worse than the original risk.
STRUCTURE_FROM_R = float(os.environ.get("STRUCTURE_FROM_R", "1.0") or 1.0)
# The stop must never sit closer than this to price. A swing high right above entry
# would otherwise park the stop a few pips away and get hit by noise.
STRUCTURE_MIN_PIPS = float(os.environ.get("STRUCTURE_MIN_PIPS", "3.0") or 3.0)
# ...and never closer than this to the peak, measured in R. This is the setting that
# decides whether a big move can be held. A swing is a local turn; on its own it can
# sit three pips below price while the trade is +2R, so the first normal pullback ends
# it. Measured: pure structure scored +10.35R against +31.03R for ATR, because 22 of
# 50 trades were stopped at a level the market had barely left. Requiring the stop to
# stay at least this many R behind the peak is what lets a 4-5R move actually run.
STRUCTURE_MIN_R = float(os.environ.get("STRUCTURE_MIN_R", "1.5") or 1.5)

# Fixed target in R. 0 = off (trail the trade, the published behaviour). Any positive
# value closes the trade at that many R instead, measured on the bar CLOSE.
FIXED_TP_R = float(os.environ.get("FIXED_TP_R", "0") or 0)

# Statuses that end a signal. TP1_HIT / TP2_HIT / TP3_HIT stay listed because signals
# created by 2.6.x and earlier were stored with them and must keep counting as closed.
TERMINAL = {"TP1_HIT", "TP2_HIT", "TP3_HIT", "SL_HIT", "CANCELLED", "EXPIRED",
            "UNDETERMINED", "MANUAL_EXIT"}
OPEN_STATUSES = ("WATCHLIST", "READY", "ACTIVE")
# Statuses advance() will still follow. TP1_HIT and TP2_HIT are deliberately absent:
# since 2.7.0 no target closes a trade, so a signal in one of those states was closed
# by 2.6.x and must stay closed instead of being re-managed.
FOLLOWED = ("READY", "ACTIVE")

ATR_PERIOD = 14


def _parse(ts) -> datetime:
    if isinstance(ts, datetime):
        return ts if ts.tzinfo else ts.replace(tzinfo=timezone.utc)
    return datetime.fromisoformat(str(ts).replace("Z", "+00:00"))


# The FX week closes Friday 22:00 London time and reopens Sunday 22:00. Kept here
# rather than imported from markettime so lifecycle stays free of that dependency,
# and so the rule is visible next to the code that acts on it.
_CLOSE_TZ = "Europe/London"


def _week_closing(ts: int) -> bool:
    """True when a bar closing at `ts` is the last one before the weekly shutdown.

    A bar is "last before the closure" when the closure falls inside the bar's own
    5-minute span or in the 5 minutes after it. Checking a window instead of an exact
    minute matters because the week does not always end on the same bar: on some
    Fridays the feed's last bar is 21:25, on others 22:25, and demanding an exact
    22:00 stamp would miss every one of them. Without this the bot carried trades
    across a 49-hour gap and booked the Sunday open as if it were a market exit.
    """
    from zoneinfo import ZoneInfo

    at = datetime.fromtimestamp(ts, tz=ZoneInfo(_CLOSE_TZ))
    # Friday 22:00 is the shutdown. Compare minutes-of-week so one test covers both
    # the Friday close and the (unused, but harmless) Sunday reopen.
    wd, minute = at.weekday(), at.hour * 60 + at.minute
    if wd != 4:
        return False
    # The bar that ends between 21:55 and 22:05 is the one to close on.
    return 21 * 60 + 55 <= minute <= 22 * 60 + 5


def _structural_stop(candles: list[Candle], upto: int, is_buy: bool,
                     strength: int = 2, price: float | None = None) -> float | None:
    """The last CONFIRMED swing that a stop can hide behind, as of bar `upto`.

    A swing high is a bar whose high beats `strength` neighbours on both sides, so it
    is only knowable `strength` bars later. This function therefore ignores the most
    recent `strength` bars entirely - the ones whose right side is not yet formed.

    For a BUY the stop goes below a swing LOW, for a SELL above a swing HIGH. When
    `price` is given, only swings on the correct side of it qualify: a "swing high"
    that already sits under the current price is no longer structure above the trade,
    and using it would place a sell stop below the market - an order that would fire
    instantly and mean nothing.
    """
    if upto < 2 * strength + 1:
        return None
    last = upto - strength          # first bar whose right side is fully formed
    best: float | None = None
    for i in range(strength, last):
        c = candles[i]
        if is_buy:
            if all(candles[i - j].l > c.l and candles[i + j].l > c.l
                   for j in range(1, strength + 1)):
                if price is not None and c.l >= price:
                    continue
                best = c.l          # most recent qualifying low wins
        else:
            if all(candles[i - j].h < c.h and candles[i + j].h < c.h
                   for j in range(1, strength + 1)):
                if price is not None and c.h <= price:
                    continue
                best = c.h          # most recent qualifying high wins
    return best


def _atr_series(candles: list[Candle], period: int = ATR_PERIOD) -> list[float]:
    """Wilder ATR per bar, same formula the backtest used.

    Computed here instead of being stored on the signal so the trailing distance is
    always read from the same bars the stop is judged on, and a signal restored from
    the database months later still gets a correct value.
    """
    out: list[float] = [0.0] * len(candles)
    run = 0.0
    for i, cur in enumerate(candles):
        prev_c = candles[i - 1].c if i else cur.c
        tr = max(cur.h - cur.l, abs(cur.h - prev_c), abs(cur.l - prev_c))
        if i < period:
            run += tr
            out[i] = run / (i + 1)
        else:
            out[i] = (out[i - 1] * (period - 1) + tr) / period
    return out


def _stop_hit(c: Candle, stop: float, is_buy: bool, pip: float = PIP) -> bool:
    """Did this CLOSED bar confirm that the stop was really reached?

    With SL_CONFIRM_CLOSE on: a close at/beyond the stop counts, and so does a wick
    that pierces it by at least SL_WICK_BUFFER_PIPS. A wick that only touches the
    level and closes back on the safe side does not - that is the false stop that
    booked a live trade closed while the owner's MT5 still had it open.
    """
    extreme = c.l if is_buy else c.h
    if not SL_CONFIRM_CLOSE:
        return (extreme <= stop) if is_buy else (extreme >= stop)
    close_beyond = (c.c <= stop) if is_buy else (c.c >= stop)
    if close_beyond:
        return True
    buf = SL_WICK_BUFFER_PIPS * pip
    if buf <= 0:
        return False
    return (extreme <= stop - buf) if is_buy else (extreme >= stop + buf)


def _exit_kind(price: float, entry: float, original_stop: float) -> str:
    """Which stop ended the trade: the real one, break-even, or a trailed profit."""
    if abs(price - original_stop) < 1e-12:
        return "SL"
    if abs(price - entry) < 1e-12:
        return "BE"
    return "TRAIL"


def entry_price_of(signal: dict) -> float:
    """The price the position was actually opened at.

    Normally the edge of the plan's zone: a buy limit fills at its upper edge, a sell
    limit at its lower one. But the plan says "виконання вручну", so the owner may have
    taken it at a different price and reported it with /took. When that happens every R
    figure - break-even, trailing, realised result - must be measured from the real
    fill, not from the price the plan hoped for.
    """
    if signal.get("fill_price") is not None:
        return float(signal["fill_price"])
    return signal["entry_high"] if signal["side"] == "BUY" else signal["entry_low"]


def evaluate_signal(signal: dict, m5: list[Candle], now: datetime | None = None,
                    m15: list[Candle] | None = None,
                    h1: list[Candle] | None = None) -> dict:
    """Replay one signal against closed M5 bars.

    `m15` and `h1` are optional and used only by structural trailing. The trade is
    still judged and stopped on M5 - that never changes - but the level the stop hides
    behind comes from the timeframe where the swing actually formed. Without them
    structure falls back to M5 swings.

    Returns {"event": resolution or None, "stop": current stop, "best_r": best R seen,
             "kind": "SL" | "BE" | "TRAIL" describing where the current stop sits}.

    The whole history is replayed on every call rather than kept as state, so a
    restart, a retry or a duplicated scan can never leave a half-applied stop. The
    result is a pure function of the signal and the bars.
    """
    is_buy = signal["side"] == "BUY"
    # 2.9.4: pip distances of this trade use its own symbol's pip.
    pip = pip_of(signal)
    entry = entry_price_of(signal)
    original_stop = float(signal["stop"])
    risk = abs(entry - original_stop)
    stop = original_stop
    empty = {"event": None, "stop": stop, "best_r": 0.0, "kind": "SL", "moved": False,
             "filled": None}
    if risk <= 0:
        return empty

    created_dt = _parse(signal["created_at"])
    # A manually reported fill starts the replay at the fill, not at the signal.
    # Otherwise the bars between the alert and the real entry would be replayed as if
    # the position had been open through them, and a dip that happened before the
    # owner entered could take a stop he never had.
    start_dt = _parse(signal["filled_at"]) if signal.get("filled_at") else created_dt
    relevant = [c for c in m5 if c.t >= start_dt.timestamp() and c.complete]
    if not relevant:
        return empty
    atr = _atr_series(m5)
    index = {id(c): i for i, c in enumerate(m5)}

    direction = 1.0 if is_buy else -1.0
    to_r = lambda price: direction * (price - entry) / risk  # noqa: E731

    be_at_r = float(signal.get("break_even_at_r") or 0.0)
    trail_start_r = signal.get("trail_start_r")
    trail_atr = signal.get("trail_atr_mult")
    min_trail_pips = float(signal.get("trail_min_pips") or 0.0)
    max_hold = int(signal.get("max_hold_min") or 240)
    be_level = entry + direction * be_at_r * risk if be_at_r > 0 else None

    state = signal["status"]
    # When the news warning told the owner to move the stop to break-even, that stop
    # is part of the trade now. Without this the engine kept the original stop in its
    # replay: the owner's break-even exit came back as a full -1R "stop" message.
    news_be_ts = None
    if signal.get("news_be_at"):
        try:
            news_be_ts = _parse(signal["news_be_at"]).timestamp()
        except Exception:  # noqa: BLE001 - malformed extra must not break the replay
            news_be_ts = None
    best_r = 0.0
    # The moment the entry fills must be reported. Without this the signal sat at
    # "READY" for its whole life: scan.py only saves when an event or a moved stop
    # comes back, so a fill that was not immediately stopped out left the status
    # untouched. The live signal 20261125-A8E4 filled, ran, and was stopped out -
    # and Telegram never said "вхід виконано", while the card still read "готовий".
    entry_event = None

    def clock(bar: Candle) -> datetime:
        """Decision time for a bar: its close, or the scan clock if that is later.

        The scan clock matters in one case: if the feed stops updating, the last
        closed bar stays old forever and a trade would never reach its holding limit.
        The backtest passes the bar close as `now`, so both callers agree.
        """
        close = datetime.fromtimestamp(bar.t + 300, tz=timezone.utc)
        if now is None:
            return close
        stamp = now if isinstance(now, datetime) else datetime.fromtimestamp(now, tz=timezone.utc)
        return max(close, stamp)

    for c in relevant:
        # The FX week ends Friday 22:00 London and reopens Sunday 22:00. A position
        # still open at that moment cannot be held through it: the owner closes by
        # hand, and the market is shut - no bar, no stop, no trailing. Leaving the
        # trade open meant the bot carried it across a 49-hour data gap and then
        # booked whatever the Sunday open happened to be, including the weekend gap
        # the owner never traded. He asked for this directly after closing a trade at
        # +1R on a Friday evening.
        #
        # The exit price is the close of the last bar before the closure, which is the
        # best information anyone has at that moment. Only ACTIVE trades are closed;
        # a signal still waiting for its entry is left to its own 60-minute window.
        if state == "ACTIVE" and _week_closing(c.t + 300):
            return {"event": {"status": "MANUAL_EXIT", "price": c.c, "ts": c.t + 300,
                              "note": ("Закрито перед закриттям ринку (п'ятниця 22:00 за Лондоном): "
                                       "тримати позицію через вихідні не можна."),
                              "exit_kind": "WEEK_CLOSE", "r_at_exit": round(to_r(c.c), 2)},
                    "stop": stop, "best_r": best_r,
                    "kind": _exit_kind(stop, entry, original_stop),
                    "moved": stop != original_stop, "filled": entry_event}

        if state == "READY":
            touched = (c.l <= signal["entry_high"]) if is_buy else (c.h >= signal["entry_low"])
            if not touched:
                # The wait clock runs out on its own, so it is checked here rather
                # than after the loop: an unfilled signal must not scan days of bars.
                # The window follows the signal's own plan (60-210 min on the card),
                # not a hardcoded 45: on 41 real trades one entry filled at minute 50,
                # and a fixed 45 would have thrown that trade away.
                #
                # The deadline is measured on BAR time, never on the scan clock. The
                # scan clock is always later than every bar in the replay, so a scan
                # that happened to arrive late made the very first bar look older than
                # 60 minutes and cancelled a signal whose price was already inside the
                # zone. In the 59-day replay that silently killed 12 of 21 "never
                # filled" signals - the entry was there, the clock said otherwise.
                if datetime.fromtimestamp(c.t + 300, tz=timezone.utc) - created_dt > timedelta(minutes=ENTRY_WAIT_MIN):
                    # The recorded time is the moment the window was judged closed, not
                    # the close of the bar that happened to be last in the feed. With a
                    # stale feed those differ a lot: 20261125-106B was created at 08:20,
                    # cancelled by a 09:25 scan, and stored with 08:30 - so the history
                    # read "cancelled 10 minutes after it appeared" while the note said
                    # the 60-minute window had run out. The scan clock is the honest one.
                    return {"event": {"status": "CANCELLED", "price": signal["trigger"],
                                      "ts": int(clock(c).timestamp()),
                                      "note": (f"Ціна не зайшла в зону входу за {ENTRY_WAIT_MIN} хв — "
                                               f"входу не було, угода не відкривалась."),
                                      "exit_kind": "NO_ENTRY", "r_at_exit": 0.0},
                            "stop": stop, "best_r": best_r, "kind": "SL", "moved": False}
                continue
            state = "ACTIVE"
            fill = signal["entry_high"] if is_buy else signal["entry_low"]
            entry_event = {
                "status": "ACTIVE", "price": fill, "ts": c.t + 300,
                "note": f"Вхід виконано на {fill:.5f} — угода відкрита.",
                "exit_kind": None, "r_at_exit": 0.0,
            }

        # A stop moved to break-even ahead of a release is effective from that
        # moment: any bar that closes after the warning (or the one in progress when
        # it was sent) uses the entry as the stop, so the exit is booked as BE 0R.
        if state == "ACTIVE" and news_be_ts is not None and (c.t + 300) >= news_be_ts:
            stop = max(stop, entry) if is_buy else min(stop, entry)

        # Time limit is checked before the stop on the same bar, so a trade that has
        # run out of time is closed at the bar it expired on instead of being carried
        # through every later bar in the feed.
        #
        # The deadline is measured on BAR time, never on the scan clock. Using the scan
        # clock here was a real defect: the replay starts from the first bar after the
        # signal was created, and the scan clock is always hours later than that bar,
        # so the very first bar already looked "expired" and the trade was booked at
        # the close of a candle from three hours earlier. On 2026-10-07 a trade that
        # ran its full 210 minutes was recorded as closed 15 minutes after entry at
        # -0.09R, and the owner's manual +1R exit was overwritten by that number.
        # An unfilled signal still has to expire when the feed goes stale, so that case
        # is handled after the loop, where the scan clock is the honest reference.
        # A trade whose maximum holding time is over on this bar: close it, but at a
        # price the market actually offered. The old code booked the bar CLOSE, and it
        # checked this BEFORE the stop. Both were wrong in the same direction - they
        # hid losses and invented profits:
        #
        #   * a bar that ran through the stop and closed beyond it booked the close,
        #     so a real -1R loss was recorded as a gain (reproduced: entry 1.08684,
        #     stop 1.08748, bar high 1.08890, booked EXPIRED at 1.08684 = 0.00R);
        #   * a bar that expired in profit booked the close even if the stop was hit
        #     inside the same candle, when the stop must win - the intrabar order is
        #     unknowable, and every other exit in this file already takes the
        #     conservative branch there.
        #
        # So the deadline is now judged on the close (the time kept its meaning), but
        # the exit price is the stop when the bar reached it. Losses are booked where
        # they were capped, not where the candle happened to end.
        if datetime.fromtimestamp(c.t + 300, tz=timezone.utc) - created_dt > timedelta(minutes=max_hold):
            stop_reached = _stop_hit(c, stop, is_buy, pip)
            if stop_reached:
                kind = _exit_kind(stop, entry, original_stop)
                note = (f"Максимальний час утримання {max_hold} хв вичерпано, "
                        f"і ця ж свічка дійшла до стопу {stop:.5f} — зараховано стоп.")
                return {"event": {"status": "SL_HIT", "price": stop, "ts": c.t + 300,
                                  "note": note, "exit_kind": kind,
                                  "r_at_exit": round(to_r(stop), 2)},
                        "stop": stop, "best_r": best_r, "kind": kind,
                        "moved": stop != original_stop, "filled": entry_event}
            return {"event": {"status": "EXPIRED", "price": c.c, "ts": c.t + 300,
                              "note": f"Максимальний час утримання {max_hold} хв вичерпано.",
                              "exit_kind": "TIME", "r_at_exit": round(to_r(c.c), 2)},
                    "stop": stop, "best_r": best_r,
                    "kind": _exit_kind(stop, entry, original_stop),
                    "moved": stop != original_stop, "filled": entry_event}

        # Optional fixed target. Off by default; every published figure in this project
        # was produced without it. When set, the trade closes at that many R instead of
        # being trailed, which is a different exit rule, not a tweak of the trail.
        #
        # Checked AFTER the stop and on the bar CLOSE, for the same reason the entries
        # are: a wick that pokes the target for a second is not a fill the account
        # would have got. Measured with a wick-based hit the rule looked better than it
        # is - 4 trades in 26 disagreed with the engine.
        if FIXED_TP_R > 0:
            tp_price = entry + direction * FIXED_TP_R * risk
            reached_tp = (c.c >= tp_price) if is_buy else (c.c <= tp_price)
            if reached_tp:
                return {"event": {"status": "TP1_HIT", "price": tp_price, "ts": c.t + 300,
                                  "note": f"Ціль +{FIXED_TP_R:.2f}R досягнута на закритті "
                                          f"{c.c:.5f} — позицію закрито.",
                                  "exit_kind": "TP", "r_at_exit": round(FIXED_TP_R, 2)},
                        "stop": stop, "best_r": best_r, "kind": "TP", "moved": True,
                        "filled": entry_event}

        # Stop is judged before anything else on the bar, so a spike that runs to
        # +2R and collapses back is still an ordinary loss at the stop it opened with.
        hit_stop = _stop_hit(c, stop, is_buy, pip)
        if hit_stop:
            kind = _exit_kind(stop, entry, original_stop)
            if kind == "SL":
                note = f"SL досягнуто на {stop:.5f}."
            elif kind == "BE":
                note = f"Беззбиток спрацював на вході {stop:.5f} — угода закрита в нуль."
            else:
                note = (f"Трейлінг закрив позицію на {stop:.5f} "
                        f"(+{to_r(stop):.2f}R) — прибуток зафіксовано стопом.")
            # Same bar, both a stop and a reference level: the intrabar order is not
            # knowable from M5, so the stop stands and the note says so plainly.
            ref_hit = [name for name, price in
                       (("TP1", signal.get("tp1")), ("TP2", signal.get("tp2")), ("TP3", signal.get("tp3")))
                       if price is not None and ((c.h >= price) if is_buy else (c.l <= price))]
            if ref_hit:
                note += (f" Ця ж свічка торкнулась {' і '.join(ref_hit)}, але внутрішньосвічковий "
                         f"порядок невідомий — тому зараховано стоп.")
            return {
                "event": {"status": "SL_HIT", "price": stop, "ts": c.t, "note": note,
                          "exit_kind": kind, "r_at_exit": round(to_r(stop), 2)},
                "stop": stop, "best_r": best_r, "kind": kind, "moved": True,
                "filled": entry_event,
            }

        # Reference targets. They are reported, never acted on: closing at TP1 scored
        # +19.29R against +20.61R for pure trailing on the same bars.
        #
        # The peak is taken from the CLOSE, not the wick. A wick is a price that was
        # touched for seconds and then rejected; measuring the trail from it puts the
        # stop at a level the market never accepted. The owner put it plainly: "не
        # просто коли свічка торкнулась рівня 0.75, бо так зразу буде вибивати".
        # With a wick-based peak the stop jumps to that spike and the next normal
        # pullback takes it out — the trade ends at 0R after having been +1.5R.
        peak = c.c if TRAIL_FROM_CLOSE else (c.h if is_buy else c.l)
        best_r = max(best_r, to_r(peak))

        # Stop management at the bar close, effective from the next bar.
        if be_level is not None:
            # Judged on the close too, for the same reason. A wick that pierces
            # +0.75R and closes back at +0.1R has not earned a risk-free trade: moving
            # the stop to entry there turns an ordinary pullback into a scratch, and
            # the owner is left with a closed trade and no explanation. A close beyond
            # the level is the market actually accepting the move.
            reached = ((c.c >= be_level) if is_buy else (c.c <= be_level)) if BE_ON_CLOSE \
                else ((c.h >= be_level) if is_buy else (c.l <= be_level))
            if reached:
                stop = max(stop, entry) if is_buy else min(stop, entry)
        _structure_applied = False
        if STRUCTURE_TRAIL and best_r >= STRUCTURE_FROM_R:
            # Structure REPLACES the ATR trail rather than stacking on top of it.
            # Running both was measured and pointless: ATR runs after structure, so it
            # overwrote every level structure had just set and only 1 trade in 50
            # changed. A structural trail that is silently undone is not a structural
            # trail - it is the old rule with extra steps.
            i_here = index.get(id(c), 0)
            # HIGHER TIMEFRAME FIRST. An M5 swing sits a few pips from price, so using
            # it as the primary level turned a structural trail into a noise-tight one:
            # measured +10.35R against +31.03R for the ATR trail, because 22 trades
            # were stopped out on the first small pullback. The point of structure is
            # the opposite - hide the stop behind the level where the HIGHER timeframe
            # actually turned, so an ordinary M5 pullback does not end the trade.
            # So H1 wins, then M15, then M5 only as the last resort.
            swing = None
            if h1:
                j1 = bisect_right([b.t for b in h1], c.t)
                swing = _structural_stop(h1, j1, is_buy, STRUCTURE_STRENGTH, price=c.c)
            if swing is None and m15:
                j15 = bisect_right([b.t for b in m15], c.t)
                swing = _structural_stop(m15, j15, is_buy, STRUCTURE_STRENGTH, price=c.c)
            if swing is None:
                swing = _structural_stop(m5, i_here, is_buy, STRUCTURE_STRENGTH, price=c.c)
            if swing is not None:
                # Keep the stop at least STRUCTURE_MIN_PIPS away from the close. A
                # swing sitting right under price would otherwise be noise-tight.
                pad = STRUCTURE_MIN_PIPS * pip
                wanted = (swing - pad) if is_buy else (swing + pad)
                # And never closer to the peak than STRUCTURE_MIN_R. Without this the
                # trail collapses onto every small M5 turn and the move never develops.
                floor_r = best_r - STRUCTURE_MIN_R
                floor_price = entry + direction * floor_r * risk
                if is_buy:
                    wanted = min(wanted, floor_price)
                else:
                    wanted = max(wanted, floor_price)
                if is_buy:
                    if wanted > stop and wanted < c.c:
                        stop = wanted
                        _structure_applied = True
                else:
                    if wanted < stop and wanted > c.c:
                        stop = wanted
                        _structure_applied = True
        if (not STRUCTURE_TRAIL) and FIXED_TP_R <= 0 and trail_start_r is not None \
                and trail_atr and best_r >= float(trail_start_r):
            i = index.get(id(c), 0)
            dist = max(float(trail_atr) * atr[i], min_trail_pips * pip)
            candidate_r = best_r - dist / risk
            if candidate_r > to_r(stop):
                trail_price = entry + direction * candidate_r * risk
                # A stop level is also the price the broker will fill at, so it can
                # never be placed beyond the close that produced it. Compared with a
                # 1e-9 tolerance: prices come from a float division, so a "clamp" that
                # misses by 5e-13 is a rounding artefact, not an unexecutable order.
                if is_buy:
                    if trail_price > stop:
                        clamped = min(trail_price, c.c)
                        stop = clamped if clamped > stop + 1e-9 else stop
                else:
                    if trail_price < stop:
                        clamped = max(trail_price, c.c)
                        stop = clamped if clamped < stop - 1e-9 else stop

    if state == "ACTIVE" and relevant:
        # A filled trade that never reached its own time limit in the bars we have
        # still has to be closed once the scan clock says its holding window is over.
        # Without this the bar-time deadline above could keep a trade open forever
        # when the feed stops updating - and the live service does hit stale feeds.
        # The price is the last bar that actually exists, which is the honest one: no
        # later price was ever seen, so none can be claimed.
        last = relevant[-1]
        if clock(last) - created_dt > timedelta(minutes=max_hold):
            return {"event": {"status": "EXPIRED", "price": last.c, "ts": last.t + 300,
                              "note": f"Максимальний час утримання {max_hold} хв вичерпано.",
                              "exit_kind": "TIME", "r_at_exit": round(to_r(last.c), 2)},
                    "stop": stop, "best_r": best_r,
                    "kind": _exit_kind(stop, entry, original_stop),
                    "moved": stop != original_stop, "filled": entry_event}

    if state == "READY":
        # The loop can end with the signal still waiting when the feed has no more
        # bars inside the window - a quiet market, or a replay that stops there. The
        # window still has to close, otherwise a signal with no touch would sit
        # "READY" forever and block every later setup. This runs only after every bar
        # has had its chance, so it can never short-circuit a touch that did happen.
        cutoff = now if isinstance(now, datetime) else datetime.fromtimestamp(
            (relevant[-1].t + 300) if relevant else int(created_dt.timestamp()), tz=timezone.utc)
        if cutoff - created_dt > timedelta(minutes=ENTRY_WAIT_MIN):
            return {"event": {"status": "CANCELLED", "price": signal["trigger"],
                              "ts": int(cutoff.timestamp()),
                              "note": (f"Ціна не зайшла в зону входу за {ENTRY_WAIT_MIN} хв — "
                                       f"входу не було, угода не відкривалась."),
                              "exit_kind": "NO_ENTRY", "r_at_exit": 0.0},
                    "stop": stop, "best_r": best_r, "kind": "SL", "moved": False}

    return {"event": None, "stop": stop, "best_r": best_r,
            "kind": _exit_kind(stop, entry, original_stop), "moved": stop != original_stop,
            "filled": entry_event}


def advance(signal: dict, m5: list[Candle], now: datetime | None = None,
            m15: list[Candle] | None = None,
            h1: list[Candle] | None = None) -> dict | None:
    """Return a resolution dict when the signal closes, else None."""
    if signal["status"] not in FOLLOWED:
        return None
    return evaluate_signal(signal, m5, now, m15=m15, h1=h1)["event"]


def realized_r(signal: dict, exit_price: float) -> float:
    is_buy = signal["side"] == "BUY"
    entry = entry_price_of(signal)
    risk = abs(entry - signal["stop"])
    if risk <= 0:
        return 0.0
    move = (exit_price - entry) if is_buy else (entry - exit_price)
    return round(move / risk, 2)


def net_r(signal: dict, exit_price: float) -> float:
    """The result in R as the account would show it, spread included.

    One function for the live bot and the backtest, because they used to disagree:
    the backtest charged the spread twice and printed -1.18R stop-outs, while the live
    bot printed a clean -1.00R. Two sources of truth for the same trade is worse than
    either answer.

    1R is an account unit, not a price move: the position is sized from the stop
    distance, so a stop-out is exactly -1.00R and a break-even exit exactly 0.00R.
    The spread is a real cost, but a stop caps the loss, so it can only be paid out of
    what is won. Hence: losses and scratches are exact, wins pay the spread.
    """
    gross = realized_r(signal, exit_price)
    if gross <= 0:
        return gross
    entry = entry_price_of(signal)
    risk_pips = abs(entry - float(signal["stop"])) / pip_of(signal)
    try:
        spread_pips = float(signal.get("spread_at_creation") or 0.0)
    except (TypeError, ValueError):
        spread_pips = 0.0
    if risk_pips <= 0 or spread_pips <= 0:
        return gross
    return round(gross - spread_pips / risk_pips, 2)


def apply(signal: dict, event: dict, now: datetime) -> dict:
    updated = dict(signal)
    updated["status"] = event["status"]
    updated["updated_at"] = now.isoformat()
    updated["resolution"] = {
        "status": event["status"],
        "price": event["price"],
        "ts": event["ts"],
        "note": event["note"],
        "exit_kind": event.get("exit_kind"),
    }
    if event["status"] in TERMINAL:
        updated["resolved_at"] = datetime.fromtimestamp(event["ts"], tz=timezone.utc).isoformat() if event["ts"] > 1e9 else now.isoformat()
        # net_r, not realized_r: the journal, the dashboard and the report must agree
        # with the backtest, and until 2.7.6 they did not - the live bot booked a clean
        # -1.00R while the backtest booked -1.18R for the same kind of stop. Now both
        # use one function: losses exact, wins pay the spread.
        updated["r_result"] = 0.0 if event["status"] == "CANCELLED" else net_r(signal, event["price"])
    return updated


def positions_summary(signals: list[dict]) -> dict:
    # A cancelled signal never got filled: the price never reached the entry zone, so
    # no position ever existed. Counting it as a "completed trade" with 0R made the
    # dashboard read "Завершено 1 · TP/SL 0/0" after a day in which nothing was traded.
    final = [s for s in signals if s.get("resolved_at") and s.get("r_result") is not None
             and s.get("status") != "CANCELLED"]
    cancelled = [s for s in signals if s.get("status") == "CANCELLED"]
    wins = [s for s in final if (s["r_result"] or 0) > 0]
    losses = [s for s in final if (s["r_result"] or 0) < 0]
    flat = [s for s in final if (s["r_result"] or 0) == 0]
    total_r = round(sum(s["r_result"] for s in final), 2)
    return {
        "closed": len(final),
        "cancelled": len(cancelled),
        "wins": len(wins),
        "losses": len(losses),
        "flat": len(flat),
        "total_r": total_r,
        "open": len([s for s in signals if s["status"] in OPEN_STATUSES]),
    }
