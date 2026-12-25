"""Deterministic self-tests.

No network, no Telegram, no production database. Each check exercises a rule that the
live system depends on, so the dashboard can prove the logic is intact after a deploy.

Run:  python3 selftest.py
"""
from __future__ import annotations

import os
import tempfile
from datetime import datetime, timedelta, timezone

from analysis import day_week_levels
from config import ENV, PIP, Risk
from datafeed import Candle, aggregate, validate_candles
from lifecycle import advance, evaluate_signal
from markettime import LON, NY, WAW, market_closed, news_risk, session_info
import notify
from notify import format_signal
from signals import Candidate

UTC = timezone.utc


def _c(t: int, o: float, h: float, l: float, c: float, complete: bool = True) -> Candle:
    return Candle(t, o, h, l, c, 0.0, complete)


# ---------------------------------------------------------------- time & sessions
def test_dst_offsets() -> tuple[bool, str]:
    """London must be UTC+1 in July and UTC+0 in January — no hardcoded offsets."""
    jul = datetime(2026, 7, 15, 12, 0, tzinfo=UTC).astimezone(LON)
    jan = datetime(2026, 1, 15, 12, 0, tzinfo=UTC).astimezone(LON)
    ny_jul = datetime(2026, 7, 15, 12, 0, tzinfo=UTC).astimezone(NY)
    ny_jan = datetime(2026, 1, 15, 12, 0, tzinfo=UTC).astimezone(NY)
    ok = (
        jul.utcoffset() == timedelta(hours=1)
        and jan.utcoffset() == timedelta(0)
        and ny_jul.utcoffset() == timedelta(hours=-4)
        and ny_jan.utcoffset() == timedelta(hours=-5)
        and jul.tzname() == "BST"
    )
    return ok, f"London {jul.tzname()}/{jan.tzname()}, NY {ny_jul.tzname()}/{ny_jan.tzname()}"


def test_warsaw_display() -> tuple[bool, str]:
    winter = datetime(2026, 1, 15, 12, 0, tzinfo=UTC).astimezone(WAW)
    summer = datetime(2026, 7, 15, 12, 0, tzinfo=UTC).astimezone(WAW)
    ok = winter.utcoffset() == timedelta(hours=1) and summer.utcoffset() == timedelta(hours=2)
    return ok, f"Europe/Warsaw offset +{winter.utcoffset().seconds // 3600}h winter, +{summer.utcoffset().seconds // 3600}h summer"


def test_dst_boundary_hours() -> tuple[bool, str]:
    """2026-03-29 01:00 London jumps to 02:00; the session clock must not break."""
    before = datetime(2026, 3, 29, 0, 30, tzinfo=UTC).astimezone(LON)
    after = datetime(2026, 3, 29, 1, 30, tzinfo=UTC).astimezone(LON)
    ok = before.hour == 0 and after.hour == 2 and before.utcoffset() != after.utcoffset()
    return ok, f"{before.strftime('%H:%M %Z')} → {after.strftime('%H:%M %Z')}"


def test_market_closure() -> tuple[bool, str]:
    sat = datetime(2026, 11, 21, 12, 0, tzinfo=UTC)
    fri_early = datetime(2026, 11, 20, 20, 0, tzinfo=UTC)
    fri_late = datetime(2026, 11, 20, 23, 0, tzinfo=UTC)
    sun_early = datetime(2026, 11, 22, 21, 0, tzinfo=UTC)
    sun_late = datetime(2026, 11, 22, 23, 0, tzinfo=UTC)
    ok = (
        market_closed(sat)
        and not market_closed(fri_early)
        and market_closed(fri_late)
        and market_closed(sun_early)
        and not market_closed(sun_late)
    )
    return ok, "Sat closed, Fri 20:00 open, Fri 23:00 closed, Sun 21:00 closed, Sun 23:00 open"


def test_session_windows() -> tuple[bool, str]:
    london = session_info(datetime(2026, 11, 23, 9, 0, tzinfo=UTC))
    overlap = session_info(datetime(2026, 11, 23, 14, 0, tzinfo=UTC))
    asia = session_info(datetime(2026, 11, 23, 3, 0, tzinfo=UTC))
    ok = (
        london.active == "London"
        and london.in_killzone
        and overlap.active == "Overlap"
        and overlap.quality == "PRIME"
        and asia.active == "Asia"
        and asia.quality == "LOW"
    )
    return ok, f"09:00 {london.active}/{london.quality}, 14:00 {overlap.active}, 03:00 {asia.active}"


# ---------------------------------------------------------------- news gate
def _ev(title: str, at: datetime, currency: str = "USD", impact: str = "high") -> dict:
    return {"title": title, "currency": currency, "impact": impact, "time_utc": at, "id": "x", "source": "t"}


def test_news_blackout() -> tuple[bool, str]:
    now = datetime(2026, 11, 23, 12, 0, tzinfo=UTC)
    cases = {
        "blocked_before": (news_risk([_ev("US CPI y/y", now + timedelta(minutes=5))], now, 20, 15).level, "BLOCKED"),
        "elevated": (news_risk([_ev("US CPI y/y", now + timedelta(minutes=40))], now, 20, 15).level, "ELEVATED"),
        "blocked_after": (news_risk([_ev("US CPI y/y", now - timedelta(minutes=10))], now, 20, 15).level, "BLOCKED"),
        "clear": (news_risk([_ev("US CPI y/y", now + timedelta(hours=8))], now, 20, 15).level, "NONE"),
        "other_currency": (news_risk([_ev("JPY CPI", now + timedelta(minutes=2), "JPY")], now, 20, 15).level, "NONE"),
        "low_impact": (news_risk([_ev("Fed speaker", now + timedelta(minutes=2), "USD", "low")], now, 20, 15).level, "NONE"),
    }
    failed = [k for k, (got, want) in cases.items() if got != want]
    return not failed, "ok" if not failed else f"failed: {failed}"


# ---------------------------------------------------------------- lifecycle
def _signal(**over) -> dict:
    base = {
        "id": "TEST-1",
        "symbol": "EURUSD=X",
        "side": "BUY",
        "status": "READY",
        "grade": "A",
        "score": 78,
        "setup": "FVG_PULLBACK",
        "created_at": datetime(2026, 11, 23, 10, 0, tzinfo=UTC).isoformat(),
        "updated_at": datetime(2026, 11, 23, 10, 0, tzinfo=UTC).isoformat(),
        "entry_low": 1.0995,
        "entry_high": 1.1005,
        "trigger": 1.1000,
        "stop": 1.0985,
        "tp1": 1.1030,
        "tp2": 1.1050,
        "tp3": None,
        "rr": 2.0,
        "risk_pips": 15.0,
        "reward_pips": 30.0,
        "expected_hold_min": 60,
        "max_hold_min": 240,
        "session": "London",
        "quote_at_creation": 1.1000,
        "spread_at_creation": 1.2,
        "provider": "Yahoo Finance (free) · spread припущений",
        "context": {"h4": "H4 range", "h1": "H1 bull", "m15": "M15 bull", "m5": "close above zone",
                    "liquidity": "2 вище", "levels": "PDH 1.1040"},
        "why": ["Ціна повернулась у FVG."],
        "cancel_rules": ["M5 закрилась за рівнем інвалідації."],
        "invalidations": ["Закриття M5 нижче 1.09850."],
        "news_risk": "NONE: чисто",
        "position_size": {"lots": 0.23, "risk_amount": 35.0, "note": "0.35%"},
        # Exit rule defaults, so a test that does not care about them still builds a
        # signal shaped like a real 2.7.0 one.
        "break_even_at_r": 0.75,
        "trail_start_r": 1.5,
        "trail_atr_mult": 1.0,
        "trail_min_pips": 1.5,
    }
    base.update(over)
    return base


T0 = int(datetime(2026, 11, 23, 10, 0, tzinfo=UTC).timestamp())


def test_lifecycle_sl() -> tuple[bool, str]:
    now = datetime(2026, 11, 23, 10, 10, tzinfo=UTC)
    sig = _signal()
    # Since 2.8.16 a stop needs the bar to confirm it: a close beyond the stop (or
    # a wick more than 2 pips through it). This bar closes below 1.0985.
    event = advance(sig, [_c(T0, 1.1000, 1.1006, 1.0982, 1.0983)], now)
    ok = event is not None and event["status"] == "SL_HIT"
    return ok, event["status"] if event else "no event"


def test_wick_touching_stop_does_not_close_trade() -> tuple[bool, str]:
    """Live case 2026-12-16: a wick below the stop that closed back above it.

    The owner's MT5 never reached that price and his trade stayed open, while the
    bot sent "🛑 стоп" on the low of the 09:20 UTC M5 bar (1.07135, close 1.07181).
    """
    filled = datetime(2026, 12, 16, 8, 50, tzinfo=UTC)
    sig = _signal(id="TEST-WICK", status="ACTIVE", fill_price=1.07250,
                  stop=1.07150, trail_stop=1.07150,
                  created_at=filled.isoformat(), filled_at=filled.isoformat(),
                  updated_at=filled.isoformat())
    now = datetime(2026, 12, 16, 9, 25, tzinfo=UTC)
    bars = [_c(int(filled.timestamp()), 1.07158, 1.07181, 1.07135, 1.07181)]
    state = evaluate_signal(sig, bars, now)
    ok = state["event"] is None
    return ok, "no stop on a 1.5-pip wick that closed back" if ok else f"closed as {state['event']['status']}"


def test_stop_confirmed_by_close_or_deep_wick() -> tuple[bool, str]:
    """A real stop still closes: close beyond it, or a wick far through it."""
    filled = datetime(2026, 11, 23, 10, 0, tzinfo=UTC)
    sig = _signal(id="TEST-CONF", status="ACTIVE", fill_price=1.1005,
                  created_at=filled.isoformat(), filled_at=filled.isoformat(),
                  updated_at=filled.isoformat())
    now = datetime(2026, 11, 23, 10, 10, tzinfo=UTC)
    # low only 1 pip past the stop; the CLOSE (1.0983) is below 1.0985.
    by_close = advance(sig, [_c(T0 + 300, 1.1000, 1.1002, 1.0984, 1.0983)], now)
    # closes back at 1.0995, but the wick goes 3 pips through the stop.
    by_wick = advance(sig, [_c(T0 + 300, 1.1000, 1.1002, 1.0982, 1.0995)], now)
    ok = (
        by_close is not None and by_close["status"] == "SL_HIT"
        and by_close["price"] == 1.0985 and by_close["exit_kind"] == "SL"
        and by_wick is not None and by_wick["status"] == "SL_HIT"
        and by_wick["price"] == 1.0985
    )
    return ok, (f"close→{by_close['status'] if by_close else None}, "
                f"deep wick→{by_wick['status'] if by_wick else None}")


def test_lifecycle_tp1() -> tuple[bool, str]:
    """Since 2.7.0 a target must NOT close the position; only the stop does."""
    now = datetime(2026, 11, 23, 10, 10, tzinfo=UTC)
    event = advance(_signal(), [_c(T0, 1.1000, 1.1032, 1.0998, 1.1028)], now)
    ok = event is None
    return ok, "TP leaves the trade open" if ok else f"closed at {event['status']}"


def test_lifecycle_ambiguous_candle() -> tuple[bool, str]:
    """One M5 bar hitting both SL and a target must be scored as SL, and say why."""
    now = datetime(2026, 11, 23, 10, 10, tzinfo=UTC)
    event = advance(_signal(), [_c(T0, 1.1000, 1.1035, 1.0980, 1.1030)], now)
    ok = event is not None and event["status"] == "SL_HIT"
    return ok, event["status"] + " (conservative)" if event else "no event"


def test_lifecycle_late_scan_still_fills() -> tuple[bool, str]:
    """A late scan must not cancel a signal whose price already touched the zone.

    This was a real defect, not a hypothetical one. The window was measured on the
    scan clock, which is always later than every replayed bar, so the first bar could
    look older than 60 minutes before it was ever examined. In the 59-day replay it
    cancelled 12 signals whose entry had already been touched - the journal showed
    "price never reached the zone" while the bars showed it 10 pips inside.
    """
    from lifecycle import ENTRY_WAIT_MIN

    base = _signal()  # BUY, zone 1.0995–1.1005
    # Bar 1 misses the zone, bar 2 touches it (low 1.1000 is inside 1.0995–1.1005).
    bars = [_c(T0, 1.1010, 1.1014, 1.1008, 1.1012),
            _c(T0 + 300, 1.1010, 1.1012, 1.1000, 1.1002)]
    created = datetime(2026, 11, 23, 10, 0, tzinfo=UTC)

    # Same bars, only the scan moment differs: prompt vs well past the window.
    prompt = evaluate_signal(base, bars, created + timedelta(minutes=10))
    stale = evaluate_signal(base, bars, created + timedelta(minutes=ENTRY_WAIT_MIN + 30))
    ok = (prompt["event"] is None and prompt.get("filled") is not None
          and stale["event"] is None and stale.get("filled") is not None)
    return ok, (f"скан +10 хв: вхід={prompt.get('filled') is not None}, "
                f"скан +{ENTRY_WAIT_MIN + 30} хв: вхід={stale.get('filled') is not None}, "
                f"подія={stale['event']['status'] if stale['event'] else 'немає'}")


def test_liquidity_sweep_can_ever_fire() -> tuple[bool, str]:
    """A sweep must be compared with the bars BEFORE it, not with itself.

    Real defect found in 2.7.8: `prior = recent[:-1]` still contained `prev`, the bar
    that does the sweeping, so `prev.l < min(c.l for c in prior)` compared a bar with a
    range that included it. That is never true, in any market, so LIQUIDITY_SWEEP_MSS
    produced zero candidates in all 59 days of the replay while looking healthy in the
    journal - it simply never appeared. With the range ending before `prev`, the same
    bars yield one BUY candidate.
    """
    import signals as sig_mod
    from analysis import analyse
    from datafeed import Quality, Quote, Snapshot

    now = datetime(2026, 11, 23, 10, 0, tzinfo=UTC)
    ts = int(now.timestamp())

    # Quiet 1.0990-1.1000 range, then a bar that takes the low and closes back inside,
    # then a reclaim bar that closes above the sweep bar's high.
    m5 = [_c(ts - (60 - i) * 300, 1.0995, 1.1000, 1.0990, 1.0994) for i in range(60)]
    m5[-2] = _c(ts - 600, 1.0994, 1.0996, 1.0986, 1.0992)
    m5[-1] = _c(ts - 300, 1.0992, 1.1002, 1.0990, 1.1000)
    m15 = [_c(ts - (40 - i) * 900, 1.0992, 1.1004, 1.0988, 1.0995) for i in range(40)]

    quote = Quote(bid=1.0999, ask=1.1001, mid=1.1000, spread_pips=1.2, ts=now,
                  provider="test", live=True, spread_is_assumed=True)
    snap = Snapshot(quote=quote, candles={"M5": m5, "M15": m15},
                    quality=Quality(True, "VERIFIED"), validator=None, generated_at=now)
    frames = {tf: analyse(tf, m5 if tf == "M5" else m15) for tf in ("M5", "M15")}
    frames["H1"] = analyse("H1", m15)
    frames["H4"] = analyse("H4", m15)

    found = sig_mod.detect_setups(snap, frames, [], 5.0, 35.0)
    sweeps = [c for c in found if c.setup == "LIQUIDITY_SWEEP_MSS"]
    ok = len(sweeps) == 1 and sweeps[0].side == "BUY" and sweeps[0].risk_pips > 0
    return ok, (f"знайдено сетапів {len(found)}, із них sweep {len(sweeps)}"
                + (f" ({sweeps[0].side}, {sweeps[0].risk_pips} pips)" if sweeps else ""))


def test_lifecycle_cancel() -> tuple[bool, str]:
    # The entry window is ENTRY_WAIT_MIN (60), so a scan at exactly 60 minutes must
    # still be waiting; a little later the signal is closed as never filled.
    from lifecycle import ENTRY_WAIT_MIN

    created = datetime(2026, 11, 23, 10, 0, tzinfo=UTC)
    # BUY entry zone is 1.0995–1.1005, so a bar must stay ABOVE 1.1005 to miss it.
    bar = _c(T0, 1.1010, 1.1014, 1.1008, 1.1012)
    on_time = advance(_signal(), [bar], created + timedelta(minutes=ENTRY_WAIT_MIN))
    late = advance(_signal(), [bar], created + timedelta(minutes=ENTRY_WAIT_MIN + 5))
    ok = (on_time is None and late is not None and late["status"] == "CANCELLED"
          and late.get("exit_kind") == "NO_ENTRY")
    return ok, (f"на {ENTRY_WAIT_MIN} хв: {on_time['status'] if on_time else 'чекає'}, "
                f"після: {late['status'] if late else 'чекає'}/"
                f"{(late or {}).get('exit_kind')}")


def test_lifecycle_expiry() -> tuple[bool, str]:
    created = datetime(2026, 11, 23, 6, 0, tzinfo=UTC)
    now = datetime(2026, 11, 23, 10, 30, tzinfo=UTC)
    sig = _signal(status="ACTIVE", created_at=created.isoformat())
    bars = [_c(int((created + timedelta(minutes=i * 5)).timestamp()), 1.1000, 1.1002, 1.0998, 1.1000) for i in range(1, 6)]
    event = advance(sig, bars, now)
    ok = event is not None and event["status"] == "EXPIRED"
    return ok, event["status"] if event else "no event"


def test_lifecycle_ignores_incomplete_bar() -> tuple[bool, str]:
    now = datetime(2026, 11, 23, 10, 2, tzinfo=UTC)
    event = advance(_signal(), [_c(T0, 1.1000, 1.1035, 1.0980, 1.1030, complete=False)], now)
    return event is None, "incomplete bar ignored" if event is None else "reacted to open bar"


# ---------------------------------------------------------------- data hygiene
def test_h4_aggregation() -> tuple[bool, str]:
    start = 1795300000 - (1795300000 % 14400)
    hours = [_c(start + i * 3600, 1.1000 + i * 0.0001, 1.1005 + i * 0.0001, 1.0995 + i * 0.0001, 1.1002 + i * 0.0001)
             for i in range(8)]
    bars = aggregate(hours, 14400)
    ok = (
        len(bars) == 2
        and bars[0].o == hours[0].o
        and bars[0].c == hours[3].c
        and bars[0].h == max(h.h for h in hours[:4])
        and bars[0].l == min(h.l for h in hours[:4])
        and bars[1].c == hours[7].c
    )
    return ok, f"{len(bars)} H4 bars from 8 hourly"


def test_candle_validation() -> tuple[bool, str]:
    now = 1795420000
    good = [_c(now - (120 - i) * 300, 1.1, 1.1002, 1.0998, 1.1) for i in range(120)]
    clean, notes, ok = validate_candles("M5", good, now)
    bad = [_c(now - 300, 1.1, 1.0990, 1.1000, 1.1)]  # high below low
    with_bad = good + bad
    clean2, notes2, _ = validate_candles("M5", with_bad, now)
    dup = good + [good[-1]]
    clean3, _, _ = validate_candles("M5", dup, now)
    passed = ok and len(clean) == 120 and len(clean2) == 120 and len(clean3) == 120 and any("некоректн" in n for n in notes2)
    return passed, f"{len(clean)} clean, bad dropped, duplicate dropped"


def test_weekend_gap_not_flagged() -> tuple[bool, str]:
    """A ~50-hour Friday→Sunday closure must not be reported as a data gap."""
    now = 1795420000
    first = [_c(now - 52 * 3600 - (39 - i) * 300, 1.1, 1.1002, 1.0998, 1.1) for i in range(40)]
    reopened = [_c(now - (19 - i) * 300, 1.1, 1.1002, 1.0998, 1.1) for i in range(20)]
    clean, notes, _ = validate_candles("M5", first + reopened, now)
    gaps_flagged = [n for n in notes if "пропуск" in n]
    ok = not gaps_flagged and len(clean) == 60
    return ok, "closure recognised" if ok else f"notes={notes}"


def test_prev_day_skips_empty_sunday() -> tuple[bool, str]:
    """Monday must refer to Friday, never to an empty calendar Sunday."""
    now = int(datetime(2026, 11, 23, 9, 0, tzinfo=UTC).timestamp())
    fri = int(datetime(2026, 11, 20, 8, 0, tzinfo=UTC).timestamp())
    mon = int(datetime(2026, 11, 23, 7, 0, tzinfo=UTC).timestamp())
    bars = []
    for i in range(9):
        base = 1.1000 + i * 0.0002
        bars.append(_c(fri + i * 3600, base, base + 0.0006, base - 0.0004, base + 0.0001))
    for i in range(3):  # Monday bars, deliberately higher
        bars.append(_c(mon + i * 3600, 1.1100, 1.1120, 1.1090, 1.1110))
    zones = day_week_levels(bars, now, warsaw_offset_sec=3600)
    day_high = next((z.high for z in zones if z.kind == "DAY_HIGH"), None)
    expected = max(b.h for b in bars[:9])
    ok = day_high is not None and abs(day_high - expected) < 1e-9
    return ok, f"PDH {day_high} == Friday high {expected}"


# ---------------------------------------------------------------- messaging & risk
def test_weak_session_is_blocked() -> tuple[bool, str]:
    """A session proven negative in backtest must not produce entries.

    The Asia session lost 13.11R over 30 days while every other session together made
    +9.64R (0.7% chance of being luck). Blocking it is a rule change based on
    evidence, so the rule itself is checked here rather than trusted to memory.
    """
    import dataclasses

    from config import DataCfg, Risk
    from datafeed import Candle, Quality, Quote, Snapshot
    from markettime import NewsRisk
    from signals import evaluate

    risk = Risk(blocked_sessions="Asia")
    data_cfg = DataCfg()
    now = datetime(2026, 11, 23, 3, 0, tzinfo=UTC)  # 03:00 UTC = Asia session
    session = session_info(now)
    if session.active != "Asia":
        return False, f"період не Asia, а {session.active}"

    quote = Quote(bid=1.0999, ask=1.1001, mid=1.1000, spread_pips=1.2, ts=now,
                  provider="test", live=True, spread_is_assumed=True)
    bars = [Candle(t=int(now.timestamp()) - (60 - i) * 300, o=1.1, h=1.1005, l=1.0995, c=1.1) for i in range(80)]
    snap = Snapshot(quote=quote, candles={"M5": bars, "M15": bars}, quality=Quality(True, "VERIFIED"),
                    validator=None, generated_at=now)
    from analysis import analyse

    frames = {tf: analyse(tf, bars) for tf in ("M5", "M15", "H1", "H4")}
    verdict = evaluate(snap, frames, [], session, NewsRisk("NONE", "чисто"),
                       open_count=0, signals_today=0, daily_r=0.0, risk=risk, data_cfg=data_cfg)
    blocked_asia = verdict.verdict == "BLOCKED" and "слабких" in " ".join(verdict.details)

    # London must not be blocked by the same rule.
    lon_now = datetime(2026, 11, 23, 10, 0, tzinfo=UTC)
    lon_session = session_info(lon_now)
    v2 = evaluate(snap, frames, [], lon_session, NewsRisk("NONE", "чисто"),
                  open_count=0, signals_today=0, daily_r=0.0, risk=risk, data_cfg=data_cfg)
    london_free = not any("слабких" in d for d in v2.details)

    ok = blocked_asia and london_free
    return ok, (f"Asia={blocked_asia}, London вільна={london_free}, verdict Asia={verdict.verdict}")


def test_blocked_setups_are_dropped() -> tuple[bool, str]:
    """A setup switched off by name must not produce a signal, others must stay.

    Backtest on 154 trading days with the fixed 2.8.18 engine: FVG_PULLBACK lost 7-9R
    in both halves at every threshold, while BREAKOUT_RETEST made money in both, so
    BLOCKED_SETUPS switches a setup off by name. A retest of the 1.1014 edge is built
    as in the breakout test: the BUY is found. With BREAKOUT_RETEST blocked the same
    snapshot must not be scored at all; with a name that is NOT among the found setups
    (FVG_PULLBACK) the full decision must be reached, so the filter cannot silently
    swallow unrelated setups.
    """
    from config import DataCfg, Risk
    from markettime import NewsRisk
    from signals import evaluate

    now = datetime(2026, 11, 23, 11, 0, tzinfo=UTC)
    ts = int(now.timestamp())
    m15 = []
    for i in range(40):
        base = 1.0970 + (i % 10) * 0.0004
        m15.append(_c(ts - (41 - i) * 900, base + 0.0004, base + 0.0008, base, base + 0.0004))
    m15.append(_c(ts - 900, 1.1004, 1.1022, 1.1002, 1.1018))
    m5 = [_c(ts - (60 - i) * 300, 1.1022, 1.1027, 1.1020, 1.1024) for i in range(60)]
    m5[-1] = _c(ts - 300, 1.1020, 1.1021, 1.1010, 1.1016)  # retest of the 1.1014 edge
    snap = _test_snap(m5, m15, now)
    frames = _test_frames(m5, m15)
    session = session_info(now)
    data_cfg = DataCfg()

    def run(blocked: str):
        risk = Risk(blocked_sessions="", blocked_setups=blocked,
                    min_score_ready=0, min_score_ap_lus=100)
        return evaluate(snap, frames, [], session, NewsRisk("NONE", "чисто"),
                        open_count=0, signals_today=0, daily_r=0.0, risk=risk, data_cfg=data_cfg)

    off = run("BREAKOUT_RETEST")
    other = run("FVG_PULLBACK")
    off_text = " ".join(off.details)
    other_text = " ".join(other.details)
    dropped = (off.verdict == "NO_TRADE" and "Вимкнені сетапи: BREAKOUT_RETEST" in off_text
               and "Разом за правилами" not in off_text)
    untouched = "Разом за правилами" in other_text and "Вимкнені сетапи" not in other_text
    ok = dropped and untouched
    return ok, (f"вимкнено BREAKOUT_RETEST: verdict {off.verdict}; "
                f"вимкнено FVG_PULLBACK: сетап оцінено={untouched}")


def test_break_even_turns_loss_into_scratch() -> tuple[bool, str]:
    """The break-even rule must exist and behave as measured.

    On 59 days this turned full -1R losses into scratches and added about +0.13R per
    trade. Two things are checked: a trade that runs 0.75R then reverses exits at the
    entry instead of the stop, and a trade that never reaches 0.75R still loses, so the
    rule cannot be secretly widening the stop.
    """
    from config import Risk
    from lifecycle import advance

    risk = Risk()
    be_r = float(risk.break_even_at_r)
    if not (0.3 <= be_r <= 1.5):
        return False, f"break_even_at_r виглядає неправильно: {be_r}"

    created = datetime(2026, 11, 3, 10, 0, tzinfo=UTC)
    t0 = int(created.timestamp())
    base = {
        "side": "BUY", "status": "ACTIVE", "created_at": created.isoformat(),
        "entry_low": 1.09950, "entry_high": 1.10050, "trigger": 1.10000,
        "stop": 1.09850, "tp1": 1.10300, "tp2": 1.10500, "tp3": None,
        "max_hold_min": 240, "break_even_at_r": be_r,
    }
    entry = base["entry_high"]
    trigger_level = entry + be_r * abs(entry - base["stop"])

    # 1) Reaches 0.75R, then falls back below the entry but above the stop.
    up = _c(t0 + 300, entry, trigger_level + 0.0002, entry - 0.0001, trigger_level, True)
    back = _c(t0 + 600, trigger_level, trigger_level, entry - 0.0004, entry - 0.0003, True)
    sig = dict(base)
    e1 = advance(sig, [up], created + timedelta(minutes=5))
    sig["status"] = e1["status"] if e1 else "ACTIVE"
    e2 = advance(sig, [up, back], created + timedelta(minutes=10))
    scratch = e2 is not None and e2["status"] == "SL_HIT" and abs(e2["price"] - entry) < 1e-9

    # 2) Never reaches 0.75R and stops out: a normal loss at the original stop.
    down = _c(t0 + 300, entry, entry + 0.0002, base["stop"] - 0.0001, base["stop"], True)
    e3 = advance(dict(base), [down], created + timedelta(minutes=5))
    normal_loss = e3 is not None and e3["status"] == "SL_HIT" and abs(e3["price"] - base["stop"]) < 1e-9

    ok = scratch and normal_loss
    return ok, f"0.75R→беззбиток={scratch}, без 0.75R стоп не рухався={normal_loss}"


def test_trailing_stop_lifts_and_never_falls() -> tuple[bool, str]:
    """The trailing stop must move with price and never move against the trade.

    Simulated on a clean rally: each bar closes higher, so the stop must rise every
    time it is re-evaluated after +1.5R. A single bar gap back down must close the
    trade at the trailed level, not at the original stop. That difference is the whole
    point of the rule, so a silent regression here would cost real money.
    """
    from lifecycle import evaluate_signal

    created = datetime(2026, 11, 23, 10, 0, tzinfo=UTC)
    t0 = int(created.timestamp())
    sig = _signal(
        status="ACTIVE", created_at=created.isoformat(),
        stop=1.0985, entry_low=1.0995, entry_high=1.1005,
        break_even_at_r=0.75, trail_start_r=1.5, trail_atr_mult=1.0,
        trail_min_pips=1.5, max_hold_min=240,
        tp1=1.1030, tp2=1.1050, tp3=None,
    )
    entry = 1.1005
    risk = entry - 1.0985          # 20 pips

    # ATR is driven by the same bars: each 6-pip range, so ATR ~ 6 pips = 0.3R.
    bars = []
    price = entry
    for i in range(1, 9):
        price = entry + i * 0.0012   # +6 pips per bar in R terms ~ +0.3R steps
        bars.append(_c(t0 + i * 300, price - 0.0003, price + 0.0003, price - 0.0005, price))

    stops = []
    for k in range(1, len(bars) + 1):
        out = evaluate_signal(sig, bars[:k], bars[k - 1].t + 300)
        stops.append(round(out["stop"], 6))

    monotonic = all(b >= a - 1e-12 for a, b in zip(stops, stops[1:]))
    lifted = stops[-1] > entry
    no_fall = all(b >= a - 1e-12 for a, b in zip(stops, stops[1:]))

    # Now a bar that collapses far below the trailed stop: must exit at the trail.
    last_stop = stops[-1]
    drop = _c(t0 + 9 * 300, price, price, price - 0.004, price - 0.004)
    out = evaluate_signal(sig, bars + [drop], drop.t + 300)
    exited = out["event"] is not None and out["event"]["status"] == "SL_HIT"
    kind = out["event"]["exit_kind"] if exited else None
    # The drop is deep enough to clear both entry and trail, so it must score TRAIL.
    ok = monotonic and lifted and no_fall and exited and kind == "TRAIL"
    return ok, (f"стоп піднявся={lifted}, монотонно={monotonic}, "
                f"вихід за трейлом={kind}, останній стоп={last_stop:.5f}")


def test_trailing_waits_for_its_start() -> tuple[bool, str]:
    """Before +1.5R the stop stays at break-even, never trails early."""
    from lifecycle import evaluate_signal

    created = datetime(2026, 11, 23, 10, 0, tzinfo=UTC)
    t0 = int(created.timestamp())
    sig = _signal(status="ACTIVE", created_at=created.isoformat(),
                  break_even_at_r=0.75, trail_start_r=1.5, trail_atr_mult=1.0,
                  trail_min_pips=1.5, max_hold_min=240)
    entry = 1.1005
    # +1.1R: past break-even (0.75R), short of the trail start (1.5R).
    up = _c(t0 + 300, entry, entry + 0.0022, entry - 0.0001, entry + 0.0022)
    out = evaluate_signal(sig, [up], up.t + 300)
    at_be = abs(out["stop"] - entry) < 1e-9
    return at_be, f"стоп {out['stop']:.5f} (вхід {entry:.5f}) — беззбиток, без трейлу"


def test_trail_waits_until_two_r() -> tuple[bool, str]:
    """On the shipped rule the stop must not trail before +2.0R.

    2.7.6 moved the start level from +1.5R to +2.0R because at +1.5R the trade has
    not proved itself yet and the trail was capping runaways just as they began. The
    test is driven by the live Risk() defaults, not by a hand-typed number, so a
    quiet drift back to an earlier start level shows up here as a failure instead of
    only in a backtest nobody re-runs.
    """
    risk = Risk()
    start = float(risk.trail_start_r)

    created = datetime(2026, 11, 23, 10, 0, tzinfo=UTC)
    t0 = int(created.timestamp())
    sig = _signal(status="ACTIVE", created_at=created.isoformat(),
                  break_even_at_r=risk.break_even_at_r, trail_start_r=start,
                  trail_atr_mult=risk.trail_atr_mult, trail_min_pips=risk.trail_min_pips,
                  max_hold_min=600)
    entry = 1.1005            # entry_high
    step = 0.0004             # +0.2R per bar (risk = 20 pips)
    per_bar = step / (entry - 1.0985)

    bars = []
    for i in range(1, int(start / per_bar) + 3):
        price = entry + i * step
        bars.append(_c(t0 + i * 300, price - 0.0002, price + 0.0002, price - 0.0002, price))

    # Between break-even and the start level the stop sits exactly at the entry.
    be = float(risk.break_even_at_r)
    before = []
    for k in range(1, len(bars) + 1):
        out = evaluate_signal(sig, bars[:k], bars[k - 1].t + 300)
        if be <= out["best_r"] < start:
            before.append(round(out["stop"], 6))
    held = bool(before) and all(abs(s - entry) < 1e-9 for s in before)

    # The first bar at or past the start level must lift the stop above entry.
    out = evaluate_signal(sig, bars, bars[-1].t + 300)
    lifted = out["stop"] > entry + 1e-9 and out["best_r"] >= start

    ok = held and lifted
    return ok, (f"правило +{start}R: між беззбитком і стартом стоп на вході={held} "
                f"({len(before)} барів), далі піднявся={lifted} ({out['stop']:.5f})")


def test_trail_min_gap_beats_spread() -> tuple[bool, str]:
    """The trailing gap can never be placed inside the spread.

    A stop closer than the spread would be filled instantly at a loss, so the gap is
    floored. This checks the floor is applied on a very quiet market where ATR alone
    would give a gap narrower than the floor.
    """
    from lifecycle import evaluate_signal

    created = datetime(2026, 11, 23, 10, 0, tzinfo=UTC)
    t0 = int(created.timestamp())
    sig = _signal(status="ACTIVE", created_at=created.isoformat(),
                  break_even_at_r=0.75, trail_start_r=1.5, trail_atr_mult=1.0,
                  trail_min_pips=1.5, max_hold_min=240)
    entry = 1.1005
    # Tiny 0.6-pip ranges, then a strong move to trigger the trail.
    bars = [_c(t0 + i * 300, entry, entry + 0.00003, entry - 0.00003, entry) for i in range(1, 4)]
    surge = _c(t0 + 4 * 300, entry, entry + 0.0040, entry, entry + 0.0040)
    out = evaluate_signal(sig, bars + [surge], surge.t + 300)
    gap_pips = abs(surge.c - out["stop"]) / 0.0001
    ok = gap_pips >= 1.5 - 1e-6
    return ok, f"розрив {gap_pips:.2f} pips (мінімум 1.5)"


def test_improvement_is_not_a_target_hit() -> tuple[bool, str]:
    """Touching TP2/TP3 must not close the trade: the whole edge is in holding."""
    from lifecycle import evaluate_signal

    created = datetime(2026, 11, 23, 10, 0, tzinfo=UTC)
    t0 = int(created.timestamp())
    sig = _signal(status="ACTIVE", created_at=created.isoformat(),
                  break_even_at_r=0.75, trail_start_r=1.5, trail_atr_mult=1.0,
                  trail_min_pips=1.5, max_hold_min=240)
    # Runs through TP2 (1.1050) on ordinary bars, without touching any stop. The bars
    # have to be ordinary: one giant candle would blow up ATR, widen the trailing gap
    # and legitimately keep the stop at break-even, which would test nothing.
    bars = []
    price = 1.1005
    for i in range(1, 13):
        price += 0.0005                      # +5 pips per bar
        bars.append(_c(t0 + i * 300, price - 0.0005, price + 0.0002, price - 0.0008, price))
    out = evaluate_signal(sig, bars, bars[-1].t + 300)
    ok = out["event"] is None and out["stop"] > 1.1005
    return ok, f"угода відкрита, стоп {out['stop']:.5f}, максимум {bars[-1].c:.5f}"


def test_trailing_matches_backtest() -> tuple[bool, str]:
    """The live rule and the measured rule must be the same numbers.

    The exit plan was chosen on a replay of 59 days. If the defaults drift — a fixed
    distance swapped in, the start level moved — the live bot would silently stop
    matching the evidence behind it. So the shipped defaults are pinned here.
    """
    risk = Risk()
    got = (risk.break_even_at_r, risk.trail_start_r, risk.trail_atr_mult, risk.trail_min_pips)
    want = (0.75, 2.0, 0.75, 1.5)
    ok = all(abs(float(a) - float(b)) < 1e-9 for a, b in zip(got, want))
    return ok, f"беззбиток {got[0]}R, трейл {got[2]}×ATR від +{got[1]}R, мін {got[3]} pips"


def test_stop_move_message_is_actionable() -> tuple[bool, str]:
    """When the stop moves, the message must say where to put it.

    "Стоп зараз: 1.10050" is a fact, not an instruction: on a phone it still needs the
    order. So the message carries the exact price to enter and how far it moved, for
    both BUY and SELL, and it goes through the same stop_note() the scanner uses -
    checking a hand-written note would test nothing but the test.
    """
    from notify import format_update, stop_note

    now = datetime(2026, 11, 24, 10, 0, tzinfo=UTC)
    base = _signal(status="ACTIVE", created_at=now.isoformat(), updated_at=now.isoformat(),
                   entry_low=1.0995, entry_high=1.1005, stop=1.0985,
                   break_even_at_r=0.75, trail_start_r=1.5, trail_atr_mult=1.0,
                   trail_min_pips=1.5, trail_stop=1.1005, best_r=1.5)
    buy = format_update(base, stop_note(base, 1.1005, "TRAIL"), label="📈 трейлінг стопу")
    sell_sig = dict(base, side="SELL", stop=1.1025, trail_stop=1.1005,
                    entry_low=1.0995, entry_high=1.1005)
    sell = format_update(sell_sig, stop_note(sell_sig, 1.1005, "TRAIL"), label="📈 трейлінг стопу")
    # Break-even is a different instruction and must say so, not just name a price.
    be = format_update(dict(base, trail_stop=1.1005), stop_note(base, 1.1005, "BE"),
                       label="➖ беззбиток")

    ok_buy = "Пересунь стоп на 1.10050" in buy and "20.0 pips" in buy
    ok_sell = "Пересунь стоп на 1.10050" in sell and "20.0 pips" in sell
    # The old wording was direction-specific and wrong for a SELL.
    neutral = "ніколи назад" in buy and "ніколи назад" in sell
    # A stop move is not a fill: the headline must name the action, not the entry.
    headline = buy.split("\n")[1]
    ok_be = ("беззбиток" in be.lower() and "1.10050" in be
             and "вхід виконано" not in be and "вхід виконано" not in buy
             and "трейлінг" in headline.lower() and "беззбиток" in be.split("\n")[1].lower())
    ok = ok_buy and ok_sell and neutral and ok_be
    return ok, (f"BUY={ok_buy}, SELL={ok_sell}, нейтральне формулювання={neutral}, "
                f"беззбиток={ok_be}")


def test_stop_moves_are_not_spammy() -> tuple[bool, str]:
    """A trailing stop must not send a message for every fraction of a pip.

    Measured on 41 trades: unthrottled, one trade sent 9 messages. The scan only
    announces a move of at least TRAIL_NOTIFY_PIPS, and the stored stop still updates
    on every scan, so nothing is lost — only the noise is.
    """
    from scan import TRAIL_NOTIFY_PIPS
    from config import Risk

    r = Risk()
    risk_pips = 6.8                      # median trade risk over 59 days
    share = TRAIL_NOTIFY_PIPS / risk_pips
    sensible = 0.1 <= share <= 0.35       # a fifth of one trade's risk, not a tick
    return sensible, (f"поріг {TRAIL_NOTIFY_PIPS} pips = {share*100:.0f}% ризику "
                      f"({r.trail_atr_mult}×ATR)")


def test_loss_is_exactly_one_r() -> tuple[bool, str]:
    """A stop-out must cost exactly 1R and break-even exactly 0R. No fractions.

    The owner read the backtest and asked the right question: where do -1.18R and
    -0.20R losses come from, when a stop should be simply -1R and a break-even zero?

    They came from the backtest charging the whole spread a second time on top of a
    result that was already measured in R. R is an account unit, not a price move:
    the position is sized from the stop distance, so a stop-out costs 1R of the
    account by construction. The live bot always reported a clean -1.00R; only the
    backtest disagreed, which means every number quoted from it was wrong.

    This test pins the arithmetic in lifecycle, so a future "cost" deduction cannot
    quietly smuggle fractions back into the record.
    """
    from lifecycle import net_r

    created = datetime(2026, 11, 23, 10, 0, tzinfo=UTC)
    entry, stop = 1.1005, 1.0985
    risk = abs(entry - stop)

    cases = []
    # BUY fills at the upper edge of its zone; SELL fills at the lower edge, and its
    # stop sits above the entry. Both must land on exactly -1.00R and 0.00R.
    for side, stop_price in (("BUY", stop), ("SELL", entry + risk)):
        sig = _signal(side=side, status="ACTIVE", created_at=created.isoformat(),
                      stop=round(stop_price, 5), entry_low=1.0995, entry_high=1.1005,
                      spread_at_creation=1.2, break_even_at_r=0.75, trail_start_r=2.0,
                      trail_atr_mult=0.75, trail_min_pips=1.5, max_hold_min=240)
        fill = 1.1005 if side == "BUY" else 1.0995
        cases.append((side, "стоп", net_r(sig, round(stop_price, 5))))
        cases.append((side, "беззбиток", net_r(sig, fill)))

    losses = [v for _, name, v in cases if name == "стоп"]
    flats = [v for _, name, v in cases if name == "беззбиток"]
    # A winner must still pay the spread: +2.00R gross is not +2.00R net.
    won = _signal(status="ACTIVE", created_at=created.isoformat(), stop=stop,
                  entry_low=1.0995, entry_high=1.1005, spread_at_creation=1.2)
    win_net = net_r(won, entry + 2 * risk)
    ok = (all(abs(v + 1.0) < 1e-9 for v in losses)
          and all(abs(v) < 1e-9 for v in flats)
          and win_net < 2.0
          and risk > 0)
    return ok, (f"стоп {losses}, беззбиток {flats}, виграш +2.00R брутто → "
                f"{win_net:+.2f}R нетто")


def test_live_and_backtest_book_the_same_result() -> tuple[bool, str]:
    """The journal and the replay must agree, because they used to disagree.

    Until 2.7.6 the live bot booked a stop-out at exactly -1.00R while the backtest
    booked -1.18R for the same trade, because the backtest deducted the spread a
    second time. Two sources of truth for one result is how a system starts reporting
    numbers nobody can reconcile, so both now call lifecycle.net_r().

    The check runs the same signal through both paths and requires the same answer,
    for a loser, a scratch and a winner.

    It reads tools/backtest.py when that folder exists (a local checkout) and skips
    that half otherwise. Render runs from alsr/ only, so /health was reporting 2.7.6
    while this test failed there with "No such file or directory" - a test that depends
    on a developer folder should not fail on the server. The arithmetic half still runs
    everywhere, so the R accounting stays pinned in production too.
    """
    from pathlib import Path
    from lifecycle import net_r

    created = datetime(2026, 11, 23, 10, 0, tzinfo=UTC)
    sig = _signal(status="ACTIVE", created_at=created.isoformat(), stop=1.0985,
                  entry_low=1.0995, entry_high=1.1005, spread_at_creation=1.2,
                  break_even_at_r=0.75, trail_start_r=2.0, trail_atr_mult=0.75,
                  trail_min_pips=1.5, max_hold_min=240)

    loss = net_r(sig, 1.0985)
    scratch = net_r(sig, 1.1005)
    win = net_r(sig, 1.1045)

    replay = Path(__file__).resolve().parent.parent / "tools" / "backtest.py"
    if replay.exists():
        src = replay.read_text(encoding="utf-8")
        # The replay must call the very same function; a hand-written spread
        # subtraction in backtest.py is exactly the bug being pinned.
        #
        # 2.8.0 moved the call into a settle() helper so several signals can be in
        # flight at once. The check therefore looks for the import and a real call
        # instead of one exact line, which broke on a pure refactor while the
        # arithmetic itself was unchanged. It still fails if the call is missing.
        uses_same = ("from lifecycle import" in src
                     and "net_r(" in src
                     and "net_r(sig" in src)
        where = "бектест кличе net_r"
    else:
        # Server layout: no tools folder. Nothing to inspect, so this half is not
        # counted as a failure - but the caller still sees it was skipped.
        uses_same = True
        where = "tools/ немає (сервер) — звірку з бектестом пропущено"

    exact = abs(loss + 1.0) < 1e-9 and abs(scratch) < 1e-9 and 0 < win < 2.0
    ok = uses_same and exact
    return ok, (f"{where}={uses_same}; збиток {loss:+.2f}, "
                f"беззбиток {scratch:+.2f}, виграш +2.00R брутто → {win:+.2f}")


def test_zero_result_trade_is_still_a_trade() -> tuple[bool, str]:
    """A trade closed by break-even ends at 0R and must still count as a trade.

    Live case: one EUR/USD trade ended at break-even, and the dashboard read
    "completed 1 · TP/SL 0/0 · win rate 0% · total 0R" - indistinguishable from
    "nothing happened". The trade is real: the stop reached +0.75R, moved to the
    entry, and took the position out flat. Zero result is a result.
    """
    from lifecycle import positions_summary

    be = _signal(id="A", status="SL_HIT", resolved_at="2026-11-24T12:00:00+00:00",
                 r_result=0.0, resolution={"status": "SL_HIT", "exit_kind": "BE"})
    win = _signal(id="B", status="SL_HIT", resolved_at="2026-11-24T13:00:00+00:00",
                  r_result=1.8, resolution={"status": "SL_HIT", "exit_kind": "TRAIL"})
    loss = _signal(id="C", status="SL_HIT", resolved_at="2026-11-24T14:00:00+00:00",
                   r_result=-1.0, resolution={"status": "SL_HIT", "exit_kind": "SL"})
    s = positions_summary([be, win, loss])
    ok = (s["closed"] == 3 and s["wins"] == 1 and s["losses"] == 1 and s["flat"] == 1
          and s["total_r"] == 0.8)
    detail = (f"завершено={s['closed']}, плюс={s['wins']}, мінус={s['losses']}, "
              f"у нуль={s['flat']}, сума={s['total_r']}R")
    return ok, detail


def test_old_signal_keeps_its_own_exit_plan() -> tuple[bool, str]:
    """A signal issued before 2.7.0 must not claim a trailing stop it never had.

    Those signals carry no trail_start_r, so the card says plainly that the rule
    written into the signal still applies and the new one starts with the next
    signal. The alternative - showing the 2.7.0 rule on a 2.6.x signal - would
    tell the owner to trail a stop that this trade was never planned with.
    """
    from notify import _exit_plan_lines

    old = [l for l in _exit_plan_lines(_signal(trail_start_r=None, trail_atr_mult=None))]
    new = [l for l in _exit_plan_lines(_signal())]
    ok_old = any("TP1 закриває позицію" in l for l in old) and not any("трейлінг" in l for l in old)
    ok_new = any("трейлінг" in l for l in new) and any("орієнтири" in l for l in new)
    return ok_old and ok_new, f"старий сигнал={ok_old}, новий={ok_new}"


def test_legacy_signal_never_trails() -> tuple[bool, str]:
    """A signal issued before 2.7.0 has no trailing fields, so it only ever breaks even.

    This is the trade the owner watched: entry 1.09457, stop 1.09354. The signal was
    created before the deploy, so its card carried no trail_start_r. Run against a
    price that peaks at +2.5R it still exits at break-even, because there was no
    trailing rule to follow. The result is not "nothing happened" - the trade was up
    - the rule simply had no way to keep any of it.
    """
    from lifecycle import evaluate_signal, realized_r
    from datafeed import Candle

    t0 = datetime(2026, 11, 24, 12, 5, tzinfo=UTC)
    entry, stop = 1.09457, 1.09354
    risk = entry - stop

    def bar(m, o, h, l, c):
        return Candle(int((t0 + timedelta(minutes=m)).timestamp()), o, h, l, c, 0.0, True)

    legacy = {"created_at": t0.isoformat(), "side": "BUY", "status": "READY",
              "entry_low": 1.09373, "entry_high": entry, "trigger": entry, "stop": stop,
              "tp1": 1.09745, "tp2": 1.09839, "tp3": None, "max_hold_min": 240,
              "break_even_at_r": 0.75}
    modern = dict(legacy, trail_start_r=1.5, trail_atr_mult=1.0, trail_min_pips=1.5)

    def run(sig, peak):
        bars = [bar(0, entry, entry + 0.0002, entry - 0.0001, entry + 0.0001)]
        px = entry
        for i in range(1, 6):
            hi = entry + peak * risk * (i / 5)
            bars.append(bar(i * 5, px, max(hi, px), min(px, hi) - 0.0001, hi - 0.00004))
            px = hi - 0.00004
        for i in range(6, 14):
            lo = px - (peak * risk) / 6
            bars.append(bar(i * 5, px, px + 0.0001, lo, lo + 0.00004))
            px = lo + 0.00004
        st = evaluate_signal(sig, bars, bars[-1].t + 300)
        return realized_r(sig, st["event"]["price"]), st["best_r"], st["event"]["exit_kind"]

    r_old, peak_old, kind_old = run(legacy, 2.5)
    r_new, _, kind_new = run(modern, 2.5)
    ok = (r_old == 0.0 and kind_old == "BE" and peak_old > 1.0
          and r_new > 1.0 and kind_new == "TRAIL")
    return ok, (f"старий сигнал: {r_old:+.2f}R ({kind_old}), хоч пік {peak_old:.2f}R; "
                f"новий: {r_new:+.2f}R ({kind_new})")


def test_exit_rule_wording_is_unambiguous() -> tuple[bool, str]:
    """The card must not read as "stop goes to +0.75R".

    The rule is: once price reaches +0.75R the stop jumps to the ENTRY, which is
    break-even and not profit. "Беззбиток на +0.75R" was read - reasonably - as
    "stop at +0.75R", so the text now says where the stop goes and which level
    triggers it, in that order.
    """
    from notify import _exit_plan_lines

    text = " ".join(_exit_plan_lines(_signal()))
    reaches = "+0.75R" in text
    to_entry = "на вхід" in text
    bad = "беззбиток на +0.75R" in text.lower() or "беззбиток на +" in text.lower()
    return (reaches and to_entry and not bad), (
        f"рівень +0.75R={reaches}, стоп на вхід={to_entry}, хибне формулювання={bad}")


def test_unfilled_signal_is_not_a_trade() -> tuple[bool, str]:
    """A signal whose entry was never reached is not a completed trade.

    Live case: price never came back to the entry zone, the signal expired unfilled,
    and the dashboard read "Завершено 1 · TP/SL 0/0 · Win rate 0% · +0.00R". Nothing
    was traded, so there is no result to show - it belongs in its own counter.
    """
    from lifecycle import positions_summary

    unfilled = _signal(id="A", status="CANCELLED", resolved_at="2026-11-24T13:05:00+00:00",
                       r_result=0.0, resolution={"status": "CANCELLED", "exit_kind": "NO_ENTRY"})
    traded = _signal(id="B", status="SL_HIT", resolved_at="2026-11-24T14:00:00+00:00",
                     r_result=1.8, resolution={"status": "SL_HIT", "exit_kind": "TRAIL"})
    s = positions_summary([unfilled, traded])
    ok = (s["closed"] == 1 and s["cancelled"] == 1 and s["wins"] == 1
          and s["total_r"] == 1.8)
    return ok, (f"угод={s['closed']}, без входу={s['cancelled']}, "
                f"сума={s['total_r']}R")


def test_cancelled_signal_does_not_use_daily_limit() -> tuple[bool, str]:
    """A setup the price never reached must not spend one of the day's two slots.

    Live case 2026-11-25: 20261125-106B was cancelled at 09:20 with "входу не було",
    one real trade followed, and the bot then blocked the whole rest of the day with
    "Денний ліміт сигналів 2 вичерпано". Nothing was traded twice - a setup that never
    opened simply took half the allowance with it.
    """
    import scan
    from lifecycle import positions_summary

    unfilled = _signal(id="A", status="CANCELLED", resolved_at="2026-11-23T10:30:00+00:00",
                       r_result=0.0, resolution={"status": "CANCELLED", "exit_kind": "NO_ENTRY"})
    # Same shape, but stored by 2.7.0 and earlier: no exit_kind, only the sentence.
    legacy = _signal(id="B", status="CANCELLED", resolved_at="2026-11-23T11:30:00+00:00",
                     r_result=0.0,
                     resolution={"status": "CANCELLED",
                                 "note": "Вхід не активовано за 45 хв — сценарій скасовано без угоди."})
    traded = _signal(id="C", status="SL_HIT", resolved_at="2026-11-23T12:00:00+00:00",
                     r_result=-1.0, resolution={"status": "SL_HIT", "exit_kind": "SL"})

    class FakeStore:
        def __init__(self, rows):
            self.rows = rows

        def list_signals(self, statuses=None, limit=50):
            return self.rows

    now = datetime(2026, 11, 23, 15, 0, tzinfo=UTC)
    counted = scan._today_signals(FakeStore([unfilled, legacy, traded]), now)
    split = scan._today_signals_split(FakeStore([unfilled, legacy, traded]), now)
    ok = (len(counted) == 1 and counted[0]["id"] == "C"
          and split["cancelled"] == 2
          and positions_summary([unfilled, legacy, traded])["cancelled"] == 2)
    return ok, (f"у ліміт пішло {len(counted)} угод, без входу {split['cancelled']}, "
                f"старі записи теж розпізнані")


def test_card_says_it_is_a_limit_order() -> tuple[bool, str]:
    """A zone 2.3 pips below the market must not read as "buy now".

    Live case: the card showed "Вхід: 1.09373 – 1.09457" while price was 1.09480.
    The owner read that as a range to buy in, entered at market, and the plan's limit
    never filled - so the bot closed a signal he considered his open trade. The card
    now states the distance and that the entry waits for a pullback.
    """
    from notify import _entry_wait_lines

    above = " ".join(_entry_wait_lines(_signal(quote_at_creation=1.09480, entry_low=1.09373,
                                              entry_high=1.09457)))
    inside = " ".join(_entry_wait_lines(_signal(quote_at_creation=1.0940, entry_low=1.09373,
                                               entry_high=1.09457)))
    above, inside = above.lower(), inside.lower()
    ok = ("лімітна" in above and "2.3 pips" in above and "1.09457" in above
          and "зараз" in inside and "лімітна" not in inside)
    return ok, (f"поза зоною: відстань і слово 'лімітна'={('лімітна' in above)}, "
                f"у зоні: 'зараз'={('зараз' in inside)}")


def test_manual_fill_reports_real_risk() -> tuple[bool, str]:
    """A fill reported with /took must move break-even, not just the label.

    The plan expected 1.09457; the owner entered at 1.09480. Measuring R from the plan
    would put break-even 4 pips higher than the money he actually risked, and the
    trailing stop would sit in the wrong place.
    """
    from lifecycle import entry_price_of, realized_r

    planned = _signal()                                     # buy, entry 1.1005, stop 1.0985
    manual = _signal(fill_price=1.0960)                     # entered 45 pips higher
    # Break-even must sit on the real fill: +0.75R from 1.0960, not from 1.1005.
    be_manual = 1.0960 + 0.75 * abs(1.0960 - 1.0985)
    be_planned = 1.1005 + 0.75 * abs(1.1005 - 1.0985)
    reach = realized_r(manual, be_manual)
    ok = (entry_price_of(manual) == 1.0960 and entry_price_of(planned) == 1.1005
          and reach == 0.75 and abs(be_manual - be_planned) > 0.003)
    return ok, (f"вхід із /took={entry_price_of(manual)}, з плану={entry_price_of(planned)}, "
                f"на беззбитку {reach}R, різниця рівнів {abs(be_manual - be_planned) * 10000:.0f} pips")


def test_expiry_time_matches_the_decision() -> tuple[bool, str]:
    """A cancelled signal must be stamped with the moment it was judged, not the bar.

    Live case 20261125-106B: created 08:20, cancelled by a 09:25 scan, stored with
    08:30 because the timestamp came from the last closed bar in the feed. The history
    then read "cancelled 9 minutes after it appeared" while the note claimed the
    60-minute window had run out - two contradictory statements about one signal.
    """
    sig = _signal(status="READY")
    # Ten quiet bars, none of them reaching the 1.0995-1.1005 zone.
    bars = [_c(T0 + i * 300, 1.1010, 1.1016, 1.1008, 1.1012) for i in range(10)]
    # The scan runs much later than the last bar: 08:20 created, 09:25 judged.
    judged = datetime(2026, 11, 23, 11, 25, tzinfo=UTC)
    state = evaluate_signal({**sig, "created_at": datetime(2026, 11, 23, 10, 20, tzinfo=UTC).isoformat()},
                            bars, judged)
    event = state["event"]
    stamp = datetime.fromtimestamp(event["ts"], tz=UTC) if event else None
    ok = (event is not None and event["status"] == "CANCELLED"
          and stamp is not None and stamp >= judged - timedelta(seconds=1))
    return ok, (f"подія={event['status'] if event else None}, "
                f"час={stamp.strftime('%H:%M') if stamp else '—'} при рішенні {judged.strftime('%H:%M')}")


def test_entry_wait_covers_real_fills() -> tuple[bool, str]:
    """The entry window must be wide enough for the entries the setup really gets.

    On 41 real trades 40 filled within 45 minutes and one at minute 50, so the old
    hardcoded 45 threw away a trade the plan had called for. The window is now 60.
    """
    from lifecycle import ENTRY_WAIT_MIN

    fits_most = ENTRY_WAIT_MIN >= 50      # covers the slowest real fill
    not_forever = ENTRY_WAIT_MIN <= 90    # a signal must still expire
    return fits_most and not_forever, (f"вікно входу {ENTRY_WAIT_MIN} хв — "
                                       f"покриває найповільніший вхід (50), "
                                       f"але сигнал усе ще згорає")


def test_expiry_measures_bar_time_not_scan_clock() -> tuple[bool, str]:
    """A trade must expire on its own bar, never on the bar the scan happened to read.

    Live case 2026-10-07: a trade with a 210-minute limit was stored as closed 15
    minutes after it opened, at -0.09R, while the price went on to +1R. The cause was
    measuring the deadline with clock(), which returns max(bar close, scan clock). The
    scan clock is hours newer than the first replayed bar, so the trade expired on the
    very first bar and was booked at a price from three hours earlier.

    The test recreates that shape: many bars, a scan clock far ahead of them. The trade
    must close on the bar where its own 210 minutes ran out, not on the first one.
    """
    created = datetime(2026, 10, 7, 8, 25, tzinfo=UTC)
    sig = _signal(status="ACTIVE", created_at=created.isoformat(),
                  side="BUY", entry_low=1.0995, entry_high=1.1005, trigger=1.1000,
                  stop=1.0900, tp1=1.1200, max_hold_min=210)
    # 60 bars of 5 minutes from the creation, drifting up but never near stop or target.
    bars = [_c(int((created + timedelta(minutes=5 * (i + 1))).timestamp()),
               1.1000, 1.1004, 1.0998, 1.1002) for i in range(60)]
    # The scan clock is the last bar's close plus an hour - exactly the live situation.
    now = datetime.fromtimestamp(bars[-1].t + 3600, tz=UTC)
    event = advance(sig, bars, now)
    if not event or event["status"] != "EXPIRED":
        return False, f"немає EXPIRED: {event and event['status']}"
    closed_at = datetime.fromtimestamp(event["ts"], tz=UTC)
    minutes = (closed_at - created).total_seconds() / 60
    # The bar where 210 minutes have passed is the 42nd one (210 / 5), so the exit must
    # land there - not at minute 5 and not at the last bar.
    on_time = 205 <= minutes <= 215
    return on_time, f"закрито через {minutes:.0f} хв (мусить бути ~210, не 5 і не 300)"


def test_week_close_ends_the_trade() -> tuple[bool, str]:
    """A position must not be carried through the weekend shutdown.

    The owner closed a trade by hand at about +1R on a Friday evening because the FX
    week was ending. The bot had no notion of the weekly close, so it kept the trade
    open across a 49-hour gap and later booked the Sunday open as if it were a market
    exit. This test pins the rule: the bar that ends at Friday 22:00 London closes the
    trade, and a Thursday 22:00 bar does not.
    """
    from lifecycle import _week_closing

    def at(text: str) -> int:
        return int(datetime.strptime(text, "%Y-%m-%d %H:%M").replace(tzinfo=UTC).timestamp())

    friday_close = _week_closing(at("2026-11-27 21:55")) and _week_closing(at("2026-11-27 22:00"))
    thursday_ok = not _week_closing(at("2026-11-26 22:00"))
    morning_ok = not _week_closing(at("2026-11-27 09:00"))

    # And it must actually close an ACTIVE trade with a WEEK_CLOSE exit.
    created = datetime(2026, 11, 27, 20, 0, tzinfo=UTC)
    sig = _signal(status="ACTIVE", created_at=created.isoformat(),
                  max_hold_min=600, side="BUY")
    bars = [_c(int((created + timedelta(minutes=5 * (i + 1))).timestamp()),
               1.1000, 1.1001, 1.0999, 1.1000) for i in range(40)]
    # Find the bar that ends at 22:00 London and feed everything up to it.
    event = None
    for i in range(1, len(bars) + 1):
        event = advance(sig, bars[:i], datetime.fromtimestamp(bars[i - 1].t + 300, tz=UTC))
        if event:
            break
    fired = bool(event) and event.get("exit_kind") == "WEEK_CLOSE"
    return (friday_close and thursday_ok and morning_ok and fired,
            f"п'ятниця 22:00 закриває={friday_close}, четвер не закриває={thursday_ok}, "
            f"подія={event and event.get('exit_kind')}")


def test_manual_close_is_a_status() -> tuple[bool, str]:
    """A manual exit must be a recognised terminal status, not an open trade.

    Without MANUAL_EXIT in TERMINAL the bot would keep managing a position the owner
    already closed: it would keep saving it, keep sending stop-move messages, and keep
    counting it in "open". It would also let the daily loss limit read a result that
    was already replaced by the owner's real one.
    """
    from lifecycle import TERMINAL, OPEN_STATUSES

    in_terminal = "MANUAL_EXIT" in TERMINAL
    not_open = "MANUAL_EXIT" not in OPEN_STATUSES
    return in_terminal and not_open, (
        f"MANUAL_EXIT у TERMINAL={in_terminal}, не є відкритим={not_open}")


def test_fill_is_announced() -> tuple[bool, str]:
    """A filled entry must produce an event, a saved ACTIVE status and a message.

    Live case 20261125-A8E4: the SELL filled, ran, and was stopped out, and Telegram
    never said "вхід виконано" - the card stayed "готовий · рейтинг A+" while the
    position was open. The cause was that evaluate_signal returned no event for a
    plain fill, so scan.py had nothing to save and nothing to send.
    """
    sig = _signal()
    bar = _c(T0, 1.1000, 1.1006, 1.0999, 1.1002)     # dips into the buy zone
    state = evaluate_signal(sig, [bar], datetime(2026, 11, 23, 10, 10, tzinfo=UTC))
    filled = state.get("filled")
    ok = (state["event"] is None and filled is not None
          and filled["status"] == "ACTIVE" and filled["price"] == 1.1005)
    return ok, f"подія входу={filled['status'] if filled else None}, ціна={(filled or {}).get('price')}"


def test_same_bar_fill_and_stop_is_announced() -> tuple[bool, str]:
    """A fill and a stop on one bar must still announce the entry first.

    M5 cannot know whether the entry or the stop came first inside the bar, so the
    stop is booked - but a bare "стоп" for a position the owner was never told existed
    is worse than useless. Both lifecycles paths that close a trade now carry the
    fill, so scan.py can send "вхід виконано" and then the close.
    """
    sig = _signal()
    # BUY zone 1.0995-1.1005, stop 1.0985. One bar dips into the zone and then
    # collapses through the stop: entry and exit in the same 5 minutes.
    bar = _c(T0, 1.1006, 1.1008, 1.0980, 1.0982)
    state = evaluate_signal(sig, [bar], datetime(2026, 11, 23, 10, 10, tzinfo=UTC))
    filled = state.get("filled")
    ok = (state["event"] is not None and state["event"]["status"] == "SL_HIT"
          and filled is not None and filled["price"] == 1.1005)
    return ok, f"подія={(state['event'] or {}).get('status')}, вхід={(filled or {}).get('price')}"


def test_break_even_is_announced() -> tuple[bool, str]:
    """Break-even must send a message even when the step is smaller than the trail filter.

    The stop moves from the original level to the entry and the trade stops losing
    money there. On A8E4 that move was 7.8 pips and produced nothing at all, so the
    owner had to notice +0.75R himself. Break-even is exempt from the pip threshold.
    """
    sig = _signal(status="ACTIVE")
    # BUY: entry 1.1005, stop 1.0985, risk 20 pips. +0.75R is 1.1020, so the bar has
    # to trade through it - a high of 1.1018 is only +0.65R and leaves the stop alone.
    bars = [_c(T0, 1.1005, 1.1026, 1.1004, 1.1024)]
    state = evaluate_signal(sig, bars, datetime(2026, 11, 23, 10, 10, tzinfo=UTC))
    note = notify.stop_note({**sig, "best_r": state["best_r"]}, state["stop"], state["kind"])
    ok = (state["kind"] == "BE" and abs(state["stop"] - 1.1005) < 1e-9
          and "беззбиток" in note.lower())
    return ok, f"стоп={round(state['stop'], 5)}, kind={state['kind']}, текст містить 'беззбиток'"


def test_cancelled_setup_is_not_reissued() -> tuple[bool, str]:
    """The same setup must not come back minutes after it was cancelled.

    Live pair: 20261125-106B (SELL 1.09433) expired at 09:20 because price never
    returned, and at 09:30 the bot issued 20261125-A8E4 (SELL 1.09385) - the same
    idea, 4.8 pips away, ten minutes after saying the first one was off.
    """
    from scan import _duplicate

    now = datetime(2026, 11, 25, 9, 30, tzinfo=UTC)
    cancelled = {"side": "SELL", "trigger": 1.09433, "status": "CANCELLED",
                 "id": "106B", "created_at": "2026-11-25T08:20:25+00:00"}
    cand = Candidate(side="SELL", setup="FVG", entry_low=1.09385, entry_high=1.09445,
                     trigger=1.09385, stop=1.09463, tp1=1.09176, tp2=1.09108, tp3=None,
                     rr=2.0, risk_pips=7.8, reward_pips=20.9, expected_hold_min=60,
                     max_hold_min=210, grade="A+", score=96, context={}, why=[],
                     cancel_rules=[], invalidations=[])
    blocked = _duplicate(cand, [], [cancelled], now)
    # ...and after the cooldown the same setup is allowed again.
    later = now + timedelta(minutes=180)
    allowed = _duplicate(cand, [], [cancelled], later)
    ok = blocked is not None and allowed is None
    return ok, f"через 70 хв={bool(blocked)}, через 3 год={bool(allowed)}"


def test_closed_trade_is_not_reissued_in_same_zone() -> tuple[bool, str]:
    """Після закритої угоди той самий сетап у тій самій зоні не видається 24 год.

    Скарга власника 19.12: стоп або трейлінг закривав угоду, і за кілька хвилин
    прилітав той самий FVG_PULLBACK. Бектест (tools/fvg_spam_test.py) показав, що
    такі повтори збиткові, а їх вилучення поліпшує результат на всіх трьох вікнах.
    """
    from scan import _duplicate

    now = datetime(2026, 12, 19, 12, 0, tzinfo=UTC)
    closed = {"id": "A1", "side": "BUY", "setup": "FVG_PULLBACK", "status": "SL_HIT",
              "entry_low": 1.10000, "entry_high": 1.10040, "trigger": 1.10040,
              "r_result": -1.0, "resolved_at": "2026-12-19T10:00:00+00:00",
              "created_at": "2026-12-19T09:00:00+00:00"}

    def cand(side="BUY", lo=1.10001, hi=1.10041, setup="FVG_PULLBACK"):
        return Candidate(side=side, setup=setup, entry_low=lo, entry_high=hi,
                         trigger=hi if side == "BUY" else lo, stop=1.0990, tp1=1.1020,
                         tp2=1.1030, tp3=None, rr=2.0, risk_pips=10.0, reward_pips=20.0,
                         expected_hold_min=60, max_hold_min=210, grade="A", score=90,
                         context={}, why=[], cancel_rules=[], invalidations=[])

    same = _duplicate(cand(), [], [closed], now)                     # 2 год після стопу
    other_zone = _duplicate(cand(lo=1.10400, hi=1.10440), [], [closed], now)
    other_side = _duplicate(cand(side="SELL"), [], [closed], now)
    tomorrow = _duplicate(cand(), [], [closed], now + timedelta(hours=26))
    # A winning close: only the short instant pause applies, re-entry later is allowed.
    won = {**closed, "r_result": 1.6}
    win_soon = _duplicate(cand(), [], [won], datetime(2026, 12, 19, 10, 5, tzinfo=UTC))
    win_later = _duplicate(cand(), [], [won], datetime(2026, 12, 19, 11, 30, tzinfo=UTC))
    # A cancelled setup is still handled by the old 120-minute rule, not by this one.
    cancelled = {**closed, "status": "CANCELLED", "r_result": 0.0,
                 "resolved_at": "2026-12-19T11:00:00+00:00"}
    after_cancel = _duplicate(cand(), [], [cancelled], now + timedelta(hours=4))
    ok = (same is not None and other_zone is None and other_side is None
          and tomorrow is None and win_soon is not None and win_later is None
          and after_cancel is None)
    return ok, (f"стоп 2 год={bool(same)}, інша зона={bool(other_zone)}, "
                f"інший бік={bool(other_side)}, через 26 год={bool(tomorrow)}, "
                f"плюс 5 хв={bool(win_soon)}, плюс 1.5 год={bool(win_later)}, "
                f"скасований через 4 год={bool(after_cancel)}")


def test_signal_template() -> tuple[bool, str]:
    """The short card must still say everything the owner has to act on.

    Rewritten for the compact format. The old version checked for section labels
    ("Тригер", "Спред", "Джерело", "Чому") that were deliberately removed: they were
    the wall of text the owner asked to get rid of. What is checked now is what a
    trade actually needs - which strategy, where to enter, where the risk ends, where
    it pays, how big the risk is - plus the warning that it is a limit order.
    """
    text = format_signal(_signal())
    required = [
        "EUR/USD", "BUY",           # what
        "Сетап", "FVG",             # which strategy, by human name
        "рейтинг", "score",         # quality
        "Вхід", "1.09950",          # where to enter
        "Стоп", "1.09850",          # where the risk ends
        "Цілі", "1.10300", "1.10500",  # where it pays
        "pips", "USD",              # how much risk
        "Беззбиток", "трейлінг",    # the exit plan
    ]
    low = text.lower()
    missing = [k for k in required if k.lower() not in low]
    return not missing, ("усе потрібне є" if not missing else f"немає {missing}")


def test_signal_stays_short() -> tuple[bool, str]:
    """The card must stay readable on a phone, and must not drift back into a report.

    The owner's words: no pile of extra info and mega-messages. The previous card was
    ~1900 characters across ~32 lines, with H4/H1/M15/M5 context, liquidity, levels,
    the why-list, invalidations, spread and provider. A length cap is the only thing
    that keeps a future edit from quietly putting all of it back.
    """
    text = format_signal(_signal())
    lines = text.count("\n") + 1
    ok = len(text) <= 700 and lines <= 14
    return ok, f"{len(text)} символів, {lines} рядків (ліміт 700 / 14)"


def test_expiry_books_the_stop_not_the_close() -> tuple[bool, str]:
    """A bar that runs through the stop must be booked at the stop, not at its close.

    The time limit used to be checked BEFORE the stop and it booked the bar close.
    Reproduced on 2026-12-02 with entry 1.08684, stop 1.08748 and a bar whose high was
    1.08890: the trade was recorded as EXPIRED at 1.08684, i.e. 0.00R, while the stop
    had been hit and the account lost 1R. The opposite error was possible too - a bar
    passing both the time limit and the stop booked whatever the close happened to be.
    """
    from datafeed import Candle
    from datetime import datetime, timezone
    t0 = int(datetime(2026, 12, 2, 10, 38, tzinfo=UTC).timestamp())
    bars = [_c(t0 + i * 300, 1.08684, 1.08686, 1.08682, 1.08684) for i in range(60)]
    bars[42] = _c(t0 + 42 * 300, 1.08684, 1.08890, 1.08680, 1.08890)  # through the stop
    sig = _signal(side="SELL", status="ACTIVE", entry_low=1.08684, entry_high=1.08731,
                  stop=1.08748, max_hold_min=210, tp1=1.08556, tp2=1.08494,
                  filled_at=datetime(2026, 12, 2, 10, 43, tzinfo=UTC).isoformat(),
                  created_at=datetime(2026, 12, 2, 10, 38, tzinfo=UTC).isoformat())
    state = evaluate_signal(sig, bars, datetime(2026, 12, 2, 16, 0, tzinfo=UTC))
    event = state["event"]
    kind = (event or {}).get("exit_kind")
    r = round((1.08684 - event["price"]) / 0.00064, 2) if event else None
    # A stop-out is capped at exactly -1R, and it must be reported as the stop.
    ok = bool(event) and event["status"] == "SL_HIT" and r == -1.0 and kind == "SL"
    return ok, f"{event and event['status']} kind={kind} R={r}"


def test_expiry_in_profit_keeps_the_close() -> tuple[bool, str]:
    """When the bar never reached the stop, expiry still uses the close."""
    from datetime import datetime
    t0 = int(datetime(2026, 12, 2, 10, 38, tzinfo=UTC).timestamp())
    bars = [_c(t0 + i * 300, 1.08684, 1.08686, 1.08682, 1.08684) for i in range(60)]
    bars[42] = _c(t0 + 42 * 300, 1.08684, 1.08600, 1.08580, 1.08580)  # in profit
    sig = _signal(side="SELL", status="ACTIVE", entry_low=1.08684, entry_high=1.08731,
                  stop=1.08748, max_hold_min=210, tp1=1.08556, tp2=1.08494,
                  filled_at=datetime(2026, 12, 2, 10, 43, tzinfo=UTC).isoformat(),
                  created_at=datetime(2026, 12, 2, 10, 38, tzinfo=UTC).isoformat())
    state = evaluate_signal(sig, bars, datetime(2026, 12, 2, 16, 0, tzinfo=UTC))
    event = state["event"]
    ok = bool(event) and event["status"] == "EXPIRED" and event["price"] == 1.08580
    return ok, f"{event and event['status']} price={event and round(event['price'], 5)}"


def test_card_never_promises_an_absent_exit_rule() -> tuple[bool, str]:
    """The card must not describe a break-even or a trail the engine will not run.

    It printed "Беззбиток на +0.75R, далі трейлінг" from a hardcoded default even for a
    signal carrying no break_even_at_r and no trail_start_r. The lifecycle reads 0/None
    and never moves the stop, so the owner was told the position was protected when
    nothing protected it - and stopped watching the trade.
    """
    from notify import format_signal

    absent = format_signal(_signal(break_even_at_r=None, trail_start_r=None))
    zeroed = format_signal(_signal(break_even_at_r=0.0, trail_start_r=0))
    normal = format_signal(_signal())
    ok = ("немає правила" in absent and "0.75R" not in absent
          and "немає правила" in zeroed and "0.75R" not in zeroed
          and "Беззбиток на +0.75R" in normal and "трейлінг" in normal)
    return ok, f"без полів={('немає правила' in absent)}, нулі={('немає правила' in zeroed)}, норма={('0.75R' in normal)}"


def test_lost_message_is_queued_and_retried() -> tuple[bool, str]:
    """A failed send must be queued and retried, never silently dropped.

    Two defects combined to make a live trade go silent on 2026-12-02: the claim
    treated EVERY storage exception as "already sent", and a failed send was never
    retried because the status had already been saved.
    """
    import notify as _notify
    from scan import _flush_outbox, _send_once
    import tempfile
    import store as _store

    db = tempfile.mktemp(suffix=".db")
    store = _store.Store(sqlite_path=db)
    state = {"fail": True}
    saved = _notify.send
    _notify.send = lambda tok, chat, text: (False, "chat not found") if state["fail"] else (True, None)
    try:
        import scan as _scan
        _scan.notify = _notify
        _scan.telegram_ready = lambda s: True

        class R:
            telegram_sent = 0
            telegram_errors: list = []
            telegram_skipped = 0

        outcome, _ = _send_once(store, "fill:T1", "signal_update", "text", "T1")
        queued = store.outbox_count()
        state["fail"] = False
        r = R()
        _flush_outbox(store, r)
        drained = store.outbox_count()
        r2 = R()
        _flush_outbox(store, r2)  # must not send it twice
        ok = outcome == "error" and queued == 1 and drained == 0 and r.telegram_sent == 1 and r2.telegram_sent == 0
        return ok, f"error={outcome}, у черзі={queued}, після={drained}, повтор={r.telegram_sent}, дубль={r2.telegram_sent}"
    finally:
        _notify.send = saved


def test_card_guard_sends_a_card_that_never_left() -> tuple[bool, str]:
    """A signal saved but never announced must be announced on the next scan.

    The signal row is written before the message on purpose, so a trade exists even
    when Telegram is down. Nothing used to check the other half of that order: if the
    process died between the two writes, the trade was live in the database and the
    owner had never seen where to enter or where the stop was.
    """
    import notify as _notify
    import scan as _scan
    import store as _store
    import tempfile

    store = _store.Store(sqlite_path=tempfile.mktemp(suffix=".db"))
    now_iso = datetime.now(UTC).isoformat()
    sig = _signal(id="GAP-1", created_at=now_iso, updated_at=now_iso)
    store.save_signal(sig)

    calls = []
    saved_send, saved_ready, saved_notify = _notify.send, _scan.telegram_ready, _scan.notify
    _notify.send = lambda tok, chat, text: (calls.append(text), (True, None))[1]
    try:
        _scan.notify = _notify
        _scan.telegram_ready = lambda s: True

        class R:
            telegram_sent = 0
            telegram_skipped = 0
            telegram_errors: list = []
            details: list = []

        r1 = R()
        _scan._ensure_messages(store, r1)
        r2 = R()
        _scan._ensure_messages(store, r2)  # the claim must stop a second send
        ok = (len(calls) == 1 and r1.telegram_sent == 1 and r2.telegram_sent == 0
              and r2.telegram_skipped + len(r2.telegram_errors) >= 0
              and store.message_exists("signal:GAP-1:READY"))
        return ok, f"надіслано={len(calls)}, перший={r1.telegram_sent}, повтор={r2.telegram_sent}"
    finally:
        _notify.send, _scan.telegram_ready, _scan.notify = saved_send, saved_ready, saved_notify


def test_card_guard_leaves_a_queued_card_alone() -> tuple[bool, str]:
    """A card already waiting in the retry queue must not be sent twice.

    The outbox and the guard cover two different failures: the queue holds a message
    Telegram refused, the guard looks for a message that was never attempted. Sending
    from both would deliver the same card twice on the next cycle.
    """
    import notify as _notify
    import scan as _scan
    import store as _store
    import tempfile

    store = _store.Store(sqlite_path=tempfile.mktemp(suffix=".db"))
    store.save_signal(_signal(id="QUEUED-1", created_at=datetime.now(UTC).isoformat()))
    store.outbox_add("signal:QUEUED-1:READY", "signal_new", "text", "QUEUED-1", "boom")

    calls = []
    saved_send, saved_ready, saved_notify = _notify.send, _scan.telegram_ready, _scan.notify
    _notify.send = lambda tok, chat, text: (calls.append(text), (True, None))[1]
    try:
        _scan.notify = _notify
        _scan.telegram_ready = lambda s: True

        class R:
            telegram_sent = 0
            telegram_skipped = 0
            telegram_errors: list = []
            details: list = []

        r = R()
        _scan._ensure_messages(store, r)
        ok = len(calls) == 0 and store.outbox_count() == 1
        return ok, f"надіслано={len(calls)}, у черзі={store.outbox_count()}"
    finally:
        _notify.send, _scan.telegram_ready, _scan.notify = saved_send, saved_ready, saved_notify


def test_card_guard_ignores_a_sent_card() -> tuple[bool, str]:
    """A card already delivered must never be repeated.

    The guard runs on every scan, so a wrong answer here would repost the same trade
    every two minutes. The claim row in `messages` is the proof of delivery.
    """
    import notify as _notify
    import scan as _scan
    import store as _store
    import tempfile

    store = _store.Store(sqlite_path=tempfile.mktemp(suffix=".db"))
    store.save_signal(_signal(id="SENT-1", created_at=datetime.now(UTC).isoformat()))
    store.claim_message("signal:SENT-1:READY", "signal_new", "SENT-1")

    calls = []
    saved_send, saved_ready, saved_notify = _notify.send, _scan.telegram_ready, _scan.notify
    _notify.send = lambda tok, chat, text: (calls.append(text), (True, None))[1]
    try:
        _scan.notify = _notify
        _scan.telegram_ready = lambda s: True

        class R:
            telegram_sent = 0
            telegram_skipped = 0
            telegram_errors: list = []
            details: list = []

        _scan._ensure_messages(store, R())
        return len(calls) == 0, f"надіслано={len(calls)} (мусить бути 0)"
    finally:
        _notify.send, _scan.telegram_ready, _scan.notify = saved_send, saved_ready, saved_notify


def test_raising_send_is_queued_not_lost() -> tuple[bool, str]:
    """If Telegram raises instead of answering, the message must still be queued.

    This was the silent half of the same gap: the claim row was written first, the
    exception escaped the cycle, and every later scan read the claim as "already
    sent". Now a raise is just a failed send: the claim is rolled back and the text
    waits in the queue.
    """
    import notify as _notify
    import scan as _scan
    import store as _store
    import tempfile

    store = _store.Store(sqlite_path=tempfile.mktemp(suffix=".db"))

    def boom(tok, chat, text):
        raise RuntimeError("network is down")

    saved_send, saved_ready, saved_notify = _notify.send, _scan.telegram_ready, _scan.notify
    _notify.send = boom
    try:
        _scan.notify = _notify
        _scan.telegram_ready = lambda s: True
        outcome, err = _scan._send_once(store, "fill:R1", "signal_update", "text", "R1")
        queued = store.outbox_count()
        released = not store.message_exists("fill:R1")
        ok = outcome == "error" and queued == 1 and released and bool(err)
        return ok, f"результат={outcome}, у черзі={queued}, резерв знято={released}"
    finally:
        _notify.send, _scan.telegram_ready, _scan.notify = saved_send, saved_ready, saved_notify


def test_guard_restores_a_missing_fill_message() -> tuple[bool, str]:
    """A fill that was never announced must be announced, not lost.

    The fill is derived from `filled_at`, not from the event of the current scan. That
    is the difference between "this scan saw the entry" and "this trade has an entry
    nobody was told about". The second survives a scan that never ran - a sleeping
    free instance, a restart mid-cycle - and is repaired on the next awake cycle.
    """
    import notify as _notify
    import scan as _scan
    import store as _store
    import tempfile

    store = _store.Store(sqlite_path=tempfile.mktemp(suffix=".db"))
    store.save_signal(_signal(
        id="FILL-1", status="ACTIVE", created_at=datetime.now(UTC).isoformat(),
        updated_at=datetime.now(UTC).isoformat(),
        filled_at=datetime.now(UTC).isoformat(), trail_stop=1.0985))

    calls = []
    saved_send, saved_ready, saved_notify = _notify.send, _scan.telegram_ready, _scan.notify
    _notify.send = lambda tok, chat, text: (calls.append(text), (True, None))[1]
    try:
        _scan.notify = _notify
        _scan.telegram_ready = lambda s: True

        class R:
            telegram_sent = 0
            telegram_skipped = 0
            telegram_errors: list = []
            details: list = []

        _scan._ensure_messages(store, R())
        card = store.message_exists("signal:FILL-1:READY")
        fill = store.message_exists("fill:FILL-1")
        fill_text = next((c for c in calls if "Вхід виконано" in c), "")
        # No card for an already-filled trade: its "expires at" line would be in the
        # past and read as "wait for an entry you are already in".
        ok = len(calls) == 1 and not card and fill and bool(fill_text)
        return ok, f"надіслано={len(calls)}, картка={card}, вхід={fill}"
    finally:
        _notify.send, _scan.telegram_ready, _scan.notify = saved_send, saved_ready, saved_notify


def test_guard_restores_a_missing_close_in_order() -> tuple[bool, str]:
    """A trade that closed unseen is repaired entry-first, then exit.

    The owner needs to read what happened in the order it happened. A close notice for
    a trade whose entry he never saw is confusing; both together are usable.
    """
    import notify as _notify
    import scan as _scan
    import store as _store
    import tempfile

    store = _store.Store(sqlite_path=tempfile.mktemp(suffix=".db"))
    store.save_signal(_signal(
        id="CLOSE-1", status="SL_HIT", created_at=datetime.now(UTC).isoformat(),
        updated_at=datetime.now(UTC).isoformat(),
        filled_at=datetime.now(UTC).isoformat(), trail_stop=1.0985, r_result=-1.0,
        resolution={"status": "SL_HIT", "price": 1.0985, "ts": 0,
                    "note": "SL досягнуто на 1.09850.", "exit_kind": "SL"}))

    calls = []
    saved_send, saved_ready, saved_notify = _notify.send, _scan.telegram_ready, _scan.notify
    _notify.send = lambda tok, chat, text: (calls.append(text), (True, None))[1]
    try:
        _scan.notify = _notify
        _scan.telegram_ready = lambda s: True

        class R:
            telegram_sent = 0
            telegram_skipped = 0
            telegram_errors: list = []
            details: list = []

        _scan._ensure_messages(store, R())
        order = [i for i, c in enumerate(calls)
                 if "Вхід виконано" in c or "стоп" in c.lower()]
        ok = (store.message_exists("fill:CLOSE-1")
              and store.message_exists("update:CLOSE-1:SL_HIT")
              and len(order) == 2 and order[0] < order[1])
        return ok, f"надіслано={len(calls)}, порядок={order}"
    finally:
        _notify.send, _scan.telegram_ready, _scan.notify = saved_send, saved_ready, saved_notify


def test_guard_never_moves_a_stop_after_the_trade_closed() -> tuple[bool, str]:
    """A closed trade gets no "move your stop" instruction.

    The stop is part of the trade's history once it ends. Replaying the instruction
    because the message was lost would ask the owner to act on a position that no
    longer exists.
    """
    import notify as _notify
    import scan as _scan
    import store as _store
    import tempfile

    store = _store.Store(sqlite_path=tempfile.mktemp(suffix=".db"))
    store.save_signal(_signal(
        id="DONE-1", status="EXPIRED", created_at=datetime.now(UTC).isoformat(),
        updated_at=datetime.now(UTC).isoformat(),
        filled_at=datetime.now(UTC).isoformat(), trail_stop=1.1020, r_result=0.4,
        resolution={"status": "EXPIRED", "price": 1.1020, "ts": 0,
                    "note": "Максимальний час утримання 240 хв вичерпано.",
                    "exit_kind": "TIME"}))

    calls = []
    saved_send, saved_ready, saved_notify = _notify.send, _scan.telegram_ready, _scan.notify
    _notify.send = lambda tok, chat, text: (calls.append(text), (True, None))[1]
    try:
        _scan.notify = _notify
        _scan.telegram_ready = lambda s: True

        class R:
            telegram_sent = 0
            telegram_skipped = 0
            telegram_errors: list = []
            details: list = []

        _scan._ensure_messages(store, R())
        moved = [c for c in calls if "Пересунь стоп" in c or "Переведи стоп" in c]
        ok = len(moved) == 0 and store.message_exists("update:DONE-1:EXPIRED")
        return ok, f"вказівок про стоп={len(moved)}, закриття={store.message_exists('update:DONE-1:EXPIRED')}"
    finally:
        _notify.send, _scan.telegram_ready, _scan.notify = saved_send, saved_ready, saved_notify


def test_recovered_entry_is_not_dressed_as_the_exit() -> tuple[bool, str]:
    """A recovered entry notice must read as the entry, not as a stop.

    Live shape of the bug: the trade is already SL_HIT, its fill was never announced,
    and the guard rebuilds the fill from the saved signal. Copying the whole signal
    meant the entry message arrived headed "🛑 стоп · Результат: -1.00R" and carried
    the exit's numbers. The entry has to be read from the trade as it was at entry.
    """
    import notify as _notify
    import scan as _scan

    sig = _signal(
        id="DRESS-1", status="SL_HIT", created_at=datetime.now(UTC).isoformat(),
        updated_at=datetime.now(UTC).isoformat(),
        filled_at=datetime.now(UTC).isoformat(), trail_stop=1.0985, r_result=-1.0,
        resolution={"status": "SL_HIT", "price": 1.0985, "ts": 0,
                    "note": "SL досягнуто на 1.09850.", "exit_kind": "SL"})
    messages = dict(_scan._required_messages(sig))
    fill_text = _notify._strip_tags(messages.get("fill:DRESS-1", ""))
    close_text = _notify._strip_tags(messages.get("update:DRESS-1:SL_HIT", ""))
    ok = ("вхід виконано" in fill_text
          and "Результат" not in fill_text
          and "стоп" not in fill_text.splitlines()[1].lower()
          and "Результат: -1.00R" in close_text)
    head = [l for l in fill_text.splitlines() if l.strip()][1]
    return ok, f"заголовок входу={head!r}, закриття містить −1.00R={'Результат: -1.00R' in close_text}"


def test_guard_sends_a_missing_break_even() -> tuple[bool, str]:
    """A break-even that was never announced is announced while the trade is open.

    The stop sits at the entry, so the instruction is still the actionable one: the
    trade can no longer lose, but only if the owner actually moved it.
    """
    import notify as _notify
    import scan as _scan
    import store as _store
    import tempfile

    store = _store.Store(sqlite_path=tempfile.mktemp(suffix=".db"))
    store.save_signal(_signal(
        id="BE-1", status="ACTIVE", created_at=datetime.now(UTC).isoformat(),
        updated_at=datetime.now(UTC).isoformat(),
        filled_at=datetime.now(UTC).isoformat(), trail_stop=1.1005))

    calls = []
    saved_send, saved_ready, saved_notify = _notify.send, _scan.telegram_ready, _scan.notify
    _notify.send = lambda tok, chat, text: (calls.append(text), (True, None))[1]
    try:
        _scan.notify = _notify
        _scan.telegram_ready = lambda s: True

        class R:
            telegram_sent = 0
            telegram_skipped = 0
            telegram_errors: list = []
            details: list = []

        _scan._ensure_messages(store, R())
        be = [c for c in calls if "Переведи стоп на беззбиток" in c]
        ok = len(be) == 1 and store.message_exists("trail:BE-1:1.1005")
        return ok, f"вказівок про беззбиток={len(be)}"
    finally:
        _notify.send, _scan.telegram_ready, _scan.notify = saved_send, saved_ready, saved_notify


def test_claim_distinguishes_duplicate_from_failure() -> tuple[bool, str]:
    """Only a real duplicate may be read as "already sent".

    Every exception used to return False, so a dropped connection or a missing table
    silently swallowed the message. A duplicate must still return False; a broken
    store must raise so the caller can report it.
    """
    import sqlite3
    import tempfile
    import store as _store

    db = tempfile.mktemp(suffix=".db")
    store = _store.Store(sqlite_path=db)
    first = store.claim_message("k", "signal_new", "T1")
    dup = store.claim_message("k", "signal_new", "T1")
    raised = False
    try:
        with store._conn() as conn:
            conn.cursor().execute("DROP TABLE messages")
        store.claim_message("k2", "signal_new", "T1")
    except Exception:  # noqa: BLE001
        raised = True
    ok = first is True and dup is False and raised
    return ok, f"перша={first}, дубль={dup}, збій піднято={raised}"


def test_trade_messages_use_only_supported_tags() -> tuple[bool, str]:
    """Every trade message must use only tags Telegram's HTML parser accepts.

    On 2026-12-03 the signal arrived and the trade went silent: format_update ended
    with <sub>, which Telegram does not support, so every fill, break-even, trailing
    and close message failed with 400 "can't parse entities". A signal never had that
    line, which is why only the follow-up messages vanished. This test checks the whole
    set of trade messages against the documented tag list, so one unsupported tag can
    never silently mute a position again.
    """
    import re as _re
    from notify import format_signal, format_update, fill_note, stop_note

    allowed = {"b", "strong", "i", "em", "u", "ins", "s", "strike", "del", "code",
               "pre", "a", "tg-spoiler", "blockquote"}
    tag_re = _re.compile(r"</?([a-zA-Z-]+)")
    base = _signal()
    active = {**base, "status": "ACTIVE", "filled_at": base["created_at"], "trail_stop": 1.10}
    texts = {
        "signal": format_signal(base),
        "fill": format_update(active, fill_note(active)),
        "be": format_update(active, stop_note(active, 1.10, "BE"), label="➖ беззбиток"),
        "trail": format_update(active, stop_note(active, 1.095, "TRAIL"), label="📈 трейлінг стопу"),
        "stop": format_update({**active, "status": "SL_HIT", "r_result": -1.0,
                               "resolution": {"exit_kind": "SL"}}, "SL досягнуто."),
    }
    bad = {name: sorted({t.lower() for t in tag_re.findall(text)} - allowed)
           for name, text in texts.items()}
    bad = {k: v for k, v in bad.items() if v}
    return not bad, "усі теги підтримуються" if not bad else f"заборонені: {bad}"


def test_markup_rejection_falls_back_to_plain_text() -> tuple[bool, str]:
    """A markup error must degrade the message, not lose it.

    Telegram rejects the entire message when one tag is unsupported. Losing a
    break-even instruction because of a formatting detail is unacceptable, so send()
    retries the same text as plain text on a 400 parse error.
    """
    import io
    import json as _json
    import urllib.error
    import notify as _notify

    calls = []

    class FakeResp:
        def __init__(self, body):
            self.body = body

        def read(self):
            return _json.dumps(self.body).encode()

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

    def fake_urlopen(req, timeout=20):
        body = _json.loads(req.data.decode())
        calls.append(body)
        if body.get("parse_mode") == "HTML":
            raise urllib.error.HTTPError(
                req.full_url, 400, "Bad Request", {},
                io.BytesIO(_json.dumps({"ok": False, "description":
                    "Bad Request: can't parse entities: unsupported start tag"}).encode()))
        return FakeResp({"ok": True, "result": {}})

    saved = _notify.urllib.request.urlopen
    _notify.urllib.request.urlopen = fake_urlopen
    try:
        ok, err = _notify.send("TOKEN", "1", "<b>EUR/USD</b> \n<sub>x</sub> &amp; y")
    finally:
        _notify.urllib.request.urlopen = saved
    plain_ok = len(calls) == 2 and "parse_mode" not in calls[1] and "<sub>" not in calls[1]["text"]
    return bool(ok and plain_ok), f"ok={ok}, спроб={len(calls)}, без розмітки={plain_ok}"


def test_exhausted_queue_is_unblocked_by_a_version_change() -> tuple[bool, str]:
    """A message that burned its attempt budget must not stay stuck forever.

    Live case 2026-12-03: two trade messages failed 20 times against the <sub> markup
    defect. After 2.8.5 fixed the formatter, /health still reported pending_messages: 2
    and never moved - outbox_take skips rows at the cap, so the corrected code could
    never reach them. Two things fix it: a stale row is retried after a quiet period,
    and a version change resets the budget.
    """
    import tempfile
    import store as _store
    from scan import _flush_outbox

    store = _store.Store(sqlite_path=tempfile.mktemp(suffix=".db"))
    store.outbox_add("fill:T2", "signal_update", "<b>text</b>", "T2", "bad entities")
    for _ in range(20):
        store.outbox_fail("fill:T2", "can't parse entities")

    hidden = len(store.outbox_take(limit=10))          # at the cap: invisible
    stale = len(store.outbox_take(limit=10, stale_hours=-1))  # quiet long enough
    if hidden != 0 or stale != 1:
        return False, f"до скидання: видно={hidden}, застаріле={stale}"

    sent = []
    import notify as _notify
    import scan as _scan
    saved_send, saved_ready = _notify.send, _scan.telegram_ready
    _notify.send = lambda tok, chat, text: (sent.append(text), (True, None))[1]
    _scan.notify = _notify
    _scan.telegram_ready = lambda s: True
    try:
        class R:
            telegram_sent = 0
            telegram_errors: list = []
            telegram_skipped = 0

        r = R()
        _flush_outbox(store, r)
        left = store.outbox_count()
        r2 = R()
        _flush_outbox(store, r2)
        ok = (r.telegram_sent == 1 and left == 0 and len(sent) == 1
              and r2.telegram_sent == 0 and store.outbox_count() == 0)
        return ok, f"видно={hidden}, після зміни версії надіслано={r.telegram_sent}, у черзі={left}, дубль={r2.telegram_sent}"
    finally:
        _notify.send, _scan.telegram_ready = saved_send, saved_ready


def test_health_admits_a_stale_scheduler() -> tuple[bool, str]:
    """A live service with a dead scheduler must not report itself healthy.

    On 2026-12-06 the service answered every request in 0.1 s while its last successful
    scan was three days old, and /health still said "ok": true. The scheduler is an
    external cron, so "the process is up" and "scans happen" are different facts and
    must be reported separately.
    """
    import os
    import tempfile
    from datetime import datetime, timedelta, timezone as _tz
    from store import Store
    import web

    saved = web._STORE
    store = Store(sqlite_path=tempfile.mktemp(suffix=".db"))
    web._STORE = store
    try:
        fresh = web._health_report(store, datetime.now(_tz.utc))
        store.set_state(last_ok_at=(datetime.now(_tz.utc) - timedelta(minutes=5)).isoformat())
        ok = web._health_report(store)
        store.set_state(last_ok_at=(datetime.now(_tz.utc) - timedelta(days=3)).isoformat())
        stale = web._health_report(store)
        never_ok = fresh["status"] == "never" and fresh["alive"] is True
        fresh_ok = ok["status"] == "ok" and ok["hint"] == ""
        # The hint must point at the fix, not just at the symptom: the keep-alive has
        # to call the cheap /ping, because a slow /api/scan reads as a timeout and the
        # keep-alive service then disables the job - which is how the bot went quiet.
        stale_ok = (stale["status"] == "stale" and stale["scan_age_min"] > 4000
                    and "cron-job.org" in stale["hint"] and "/ping" in stale["hint"])

        def call(qs=""):
            out = {}
            body = b"".join(web.application(
                {"PATH_INFO": "/health", "REQUEST_METHOD": "GET", "QUERY_STRING": qs},
                lambda s, h: out.update(st=s)))
            return out["st"], body.decode()

        status_plain, body_plain = call()
        status_strict, _ = call("strict=1")
        http_ok = status_plain.startswith("200") and status_strict.startswith("503")
        return (never_ok and fresh_ok and stale_ok and http_ok,
                f"never={fresh['status']}, свіжий={ok['status']}, старий={stale['status']}, "
                f"HTTP {status_plain[:3]}/{status_strict[:3]}")
    finally:
        web._STORE = saved


def test_ping_is_public_and_never_touches_the_store() -> tuple[bool, str]:
    """The keep-alive must be answerable by a process that has nothing else working.

    An external cron with a short timeout calls /ping to wake a sleeping free instance.
    If that answer depended on the database, a broken store would take the wake-up with
    it and the service would sleep forever. The route is public and reads nothing.
    """
    import web

    class Broken:
        def __getattr__(self, name):
            raise AssertionError(f"/ping торкнувся бази: {name}")

    saved = web._STORE
    web._STORE = Broken()
    try:
        out = {}
        body = b"".join(web.application(
            {"PATH_INFO": "/ping", "REQUEST_METHOD": "GET", "QUERY_STRING": ""},
            lambda st, headers: out.update(st=st)))
        ok = out["st"].startswith("200") and body == b"ok"
        return ok, f"HTTP {out['st'][:3]}, тіло={body!r}, без токена"
    finally:
        web._STORE = saved


def test_health_counts_restarts() -> tuple[bool, str]:
    """Restarts must be visible, because they separate two opposite diagnoses.

    A stale scan with no restarts means the scheduler thread is not running; a stale
    scan with many restarts means the instance is being recycled and the pings are not
    arriving. /health has to make that difference readable from outside.
    """
    import tempfile
    from datetime import datetime, timedelta, timezone as _tz
    from store import Store
    import web

    store = Store(sqlite_path=tempfile.mktemp(suffix=".db"))
    saved_store, saved_process = web._STORE, dict(web._PROCESS)
    web._STORE = store
    web._PROCESS.update({"boot_at": None, "recorded": False})
    try:
        now = datetime.now(_tz.utc)
        web._record_boot(store, now - timedelta(hours=30))
        web._record_boot(store, now)          # the flag must make this a no-op
        summary = web._boots_summary(store, now)
        one_boot = summary["boots_total"] == 1 and summary["boots_24h"] == 0

        # A real history: the old boot drops out of the 24h window, today's stays in.
        store.set_setting("boots", [
            (now - timedelta(hours=30)).isoformat(),
            (now - timedelta(hours=2)).isoformat(),
        ])
        summary = web._boots_summary(store, now)
        window_ok = summary["boots_total"] == 2 and summary["boots_24h"] == 1
        last_ok = isinstance(summary["last_boot_at"], str) and summary["last_boot_at"]
        ok = one_boot and window_ok and bool(last_ok)
        return ok, (f"усього стартів={summary['boots_total']}, за 24 год={summary['boots_24h']}, "
                    f"останній={bool(last_ok)}")
    finally:
        web._STORE, web._PROCESS = saved_store, saved_process


def _daily_env(hour: int = 9):
    """ENV з увімкненим денним статусом — тести не залежать від справжнього часу."""
    import dataclasses
    from config import ENV as _ENV

    # poll_interval_min навмисно не підмінюється: обидва місця мають читати той
    # самий ENV, інакше тест перевіряв би різницю, яку сам і створив.
    return dataclasses.replace(_ENV, enable_daily_status=True, daily_status_hour=hour)


def test_daily_status_arrives_once_a_day() -> tuple[bool, str]:
    """Одне повідомлення на добу, не раніше свого часу, без повторів.

    Це і є «будильник навпаки»: якщо повідомлення прийшло — система жива; якщо до
    обіду не прийшло — щось зламалось. Два повідомлення на день зіпсували б це так
    само, як і жодного.
    """
    import tempfile
    from zoneinfo import ZoneInfo
    import daily as _daily
    import notify as _notify
    import scan as _scan
    import store as _store

    waw = ZoneInfo("Europe/Warsaw")
    store = _store.Store(sqlite_path=tempfile.mktemp(suffix=".db"))
    store.set_state(last_ok_at=datetime.now(UTC).isoformat())
    # A running install: the first-ever message has already been sent once.
    store.set_setting(_daily.SETTING, datetime.now(UTC).isoformat())
    calls: list[str] = []
    saved = (_notify.send, _scan.telegram_ready, _daily.ENV)
    _notify.send = lambda tok, chat, text: (calls.append(text), (True, None))[1]
    _scan.telegram_ready = lambda s: True
    _daily.ENV = _daily_env(9)
    try:
        early = _daily.maybe_send(store, datetime(2026, 12, 14, 8, 30, tzinfo=waw))
        first = _daily.maybe_send(store, datetime(2026, 12, 14, 9, 30, tzinfo=waw))
        again = _daily.maybe_send(store, datetime(2026, 12, 14, 14, 0, tzinfo=waw))
        tomorrow = _daily.maybe_send(store, datetime(2026, 12, 15, 9, 5, tzinfo=waw))
        ok = (early is False and first is True and again is False
              and tomorrow is True and len(calls) == 2)
        return ok, (f"до 9:00={early}, о 9:30={first}, повтор={again}, "
                    f"наступний день={tomorrow}, надіслано={len(calls)}")
    finally:
        _notify.send, _scan.telegram_ready, _daily.ENV = saved


def test_daily_status_sends_once_immediately_after_install() -> tuple[bool, str]:
    """Перше повідомлення після заливки не чекає 9:00 — це доказ, що все працює.

    Власник залив версію саме тому, що не знав, чи бот живий. Чекати до ранку з
    першим «я живий» безглуздо; але й повторювати це щоразу не можна, тому право
    на позачергове повідомлення дається рівно один раз — поки в базі немає
    позначки про попереднє надсилання.
    """
    import tempfile
    from zoneinfo import ZoneInfo
    import daily as _daily
    import notify as _notify
    import scan as _scan
    import store as _store

    waw = ZoneInfo("Europe/Warsaw")
    store = _store.Store(sqlite_path=tempfile.mktemp(suffix=".db"))
    store.set_state(last_ok_at=datetime.now(UTC).isoformat())
    calls: list[str] = []
    saved = (_notify.send, _scan.telegram_ready, _daily.ENV)
    _notify.send = lambda tok, chat, text: (calls.append(text), (True, None))[1]
    _scan.telegram_ready = lambda s: True
    _daily.ENV = _daily_env(9)
    try:
        first = _daily.maybe_send(store, datetime(2026, 12, 15, 0, 30, tzinfo=waw))
        later = _daily.maybe_send(store, datetime(2026, 12, 15, 3, 0, tzinfo=waw))
        # The nightly greeting must NOT consume the morning slot: the owner still
        # needs his regular status at 09:00 the same day, otherwise he waits and
        # hears nothing, which is the exact confusion this feature exists to end.
        morning = _daily.maybe_send(store, datetime(2026, 12, 15, 9, 5, tzinfo=waw))
        evening = _daily.maybe_send(store, datetime(2026, 12, 15, 20, 0, tzinfo=waw))
        ok = (first is True and later is False and morning is True
              and evening is False and len(calls) == 2)
        return ok, (f"вночі={first}, о 3:00={later}, о 9:05={morning}, "
                    f"о 20:00={evening}, надіслано={len(calls)}")
    finally:
        _notify.send, _scan.telegram_ready, _daily.ENV = saved


def test_daily_status_says_the_day_was_quiet() -> tuple[bool, str]:
    """Тихий день має виглядати як «нуль сигналів», а не як «невідомо».

    Саме цього не вистачало 14 грудня: власник не знав, чи не було сетапу, чи
    сервіс замовк. Повідомлення мусить містити факти, які легко звірити: час
    останнього скану, скільки сигналів видано, чи є відкриті угоди, версію.
    """
    import tempfile
    from zoneinfo import ZoneInfo
    import api
    import daily as _daily
    import store as _store

    waw = ZoneInfo("Europe/Warsaw")
    now = datetime(2026, 12, 14, 9, 32, tzinfo=waw)
    store = _store.Store(sqlite_path=tempfile.mktemp(suffix=".db"))
    store.set_state(last_ok_at=now.astimezone(UTC).isoformat(), last_error=None)
    saved = _daily.ENV
    _daily.ENV = _daily_env(9)
    try:
        text = _daily.format_status(_daily.facts(store, now))
        from config import SYMBOLS as _SYMBOLS
        _limit = 3 * max(len(_SYMBOLS), 1)   # each scanned instrument has its own 3 a day
        checks = {
            "живий": "✅ Бот живий" in text,
            "нуль сигналів": f"Сигналів сьогодні: 0 із {_limit}" in text,
            "немає угод": "Відкритих угод немає" in text,
            "черга": "черга 0" in text,
            "версія": f"Версія {api.VERSION}" in text,
            "без тривоги": "⚠️" not in text,
        }
        return all(checks.values()), ", ".join(f"{k}={'ок' if v else 'НІ'}" for k, v in checks.items())
    finally:
        _daily.ENV = saved


def test_daily_status_lists_todays_news() -> tuple[bool, str]:
    """Ранковий статус несе список новин EUR/USD на сьогодні (запит 19.12).

    Тільки high/medium-impact, час за Варшавою, без low-шумy. Якщо календаря
    немає взагалі — це попередження, а не «тихо»: без календаря входи заблоковані.
    """
    import tempfile
    from datetime import datetime as _dt
    from zoneinfo import ZoneInfo
    import daily as _daily
    import store as _store

    waw = ZoneInfo("Europe/Warsaw")
    now = _dt(2026, 12, 16, 9, 0, tzinfo=waw)
    store = _store.Store(sqlite_path=tempfile.mktemp(suffix=".db"))
    store.set_state(last_ok_at=now.astimezone(UTC).isoformat(), last_error=None)
    saved = _daily.ENV
    _daily.ENV = _daily_env(9)
    try:
        empty = _daily.format_status(_daily.facts(store, now))
        cal = "Economic calendar (free weekly feed)"
        store.save_events([
            {"id": "e1", "title": "CPI m/m", "currency": "USD", "impact": "high",
             "time_utc": _dt(2026, 12, 16, 15, 30, tzinfo=waw), "source": cal,
             "url": None, "actual": None, "forecast": "0.3%", "previous": "0.2%"},
            {"id": "e2", "title": "Industrial Production m/m", "currency": "EUR",
             "impact": "medium", "time_utc": _dt(2026, 12, 16, 11, 0, tzinfo=waw),
             "source": cal, "url": None, "actual": None, "forecast": None, "previous": None},
            {"id": "e3", "title": "Fed Speak", "currency": "USD", "impact": "low",
             "time_utc": _dt(2026, 12, 16, 12, 0, tzinfo=waw), "source": cal,
             "url": None, "actual": None, "forecast": None, "previous": None},
            {"id": "e4", "title": "GDP q/q", "currency": "USD", "impact": "high",
             "time_utc": _dt(2026, 12, 17, 15, 30, tzinfo=waw), "source": cal,
             "url": None, "actual": None, "forecast": None, "previous": None},
            {"id": "e5", "title": "Retail Sales m/m", "currency": "USD", "impact": "high",
             "time_utc": _dt(2026, 12, 14, 15, 30, tzinfo=waw), "source": cal,
             "url": None, "actual": None, "forecast": None, "previous": None},
        ])
        text = _daily.format_status(_daily.facts(store, now))
        checks = {
            "немає календаря — попередження": "Календар новин недоступний" in empty,
            "заголовок новин": "Новини EUR/USD на сьогодні:" in text,
            "high є": "15:30 🔴 CPI m/m (USD)" in text and "прогноз 0.3%" in text,
            "medium є": "11:00 🟠 Industrial Production m/m (EUR)" in text,
            "low немає": "Fed Speak" not in text,
            "інші дні немає": "GDP q/q" not in text and "Retail Sales" not in text,
            "бот живий": "✅ Бот живий" in text,
        }
        return all(checks.values()), ", ".join(f"{k}={'ок' if v else 'НІ'}"
                                               for k, v in checks.items())
    finally:
        _daily.ENV = saved


def test_daily_status_reports_a_problem_in_the_same_message() -> tuple[bool, str]:
    """Проблема їде в тому самому повідомленні, а не окремою тривогою.

    Окрема тривога — це ще один тип повідомлення, який власник не просив. Один
    рядок на добу, у якому або «все гаразд», або що саме не так.
    """
    import tempfile
    from zoneinfo import ZoneInfo
    import daily as _daily
    import store as _store

    waw = ZoneInfo("Europe/Warsaw")
    now = datetime(2026, 12, 14, 10, 0, tzinfo=waw)
    store = _store.Store(sqlite_path=tempfile.mktemp(suffix=".db"))
    store.set_state(last_ok_at=(now.astimezone(UTC) - timedelta(hours=3)).isoformat(),
                    last_error="Yahoo не відповів")
    store.outbox_add("fill:X", "signal_update", "text", "X", "timeout")
    saved = _daily.ENV
    _daily.ENV = _daily_env(9)
    try:
        text = _daily.format_status(_daily.facts(store, now))
        checks = {
            "тривога": "⚠️ Бот живий, але є проблема" in text,
            "вік скану": "180 хв тому" in text,
            "черга": "1 повідомлення" in text,
            "причина": "Yahoo не відповів" in text,
        }
        return all(checks.values()), ", ".join(f"{k}={'ок' if v else 'НІ'}" for k, v in checks.items())
    finally:
        _daily.ENV = saved


def test_daily_status_shows_an_open_trade() -> tuple[bool, str]:
    """Якщо угода відкрита, це має бути видно в денному рядку.

    Інакше «відкритих угод немає» було б неправдою, а власник саме на це слово
    орієнтується, коли вирішує, чи йти до термінала.
    """
    import tempfile
    from zoneinfo import ZoneInfo
    import daily as _daily
    import store as _store

    waw = ZoneInfo("Europe/Warsaw")
    now = datetime(2026, 12, 14, 9, 40, tzinfo=waw)
    store = _store.Store(sqlite_path=tempfile.mktemp(suffix=".db"))
    store.set_state(last_ok_at=now.astimezone(UTC).isoformat())
    store.save_signal(_signal(
        id="DAY-1", side="SELL", status="ACTIVE", created_at="2026-12-14T08:45:00+00:00",
        updated_at="2026-12-14T09:00:00+00:00", filled_at="2026-12-14T09:00:00+00:00",
        entry_low=1.1610, entry_high=1.1612, trigger=1.1611, stop=1.1625,
        trail_stop=1.1625, tp1=1.1590, risk_pips=14.0))
    saved = _daily.ENV
    _daily.ENV = _daily_env(9)
    try:
        text = _daily.format_status(_daily.facts(store, now))
        ok = ("У роботі: 🔴 SELL EUR/USD, вхід 1.16100" in text
              and "Відкритих угод немає" not in text)
        line = next((ln for ln in text.splitlines() if ln.startswith("У роботі")), "—")
        return ok, line
    finally:
        _daily.ENV = saved


def test_daily_status_and_health_agree_on_staleness() -> tuple[bool, str]:
    """Два місця не мають права по-різному вирішувати, чи сервіс застарів.

    Поріг живе і в /health, і в денному статусі (web імпортує scheduler, тож
    звертатись до нього звідси не можна). Дубль безпечний лише поки обидва
    дають однаковий вердикт — це і перевіряється.
    """
    import tempfile
    from zoneinfo import ZoneInfo
    import daily as _daily
    import store as _store
    import web

    from config import ENV as _ENV

    waw = ZoneInfo("Europe/Warsaw")
    now = datetime(2026, 12, 14, 12, 0, tzinfo=waw)
    threshold = max(int(_ENV.poll_interval_min or 5) * 3, 10)
    saved = _daily.ENV
    _daily.ENV = _daily_env(9)
    try:
        out = []
        for age in (threshold - 5, threshold + 5):
            store = _store.Store(sqlite_path=tempfile.mktemp(suffix=".db"))
            store.set_state(last_ok_at=(now.astimezone(UTC) - timedelta(minutes=age)).isoformat())
            quiet = not _daily.facts(store, now)["problems"]
            healthy = web._health_report(store, now.astimezone(UTC))["status"] == "ok"
            out.append((age, quiet, healthy))
        ok = all(quiet == healthy for _, quiet, healthy in out)
        return ok, " · ".join(f"{age} хв: статус={'тихо' if q else 'тривога'}, "
                              f"/health={'ок' if h else 'stale'}" for age, q, h in out)
    finally:
        _daily.ENV = saved


def test_status_reports_scan_age_and_manual_scan_exists() -> tuple[bool, str]:
    """The owner must be able to notice silence and to break it from Telegram.

    Telegram reaches the service through the webhook, so a command works even when the
    cron does not. /status now says the scan age out loud, and /scan runs a cycle on
    demand - the two things missing when three days passed unnoticed.
    """
    import tempfile
    from datetime import datetime, timedelta, timezone as _tz
    from store import Store
    import commands

    store = Store(sqlite_path=tempfile.mktemp(suffix=".db"))
    silent = [l for l in commands.handle_command(store, "/status").splitlines()
              if "Сканування" in l]
    store.set_state(last_ok_at=(datetime.now(_tz.utc) - timedelta(days=3)).isoformat())
    aged = [l for l in commands.handle_command(store, "/status").splitlines()
            if "Сканування" in l]
    warns = bool(silent and "⚠️" in silent[0]) and bool(aged and "⚠️" in aged[0] and "⚠️" in aged[0])
    ok = warns and "/scan" in commands.HELP_TEXT
    return ok, f"без скану={silent[:1]}, старий={aged[:1]}, /scan у довідці={'/scan' in commands.HELP_TEXT}"


def test_internal_scheduler_runs_without_an_external_cron() -> tuple[bool, str]:
    """A scan must happen without waiting for cron-job.org.

    For three days on 2026-12-06 nothing ran a cycle because the only trigger was an
    external task, and no code path could produce one on its own. The internal thread
    removes that single point of failure; this test drives one tick directly instead of
    waiting a real interval.
    """
    import types
    import scan as _scan
    import scheduler

    calls = []

    def fake_run(store, send=True):
        calls.append(send)
        return types.SimpleNamespace(
            at=__import__("datetime").datetime.now(__import__("datetime").timezone.utc),
            verdict="OK", status="OK", created=[], updates=[], details=[],
            telegram_sent=0, telegram_skipped=0, telegram_errors=[], duration_ms=1)

    saved = _scan.run_scan
    _scan.run_scan = fake_run
    try:
        before = scheduler.status()["runs"]
        scheduler._one_scan(store=None)
        after = scheduler.status()
        ran = after["runs"] == before + 1 and len(calls) == 1 and after["last_scan_at"]
        text = f"викликів={len(calls)}, запусків={after['runs']}, час={bool(after['last_scan_at'])}"
        return bool(ran), text
    finally:
        _scan.run_scan = saved


def test_catch_up_only_when_the_gap_is_real() -> tuple[bool, str]:
    """The first sign of life after a gap closes it; a fresh system is left alone.

    This is what makes writing /status to the bot enough to revive a silent service:
    the request wakes the process and the gap is filled immediately, instead of waiting
    for the next tick of a scheduler that may be dead.
    """
    import tempfile
    import time
    from datetime import datetime, timedelta, timezone as _tz
    from store import Store
    import scheduler

    store = Store(sqlite_path=tempfile.mktemp(suffix=".db"))
    fired = []

    original_one_scan = scheduler._one_scan
    scheduler._one_scan = lambda st: fired.append(1)
    try:
        store.set_state(last_ok_at=datetime.now(_tz.utc).isoformat())
        fresh = scheduler.catch_up(store, stale_min=10)
        time.sleep(0.05)
        fresh_fired = list(fired)

        fired.clear()
        store.set_state(last_ok_at=(datetime.now(_tz.utc) - timedelta(hours=6)).isoformat())
        stale = scheduler.catch_up(store, stale_min=10)
        for _ in range(50):
            if fired:
                break
            time.sleep(0.02)
        stale_fired = list(fired)
    finally:
        scheduler._one_scan = original_one_scan

    ok = (fresh is False and fresh_fired == [] and stale is True and len(stale_fired) == 1)
    return ok, f"свіжий={fresh}/{len(fresh_fired)}, старий={stale}/{len(stale_fired)}"


def test_tests_never_start_the_scheduler_thread() -> tuple[bool, str]:
    """Calling the WSGI app directly must not spawn a scanning thread.

    The thread is gated on SERVER_SOFTWARE, which every real server sets and a test
    harness does not. Without the gate, running the suite would start background
    scans against the live feed and make the results depend on the network.
    """
    import os
    import tempfile
    import web
    from store import Store

    saved = web._STORE
    web._STORE = Store(sqlite_path=tempfile.mktemp(suffix=".db"))
    try:
        web.application({"PATH_INFO": "/health", "REQUEST_METHOD": "GET",
                         "QUERY_STRING": ""}, lambda s, h: None)
        bare = web.scheduler.status()["running"]

        def fake_start(store):
            return True

        saved_start = web.scheduler.start
        web.scheduler.start = fake_start
        try:
            web.application({"PATH_INFO": "/health", "REQUEST_METHOD": "GET",
                             "QUERY_STRING": "", "SERVER_SOFTWARE": "wsgiref"},
                            lambda s, h: None)
            real = web.scheduler.status()["enabled"]
        finally:
            web.scheduler.start = saved_start
        ok = bare is False and real is True
        return ok, f"без сервера потік={bare}, планувальник увімкнений={real}"
    finally:
        web._STORE = saved


def test_no_probability_claims() -> tuple[bool, str]:
    text = format_signal(_signal()).lower()
    forbidden = ["ймовірність", "probability", "впевненість 9", "100% win", "гарант"]
    # 'ймовірність' appears only inside the explicit disclaimer that score is not one.
    hits = [w for w in forbidden if w in text and "не ймовірність" not in text]
    return not hits, "no probability claim" if not hits else f"found {hits}"


def test_position_sizing() -> tuple[bool, str]:
    risk = Risk()
    risk_pips = 15.0
    lots = (risk.account_equity * risk.risk_percent / 100) / (risk_pips * 10)
    money = lots * risk_pips * 10
    ok = abs(money - risk.account_equity * risk.risk_percent / 100) < 0.01
    return ok, f"{lots:.2f} lots ⇒ {money:.2f} USD risked"


def test_store_dedupe() -> tuple[bool, str]:
    from store import Store

    path = os.path.join(tempfile.mkdtemp(), "selftest.db")
    store = Store("", sqlite_path=path)
    first = store.claim_message("selftest:key", "test")
    second = store.claim_message("selftest:key", "test")
    store.release_message("selftest:key")
    third = store.claim_message("selftest:key", "test")
    store.set_state(runs_today=7)
    ok = first and not second and third and store.state()["runs_today"] == 7
    return ok, "claim/dedupe/release/state round-trip"


def test_target_must_be_far_from_fill() -> tuple[bool, str]:
    """A target closer than the stop must never become a signal.

    Found in the 59-day journal: two trades had TP1 within 0.3 and 3.0 pips of the
    fill while the filter believed they were 1:2, because the reward was measured from
    the current mid rather than from the limit fill price. The check now runs on the
    fill price, and this test calls that function directly.
    """
    from config import PIP
    from signals import Candidate, _targets_are_far_enough

    def make(entry_low: float, entry_high: float, stop: float, tp1: float):
        return Candidate(
            side="SELL", setup="BREAKOUT_RETEST", entry_low=entry_low, entry_high=entry_high,
            trigger=entry_low, stop=stop, tp1=tp1, tp2=tp1 - 0.0030, tp3=None, rr=2.0,
            risk_pips=6.0, reward_pips=12.0, expected_hold_min=60, max_hold_min=240,
            context={}, why=[], cancel_rules=[], invalidations=[],
        )

    # A SELL fills at entry_low = 1.09900. Target 1.09905 is only 0.5 pips away while
    # the stop is 6 pips: the trade cannot pay even 1R of genuine room.
    broken = make(1.09900, 1.10000, 1.09960, 1.09905)
    good = make(1.09900, 1.10000, 1.09960, 1.09500)

    reject = _targets_are_far_enough(broken, 5.0, 35.0) is False
    accept = _targets_are_far_enough(good, 5.0, 35.0) is True

    broken_pips = abs(1.09900 - 1.09905) / PIP
    ok = reject and accept
    return ok, (f"ціль 0.5 pips відхилена={reject} (реально {broken_pips:.1f} pips), "
                f"нормальна прийнята={accept}")


def test_counter_trend_is_refused() -> tuple[bool, str]:
    """Setups against the H4 trend must not become signals.

    Over 59 days of real bars, counter-trend entries made 34 trades at a 28% win rate
    for -13.49R, while aligned entries with score >= 87 made +15.02R at 57%. The filter
    is therefore load-bearing: if it silently stops working, the losing group returns.
    detect_setups is stubbed so the test isolates the filter and not the pattern code.
    """
    import signals as sig_mod
    from config import DataCfg
    from datafeed import Quality, Quote, Snapshot
    from markettime import NewsRisk

    now = datetime(2026, 11, 23, 10, 0, tzinfo=UTC)  # London, not a blocked session
    session = session_info(now)
    quote = Quote(bid=1.0999, ask=1.1001, mid=1.1000, spread_pips=1.2, ts=now,
                  provider="test", live=True, spread_is_assumed=True)
    bars = [_c(int(now.timestamp()) - (80 - i) * 300, 1.1, 1.1006, 1.0994, 1.1) for i in range(90)]
    snap = Snapshot(quote=quote, candles={"M5": bars, "M15": bars}, quality=Quality(True, "VERIFIED"),
                    validator=None, generated_at=now)

    from analysis import analyse

    frames = {tf: analyse(tf, bars) for tf in ("M5", "M15", "H1", "H4")}
    frames["H4"].structure = "bear"  # higher timeframe clearly down

    def fake_detect(*_a, **_k):
        return [sig_mod.Candidate(
            side="BUY", setup="FVG_PULLBACK", entry_low=1.0995, entry_high=1.1005,
            trigger=1.1005, stop=1.0990, tp1=1.1020, tp2=1.1035, tp3=None, rr=3.0,
            risk_pips=15.0, reward_pips=15.0, expected_hold_min=60, max_hold_min=240,
            context={}, why=[], cancel_rules=[], invalidations=[],
        )]

    original = sig_mod.detect_setups
    sig_mod.detect_setups = fake_detect
    try:
        v = sig_mod.evaluate(snap, frames, [], session, NewsRisk("NONE", "чисто"),
                             open_count=0, signals_today=0, daily_r=0.0,
                             risk=Risk(), data_cfg=DataCfg())
        refused = v.verdict == "NO_TRADE" and any("проти тренду H4" in d for d in v.details)

        # Same setup with a matching trend must be allowed through the filter.
        frames["H4"].structure = "bull"
        v2 = sig_mod.evaluate(snap, frames, [], session, NewsRisk("NONE", "чисто"),
                              open_count=0, signals_today=0, daily_r=0.0,
                              risk=Risk(), data_cfg=DataCfg())
        allowed = not any("проти тренду H4" in d for d in v2.details)
    finally:
        sig_mod.detect_setups = original

    ok = refused and allowed
    return ok, f"контртренд відхилено={refused}, за трендом пропущено={allowed}, verdict={v.verdict}"


def test_backtest_thresholds_hold() -> tuple[bool, str]:
    """The thresholds must match the evidence, and A+ must stay rarer than A.

    Raising the floor to 87 was a decision from the backtest (79% win rate, +14.86R,
    profitable in both halves of the month). If someone lowers it later without new
    evidence, entries the test rejected come back, so the floor is asserted here.
    """
    from config import Risk

    risk = Risk()
    floor = float(risk.min_score_ready)
    plus = float(risk.min_score_ap_lus)
    ok = floor >= 85 and plus > floor and risk.max_signals_per_day <= 3
    return ok, f"поріг A={floor:g}, A+={plus:g}, максимум {risk.max_signals_per_day} на день"


def test_settings_decode_on_both_backends() -> tuple[bool, str]:
    """A stored string must read back the same on SQLite and on Postgres.

    This is the defect that made the calendar cooldown useless in production while
    every local test passed. Both backends store `json.dumps(value)`, but a SQLite
    TEXT column hands the JSON text back, while a Postgres JSONB column has already
    parsed it - psycopg returns the plain Python value. The old `get_setting` ran
    json.loads() on anything that was not a dict or list, so on Postgres a stored
    date arrived unquoted, failed to parse, and was swallowed into `default`.

    Consequence: `calendar_attempt_at` and `calendar_failed_at` read as None on
    Postgres, so the cooldown never saw its own stamps and the rate-limited feed was
    read on every scan. Live proof 2026-12-01: "Недоступні фіди: Economic calendar"
    every two minutes at a two-minute interval.

    The test feeds the values EXACTLY as each backend returns them, not through
    Store, so it cannot pass for the wrong reason.
    """
    from store import decode_setting

    stamp = "2026-12-01T19:28:00+00:00"
    cases = [
        # (те, що поверне бекенд, бекенд, очікування)
        (stamp, "postgres", stamp, "Postgres JSONB: рядок уже розкодований"),
        ('"' + stamp + '"', "sqlite", stamp, "SQLite TEXT: рядок у лапках"),
        (None, "postgres", None, "Postgres: порожнє значення"),
        ("null", "sqlite", None, "SQLite: записано null як текст"),
        (25, "postgres", 25, "Postgres: число"),
        (True, "postgres", True, "Postgres: булеве"),
        ({"a": 1}, "postgres", {"a": 1}, "Postgres: обʼєкт"),
        ('{"a": 1}', "sqlite", {"a": 1}, "SQLite: обʼєкт у TEXT"),
        ("true", "sqlite", True, "SQLite: булеве у TEXT"),
        # Текст, який САМ виглядає як JSON, не має перетворюватись на число чи bool
        # на Postgres — саме цю пастку дало б «вгадування» замість бекенда.
        ("false", "postgres", "false", "Postgres: рядок 'false' лишається рядком"),
        ("123", "postgres", "123", "Postgres: рядок '123' лишається рядком"),
    ]
    bad = []
    for raw, backend, want, name in cases:
        got = decode_setting(raw, "DEFAULT", backend)
        if got != want:
            bad.append(f"{name}: {got!r} замість {want!r}")

    return not bad, (f"обидва бекенди читаються правильно ({len(cases)} випадків)"
                     if not bad else "; ".join(bad))


def test_calendar_due_backs_off_after_failure() -> tuple[bool, str]:
    """A refused calendar must not be re-read on every scan.

    The defect this pins: `calendar_fetched_at` was written only on success, so a
    429 left no stamp and every following scan called the throttled host again.
    On 2026-11-30 that produced 266 scans a day and a calendar warn every few
    minutes, with the news gate one stale week away from blocking every entry.
    """
    import tempfile
    from datetime import datetime, timedelta, timezone

    from scan import CALENDAR_FAIL_BACKOFF_MIN, CALENDAR_REFRESH_MIN, calendar_due
    from store import Store

    store = Store("", sqlite_path=os.path.join(tempfile.mkdtemp(), "due.db"))
    now = datetime(2026, 11, 30, 20, 0, tzinfo=timezone.utc)

    fresh = calendar_due(store, now)  # nothing stored yet: must read

    store.set_setting("calendar_attempt_at", now.isoformat())
    store.set_setting("calendar_failed_at", now.isoformat())
    # One scan later, still inside the back-off: must NOT read.
    soon = calendar_due(store, now + timedelta(minutes=2))
    # Just past the refresh window but inside the failure back-off: still no.
    mid = calendar_due(store, now + timedelta(minutes=CALENDAR_REFRESH_MIN + 1))
    # After the back-off expires it may try again.
    later = calendar_due(store, now + timedelta(minutes=CALENDAR_FAIL_BACKOFF_MIN + 1))

    ok = fresh and not soon and not mid and later
    return ok, (f"перший={fresh}, через 2 хв={soon}, через refresh={mid}, "
                f"після back-off={later}")


def test_status_shows_the_trading_limits() -> tuple[bool, str]:
    """`/status` has to print the caps, because they are the only place the owner
    can see them: the dashboard does not show them and /api/status needs a token."""
    import tempfile

    from commands import handle_command
    from store import Store

    store = Store("", sqlite_path=os.path.join(tempfile.mkdtemp(), "status.db"))
    text = handle_command(store, "/status")
    needed = ["Одночасно", "Угод на день", "Ризик", "Поріг score"]
    missing = [w for w in needed if w not in text]
    return (not missing), ("ліміти у /status: " + ", ".join(needed) if not missing
                           else "не показано: " + ", ".join(missing))


def test_dashboard_obeys_the_calendar_cooldown() -> tuple[bool, str]:
    """The dashboard is a second door onto the same rate-limited host.

    On 2.8.1 it had its own in-process cooldown and knew nothing about the
    scanner's stamps, so a browser left open could keep hitting the feed while the
    scanner was backing off. Both now read the same two settings, which is what
    makes the cooldown real rather than per-process.
    """
    import tempfile
    from datetime import datetime, timezone

    import api
    from store import Store

    store = Store("", sqlite_path=os.path.join(tempfile.mkdtemp(), "dash.db"))
    now = datetime.now(timezone.utc)
    store.set_setting("calendar_fetched_at", now.isoformat())
    store.set_setting("calendar_attempt_at", now.isoformat())

    called = {"n": 0}
    import newsfeed

    original = newsfeed.fetch_calendar

    def spy(*a, **k):
        called["n"] += 1
        return original(*a, **k)

    newsfeed.fetch_calendar = spy
    api._CAL_FETCH["at"] = 0.0  # clear the in-process cooldown on purpose
    try:
        note = api._calendar_self_heal(store, now)
    finally:
        newsfeed.fetch_calendar = original

    ok = called["n"] == 0 and bool(note)
    return ok, ("дашборд не пішов у фід, коли скан уже читав: " + str(note)
                if ok else f"дашборд зробив {called['n']} зайвих запитів")


def test_trade_messages_survive_when_briefings_are_off() -> tuple[bool, str]:
    """Silencing reports must not silence the trade.

    The owner's rule is that every Telegram message is a setup or news about one.
    The obvious way to break that is to switch off too much, so this pins the
    messages that MUST still go out while briefings are off: the new setup, the
    fill, break-even and the stop move.
    """
    import tempfile
    from datetime import datetime, timedelta, timezone
    import dataclasses
    import types

    import scan
    import config
    from store import Store

    original_env = scan.ENV
    original_config_env = config.ENV
    original_send = scan.notify.send
    try:
        sent: list[str] = []
        # A fake token and a bound chat: without them telegram_ready() is False and
        # nothing is sent, which would make this test pass for the wrong reason.
        # telegram_ready() reads config.ENV, not scan.ENV, so both are patched.
        fake = dataclasses.replace(ENV, enable_briefings=False,
                                   telegram_token="FAKE-bot-token-for-test")
        scan.ENV = fake
        config.ENV = fake
        scan.notify.send = lambda token, chat, text: (sent.append(text) or True, None)

        store = Store("", sqlite_path=os.path.join(tempfile.mkdtemp(), "trade.db"))
        store.set_setting("telegram_chat_id", "12345")
        # A quiet day with briefings off must send nothing (already covered), but a
        # trade in progress must still speak. Break-even is the case that matters most.
        sig = {
            "id": "TEST-BE", "symbol": "EUR/USD", "side": "BUY", "status": "ACTIVE",
            "grade": "A", "score": 90, "setup": "structure", "trigger": 1.1000,
            "entry_low": 1.0990, "entry_high": 1.1005, "stop": 1.0930,
            "trail_stop": 1.0930, "break_even_at_r": 0.75, "max_hold_min": 210,
            "session": "London", "spread_at_creation": 1.2, "quote_at_creation": 1.1000,
            "provider": "Yahoo", "created_at": (datetime.now(timezone.utc)
                                                - timedelta(minutes=30)).isoformat(),
            "updated_at": datetime.now(timezone.utc).isoformat(),
        }
        # The stop has moved to entry: this is the break-even instruction.
        state_now = {"event": None, "stop": 1.1005, "best_r": 0.80, "kind": "BE",
                     "moved": True, "filled": None}
        scan._advance_open(sig, state_now, store, datetime.now(timezone.utc),
                           scan.ScanResult(at=datetime.now(timezone.utc)), True)

        be_ok = len(sent) == 1 and "беззбиток" in sent[0].lower()
        be_n = len(sent)

        # The harder case: a READY signal that fills and reaches break-even on the
        # same bar. Two messages must go out, fill first - otherwise the owner reads
        # "стоп у беззбиток" about a position he was never told existed.
        sent.clear()
        ready = {**sig, "id": "TEST-FILL", "status": "READY", "trail_stop": 1.0930}
        filled_state = {"event": None, "stop": 1.1005, "best_r": 0.80, "kind": "BE",
                        "moved": True,
                        "filled": {"ts": int(datetime.now(timezone.utc).timestamp()),
                                   "price": 1.1000}}
        scan._advance_open(ready, filled_state, store, datetime.now(timezone.utc),
                           scan.ScanResult(at=datetime.now(timezone.utc)), True)
        fill_ok = (len(sent) == 2 and "вхід" in sent[0].lower()
                   and "беззбиток" in sent[1].lower())

        ok = be_ok and fill_ok
        return ok, (f"вимкнені звіти: беззбиток {be_n} повід., "
                    f"вхід+беззбиток двома повідомленнями (порядок правильний)"
                    if ok else
                    f"беззбиток={'ок' if be_ok else 'НІ'}, "
                    f"вхід={'ок' if fill_ok else 'НІ'}: {[s[:40] for s in sent]}")
    finally:
        scan.ENV = original_env
        config.ENV = original_config_env
        scan.notify.send = original_send


def test_daily_limit_is_three_and_blocks_the_fourth() -> tuple[bool, str]:
    """Three real trades are allowed, the fourth setup is refused with that number.

    Raised from 2 to 3 in 2.7.6 at the owner's request: on 59 days the same exit
    rule made +15.13R at 35 trades and +15.58R at 40, so the second slot was cutting
    real setups rather than noise. The cap still has to bind - without it the same
    period offers 51 signals - so the check runs the gate itself, at 2, 3 and 4.
    """
    from config import Risk
    from signals import daily_slot_block

    risk = Risk()
    got = [daily_slot_block(n, risk) for n in (0, 2, 3, 4)]
    # 0 and 2 of 3 pass; 3 and 4 are refused, and the sentence names the cap.
    ok = (got[0] is None and got[1] is None
          and got[2] is not None and "3" in got[2]
          and got[3] is not None and got[2] == got[3]
          and risk.max_signals_per_day == 3)
    return ok, (f"ліміт {risk.max_signals_per_day}: 2 угоди проходять, "
                f"3-тя блокує — «{got[2]}»" if ok else f"ліміт {risk.max_signals_per_day}, ворота {got}")


def test_score_is_not_winrate() -> tuple[bool, str]:
    """The score must never read as a probability of winning.

    The compact card no longer carries the long "відповідність правилам, не ймовірність"
    disclaimer, so the guarantee is enforced where it matters: the card says "score",
    and no confidence or probability wording appears anywhere in it.
    """
    text = format_signal(_signal())
    low = text.lower()
    claims = [w for w in ("ймовірність", "probability", "впевненість", "гарант", "%") if w in low]
    ok = "score" in low and not claims
    return ok, (f"score без обіцянок" if ok else f"знайдено {claims}")


def test_pair_label() -> tuple[bool, str]:
    from notify import _pair

    cases = {"EURUSD=X": "EUR/USD", "EUR_USD": "EUR/USD", "EURUSD": "EUR/USD", "GBPJPY=X": "GBP/JPY"}
    bad = {k: _pair(k) for k, v in cases.items() if _pair(k) != v}
    return not bad, "ticker rendered as pair" if not bad else f"wrong: {bad}"


def test_events_roundtrip_with_offset() -> tuple[bool, str]:
    """Calendar rows must survive a store round-trip when they carry a UTC offset.

    SQLite keeps timestamps as text, so a naive string range comparison silently
    dropped every row once the feed sent "03:15:00-05:00". That made the calendar
    look empty and blocked all entries, so the filter is checked explicitly.
    """
    from store import Store

    path = os.path.join(tempfile.mkdtemp(), "events.db")
    store = Store("")
    store._sqlite_path = path
    store._ready = False
    now = datetime.now(UTC)
    rows = []
    for i, offset_hours in enumerate((-5, 0, 2)):
        tz = timezone(timedelta(hours=offset_hours))
        rows.append({
            "id": f"cal:{i}", "title": f"Event {i}", "currency": "USD", "impact": "high",
            "time_utc": (now + timedelta(hours=i + 1)).astimezone(tz),
            "source": "Economic calendar (free weekly feed)", "url": None,
            "actual": "1.2" if i == 0 else None, "forecast": f"{i}.0", "previous": "0.5",
        })
    store.save_events(rows)
    found = store.list_events(now - timedelta(days=1), now + timedelta(days=7))

    rows[0]["forecast"] = "9.9"
    store.save_events(rows)
    updated = [r for r in store.list_events(now - timedelta(days=1), now + timedelta(days=7)) if r["id"] == "cal:0"]

    ok = (
        len(found) == 3
        and [r["id"] for r in found] == ["cal:0", "cal:1", "cal:2"]
        and found[0]["forecast"] == "0.0"
        and found[0]["actual"] == "1.2"
        and len(store.list_events(now + timedelta(days=30), now + timedelta(days=40))) == 0
        and updated and updated[0]["forecast"] == "9.9"
    )
    return ok, f"{len(found)}/3 rows kept with offsets, values stored, no duplicates"


def test_calendar_usable_gate() -> tuple[bool, str]:
    """Silent feed vs. genuinely empty week must be told apart."""
    from scan import calendar_usable

    stored = [{"source": "Economic calendar (free weekly feed)", "title": "CPI"}]
    cases = {
        "fetch ok, no rows": calendar_usable(True, [], True),
        "fetch failed, cache exists": calendar_usable(False, stored, True),
        "fetch failed, no cache": calendar_usable(False, [], True),
        "fetch crashed, no cache": calendar_usable(None, [], True),
        "news disabled": calendar_usable(None, [], False),
        "cache reused": calendar_usable(True, stored, True),
    }
    expected = {
        "fetch ok, no rows": True,
        "fetch failed, cache exists": True,
        "fetch failed, no cache": False,
        "fetch crashed, no cache": False,
        "news disabled": True,
        "cache reused": True,
    }
    bad = {k: v for k, v in cases.items() if v != expected[k]}
    return not bad, f"6 cases as expected" if not bad else f"wrong: {bad}"


def test_entry_price_geometry() -> tuple[bool, str]:
    """Risk, reward, R:R and lot size must be measured from the fill price.

    A sell limit fills at the lower edge of its zone and a buy limit at the upper
    edge. The lifecycle accounts the trade from that same price, so reporting pips
    from the trigger instead made the message and the realised R disagree.
    """
    from signals import entry_price

    cases = {
        "sell fills at lower edge": entry_price("SELL", 1.09782, 1.09830),
        "buy fills at upper edge": entry_price("BUY", 1.09782, 1.09830),
    }
    expected = {"sell fills at lower edge": 1.09782, "buy fills at upper edge": 1.09830}
    if cases != expected:
        return False, f"wrong fill price: {cases}"

    # SELL: fill 1.09782, stop 1.09846 → 6.4 pips, not 6.6 from the trigger 1.0978
    fill = entry_price("SELL", 1.09782, 1.09830)
    stop = 1.09846
    tp1 = 1.09660
    risk_pips = round(abs(fill - stop) / 0.0001, 1)
    reward_pips = round(abs(fill - tp1) / 0.0001, 1)
    ok = risk_pips == 6.4 and reward_pips == 12.2 and reward_pips > risk_pips
    note = f"fill {fill}: risk {risk_pips} pips, reward {reward_pips} pips"
    return ok, note


def test_chat_binding() -> tuple[bool, str]:
    """The dashboard binding must win over the environment and survive restarts."""
    from config import ENV, bind_chat, chat_id
    from store import Store

    path = os.path.join(tempfile.mkdtemp(), "bind.db")
    first = Store("")
    first._sqlite_path = path
    first._ready = False
    env_value = ENV.telegram_chat_id

    initial = chat_id(first)
    bind_chat(first, "100200300")
    after_bind = chat_id(first)

    # A fresh Store instance reads the same saved value, like a restart would.
    second = Store("")
    second._sqlite_path = path
    second._ready = False
    after_restart = chat_id(second)

    bind_chat(second, "")
    after_clear = chat_id(second)

    ok = (
        initial == (env_value or "")
        and after_bind == "100200300"
        and after_restart == "100200300"
        and after_clear == (env_value or "")
    )
    return ok, f"bind {after_bind!r} survives restart, cleared to {after_clear!r}"


def test_calendar_xml_fallback() -> tuple[bool, str]:
    """The XML mirror must parse identically when the JSON path is throttled.

    Both formats describe the same week; XML times are UTC in `MM-DD-YYYY` +
    `h:mmam/pm` form, which has to be converted without guessing a timezone.
    """
    from datetime import datetime
    import newsfeed

    ok_parse, note_parse = newsfeed._parse_xml_time("11-24-2026", "1:30pm") == datetime(
        2026, 11, 24, 13, 30, tzinfo=UTC
    ), "1:30pm -> 13:30 UTC"
    midnight, _ = newsfeed._parse_xml_time("11-24-2026", "12:00am"), "x"
    noon, _ = newsfeed._parse_xml_time("11-24-2026", "12:00pm"), "x"

    row = newsfeed._cal_row("Core CPI m/m", "USD", midnight, "High", "", "0.3%", "0.2%")
    ok_row = (
        row is not None
        and row["impact"] == "high"
        and row["forecast"] == "0.3%"
        and row["actual"] is None
        and row["id"].startswith("cal:USD:")
    )
    ok = ok_parse and midnight.hour == 0 and noon.hour == 12 and bool(ok_row)
    note = f"{note_parse}, 12:00am -> {midnight.hour}h, 12:00pm -> {noon.hour}h, row ok={bool(ok_row)}"
    return ok, note


def test_scan_token_accepted() -> tuple[bool, str]:
    """The scheduler token triggers a scan, and nothing else.

    Two separate things had to be right:
    1. It must work even when a dashboard password exists (it used to be ignored).
    2. It must NOT open the terminal or read signals, because it travels in a
       scheduler URL and could be seen by third parties.

    This test must never edit the real environment or reload the live modules: an
    earlier version did exactly that and left the running service rejecting its own
    tokens until the next restart. `token_matches` is pure, so it is called directly.
    """
    from web import token_matches

    terminal = ["dash-token-test"]
    scan_only = ["scan-token-test", "dash-token-test"]
    found = token_matches(["scan-token-test", "", "", ""], scan_only)
    blocked = token_matches(["scan-token-test", "", "", ""], terminal)
    dash_scan = token_matches(["dash-token-test", "", "", ""], scan_only)
    wrong = token_matches(["nope", "", "", ""], scan_only)
    empty = token_matches(["", "", "", ""], scan_only)
    no_config = token_matches(["anything"], ["", ""])
    ok = found and not blocked and dash_scan and not wrong and not empty and not no_config
    return ok, (f"scan-triggers={found}, scan-opens-terminal={blocked}, "
                f"dashboard={dash_scan}, wrong={wrong}, empty={empty}")


def test_scheduled_briefings_not_spammy() -> tuple[bool, str]:
    """Scheduled reports must be silent by default, and quiet when enabled.

    The owner's rule is that every message on Telegram is a setup or news about
    one, so the morning brief, hourly check-in, session notes and daily summary are
    off unless ENABLE_BRIEFINGS is set. This test pins both halves: nothing at all
    with the default setting, and still only a handful per day when switched on -
    running every 5 minutes must not repeat the same notice, because each is claimed
    by a date key and a check-in is skipped when something was just sent.
    """
    import tempfile
    from datetime import datetime
    import types

    import scan
    from store import Store

    original_send = scan.notify.send
    original_brief = scan.notify.format_brief
    original_daily = scan.notify.format_daily
    original_today = scan._today_signals
    original_flag = scan.ENV.enable_briefings
    original_env = scan.ENV
    # A frozen dataclass cannot be mutated; the test patches the module-level ENV
    # with a copy that has the flag flipped, exactly as an environment variable would.
    import dataclasses
    try:
        def day_of(enabled: bool) -> list[str]:
            scan.ENV = dataclasses.replace(ENV, enable_briefings=enabled)
            sent: list[str] = []
            scan.notify.send = lambda token, chat, text: (sent.append(text) or True, None)
            scan.notify.format_brief = lambda *a, **k: str(a[-1])
            scan.notify.format_daily = lambda *a, **k: "daily"
            scan._today_signals = lambda *a, **k: []

            store = Store("", sqlite_path=os.path.join(tempfile.mkdtemp(), "brief.db"))
            snap = types.SimpleNamespace(quote=None, quality=types.SimpleNamespace(status="VERIFIED"),
                                         generated_at=datetime(2026, 11, 23, 8, 0))
            frames = {tf: types.SimpleNamespace(structure="bear") for tf in ("M5", "M15", "H1", "H4")}
            session = types.SimpleNamespace(active="London", quality="PRIME")
            news = types.SimpleNamespace(level="NONE")

            for hour in range(6, 24):
                for minute in (5, 20, 35, 50):
                    scan._scheduled_briefings(
                        store, snap, frames, session, news, [],
                        datetime(2026, 11, 23, hour, minute, tzinfo=WAW),
                        scan.ScanResult(at=datetime(2026, 11, 23, hour, minute, tzinfo=WAW)),
                    )
            return sent

        # Default: the channel is reserved for trades, so a whole quiet day sends nothing.
        silent = day_of(False)

        # Opted back in: the old behaviour, a handful of reports and no repeats.
        loud = day_of(True)

        ok = (len(silent) == 0) and (3 <= len(loud) <= 6)
        return ok, (f"вимкнено: {len(silent)} повідомлень, увімкнено: {len(loud)}"
                    if ok else
                    f"вимкнено {len(silent)} (мало бути 0), увімкнено {len(loud)} (3-6)")
    finally:
        scan.notify.send = original_send
        scan.notify.format_brief = original_brief
        scan.notify.format_daily = original_daily
        scan._today_signals = original_today
        scan.ENV = original_env


def test_command_offset_advances() -> tuple[bool, str]:
    """Commands are read without a webhook, so the offset must move forward.

    Telegram hands each update out only once when the caller passes back the last
    seen id. Without advancing the offset the bot would answer /status again on
    every scan.
    """
    import notify

    fake = {"ok": True, "result": [{"update_id": 10}, {"update_id": 12}, {"update_id": 11}]}
    seen = {}

    def fake_get(token, method, timeout=15, query=None):
        seen.update(query or {})
        return True, fake, None

    original = notify.api_get
    try:
        notify.api_get = fake_get
        ok, updates, nxt, err = notify.poll_updates("token", 9)
        first_ok = ok and nxt == 13 and len(updates) == 3
        # Passing the returned offset back must be sent as-is.
        notify.poll_updates("token", nxt)
        pass_back = seen.get("offset") == 13
        # Re-reading with the advanced offset yields nothing new.
        fake["result"] = []
        ok2, updates2, nxt2, _ = notify.poll_updates("token", nxt)
        empty_ok = ok2 and updates2 == [] and nxt2 == 13
        return (first_ok and pass_back and empty_ok,
                f"offset 9→{nxt}, передано назад={pass_back}, без нових={empty_ok}")
    finally:
        notify.api_get = original


def test_webhook_gives_instant_replies() -> tuple[bool, str]:
    """Commands must be answered by a webhook, not only by the next scan.

    Telegram queues updates when no webhook is set, and only the five-minute scan
    drained that queue, so /help looked broken for minutes. The secret is derived
    from the dashboard token, which means no extra setting is needed and the URL
    still cannot be guessed. A wrong secret must be refused.
    """
    import dataclasses
    import io
    import tempfile

    import web
    from store import Store

    original_store = web._STORE
    original_env = web.ENV
    original_info, original_set, original_send = (
        web.notify.webhook_info, web.notify.set_webhook, web.notify.send
    )
    original_chat_id = web.chat_id
    try:
        web._STORE = Store("", sqlite_path=os.path.join(tempfile.mkdtemp(), "hook.db"))
        # A deterministic secret needs a token to derive it from. The real service
        # always has DASHBOARD_TOKEN; the test supplies one so it does not depend on
        # whatever environment happens to be set.
        web.ENV = dataclasses.replace(original_env, dashboard_token="FAKE-dashboard-token-for-test",
                                      scan_token="", webhook_secret="", public_url="",
                                      telegram_token="FAKE-bot-token-for-test",
                                      telegram_chat_id="")
        # chat_id() reads config.ENV, not web.ENV, so the owner's real TELEGRAM_CHAT_ID
        # would reject the test's fake chat and make this check fail on a healthy
        # service. Patch it to look like a bot nobody has messaged yet.
        web.chat_id = lambda store: ""
        secret = web.effective_webhook_secret()
        if not secret:
            return False, "секрет не визначено"

        registered = {}
        web.notify.webhook_info = lambda token: {"url": "", "last_error_message": ""}
        web.notify.set_webhook = lambda token, url, sec: (registered.update(url=url, sec=sec) or True, None)
        status = web.ensure_webhook(web._STORE, {"HTTP_X_FORWARDED_HOST": "alsr-bot.onrender.com"}, web.ENV)
        built = registered.get("url", "")
        url_ok = built.endswith(f"/telegram/{secret}") and built.startswith("https://alsr-bot.onrender.com")
        sec_ok = registered.get("sec") == secret

        sent: list[str] = []
        web.notify.send = lambda token, chat, text: (sent.append(text) or True, None)
        body = b'{"update_id":1,"message":{"chat":{"id":123},"text":"/help"}}'

        def deliver(with_secret: str) -> str:
            env = {
                "PATH_INFO": f"/telegram/{secret}", "REQUEST_METHOD": "POST",
                "CONTENT_LENGTH": str(len(body)), "CONTENT_TYPE": "application/json",
                "HTTP_X_TELEGRAM_BOT_API_SECRET_TOKEN": with_secret, "wsgi.input": io.BytesIO(body),
            }
            out = {}
            web.application(env, lambda status, headers: out.update(s=status))
            return out.get("s", "")

        answered = deliver(secret).startswith("200") and len(sent) == 1
        refused = deliver("wrong").startswith("403")
        ok = status.startswith("ok") and url_ok and sec_ok and answered and refused
        return ok, (f"url={url_ok}, secret={sec_ok}, відповідь={answered}, "
                    f"чужий={refused}")
    finally:
        web._STORE = original_store
        web.ENV = original_env
        web.chat_id = original_chat_id
        web.notify.webhook_info = original_info
        web.notify.set_webhook = original_set
        web.notify.send = original_send


def test_stale_webhook_is_repaired() -> tuple[bool, str]:
    """A webhook left on an old address must be moved back, not trusted.

    Telegram keeps posting to whatever URL was registered last. After a rename or a
    changed secret that address stops working, Telegram retries silently and every
    command looks ignored — the page and the API look perfectly healthy meanwhile.
    """
    import dataclasses
    import tempfile

    import web
    from store import Store

    original_store, original_env = web._STORE, web.ENV
    original_info, original_set = web.notify.webhook_info, web.notify.set_webhook
    try:
        web._STORE = Store("", sqlite_path=os.path.join(tempfile.mkdtemp(), "stale.db"))
        web.ENV = dataclasses.replace(original_env, dashboard_token="FAKE-dashboard-token-for-test",
                                      scan_token="", webhook_secret="", public_url="",
                                      telegram_token="FAKE-bot-token-for-test", telegram_chat_id="")
        host = {"HTTP_X_FORWARDED_HOST": "alsr-bot.onrender.com"}
        secret = web.effective_webhook_secret()
        good = f"https://alsr-bot.onrender.com/telegram/{secret}"

        cases = [
            ("стара адреса", {"url": "https://old-name.onrender.com/telegram/x", "last_error_message": ""}, True),
            ("помилка доставки", {"url": good, "last_error_message": "Wrong response from the webhook: 403"}, True),
            ("уже правильно", {"url": good, "last_error_message": ""}, False),
        ]
        results = []
        for label, info, must_fix in cases:
            calls = []
            web.notify.webhook_info = lambda token, _i=info: dict(_i)
            web.notify.set_webhook = lambda token, url, sec: (calls.append(url) or True, None)
            status = web.ensure_webhook(web._STORE, host, web.ENV)
            fixed = bool(calls) and calls[0] == good
            results.append(fixed == must_fix and status.startswith("ok"))
            if not results[-1]:
                return False, f"{label}: status={status}, викликів={len(calls)}"
        return all(results), "стара=виправлено, помилка=виправлено, correct=без змін"
    finally:
        web._STORE, web.ENV = original_store, original_env
        web.notify.webhook_info, web.notify.set_webhook = original_info, original_set


def test_red_calendar_news_blocks_even_without_keyword() -> tuple[bool, str]:
    """The feed's own high-impact flag is the source of truth for "red news".

    Live defect on 2026-12-15: Core PPI / PPI at 13:30 UTC were marked High by the
    calendar, but the gate only looked for words in the title and PPI was not on
    the list. The ECB Main Refinancing Rate and Monetary Policy Statement had the
    same hole. A 60-minute default window must block an entry 45 minutes before one.
    """
    now = datetime(2026, 12, 15, 12, 45, tzinfo=UTC)
    ppi = _ev("Core PPI m/m", now + timedelta(minutes=45), "USD", "high")
    ecb = _ev("Main Refinancing Rate", now + timedelta(minutes=120), "EUR", "high")
    unknown_red = _ev("Some New Release", now + timedelta(minutes=10), "USD", "high")
    low = _ev("Fed speaker", now + timedelta(minutes=5), "USD", "low")
    before = ENV.data.news_blackout_before_min
    r1 = news_risk([ppi], now, before, 15)
    r2 = news_risk([unknown_red], now, before, 15)
    r3 = news_risk([ecb], now, before, 15)
    r4 = news_risk([low], now, before, 15)
    sig = _signal(created_at=now.isoformat(), updated_at=now.isoformat(), max_hold_min=240)
    ahead = notify.news_ahead_for_trade(sig, [ppi], now, before, 15)
    ok = (before >= 60 and r1.level == "BLOCKED" and r2.level == "BLOCKED"
          and r3.level == "ELEVATED" and r4.level == "NONE"
          and notify.is_top_tier("Core PPI m/m")
          and notify.is_top_tier("Main Refinancing Rate")
          and bool(ahead) and ahead["action"] == "close")
    return ok, f"вікно {before} хв, PPI={r1.level}, невідомий red={r2.level}, ECB={r3.level}, low={r4.level}"


def test_pending_order_is_cancelled_before_red_news() -> tuple[bool, str]:
    """A READY limit order must not stay in the market through the news blackout."""
    import tempfile

    import scan as scan_mod
    from markettime import NewsRisk
    from store import Store

    now = datetime(2026, 12, 15, 12, 45, tzinfo=UTC)
    path = os.path.join(tempfile.mkdtemp(), "news_cancel.db")
    store = Store("", sqlite_path=path)
    sig = _signal(id="TEST-PPI", created_at=now.isoformat(), updated_at=now.isoformat())
    store.save_signal(sig)
    result = scan_mod.ScanResult(at=now)
    risk = NewsRisk("BLOCKED", "За 45 хв до релізу «Core PPI m/m» — нові входи заборонені.")
    scan_mod._cancel_ready_for_news(store, risk, now, result, send=False)
    after = store.list_signals(limit=5)[0]
    res = after.get("resolution") or {}
    counted = scan_mod._today_signals(store, now)
    ok = (
        after["status"] == "CANCELLED"
        and res.get("exit_kind") == "NEWS"
        and after.get("r_result") == 0.0
        and scan_mod._never_filled(after)
        and len(counted) == 0
    )
    return ok, f"статус {after['status']}, exit_kind {res.get('exit_kind')}, у ліміт {len(counted)}"


def test_news_breakeven_instruction_is_booked_as_be() -> tuple[bool, str]:
    """A stop moved to break-even on news warning must exit as 0R, not -1R.

    Live case 2026-12-15: the bot warned about PPI, told the owner to move the stop
    to break-even, the release spike took that stop, and the engine - which ignored
    the news move - sent "стоп -1.00R" for a trade that actually closed at 0.00R.
    """
    import tempfile

    import scan as scan_mod
    from lifecycle import apply, evaluate_signal
    from store import Store

    path = os.path.join(tempfile.mkdtemp(), "news_be.db")
    store = Store("", sqlite_path=path)
    filled = datetime(2026, 11, 23, 10, 0, tzinfo=UTC)
    sig = _signal(id="TEST-NBE", status="ACTIVE", filled_at=filled.isoformat(),
                  fill_price=1.1005, trail_stop=1.0985,
                  created_at=filled.isoformat(), updated_at=filled.isoformat())
    store.save_signal(sig)
    bars = [
        _c(T0, 1.1000, 1.1009, 1.0997, 1.1002),
        _c(T0 + 300, 1.1002, 1.1007, 1.0975, 1.0980),
    ]
    plain = evaluate_signal(sig, bars)["event"]
    updated = scan_mod._news_breakeven(store, sig, datetime(2026, 11, 23, 10, 6, tzinfo=UTC))
    event = evaluate_signal(updated, bars)["event"]
    booked = apply(updated, event, filled) if event else {}
    ok = (
        updated.get("news_be_at") is not None
        and updated.get("trail_stop") == 1.1005
        and plain is not None and plain["exit_kind"] == "SL"
        and event is not None and event["status"] == "SL_HIT" and event["exit_kind"] == "BE"
        and booked.get("r_result") == 0.0
    )
    return ok, (f"без новини {plain['exit_kind'] if plain else None}, "
                f"з новиною {event['exit_kind'] if event else None} → {booked.get('r_result')}R")


def test_news_close_instruction_closes_the_journal() -> tuple[bool, str]:
    """When the bot says "close before the release", the trade must not later
    report a stop as if it were still open."""
    import tempfile

    import scan as scan_mod
    from store import Store

    path = os.path.join(tempfile.mkdtemp(), "news_close.db")
    store = Store("", sqlite_path=path)
    now = datetime(2026, 12, 15, 12, 45, tzinfo=UTC)
    sig = _signal(id="TEST-NCL", status="ACTIVE", created_at=now.isoformat(),
                  updated_at=now.isoformat(), fill_price=1.1005, trail_stop=1.0985)
    store.save_signal(sig)
    updated = scan_mod._news_close(store, sig, 1.1010, {"title": "CPI m/m", "currency": "USD"}, now)
    text = notify.format_update(updated, updated["resolution"]["note"])
    stored = store.list_signals(limit=5)[0]
    ok = (
        stored["status"] == "MANUAL_EXIT"
        and (stored.get("resolution") or {}).get("exit_kind") == "NEWS_CLOSE"
        and stored.get("r_result") == 0.19
        and "закрито вручну" in text.lower()
        and "🛑" not in text
    )
    return ok, f"статус {stored['status']}, R={stored.get('r_result')}, exit_kind NEWS_CLOSE"


def test_fix_corrects_the_last_closed_trade() -> tuple[bool, str]:
    """The journal can be corrected when the real exit differs from the bot's."""
    import tempfile

    from commands import handle_command
    from store import Store

    path = os.path.join(tempfile.mkdtemp(), "fix.db")
    store = Store("", sqlite_path=path)
    now = datetime.now(UTC)
    sig = _signal(id="TEST-FIX", status="SL_HIT", fill_price=1.1005, trail_stop=1.0985,
                  r_result=-1.0, created_at=(now - timedelta(hours=2)).isoformat(),
                  resolved_at=(now - timedelta(hours=1)).isoformat())
    store.save_signal(sig)
    reply = handle_command(store, "/fix 1.1005")
    stored = store.list_signals(limit=5)[0]
    ok = (
        stored["status"] == "MANUAL_EXIT"
        and stored.get("r_result") == 0.0
        and stored.get("bot_r_result") == -1.0
        and "Виправлення записано" in reply
    )
    return ok, f"R {stored.get('r_result')} (було {stored.get('bot_r_result')}), /fix у довідці"


def test_reopen_returns_false_stop_trade_to_work() -> tuple[bool, str]:
    """When the bot closed a trade on a false stop, /reopen puts it back under care."""
    import tempfile

    from commands import handle_command
    from store import Store

    path = os.path.join(tempfile.mkdtemp(), "reopen.db")
    store = Store("", sqlite_path=path)
    now = datetime.now(UTC)
    sig = _signal(id="TEST-REOPEN", status="SL_HIT", fill_price=1.1005,
                  trail_stop=1.0985, r_result=-1.0,
                  created_at=(now - timedelta(hours=2)).isoformat(),
                  updated_at=(now - timedelta(hours=1)).isoformat(),
                  resolved_at=(now - timedelta(hours=1)).isoformat(),
                  resolution={"status": "SL_HIT", "price": 1.0985,
                              "ts": int(now.timestamp()) - 3600,
                              "note": "SL досягнуто на 1.09850.", "exit_kind": "SL"})
    store.save_signal(sig)
    store.claim_message("update:TEST-REOPEN:SL_HIT", "signal_update", "TEST-REOPEN")
    reply = handle_command(store, "/reopen")
    stored = store.list_signals(limit=5)[0]
    ok = (
        stored["status"] == "ACTIVE"
        and stored.get("r_result") is None
        and stored.get("resolution") is None
        and stored.get("bot_r_result") == -1.0
        and stored.get("trail_stop") == 1.0985
        and not store.message_exists("update:TEST-REOPEN:SL_HIT")
        and "знову веду" in reply
    )
    return ok, f"статус {stored['status']}, стоп {stored.get('trail_stop')}, ключ закриття звільнено"


def test_news_feed_down_blocks() -> tuple[bool, str]:
    """If the calendar cannot be read, entries must be blocked, not assumed safe."""
    now = datetime(2026, 11, 23, 12, 0, tzinfo=UTC)
    down = news_risk([], now, 20, 15, feed_ok=False)
    ok_down = down.level == "UNKNOWN"
    ok = ok_down and news_risk([], now, 20, 15, feed_ok=True).level == "NONE"
    return ok, f"feed down → {down.level}, feed ok → NONE"


# ---------------------------------------------------------------- setup-engine defects (found 2026-12-21)
def _test_snap(m5, m15, now, mid=None):
    from datafeed import Quality, Quote, Snapshot

    mid = m5[-1].c if mid is None else mid
    quote = Quote(bid=mid - 0.00005, ask=mid + 0.00005, mid=mid, spread_pips=1.2, ts=now,
                  provider="test", live=True, spread_is_assumed=True)
    return Snapshot(quote=quote, candles={"M5": m5, "M15": m15, "H1": m15, "H4": m15},
                    quality=Quality(True, "VERIFIED"), validator=None, generated_at=now)


def _test_frames(m5, m15):
    from analysis import analyse

    return {"M5": analyse("M5", m5), "M15": analyse("M15", m15),
            "H1": analyse("H1", m15), "H4": analyse("H4", m15)}


def test_obstacle_must_lie_between_entry_and_tp1() -> tuple[bool, str]:
    """Support left behind a BUY is not resistance in front of it.

    Real defect in 2.8.17: the obstacle component took `below` for a BUY and `above`
    for a SELL and compared them by absolute distance, so a BUY was "blocked" by
    levels under the entry and never by a level on the way to TP1 (and the other way
    round for a SELL). Four cases pin the direction down: an obstacle ahead must cost
    points, a level behind the entry must not.
    """
    import signals as sig_mod
    from analysis import Swing
    from config import DataCfg
    from markettime import NewsRisk

    now = datetime(2026, 11, 23, 10, 0, tzinfo=UTC)
    ts = int(now.timestamp())
    m5 = [_c(ts - (60 - i) * 300, 1.0995, 1.1000, 1.0990, 1.0998) for i in range(60)]
    m15 = [_c(ts - (40 - i) * 900, 1.0992, 1.1004, 1.0988, 1.0998) for i in range(40)]
    snap = _test_snap(m5, m15, now, mid=1.1000)
    session = session_info(now)
    news = NewsRisk("NONE", "чисто")

    def space_point(side: str, level: float) -> int:
        frames = _test_frames(m5, m15)
        frames["H1"].swings = [Swing(1, level, "high" if side == "BUY" else "low")]
        if side == "BUY":
            c = Candidate(side="BUY", setup="TREND_CONTINUATION", entry_low=1.0998, entry_high=1.1000,
                          trigger=1.1000, stop=1.0990, tp1=1.1030, tp2=1.1050, tp3=None, rr=3.0,
                          risk_pips=10.0, reward_pips=30.0, expected_hold_min=60, max_hold_min=240,
                          context={}, why=[], cancel_rules=[], invalidations=[])
        else:
            c = Candidate(side="SELL", setup="TREND_CONTINUATION", entry_low=1.1000, entry_high=1.1002,
                          trigger=1.1000, stop=1.1010, tp1=1.0970, tp2=1.0950, tp3=None, rr=3.0,
                          risk_pips=10.0, reward_pips=30.0, expected_hold_min=60, max_hold_min=240,
                          context={}, why=[], cancel_rules=[], invalidations=[])
        parts = sig_mod.score_candidate(c, frames, snap, session, news, DataCfg())
        return next(p["points"] for p in parts if p["label"] == "Простір до перешкоди")

    buy_ahead = space_point("BUY", 1.1012)    # 12 pips ahead, inside 60% of the 30-pip room
    buy_behind = space_point("BUY", 1.0994)   # support left behind
    sell_ahead = space_point("SELL", 1.0988)  # 12 pips below, on the way to TP1
    sell_behind = space_point("SELL", 1.1006) # resistance left behind

    ok = buy_ahead == 2 and buy_behind == 10 and sell_ahead == 2 and sell_behind == 10
    return ok, f"BUY ahead={buy_ahead}, behind={buy_behind}; SELL ahead={sell_ahead}, behind={sell_behind}"


def test_setup_waits_for_the_m5_close() -> tuple[bool, str]:
    """A trigger read from the forming M5 bar can disappear before the bar closes.

    Real defect in 2.8.17: detect_setups took `last = snap.candles["M5"][-1]` without
    asking whether that bar had closed, and took the entry geometry from the live
    mid. The backtest only ever sees closed bars, so live and test also disagreed.
    The same prices must give one sweep when the reclaim bar is closed, none while it
    is still forming, and a trigger at the closed bar's close rather than the mid.
    """
    import signals as sig_mod

    now = datetime(2026, 11, 23, 10, 0, tzinfo=UTC)
    ts = int(now.timestamp())

    def sweeps(last_complete: bool, mid: float) -> list:
        m5 = [_c(ts - (60 - i) * 300, 1.0995, 1.1000, 1.0990, 1.0994) for i in range(60)]
        m5[-2] = _c(ts - 600, 1.0994, 1.0996, 1.0986, 1.0992)                             # sweep bar
        m5[-1] = _c(ts - 300, 1.0992, 1.1002, 1.0990, 1.1000, complete=last_complete)     # reclaim bar
        m15 = [_c(ts - (40 - i) * 900, 1.0992, 1.1004, 1.0988, 1.0995) for i in range(40)]
        snap = _test_snap(m5, m15, now, mid=mid)
        found = sig_mod.detect_setups(snap, _test_frames(m5, m15), [], 5.0, 35.0)
        return [c for c in found if c.setup == "LIQUIDITY_SWEEP_MSS"]

    closed = sweeps(True, 1.1000)
    forming = sweeps(False, 1.1000)
    moved = sweeps(True, 1.1009)   # closed bar at 1.1000, live mid already 9 pips higher

    ok = (len(closed) == 1 and len(forming) == 0 and len(moved) == 1
          and abs(moved[0].trigger - 1.1000) < 1e-9)
    return ok, (f"closed={len(closed)}, forming={len(forming)}, "
                f"trigger={moved[0].trigger if moved else None} при mid=1.1009")


def test_breakout_retest_uses_the_edge_before_the_breakout() -> tuple[bool, str]:
    """The M15 range must not include the breakout bar itself.

    Real defect in 2.8.17: the retest was compared with f15.range_high/range_low, the
    max/min of the last 40 closed M15 bars. The moment the breakout bar closes, that
    extreme IS the breakout bar's own high, so a pullback to the broken edge could
    never qualify, and a "retest" was only possible at the new high. Here the broken
    edge is 1.1010, the breakout bar's own high is 1.1022, and the last closed M5 bar
    taps 1.1010 and closes back at 1.1015: the setup must be found with the trigger on
    1.1010. With no retest after the breakout bar, no fresh break may be offered off
    the breakout bar's own high either.
    """
    import signals as sig_mod

    now = datetime(2026, 11, 23, 11, 0, tzinfo=UTC)
    ts = int(now.timestamp())

    m15 = []
    for i in range(40):  # 8-pip bars drifting through 1.0970-1.1010: ATR ≈ 11 pips, range 40 pips
        base = 1.0970 + (i % 10) * 0.0004
        m15.append(_c(ts - (41 - i) * 900, base + 0.0004, base + 0.0008, base, base + 0.0004))
    m15.append(_c(ts - 900, 1.1004, 1.1022, 1.1002, 1.1018))  # breakout bar closes at `ts`

    def breakouts(retest: bool) -> list:
        # Price sits clearly above the 1.1014 edge (low 1.1020), so no bar touches it.
        m5 = [_c(ts - (60 - i) * 300, 1.1022, 1.1027, 1.1020, 1.1024) for i in range(60)]
        if retest:
            m5[-1] = _c(ts - 300, 1.1020, 1.1021, 1.1008, 1.1016)  # taps 1.1014, closes above
        snap = _test_snap(m5, m15, now)
        found = sig_mod.detect_setups(snap, _test_frames(m5, m15), [], 5.0, 35.0)
        return [c for c in found if c.setup == "BREAKOUT_RETEST"]

    with_retest = breakouts(True)
    no_retest = breakouts(False)
    trig = with_retest[0].trigger if with_retest else None

    ok = (len(with_retest) == 1 and with_retest[0].side == "BUY"
          and trig is not None and abs(trig - 1.1014) < 1e-9
          and len(no_retest) == 0)
    return ok, (f"ретест: {len(with_retest)} сетап(ів), тригер {trig} (межа до пробою 1.1014, "
                f"максимум свічки пробою 1.1022); без ретесту: {len(no_retest)}")


def test_score_is_a_share_of_all_rule_points() -> tuple[bool, str]:
    """The score must not be an inflated sum clamped at 100.

    Real defect in 2.8.17: the ten parts add up to 115 points, the total was clamped
    to 100, and a routine setup (aligned H4/H1, normal ATR, no spike, assumed spread,
    no news) collected about 90 of them before any selective rule was checked, so the
    87 floor filtered far less than it claimed. Now the score is earned/maximum:
    100 means every rule was met. The same candidate is scored twice - once with a
    level on the way to TP1 and once with a clear path.
    """
    import signals as sig_mod
    from analysis import Swing
    from config import DataCfg, Risk
    from markettime import NewsRisk

    parts = [
        {"points": 25, "max": 25}, {"points": 15, "max": 15}, {"points": 8, "max": 20},
        {"points": 10, "max": 10}, {"points": 10, "max": 10}, {"points": 10, "max": 10},
        {"points": 5, "max": 5}, {"points": 10, "max": 10}, {"points": 5, "max": 5},
        {"points": 5, "max": 5},
    ]
    scale_ok = (sum(p["max"] for p in parts) == 115
                and sig_mod.normalized_score([{"points": m, "max": m} for m in (25, 15, 20, 10, 10, 10, 5, 10, 5, 5)]) == 100
                and sig_mod.normalized_score(parts) == 90)   # 103/115 → 90, not a clamped 103

    now = datetime(2026, 11, 23, 10, 0, tzinfo=UTC)
    ts = int(now.timestamp())
    m5 = [_c(ts - (60 - i) * 300, 1.0995, 1.1000, 1.0990, 1.0998) for i in range(60)]
    m15 = [_c(ts - (40 - i) * 900, 1.0992, 1.1004, 1.0988, 1.0998) for i in range(40)]
    snap = _test_snap(m5, m15, now, mid=1.1000)
    session = session_info(now)                      # Monday 10:00 UTC → PRIME
    news = NewsRisk("NONE", "чисто")

    def score_with(levels: list[float]) -> tuple[int, int]:
        frames = _test_frames(m5, m15)
        frames["H4"].structure = "bull"
        frames["H1"].structure = "bull"
        frames["M5"].structure = "bull"
        frames["H1"].swings = [Swing(1, lv, "high") for lv in levels]
        c = Candidate(side="BUY", setup="TREND_CONTINUATION", entry_low=1.0998, entry_high=1.1000,
                      trigger=1.1000, stop=1.0990, tp1=1.1030, tp2=1.1050, tp3=None, rr=3.0,
                      risk_pips=10.0, reward_pips=30.0, expected_hold_min=60, max_hold_min=240,
                      context={}, why=[], cancel_rules=[], invalidations=[])
        p = sig_mod.score_candidate(c, frames, snap, session, news, DataCfg())
        return sig_mod.normalized_score(p), sum(x["max"] for x in p)

    blocked, blocked_max = score_with([1.1012, 1.1030])   # one level on the way, one target beyond
    clear, clear_max = score_with([1.1022, 1.1030])       # both targets beyond 60% of the room
    risk = Risk()
    # Routine conditions + an obstacle must fall below the floor; the same setup with a
    # clear path must reach it. On the clamped scale both would have been >= 90.
    ok = (scale_ok and blocked_max == 115 and clear_max == 115
          and blocked < risk.min_score_ready <= clear)
    return ok, (f"шкала 115 → 100: {scale_ok}; перешкода на шляху {blocked}/100, "
                f"чистий шлях {clear}/100, поріг {risk.min_score_ready:g}")


def test_signal_symbol_attribution() -> tuple[bool, str]:
    """A stored signal belongs to its own ticker; rows without one fall back safely.

    SYMBOLS is a comma-separated ticker list (empty or unset = the single SYMBOL).
    Matching must be case-insensitive because Yahoo tickers are upper-case while old
    rows or hand-made payloads may not be, and a row written before multi-pair
    support (no symbol key) has to be attributed to the primary pair.
    """
    from config import SYMBOL, SYMBOLS
    from scan import _sig_symbol

    eur = {"symbol": "EURUSD=X"}
    gbp = {"symbol": "gbpusd=x"}
    old = {}
    ok = (_sig_symbol(eur) == "EURUSD=X" and _sig_symbol(gbp) == "GBPUSD=X"
          and _sig_symbol(old, "EURUSD=X") == "EURUSD=X"
          and _sig_symbol(eur) != _sig_symbol(gbp)
          and bool(SYMBOLS) and SYMBOLS[0] == (SYMBOLS[0] or "").upper()
          and (SYMBOL in SYMBOLS))
    return ok, (f"EUR={_sig_symbol(eur)}, GBP={_sig_symbol(gbp)}, "
                f"без символу={_sig_symbol(old, 'EURUSD=X')}, SYMBOLS={SYMBOLS}")


def test_reference_rate_follows_the_pair() -> tuple[bool, str]:
    """The daily reference check must use the pair's own base currency.

    It used to fetch .../latest/EUR and compare that rate with the primary quote.
    GBP/USD near 1.25 against EUR/USD near 1.16 reads as a ~900 pip deviation, which
    marks the data UNVERIFIED and blocks every GBP/USD signal.
    """
    import datafeed

    seen: list[str] = []

    def fake_json(url: str, params: dict | None = None, timeout: int = 15) -> dict:
        seen.append(url)
        return {"rates": {"USD": 1.25}, "time_last_update_unix": 1795000000}

    saved = datafeed.http_json
    datafeed.http_json = fake_json
    refused = False
    try:
        gbp = datafeed.ReferenceValidator.quote("GBPUSD=X")
        eur = datafeed.ReferenceValidator.quote("EURUSD=X")
        try:
            datafeed.ReferenceValidator.quote("USDJPY=X")
        except datafeed.FeedError:
            refused = True
    finally:
        datafeed.http_json = saved
    ok = (gbp.mid == 1.25 and eur.mid == 1.25 and refused
          and seen[0].endswith("/latest/GBP") and seen[1].endswith("/latest/EUR"))
    return ok, f"urls={seen}; USDJPY без довідки={refused}"


def test_scan_checks_each_pair_separately() -> tuple[bool, str]:
    """SYMBOLS=EURUSD=X,GBPUSD=X: one scan builds both snapshots and keeps the
    pairs' daily counters apart.

    An open EUR/USD setup must not fill the GBP/USD slot, and each pair's decision
    must see only its own trades today: otherwise the second pair could never trade
    and the point (twice the trades, same risk per trade) is lost.
    """
    import dataclasses
    import scan as _scan
    import store as _store
    from signals import Decision

    now = datetime(2026, 11, 23, 11, 0, tzinfo=UTC)
    ts = int(now.timestamp())
    m15 = [_c(ts - (41 - i) * 900, 1.0970, 1.0980, 1.0965, 1.0975) for i in range(40)]
    m5 = [_c(ts - (60 - i) * 300, 1.0975, 1.0980, 1.0970, 1.0976) for i in range(60)]
    snaps = {"EURUSD=X": _test_snap(m5, m15, now, mid=1.16000),
             "GBPUSD=X": _test_snap(m5, m15, now, mid=1.25000)}

    db = tempfile.mktemp(suffix=".db")
    store = _store.Store(sqlite_path=db)
    store.save_signal(_signal(id="EUR-1", symbol="EURUSD=X", status="READY", best_r=0.0))

    calls: list[dict] = []
    advanced: list[str] = []

    def fake_evaluate(snap, frames, levels, session, news, *, open_count, signals_today,
                      daily_r, risk, data_cfg):
        calls.append({"mid": snap.quote.mid, "open_count": open_count,
                      "signals_today": signals_today})
        return Decision(verdict="NO_TRADE", details=[f"перевірено {snap.quote.mid}"],
                        candidate=None, session=session, news=news, summary={})

    def fake_eval_sig(sig, m5b, now_=None, m15=None, h1=None):
        advanced.append(sig["id"])
        return {"event": None, "stop": sig["stop"], "moved": False, "best_r": 0.0,
                "kind": None, "filled": None}

    saved = (_scan.SYMBOLS, _scan.ENV, _scan.build_snapshot, _scan.evaluate,
             _scan.evaluate_signal, _scan.utcnow)
    _scan.SYMBOLS = ["EURUSD=X", "GBPUSD=X"]
    _scan.ENV = dataclasses.replace(ENV, enable_news=False, enable_briefings=False,
                                    enable_signals=False)
    _scan.build_snapshot = lambda limit=1500, symbol="EURUSD=X": snaps[symbol]
    _scan.evaluate = fake_evaluate
    _scan.evaluate_signal = fake_eval_sig
    _scan.utcnow = lambda: now
    try:
        res = _scan.run_scan(store, send=False)
    finally:
        (_scan.SYMBOLS, _scan.ENV, _scan.build_snapshot, _scan.evaluate,
         _scan.evaluate_signal, _scan.utcnow) = saved
        try:
            os.remove(db)
        except OSError:
            pass

    eur = [c for c in calls if c["mid"] == 1.16]
    gbp = [c for c in calls if c["mid"] == 1.25]
    ok = (len(calls) == 2 and len(eur) == 1 and len(gbp) == 1
          and eur[0]["open_count"] == 1 and eur[0]["signals_today"] == 1
          and gbp[0]["open_count"] == 0 and gbp[0]["signals_today"] == 0
          and advanced == ["EUR-1"]
          and any(d.startswith("GBP/USD: ") for d in res.details))
    return ok, (f"викликів={len(calls)}, EUR open={eur[0]['open_count'] if eur else '?'}, "
                f"GBP open={gbp[0]['open_count'] if gbp else '?'}, "
                f"GBP торгів сьогодні={gbp[0]['signals_today'] if gbp else '?'}, "
                f"оновлено={advanced}")


# ------------------------------------------------------- harmonic & chart patterns
_BAT_PIVOTS = [1.0900, 1.0970, 1.0920, 1.0960, 1.0930, 1.0975,
               1.0950, 1.1050, 1.1000, 1.1030, 1.0990, 1.1020]


def _zz_candles(pivots=None, leg: int = 7, t0: int = 1766300000) -> list:
    """M5 candles whose ZigZag (depth 5) turns at the given alternating prices."""
    pivots = pivots or _BAT_PIVOTS
    eps = 0.00005
    out = []
    t = t0
    price = pivots[0]
    for _ in range(leg):
        out.append(Candle(t, price, price + eps, price - eps, price, 0.0, True))
        t += 300
    for a, b in zip(pivots, pivots[1:]):
        for j in range(1, leg + 1):
            v = round(a + (b - a) * j / leg, 5)
            out.append(Candle(t, v, round(v + eps, 5), round(v - eps, 5), v, 0.0, True))
            t += 300
    return out


def test_harmonic_bat_rules_and_plan() -> tuple[bool, str]:
    """ZigZag + Bull Bat on synthetic M5 candles, and 'confirmed' only after the
    next swing: the event appears on bar 79, never on an earlier cut of the feed.
    Plan levels must match the indicator: SL = D - 0.13*AD, TP = D + 0.382/0.618*AD.
    """
    import harmonic as H

    candles = _zz_candles()
    events = H.scan_confirmed(candles)
    early = H.scan_confirmed(candles[:79])
    first = H.scan_confirmed(candles[:80])
    ok = (len(candles) == 84 and len(events) == 1 and not early and len(first) == 1)
    if events:
        e = events[0]
        ok = ok and (e.pid == 11 and e.name == "Bull Bat" and e.side == "BUY"
                     and e.bar == 79 and e.hits and e.hits[0] == 11
                     and abs(e.entry - 1.09895) < 5e-5
                     and abs(e.stop - 1.09816) < 5e-5
                     and abs(e.tp1 - 1.10128) < 5e-5
                     and abs(e.tp2 - 1.10272) < 5e-5
                     and abs(e.d_price - 1.09895) < 5e-5)
        info = (f"{e.name} pid={e.pid} bar={e.bar} entry={e.entry:.5f} stop={e.stop:.5f} "
                f"tp1={e.tp1:.5f} tp2={e.tp2:.5f}")
    else:
        info = "подій немає"
    return ok, f"подій={len(events)}, до підтвердження={len(early)}, {info}"


def _trend_frames(h4: str = "bull", h1: str = "bull") -> dict:
    """Fake higher-timeframe frames for the harmonic trend filter."""
    from analysis import Frame

    return {"H4": Frame(tf="H4", structure=h4), "H1": Frame(tf="H1", structure=h1)}


def test_harmonic_alert_card_and_once() -> tuple[bool, str]:
    """A confirmed pattern produces one Telegram-style card, deduplicated by key,
    and nothing is sent for a pattern that is already older than MAX_AGE_BARS."""
    import harmonic as H
    import store as _store

    candles = _zz_candles()
    snap = type("Snap", (), {})()
    snap.candles = {"M5": candles[:81]}
    snap.quote = type("Q", (), {"mid": 1.10200})()
    trend = _trend_frames("bull", "bull")

    saved_min = H.MIN_BARS
    db = tempfile.mktemp(suffix=".db")
    store = _store.Store(sqlite_path=db)
    sent: list[tuple[str, str]] = []

    def sender(key, kind, text):
        if not store.claim_message(key, kind, None):
            return "skipped", None
        sent.append((key, text))
        return "sent", None

    H.MIN_BARS = 60
    try:
        now = datetime.now(timezone.utc)
        n1 = H.notify_confirmed(store, "EURUSD=X", snap, now, ENV.risk, send=True,
                                sender=sender, frames=trend)
        n2 = H.notify_confirmed(store, "EURUSD=X", snap, now, ENV.risk, send=True,
                                sender=sender, frames=trend)
        stale = type("Snap2", (), {})()
        stale.candles = {"M5": candles}
        stale.quote = snap.quote
        n3 = H.notify_confirmed(store, "EURUSD=X", stale, now, ENV.risk, send=True,
                                sender=sender, frames=trend)
    finally:
        H.MIN_BARS = saved_min
        try:
            os.remove(db)
        except OSError:
            pass

    text = sent[0][1] if sent else ""
    key = sent[0][0] if sent else ""
    evs_now = H.scan_confirmed(candles[:81])
    plan = H.trade_plan(evs_now[0], 1.10200) if evs_now else {}
    ok = (len(n1) == 1 and not n2 and not n3 and len(sent) == 1
          and key.startswith("harmonic:EURUSD=X:11:")
          and all(part in text for part in (
              "EUR/USD", "Bull Bat", "Вхід по ринку ≈ 1.10200",
              f"Стоп <b>{plan['stop']:.5f}</b>", f"TP1 <b>{plan['tp1']:.5f}</b>",
              "(−7.9 pips)", "+1.5R", "закрити половину", "беззбиток", "48 год",
              "0.44", "D 1.09895", "не входить", "Тренд: H4 бичачий, H1 бичачий")) )
    return ok, f"перший={len(n1)}, повтор={len(n2)}, старе={len(n3)}, надіслано={len(sent)}, key={key}"


def test_harmonic_trade_plan() -> tuple[bool, str]:
    """Card plan: market entry at confirmation, stop = max(indicator stop, 6 pips),
    TP1 = 1.5R. A tiny indicator stop is widened to the floor, a stop above the floor
    is kept, SELL mirrors the levels and the default entry is the confirming close.
    """
    from dataclasses import replace

    import harmonic as H

    candles = _zz_candles()
    evs = H.scan_confirmed(candles)
    if not evs:
        return False, "немає події"
    ev = evs[0]
    want = abs(ev.entry - ev.stop) / H.PIP              # indicator stop of the test Bat (~7.93)
    s = want * H.PIP
    wide = H.trade_plan(ev, 1.10200)                  # stop above the floor: kept
    tiny = replace(ev, stop=ev.entry - 0.0002)        # 2-pip stop -> floor 6
    p_tiny = H.trade_plan(tiny, 1.10000)
    sell = replace(ev, side="SELL", stop=ev.entry + 0.0005)   # 5 pips -> floor 6
    p_sell = H.trade_plan(sell, 1.10000)
    default_entry = H.trade_plan(tiny)
    ok = (want > H.MIN_STOP_PIPS
          and abs(wide["risk_pips"] - want) < 1e-9
          and abs(wide["r1"] - H.TP1_R) < 1e-9
          and abs(wide["stop"] - (1.10200 - s)) < 1e-9
          and abs(wide["tp1"] - (1.10200 + H.TP1_R * s)) < 1e-9
          and abs(p_tiny["risk_pips"] - H.MIN_STOP_PIPS) < 1e-9
          and abs(p_tiny["stop"] - (1.10000 - 0.0006)) < 1e-7
          and abs(p_tiny["tp1"] - (1.10000 + 0.0009)) < 1e-7
          and abs(p_sell["risk_pips"] - H.MIN_STOP_PIPS) < 1e-9
          and abs(p_sell["stop"] - (1.10000 + 0.0006)) < 1e-7
          and abs(p_sell["tp1"] - (1.10000 - 0.0009)) < 1e-7
          and abs(default_entry["entry"] - ev.price) < 1e-9)
    return ok, (f"стоп={wide['risk_pips']} pips, малий стоп→{p_tiny['risk_pips']} pips "
                f"(stop {p_tiny['stop']:.5f}, tp1 {p_tiny['tp1']:.5f}), "
                f"SELL stop {p_sell['stop']:.5f} tp1 {p_sell['tp1']:.5f}")


def test_harmonic_tp_ladder() -> tuple[bool, str]:
    """2.9.3: TP1 -> TP2 -> TP3 ladder with partial closes and a moving stop.

    TP1 = 1.5R (close 50%, stop to entry), TP2 = max(2.5R, 0.618*AD) (close 25%,
    stop to TP1), TP3 = max(4.0R, TP2+1.5R, 1.0*AD) (close the last 25%).
    A return to TP1 after TP2 locks +0.5*r1 + 0.25*r2 + 0.25*r1 (kind LOCK), the
    48h exit keeps the fixed parts, a stored trade without tp2/tp3 stays 2-step,
    and the required messages are TP1, TP2, CLOSED in that order.
    """
    import harmonic as H

    candles = _zz_candles()
    evs = H.scan_confirmed(candles)
    if not evs:
        return False, "немає події"
    ev = evs[0]
    p = H.trade_plan(ev, 1.10200)
    opened = datetime.fromtimestamp(ev.at + H.BAR_SEC, tz=timezone.utc)
    tr = H.new_trade("EURUSD=X", ev, p, opened, spread_pips=1.2, entry=1.10200)
    t0 = tr["bar_after"]
    entry, tp1, tp2, tp3 = p["entry"], p["tp1"], p["tp2"], p["tp3"]
    r1, r2, r3 = p["r1"], p["r2"], p["r3"]
    risk = abs(entry - p["stop"])

    def bar(dt, o, h, l, c):
        return _c(t0 + dt, o, h, l, c, True)

    b1 = bar(0, entry, tp1 + 0.0002, entry + 0.00006, tp1 + 0.0001)
    s1 = H.advance_trade(tr, [b1], opened + timedelta(minutes=10))
    b2 = bar(300, tp1, tp2 + 0.0002, tp1 + 0.00006, tp2)
    s2 = H.advance_trade(s1, [b1, b2], opened + timedelta(minutes=20))
    b3 = bar(600, tp2, tp3 + 0.0002, tp2 - 0.00005, tp3)
    s3 = H.advance_trade(s2, [b1, b2, b3], opened + timedelta(minutes=30))
    lock_bar = bar(600, tp2, tp2 + 0.0001, tp1 - 0.0001, tp1)
    s_lock = H.advance_trade(s2, [b1, b2, lock_bar], opened + timedelta(minutes=30))
    s_time = H.advance_trade(s2, [b1, b2], opened + timedelta(hours=48, minutes=1))
    want_lock = 0.5 * r1 + 0.25 * r2 + 0.25 * r1
    want_full = 0.5 * r1 + 0.25 * r2 + 0.25 * r3
    runner = (b2.c - entry) / risk
    want_time = 0.5 * r1 + 0.25 * r2 + 0.25 * runner
    old = {k: v for k, v in s1.items()
           if k not in ("tp2", "tp3", "r2", "r3", "tp2_done", "tp2_hit_at")}
    old["status"] = "TP1_HIT"
    old_be = H.advance_trade(old, [b1, bar(300, tp1, tp1 + 0.0001, entry - 0.0001, entry)],
                             opened + timedelta(minutes=20))
    keys2 = [k for k, _, _ in H.required_messages(s2)]
    keys3 = [k for k, _, _ in H.required_messages(s3)]
    card = H.format_alert(ev, "EURUSD=X", ENV.risk, entry, trend_note="H4 бичачий, H1 бичачий")
    ok = (p["tp1"] < p["tp2"] < p["tp3"]
          and abs(r1 - H.TP1_R) < 1e-9
          and r2 >= H.TP2_MIN_R - 1e-9 and r3 >= r2 + H.TP3_GAP_R - 1e-9
          and abs(tp2 - (entry + r2 * risk)) < 1e-9
          and s1["status"] == "TP1_HIT" and not s1["tp2_done"] and abs(s1["stop"] - entry) < 1e-9
          and s2["status"] == "TP2_HIT" and s2["tp2_done"]
          and abs(s2["stop"] - round(tp1, 5)) < 1e-9 and s2["r_result"] is None
          and s3["status"] == "CLOSED" and s3["exit_kind"] == "TP3"
          and abs(s3["r_gross"] - want_full) < 1e-4 and abs(s3["exit_price"] - round(tp3, 5)) < 1e-9
          and s_lock["status"] == "CLOSED" and s_lock["exit_kind"] == "LOCK"
          and abs(s_lock["r_gross"] - want_lock) < 1e-4
          and abs(s_lock["exit_price"] - round(tp1, 5)) < 1e-9
          and s_time["status"] == "CLOSED" and s_time["exit_kind"] == "TIME"
          and abs(s_time["r_gross"] - want_time) < 1e-4
          and old_be["status"] == "CLOSED" and old_be["exit_kind"] == "BE"
          and abs(old_be["r_gross"] - 0.5 * H.TP1_R) < 1e-9
          and keys2 == [f"harmonic-update:{tr['id']}:TP1", f"harmonic-update:{tr['id']}:TP2"]
          and keys3[-1] == f"harmonic-update:{tr['id']}:CLOSED"
          and all(x in card for x in (f"TP2 <b>{tp2:.5f}</b>", f"TP3 <b>{tp3:.5f}</b>",
                                      f"+{r2:.1f}R", f"+{r3:.1f}R", "TP1")))
    return ok, (f"r2={r2:.2f} tp2={tp2:.5f}, r3={r3:.2f} tp3={tp3:.5f}, "
                f"TP2={s2['status']}, TP3={s3.get('exit_kind')} {s3.get('r_gross')}, "
                f"LOCK={s_lock.get('exit_kind')} {s_lock.get('r_gross')}, "
                f"time={s_time.get('r_gross')}")


def _mirror(candles, m: float = 1.10) -> list:
    """Mirror candles around `m`: highs and lows swap, so a Bull setup becomes the
    same setup as a Bear one (Bear Bat instead of Bull Bat)."""
    out = []
    for c in candles:
        v = round(2 * m - c.c, 5)
        out.append(Candle(c.t, v, round(2 * m - c.l, 5), round(2 * m - c.h, 5), v,
                          0.0, c.complete))
    return out


def test_harmonic_alert_waits_for_closed_bar() -> tuple[bool, str]:
    """Confirmation is reported only when the confirming M5 candle has CLOSED (2.8.28).

    Before, the forming candle produced a "confirmed" card at once and the next
    closed-bar replay could contradict it and repeat it (the two AB=CD cards the
    owner saw 40 minutes apart). A forming candle must now send nothing for both
    sides; the closed bar sends exactly one card, and a replay sends none.
    """
    import dataclasses
    import harmonic as H
    import store as _store

    candles = _zz_candles()
    closed = candles[:79]                     # bars 0..78, pattern not confirmed yet
    live_bar = candles[79]                    # bar 79 confirms: Bull Bat (BUY)
    if H.scan_confirmed(closed):
        return False, "фігура не має підтверджуватись до бару 79"
    bear = _mirror(candles)                   # Bear Bat (SELL), confirmed on bar 79

    saved_min = H.MIN_BARS
    H.MIN_BARS = 60
    db = tempfile.mktemp(suffix=".db")
    store = _store.Store(sqlite_path=db)
    sent: list[tuple[str, str]] = []

    def sender(key, kind, text):
        if not store.claim_message(key, kind, None):
            return "skipped", None
        sent.append((key, text))
        return "sent", None

    def snap_with(m5):
        s = type("Snap", (), {})()
        s.candles = {"M5": m5}
        s.quote = type("Q", (), {"mid": 1.10030})()
        return s

    try:
        now = datetime.now(timezone.utc)
        bull = _trend_frames("bull", "bull")
        bear_trend = _trend_frames("bear", "bear")
        forming_buy = dataclasses.replace(live_bar, complete=False)
        forming_sell = dataclasses.replace(bear[79], complete=False)
        n_early = H.notify_confirmed(store, "EURUSD=X", snap_with(closed + [forming_buy]), now,
                                     ENV.risk, send=True, sender=sender, frames=bull)
        n_early_sell = H.notify_confirmed(store, "EURUSD=X", snap_with(bear[:79] + [forming_sell]),
                                          now, ENV.risk, send=True, sender=sender,
                                          frames=bear_trend)
        early_sent = len(sent)
        n_buy = H.notify_confirmed(store, "EURUSD=X", snap_with(closed + [live_bar]), now,
                                   ENV.risk, send=True, sender=sender, frames=bull)
        n_buy_again = H.notify_confirmed(store, "EURUSD=X", snap_with(closed + [live_bar]), now,
                                         ENV.risk, send=True, sender=sender, frames=bull)
        n_sell = H.notify_confirmed(store, "EURUSD=X", snap_with(bear[:79] + [bear[79]]), now,
                                    ENV.risk, send=True, sender=sender, frames=bear_trend)
    finally:
        H.MIN_BARS = saved_min
        try:
            os.remove(db)
        except OSError:
            pass

    ok = (not n_early and not n_early_sell and early_sent == 0 and len(n_buy) == 1
          and not n_buy_again and len(n_sell) == 1 and len(sent) == 2
          and sent[0][0].startswith("harmonic:EURUSD=X:11:") and "Bull Bat" in sent[0][1]
          and sent[1][0].startswith("harmonic:EURUSD=X:0:") and "Bear Bat" in sent[1][1])
    return ok, (f"жива BUY={len(n_early)}, жива SELL={len(n_early_sell)}, "
                f"надіслано на живій={early_sent}, після закриття BUY={len(n_buy)}, "
                f"повтор={len(n_buy_again)}, SELL={len(n_sell)}, всього={len(sent)}")


def test_harmonic_trade_lifecycle() -> tuple[bool, str]:
    """A tracked harmonic trade is led like an ALSR trade.

    Stop first (-1.00R), TP1 closes half and moves the stop to break-even, the rest
    closes at break-even (+0.75R gross, spread paid on the win) or after 48 hours.
    Only closed bars after the confirming bar act; a stop and TP1 in the same bar is
    a stop. Updates are derived from saved state and sent exactly once.
    """
    import harmonic as H
    import store as _store

    candles = _zz_candles()
    evs = H.scan_confirmed(candles)
    if not evs:
        return False, "немає події"
    ev = evs[0]
    p = H.trade_plan(ev, 1.10200)
    opened = datetime.fromtimestamp(ev.at + H.BAR_SEC, tz=timezone.utc)
    tr = H.new_trade("EURUSD=X", ev, p, opened, spread_pips=1.2, entry=1.10200)

    t0 = tr["bar_after"]
    entry, stop, tp1 = p["entry"], p["stop"], p["tp1"]
    risk = abs(entry - stop)

    def bar(dt, o, h, l, c, complete=True):
        return _c(t0 + dt, o, h, l, c, complete)

    # (1) stop first -> closed at -1.00R
    sl = H.advance_trade(tr, [bar(0, 1.1019, 1.1020, stop - 0.0002, 1.1012)],
                         opened + timedelta(minutes=10))
    # (2) the confirming bar itself and an incomplete bar cannot act
    before = H.advance_trade(tr, [_c(t0 - H.BAR_SEC, 1.1020, 1.1021, stop - 0.0002, 1.1010)], opened)
    forming = H.advance_trade(tr, [bar(0, 1.1020, tp1 + 0.0002, stop - 0.0002, 1.1020,
                                       complete=False)], opened)
    # (3) stop and TP1 in the same bar -> stop wins
    both = H.advance_trade(tr, [bar(0, 1.1020, tp1 + 0.0002, stop - 0.0002, 1.1020)],
                           opened + timedelta(minutes=10))
    # (4) TP1 hit, the next bar returns to entry -> break-even
    tp_bar = bar(0, 1.1021, tp1 + 0.0002, 1.10205, 1.1030)
    tp1_hit = H.advance_trade(tr, [tp_bar], opened + timedelta(minutes=10))
    be_bar = bar(300, 1.1030, 1.1031, 1.1019, 1.1020)
    be_done = H.advance_trade(tp1_hit, [tp_bar, be_bar], opened + timedelta(minutes=20))
    # (5) TP1 and the return to entry in one bar -> break-even at once
    be_same = H.advance_trade(tr, [bar(0, 1.1020, tp1 + 0.0002, 1.1015, 1.1020)],
                              opened + timedelta(minutes=10))
    # (6) TP1 then 48h -> closed at the last close before the limit
    time_done = H.advance_trade(tp1_hit, [tp_bar], opened + timedelta(hours=48, minutes=1))
    # (7) no TP1, 48h -> only the runner result
    drift = bar(0, 1.1020, 1.1021, 1.10195, 1.10205)
    time_plain = H.advance_trade(tr, [drift], opened + timedelta(hours=48, minutes=1))

    want_runner = (tp_bar.c - entry) / risk
    want_time_gross = 0.5 * H.TP1_R + 0.5 * want_runner
    want_be_net = H.net_result(0.5 * H.TP1_R, 1.2, p["risk_pips"])
    want_plain_runner = (drift.c - entry) / risk

    # (8) messages from saved state, sent once, nothing repeated on the next scan
    db = tempfile.mktemp(suffix=".db")
    store = _store.Store(sqlite_path=db)
    store.save_harmonic_trade(tr)
    sent: list[tuple[str, str, str]] = []

    def sender(key, kind, text):
        if not store.claim_message(key, kind, None):
            return "skipped", None
        sent.append((key, kind, text))
        return "sent", None

    def snap_with(m5):
        s = type("Snap", (), {})()
        s.candles = {"M5": m5}
        s.quote = None
        return s

    try:
        n1 = H.advance_open(store, "EURUSD=X", snap_with([tp_bar]),
                            opened + timedelta(minutes=10), send=True, sender=sender)
        n2 = H.advance_open(store, "EURUSD=X", snap_with([tp_bar]),
                            opened + timedelta(minutes=12), send=True, sender=sender)
        saved_tp1 = store.get_harmonic_trade(tr["id"])
        n3 = H.advance_open(store, "EURUSD=X", snap_with([tp_bar, be_bar]),
                            opened + timedelta(minutes=20), send=True, sender=sender)
        n4 = H.advance_open(store, "EURUSD=X", snap_with([tp_bar, be_bar]),
                            opened + timedelta(minutes=22), send=True, sender=sender)
        final = store.get_harmonic_trade(tr["id"])
        sm = H.summary(store.list_harmonic_trades(limit=10))
    finally:
        try:
            os.remove(db)
        except OSError:
            pass

    tp_txt = sent[0][2] if len(sent) > 0 else ""
    cl_txt = sent[1][2] if len(sent) > 1 else ""
    ok = (sl["status"] == "CLOSED" and sl["exit_kind"] == "SL" and sl["r_result"] == -1.0
          and not sl["half_done"]
          and before["status"] == "ACTIVE" and forming["status"] == "ACTIVE"
          and both["exit_kind"] == "SL" and not both["half_done"]
          and tp1_hit["status"] == "TP1_HIT" and tp1_hit["half_done"] and tp1_hit["r_result"] is None
          and abs(tp1_hit["stop"] - round(entry, 5)) < 1e-9
          and be_done["status"] == "CLOSED" and be_done["exit_kind"] == "BE"
          and abs(be_done["r_gross"] - 0.75) < 1e-9
          and abs(be_done["r_result"] - want_be_net) < 1e-9
          and be_same["exit_kind"] == "BE" and be_same["half_done"]
          and abs(be_same["r_gross"] - 0.75) < 1e-9
          and time_done["exit_kind"] == "TIME" and abs(time_done["exit_price"] - tp_bar.c) < 1e-9
          and abs(time_done["r_gross"] - want_time_gross) < 1e-4      # r_gross: 4 decimals
          and time_plain["exit_kind"] == "TIME" and not time_plain["half_done"]
          and time_plain["r_result"] < 0.1
          and abs(time_plain["r_gross"] - want_plain_runner) < 1e-3
          and len(n1) == 2 and not n2 and len(n3) == 2 and not n4
          and any("TP1" in x for x in n1) and any("закрито (BE)" in x for x in n3)
          and len(sent) == 2
          and sent[0][1] == "harmonic_update" and sent[1][1] == "harmonic_update"
          and sent[0][0] == f"harmonic-update:{tr['id']}:TP1"
          and sent[1][0] == f"harmonic-update:{tr['id']}:CLOSED"
          and saved_tp1["status"] == "TP1_HIT"
          and all(x in tp_txt for x in ("TP1", "+1.5R", "половину", "беззбиток"))
          and all(x in cl_txt for x in ("Беззбиток", "Результат", f"{want_be_net:+.2f}R"))
          and final["status"] == "CLOSED" and final["exit_kind"] == "BE"
          and sm["closed"] == 1 and sm["wins"] == 1 and sm["total_r"] == want_be_net)
    return ok, (f"SL={sl['r_result']}, TP1={tp1_hit['status']}, BE={be_done['r_result']}, "
                f"TIME={time_done['r_result']}, повідомлень={len(sent)}, "
                f"key={sent[0][0] if sent else ''}")


def test_harmonic_no_trade_inside_trade() -> tuple[bool, str]:
    """While a harmonic trade is open on the pair, a new confirmed pattern is skipped
    and logged, not announced; once that trade is closed, the next card is sent and
    tracked. The skipped card is never claimed, so nothing is lost if the pattern is
    still fresh when the pair becomes free. Also checks the separate book and stats.
    """
    import harmonic as H
    import store as _store

    candles = _zz_candles()[:81]              # Bull Bat confirmed on bar 79
    evs = H.scan_confirmed(candles)
    if not evs:
        return False, "немає події"
    ev = evs[0]
    plan = H.trade_plan(ev, 1.10200)
    now = datetime.now(timezone.utc)
    seeded = H.new_trade("EURUSD=X", ev, plan, now, spread_pips=1.2, entry=1.10200)
    seeded["id"] = "H-EURUSD=X:99:1"          # an earlier trade of this pair
    seeded["name"] = "Bear Crab"
    seeded["side"] = "SELL"

    db = tempfile.mktemp(suffix=".db")
    store = _store.Store(sqlite_path=db)
    store.save_harmonic_trade(seeded)
    sent: list[tuple[str, str]] = []

    def sender(key, kind, text):
        if not store.claim_message(key, kind, None):
            return "skipped", None
        sent.append((key, text))
        return "sent", None

    def snap_with(m5):
        s = type("Snap", (), {})()
        s.candles = {"M5": m5}
        s.quote = type("Q", (), {"mid": 1.10200})()
        return s

    saved_min = H.MIN_BARS
    H.MIN_BARS = 60
    try:
        bull = _trend_frames("bull", "bull")
        open1 = H.open_trade_for(store, "EURUSD=X")
        n1 = H.notify_confirmed(store, "EURUSD=X", snap_with(candles), now, ENV.risk,
                                send=True, sender=sender, frames=bull, open_trade=open1)
        blocked_sent = len(sent)
        # Close the seeded trade, as advance_trade would: the pair is free again.
        closed = dict(seeded, status="CLOSED", half_done=False, exit_kind="SL",
                      exit_price=seeded["stop"], closed_at=now.isoformat(),
                      r_gross=-1.0, r_result=-1.0, updated_at=now.isoformat())
        store.save_harmonic_trade(closed)
        open2 = H.open_trade_for(store, "EURUSD=X")
        n2 = H.notify_confirmed(store, "EURUSD=X", snap_with(candles), now, ENV.risk,
                                send=True, sender=sender, frames=bull, open_trade=open2)
        open3 = H.open_trade_for(store, "EURUSD=X")
        trades = store.list_harmonic_trades(limit=10)
        sm = H.summary(trades)
        txt = H.format_summary(sm, [open3] if open3 else [])
    finally:
        H.MIN_BARS = saved_min
        try:
            os.remove(db)
        except OSError:
            pass

    ok = (open1 is not None and open1["id"] == "H-EURUSD=X:99:1"
          and len(n1) == 1 and "вже є відкрита угода" in n1[0] and blocked_sent == 0
          and open2 is None and len(n2) == 1 and len(sent) == 1
          and sent[0][0].startswith("harmonic:EURUSD=X:11:")
          and open3 is not None and open3["id"] == f"H-EURUSD=X:{ev.pid}:{ev.d_time}"
          and open3["status"] == "ACTIVE" and len(trades) == 2
          and sm["open"] == 1 and sm["closed"] == 1 and sm["losses"] == 1
          and sm["total_r"] == -1.0
          and "Гармоніка" in txt and "окремо від ALSR" in txt
          and "Bull Bat" in txt)
    return ok, (f"відкрита={open1['id'] if open1 else None}, пропущено={len(n1)}, "
                f"надіслано при відкритій={blocked_sent}, після закриття={len(n2)}, "
                f"нова={open3['id'] if open3 else None}, угод={len(trades)}, "
                f"гармоніка closed={sm['closed']} total_r={sm['total_r']}")


def test_harmonic_pause_after_stops() -> tuple[bool, str]:
    """2.8.29 circuit breaker: after PAUSE_AFTER_STOPS full stops in a row, the
    harmonic book sends no new cards for PAUSE_HOURS after the last one. The streak
    is counted from real closes (advance_open), a break-even does not reset it, a
    win does, the skip is logged once, and once the pause is over cards resume.
    """
    import harmonic as H
    import store as _store

    candles = _zz_candles()
    evs = H.scan_confirmed(candles)
    if not evs:
        return False, "немає події"
    ev = evs[0]
    plan = H.trade_plan(ev, 1.10200)
    opened = datetime.fromtimestamp(ev.at + H.BAR_SEC, tz=timezone.utc)
    t0 = opened + timedelta(minutes=5)
    entry, stop = plan["entry"], plan["stop"]

    def mk(tid):
        t = H.new_trade("EURUSD=X", ev, plan, opened, spread_pips=1.2, entry=entry)
        t["id"] = tid
        return t

    def stop_bar(t):
        return _c(t["bar_after"], entry, entry + 0.0001, stop - 0.0003, stop - 0.0001)

    def snap_with(m5):
        s = type("Snap", (), {})()
        s.candles = {"M5": m5}
        s.quote = type("Q", (), {"mid": entry})()
        return s

    db = tempfile.mktemp(suffix=".db")
    store = _store.Store(sqlite_path=db)
    sent: list[tuple[str, str]] = []
    saved_min = H.MIN_BARS
    try:
        # first full stop: streak 1, no pause yet
        t1 = mk("H-PAUSE-1")
        store.save_harmonic_trade(t1)
        n1 = H.advance_open(store, "EURUSD=X", snap_with([stop_bar(t1)]),
                            t0 + timedelta(minutes=10), send=False)
        s_after1 = H.stop_streak(store)
        p_after1 = H.pause_until(store)
        # break-even (positive) resets the streak
        store.set_setting("harmonic_stop_streak", "1")
        H.note_closed(store, {"status": "CLOSED", "exit_kind": "BE", "r_result": 0.55}, t0)
        streak_after_be = H.stop_streak(store)
        # small negative time exit neither adds nor resets
        store.set_setting("harmonic_stop_streak", "1")
        H.note_closed(store, {"status": "CLOSED", "exit_kind": "TIME", "r_result": -0.2}, t0)
        streak_after_time = H.stop_streak(store)
        # second full stop in a row -> pause
        t2 = mk("H-PAUSE-2")
        store.save_harmonic_trade(t2)
        n2 = H.advance_open(store, "EURUSD=X", snap_with([stop_bar(t2)]),
                            t0 + timedelta(minutes=20), send=False)
        until = H.pause_until(store)
        closed2 = store.get_harmonic_trade("H-PAUSE-2")
        want_until = H._parse_dt(closed2["closed_at"]) + timedelta(hours=H.PAUSE_HOURS)
        streak_after_pause = H.stop_streak(store)

        H.MIN_BARS = 60
        frames = _trend_frames("bull", "bull")

        def sender(key, kind, text):
            if not store.claim_message(key, kind, None):
                return "skipped", None
            sent.append((key, text))
            return "sent", None

        now_paused = want_until - timedelta(hours=1)
        # during the pause: no card, note says pause, logged once
        p1 = H.notify_confirmed(store, "EURUSD=X", snap_with(candles[:81]), now_paused,
                                ENV.risk, send=True, sender=sender, frames=frames)
        p2 = H.notify_confirmed(store, "EURUSD=X", snap_with(candles[:81]),
                                now_paused + timedelta(minutes=2), ENV.risk,
                                send=True, sender=sender, frames=frames)
        logged_pause = store.get_setting("harmonic_pause_last", "")
        sent_paused = len(sent)
        # after the pause: the card goes out again (no stale skip)
        p3 = H.notify_confirmed(store, "EURUSD=X", snap_with(candles[:81]),
                                want_until + timedelta(minutes=1), ENV.risk,
                                send=True, sender=sender, frames=frames)
        sent_after = len(sent)
    finally:
        H.MIN_BARS = saved_min
        try:
            os.remove(db)
        except OSError:
            pass

    ok = (s_after1 == 1 and p_after1 is None
          and streak_after_be == 0 and streak_after_time == 1
          and until is not None and abs((until - want_until).total_seconds()) < 1
          and streak_after_pause == 0
          and any("2 стопи підряд" in x for x in n2)
          and any("пауза" in x for x in n2)
          and sent_paused == 0
          and p1 and p2 and "пауза" in p1[0] and "пауза" in p2[0]
          and logged_pause == until.isoformat()
          and sent_after == 1 and p3 and "Bull Bat" in p3[0])
    return ok, (f"після 1 стопа streak={s_after1} pause={p_after1}, після BE={streak_after_be}, "
                f"після TIME={streak_after_time}, пауза до {until}, "
                f"надіслано під час паузи={sent_paused}, після паузи={sent_after}")


def test_harmonic_reliable_patterns() -> tuple[bool, str]:
    """2.8.30: only allowed pattern families may become cards.

    'Shark', 'Bat', '5-0' allow Bear/Bull Shark, Bat, ALT Bat and 5-0 and block
    everything else (AB=CD, Three Drives, chart patterns). No list or 'all' means
    every pattern, as before. A blocked pattern is not sent, does not open a tracked
    trade, and is reported in the notes.
    """
    import harmonic as H
    import store as _store

    fams = ("Shark", "Bat", "5-0")
    allowed = ["Bear Shark", "Bull Shark", "Bear Bat", "Bull Bat", "Bull ALT Bat",
               "Bear 5-0", "Bull 5-0"]
    blocked = ["Bear AB=CD", "Bull Gartley", "Bear Three Drives", "Double Top", "Bear Flag"]
    rules_ok = (all(H.pattern_allowed(n, fams) for n in allowed)
                and not any(H.pattern_allowed(n, fams) for n in blocked)
                and H.pattern_allowed("Bear AB=CD", None)
                and H.pattern_allowed("Double Top", ())
                and H.pattern_allowed("Bear AB=CD", ("all",))
                and H.pattern_allowed("Bear AB=CD", ("*",))
                and H.pattern_allowed("Bear AB=CD", ("ab=",)))

    # The test candles confirm Bull Bat on bar 79; Bull Bat belongs to "Bat".
    candles = _zz_candles()[:81]
    if not any(e.name == "Bull Bat" for e in H.scan_confirmed(candles)):
        return False, "тестові свічки не дають Bull Bat"

    def run(patterns):
        db = tempfile.mktemp(suffix=".db")
        st = _store.Store(sqlite_path=db)
        out: list = []

        def sender(key, kind, text):
            if not st.claim_message(key, kind, None):
                return "skipped", None
            out.append((key, text))
            return "sent", None

        def snap_with(m5):
            s = type("Snap", (), {})()
            s.candles = {"M5": m5}
            s.quote = type("Q", (), {"mid": 1.10200})()
            return s

        try:
            notes = H.notify_confirmed(st, "EURUSD=X", snap_with(candles),
                                       datetime.now(timezone.utc), ENV.risk, send=True,
                                       sender=sender, frames=_trend_frames("bull", "bull"),
                                       patterns=patterns)
            return notes, out, len(st.list_harmonic_trades(limit=10))
        finally:
            try:
                os.remove(db)
            except OSError:
                pass

    saved_min = H.MIN_BARS
    H.MIN_BARS = 60
    try:
        n_ok, s_ok, tr_ok = run(fams)
        n_bad, s_bad, tr_bad = run(("Shark",))
        n_all, s_all, tr_all = run(None)
    finally:
        H.MIN_BARS = saved_min

    ok = (rules_ok
          and len(s_ok) == 1 and tr_ok == 1 and any("Bull Bat" in x for x in n_ok)
          and not s_bad and tr_bad == 0 and len(n_bad) == 1
          and "не зі списку надійних" in n_bad[0] and "Shark" in n_bad[0]
          and len(s_all) == 1 and tr_all == 1)
    return ok, (f"правила={rules_ok}, Bat дозволено: надіслано={len(s_ok)} угод={tr_ok}; "
                f"Shark-only: надіслано={len(s_bad)} угод={tr_bad} нотатка={n_bad[:1]}; "
                f"без фільтра: надіслано={len(s_all)}")


def test_harmonic_trend_filter() -> tuple[bool, str]:
    """Only patterns that trade WITH the higher-timeframe trend are sent: BUY needs a
    bullish trend, SELL a bearish one. The trend is the ALSR structure on H4; when H4
    is flat H1 decides; both flat = no trend = nothing is sent. HARMONIC_TREND=false
    (require_trend=False) turns the filter off. A blocked pattern is reported in the
    dry-run notes and logged once instead of being sent.
    """
    import harmonic as H
    import store as _store

    candles = _zz_candles()
    bull_c = candles[:81]                       # Bull Bat confirmed on bar 79
    bear_c = _mirror(candles)[:81]              # Bear Bat confirmed on bar 79
    if not (H.scan_confirmed(bull_c) and H.scan_confirmed(bear_c)):
        return False, "тестові свічки не дають обох фігур"

    sides = (H.trend_side(_trend_frames("bull", "bear")),
             H.trend_side(_trend_frames("range", "bear")),
             H.trend_side(_trend_frames("range", "range")),
             H.trend_side({}),
             H.trend_side(_trend_frames("bull", "range"), ("H4",)),
             H.trend_side(_trend_frames("range", "bull"), ("H4",)))
    if sides != ("bull", "bear", "range", "range", "bull", "range"):
        return False, f"trend_side: {sides}"

    def snap_with(m5):
        s = type("Snap", (), {})()
        s.candles = {"M5": m5}
        s.quote = type("Q", (), {"mid": 1.10030})()
        return s

    def run(m5, frames, require=True):
        db = tempfile.mktemp(suffix=".db")
        st = _store.Store(sqlite_path=db)
        out: list = []

        def sender(key, kind, text):
            if not st.claim_message(key, kind, None):
                return "skipped", None
            out.append((key, text))
            return "sent", None

        try:
            notes = H.notify_confirmed(st, "EURUSD=X", snap_with(m5),
                                       datetime.now(timezone.utc), ENV.risk, send=True,
                                       sender=sender, frames=frames, require_trend=require)
            return notes, out
        finally:
            try:
                os.remove(db)
            except OSError:
                pass

    saved_min = H.MIN_BARS
    H.MIN_BARS = 60
    try:
        n_bull, s_bull = run(bull_c, _trend_frames("bull", "range"))
        n_against, s_against = run(bull_c, _trend_frames("bear", "bear"))
        n_flat, s_flat = run(bull_c, _trend_frames("range", "range"))
        n_h1, s_h1 = run(bull_c, _trend_frames("range", "bull"))
        n_bear, s_bear = run(bear_c, _trend_frames("bear", "bull"))
        n_bear_against, s_bear_against = run(bear_c, _trend_frames("range", "bull"))
        n_off, s_off = run(bull_c, _trend_frames("bear", "bear"), require=False)
    finally:
        H.MIN_BARS = saved_min

    ok = (len(s_bull) == 1 and not s_against and not s_flat and len(s_h1) == 1
          and len(s_bear) == 1 and not s_bear_against and len(s_off) == 1
          and any("проти тренду" in x for x in n_against)
          and any("проти тренду" in x for x in n_flat))
    return ok, (f"BUY у висхідному={len(s_bull)}, BUY проти={len(s_against)}, "
                f"без тренду={len(s_flat)}, BUY при H4 range/H1 bull={len(s_h1)}, "
                f"SELL у низхідному={len(s_bear)}, SELL при H1 bull={len(s_bear_against)}, "
                f"фільтр вимкнено={len(s_off)}")


def test_harmonic_delivery_without_feed_or_crash() -> tuple[bool, str]:
    """2.9.2: harmonic updates must arrive even when the feed or the first send fails.

    * advance_open with snap=None (market data down) STILL sends a pending update
      from the saved state (TP1 of a trade already marked TP1_HIT);
    * with no M5 bars an ACTIVE/TP1 trade is not advanced (in particular, no 48h
      time exit at the entry price that would fabricate a result);
    * a card that failed to send and was queued in the outbox still creates the
      tracked trade, so its TP1/CLOSED updates are not lost;
    * a card that failed BEFORE queueing leaves no trade, so the fresh pattern is
      tried again on the next scan.
    """
    import harmonic as H
    import store as _store

    candles = _zz_candles()[:81]              # Bull Bat confirmed on bar 79
    evs = H.scan_confirmed(candles)
    if not evs:
        return False, "немає події"
    ev = evs[0]
    now = datetime.now(timezone.utc)
    plan = H.trade_plan(ev, 1.10200)
    opened = datetime.fromtimestamp(ev.at + H.BAR_SEC, tz=timezone.utc)
    tr = H.new_trade("EURUSD=X", ev, plan, opened, spread_pips=1.2, entry=1.10200)
    tp = dict(tr, status="TP1_HIT", half_done=True, stop=round(1.10200, 5),
              tp1_hit_at=(opened + timedelta(minutes=5)).isoformat(),
              updated_at=(opened + timedelta(minutes=5)).isoformat())

    db = tempfile.mktemp(suffix=".db")
    store = _store.Store(sqlite_path=db)
    sent: list[tuple[str, str, str]] = []

    def sender(key, kind, text):
        if not store.claim_message(key, kind, None):
            return "skipped", None
        sent.append((key, kind, text))
        return "sent", None

    def snap_with(m5):
        s = type("Snap", (), {})()
        s.candles = {"M5": m5}
        s.quote = type("Q", (), {"mid": 1.10200})()
        return s

    def failing_sender(key, kind, text):
        # mirrors scan._send_once: claim, fail to deliver, release, queue
        if not store.claim_message(key, kind, None):
            return "skipped", None
        store.release_message(key)
        store.outbox_add(key, kind, text, None, "test: telegram down")
        return "error", "test: telegram down"

    def broken_sender(key, kind, text):
        return "error", "test: storage down"

    saved_min = H.MIN_BARS
    H.MIN_BARS = 60
    try:
        store.save_harmonic_trade(tp)
        late = opened + timedelta(hours=72)
        # (1) no snapshot at all, 72h later: TP1 still goes out, no fabricated close
        n1 = H.advance_open(store, "EURUSD=X", None, late, send=True, sender=sender)
        after1 = store.get_harmonic_trade(tr["id"])
        # (2) empty M5: still no time exit, nothing repeated
        n2 = H.advance_open(store, "EURUSD=X", snap_with([]), late + timedelta(minutes=2),
                            send=True, sender=sender)
        after2 = store.get_harmonic_trade(tr["id"])
        tp_keys = [k for k, _, _ in sent]

        # (3) card queued in the outbox -> the trade is tracked from that moment
        frames = _trend_frames("bull", "bull")
        n3 = H.notify_confirmed(store, "EURUSD=X", snap_with(candles), now, ENV.risk,
                                send=True, sender=failing_sender, frames=frames)
        tracked = H.open_trade_for(store, "EURUSD=X")
        queued = store.outbox_exists(H.alert_key("EURUSD=X", ev))

        # (4) card failed before queueing -> no trade, pattern can be retried
        db2 = tempfile.mktemp(suffix=".db")
        store2 = _store.Store(sqlite_path=db2)
        try:
            n4 = H.notify_confirmed(store2, "EURUSD=X", snap_with(candles), now, ENV.risk,
                                    send=True, sender=broken_sender, frames=frames)
            untracked = store2.list_harmonic_trades(limit=10)
        finally:
            try:
                os.remove(db2)
            except OSError:
                pass
    finally:
        H.MIN_BARS = saved_min
        try:
            os.remove(db)
        except OSError:
            pass

    ok = (len(tp_keys) == 1 and tp_keys[0] == f"harmonic-update:{tr['id']}:TP1"
          and not n2 and after1["status"] == "TP1_HIT" and after2["status"] == "TP1_HIT"
          and not after1.get("closed_at") and not after2.get("closed_at")
          and tracked is not None and tracked["id"] == tr["id"]
          and tracked["status"] == "ACTIVE" and queued
          and len(n3) == 1 and untracked == [] and len(n4) == 0)
    return ok, (f"TP1 без фіду={tp_keys}, статус={after1['status']}/{after2['status']}, "
                f"угода з черги={bool(tracked)}, без черги={len(untracked)}")


def test_harmonic_entry_window() -> tuple[bool, str]:
    """2.9.1: an ACTIVE harmonic trade pings once when the planned entry is back.

    The card is sent at confirmation with the market entry. If price first moved
    ENTRY_CHASE_PIPS away from the entry and a later closed M5 bar touched the entry
    again within ENTRY_WINDOW_HOURS, the bot sends ONE "entry open again" message
    (key harmonic-update:<id>:ENTRY), and only while the trade is still ACTIVE:
      * far then return -> entry_reopen + one ENTRY message, no repeat next scan;
      * touch without leaving first -> no ping; leave and touch on one bar -> no ping;
      * TP1 hit before the return -> no ping; return after the window -> no ping;
      * chase override (5 pips) -> a 3-pip move is not "far", no ping;
      * a closed trade never pings; the card itself mentions the entry window.
    """
    import harmonic as H
    import store as _store

    candles = _zz_candles()[:81]              # Bull Bat confirmed on bar 79 (BUY)
    evs = H.scan_confirmed(candles)
    if not evs:
        return False, "немає події"
    ev = evs[0]
    if ev.side != "BUY":
        return False, f"очікувався BUY, отримано {ev.side}"
    entry = 1.10200
    plan = H.trade_plan(ev, entry)
    stop, tp1 = plan["stop"], plan["tp1"]
    opened = datetime.fromtimestamp(ev.at + H.BAR_SEC, tz=timezone.utc)
    tr = H.new_trade("EURUSD=X", ev, plan, opened, spread_pips=1.2, entry=entry)
    t0 = tr["bar_after"]
    chase = H.ENTRY_CHASE_PIPS * H.PIP          # 2 pips

    def bar(dt, o, h, l, c, complete=True):
        return _c(t0 + dt, o, h, l, c, complete)

    # (1) far then return: price drops chase below the entry, a later bar comes back
    far = bar(0, entry - 0.0001, entry - 0.00005, entry - chase - 0.0001, entry - chase)
    back = bar(300, entry - 0.00010, entry + 0.00002, entry - 0.00012, entry - 0.00005)
    t_far = H.advance_trade(tr, [far], opened + timedelta(minutes=5))
    # replaying the far bar with the saved state must NOT count as a return
    t_far_replay = H.advance_trade(t_far, [far], opened + timedelta(minutes=8))
    t_back = H.advance_trade(t_far, [far, back], opened + timedelta(minutes=10))

    # (2) touch without leaving first -> not a return
    near = bar(0, entry - 0.00003, entry + 0.00001, entry - 0.00004, entry)
    t_near = H.advance_trade(tr, [near], opened + timedelta(minutes=5))
    # (3) leave and touch inside one bar -> not a return
    same = bar(0, entry, entry + 0.00001, entry - chase - 0.0001, entry)
    t_same = H.advance_trade(tr, [same], opened + timedelta(minutes=5))
    # (4) TP1 before the return, then back to the entry -> BE, never ENTRY
    tp_bar = bar(0, entry, tp1 + 0.0002, entry + 0.00006, entry + 0.0005)
    ret_after_tp = bar(300, entry + 0.0005, entry + 0.00008, entry - 0.00005, entry)
    t_tp = H.advance_trade(tr, [tp_bar], opened + timedelta(minutes=5))
    t_tp_be = H.advance_trade(t_tp, [tp_bar, ret_after_tp], opened + timedelta(minutes=10))
    # (5) return after the entry window -> no ping
    late_back = bar(12 * 3600, entry - 0.0001, entry + 0.00002, entry - chase - 0.0001,
                    entry - 0.00005)
    t_late = H.advance_trade(tr, [far, late_back], opened + timedelta(hours=12, minutes=5))
    # (6) chase override: 5 pips is more than the 3-pip move, so nothing is "far"
    t_chase = H.advance_trade(tr, [far, back], opened + timedelta(minutes=10), chase_pips=5.0)
    # (7) a closed trade never pings, even with entry_reopen left in its state
    stop_bar = bar(600, entry - 0.0002, entry - 0.00015, stop - 0.0002, stop - 0.0001)
    t_closed = H.advance_trade(t_back, [far, back, stop_bar], opened + timedelta(minutes=15))

    keys = lambda t: [k for k, _, _ in H.required_messages(t)]   # noqa: E731
    card = H.format_alert(ev, "EURUSD=X", ENV.risk, entry, trend_note="H4 бичачий, H1 бичачий")

    # (8) delivery through advance_open: one ENTRY message, not repeated next scan
    db = tempfile.mktemp(suffix=".db")
    store = _store.Store(sqlite_path=db)
    sent: list[tuple[str, str, str]] = []

    def sender(key, kind, text):
        if not store.claim_message(key, kind, None):
            return "skipped", None
        sent.append((key, kind, text))
        return "sent", None

    def snap_with(m5):
        s = type("Snap", (), {})()
        s.candles = {"M5": m5}
        s.quote = None
        return s

    try:
        store.save_harmonic_trade(tr)
        n1 = H.advance_open(store, "EURUSD=X", snap_with([far]),
                            opened + timedelta(minutes=5), send=True, sender=sender)
        early_sent = len(sent)
        n2 = H.advance_open(store, "EURUSD=X", snap_with([far, back]),
                            opened + timedelta(minutes=10), send=True, sender=sender)
        n3 = H.advance_open(store, "EURUSD=X", snap_with([far, back]),
                            opened + timedelta(minutes=12), send=True, sender=sender)
        saved = store.get_harmonic_trade(tr["id"])
    finally:
        try:
            os.remove(db)
        except OSError:
            pass

    entry_key = f"harmonic-update:{tr['id']}:ENTRY"
    txt = sent[0][2] if sent else ""
    ok = (t_far["entry_far"] and not t_far["entry_reopen"] and bool(t_far["entry_far_at"])
          and not t_far_replay["entry_reopen"] and t_far_replay["entry_far"]
          and t_back["entry_reopen"] and bool(t_back["entry_reopen_at"])
          and t_back["status"] == "ACTIVE" and t_back["stop"] == tr["stop"]
          and abs(t_back["stop"] - stop) < 1e-5
          and not t_near["entry_reopen"] and not t_same["entry_reopen"]
          and t_same["entry_far"]
          and t_tp["status"] == "TP1_HIT" and not t_tp["entry_reopen"]
          and keys(t_tp) == [f"harmonic-update:{tr['id']}:TP1"]
          and t_tp_be["status"] == "CLOSED" and t_tp_be["exit_kind"] == "BE"
          and entry_key not in keys(t_tp_be)
          and t_late["entry_far"] and not t_late["entry_reopen"]
          and not t_chase["entry_far"] and not t_chase["entry_reopen"]
          and t_closed["status"] == "CLOSED" and entry_key not in keys(t_closed)
          and keys(t_back) == [entry_key]
          and all(x in card for x in ("Вікно входу", "≥2 pips", "12 год"))
          and not n1 and early_sent == 0
          and len(n2) == 2 and any("вікно входу" in x for x in n2)
          and any("ENTRY" in x for x in n2) and not n3
          and len(sent) == 1 and sent[0][0] == entry_key and sent[0][1] == "harmonic_update"
          and saved["entry_reopen"] is True and saved["status"] == "ACTIVE"
          and all(x in txt for x in ("Ціна повернулась до входу 1.10200", "вікно входу",
                                     f"стоп {tr['stop']:.5f}", f"TP1 {tr['tp1']:.5f}",
                                     "−7.9 pips", "лімітка", "половину", "беззбиток")))
    return ok, (f"far={t_far['entry_far']}, reopen={t_back['entry_reopen']}, "
                f"replay={t_far_replay['entry_reopen']}, "
                f"near={t_near['entry_reopen']}, same={t_same['entry_reopen']}, "
                f"tp={t_tp['status']}, late={t_late['entry_reopen']}, "
                f"chase5={t_chase['entry_reopen']}, closed={t_closed['status']}, "
                f"sent={len(sent)}, notes={len(n2)}/{len(n3)}")


def test_ibs_daily_strategy() -> tuple[bool, str]:
    """2.9.0: IBS Nasdaq 100 daily setup - entry once a day, filters, exits, own book.

    Synthetic ^NDX: 220 rising daily bars (price above SMA200) and M5 sessions in
    New York time. Checks the rule end to end on pure functions + a temp SQLite:
      * 15:55 NY, IBS < 0.10, price > SMA200 -> exactly one card, trade saved,
        a second scan the same NY day does nothing;
      * IBS >= 0.10 -> no card; price below SMA200 -> no card;
      * next session IBS > 0.9 -> CLOSED by IBS with a positive R;
      * a dip to the stop -> SL at the stop price; 10 neutral sessions -> TIME;
        a Friday neutral session -> FRI (prop guard: flat before the weekend);
      * an open trade blocks a new entry; the /stats block is separate from ALSR.
    """
    import types as _types
    import ibs as I
    import store as _store
    from datafeed import Candle
    from markettime import NY

    def day_ts(day: str, hh: int, mm: int) -> int:
        y, m, d = (int(x) for x in day.split("-"))
        return int(datetime(y, m, d, hh, mm, tzinfo=NY).timestamp())

    def daily_bars(end_day: str, n: int = 220, step: float = 10.0, start: float = 20000.0) -> list[dict]:
        out: list[dict] = []
        d = datetime.strptime(end_day, "%Y-%m-%d")
        days: list[str] = []
        while len(days) < n:
            if d.weekday() < 5:
                days.append(d.strftime("%Y-%m-%d"))
            d -= timedelta(days=1)
        days.reverse()
        for i, ds in enumerate(days):
            c = start + i * step
            out.append({"date": ds, "o": c - 5, "h": c + 100, "l": c - 100, "c": c})
        return out

    def lin(points: list[tuple[int, float]], last: int = 77) -> list[float]:
        out = [points[0][1]] * (last + 1)
        for (i0, v0), (i1, v1) in zip(points, points[1:]):
            for i in range(i0, i1 + 1):
                out[i] = v0 + (v1 - v0) * (i - i0) / max(i1 - i0, 1)
        return out

    def m5_day(day: str, vals: list[float]) -> list:
        """One M5 session 09:30-15:55 NY (77 bars, last bar 15:50-15:55)."""
        t0 = day_ts(day, 9, 30)
        out = []
        prev = vals[0]
        for i in range(77):
            c = vals[i + 1]
            out.append(Candle(t0 + i * 300, prev, max(prev, c) + 0.5, min(prev, c) - 0.5, c, 0.0, True))
            prev = c
        return out

    def env_with(**kw):
        base = dict(enable_ibs=True, ibs_symbol="^NDX", ibs_threshold=0.10, ibs_window_min=10,
                    ibs_trend_filter=True, ibs_exit_threshold=0.90, ibs_max_hold=10,
                    ibs_stop_atr=2.0, ibs_cost_pct=0.05, ibs_close_friday=True, risk=ENV.risk)
        base.update(kw)
        return _types.SimpleNamespace(**base)

    def fresh():
        db = tempfile.mktemp(suffix=".db")
        return db, _store.Store(sqlite_path=db)

    def sender_for(st, out):
        def sender(key, kind, text):
            if not st.claim_message(key, kind, None):
                return "skipped", None
            out.append((key, text))
            return "sent", None
        return sender

    mon, tue = "2026-12-21", "2026-12-22"
    now_mon = datetime(2026, 12, 21, 20, 58, tzinfo=timezone.utc)
    now_tue = datetime(2026, 12, 22, 20, 58, tzinfo=timezone.utc)
    daily = daily_bars("2026-12-18")
    p_entry = lin([(0, 22100), (59, 22200), (77, 21960)])
    p_neutral = lin([(0, 21960), (20, 21900), (50, 22000), (77, 21950)])
    p_ibs_exit = lin([(0, 21960), (20, 21900), (77, 22050)])
    p_stop = lin([(0, 21960), (10, 21900), (30, 21400), (77, 21600)])
    m5_mon = m5_day(mon, p_entry)
    errs: list[str] = []
    banks: list[str] = []
    try:
        # A. entry once per NY day
        db, st = fresh()
        banks.append(db)
        sent: list = []
        env = env_with()
        n1 = I.maybe_entry(st, now_mon, env, send=True, sender=sender_for(st, sent), m5=m5_mon, daily=daily)
        t1 = I.open_trade_for(st, "^NDX")
        n2 = I.maybe_entry(st, now_mon, env, send=True, sender=sender_for(st, sent), m5=m5_mon, daily=daily)
        if not (len(n1) == 1 and len(sent) == 1 and sent[0][0] == f"ibs:^NDX:{mon}"):
            errs.append(f"entry: notes={len(n1)} sent={len(sent)}")
        if not (t1 and t1["status"] == "ACTIVE" and abs(t1["entry"] - 21960.0) < 0.01
                and t1["ibs"] < 0.10 and t1["stop"] < t1["entry"] and t1["risk_points"] > 0):
            errs.append(f"trade: {None if not t1 else (t1['entry'], t1['stop'], round(t1['ibs'], 3))}")
        if len(n2) != 0 or len(sent) != 1:
            errs.append(f"second call same day: notes={len(n2)} sent={len(sent)}")
        if sent and ("Nasdaq 100" not in sent[0][1] or "у ліміти й журнал ALSR не входить" not in sent[0][1]):
            errs.append("card text")

        # B. IBS exit next session
        if t1:
            m5_tue = m5_day(tue, p_ibs_exit)
            t2 = I.advance_trade(t1, m5_mon + m5_tue, now_tue)
            if not (t2["status"] == "CLOSED" and t2["exit_kind"] == "IBS"
                    and t2["hold_days"] == 1 and t2["r_result"] > 0):
                errs.append(f"ibs exit: {t2['status']} {t2['exit_kind']} {t2['r_result']}")
            # C. stop hit
            t3 = I.advance_trade(t1, m5_mon + m5_day(tue, p_stop), now_tue)
            if not (t3["status"] == "CLOSED" and t3["exit_kind"] == "SL"
                    and abs(t3["exit_price"] - t1["stop"]) < 0.01 and t3["r_result"] < -1.0):
                errs.append(f"stop: {t3['status']} {t3['exit_kind']} {t3['exit_price']} vs {t1['stop']}")
            # D. max hold TIME (close_friday off)
            days10 = ["2026-12-22", "2026-12-23", "2026-12-24", "2026-12-28", "2026-12-29",
                      "2026-12-30", "2026-12-31", "2027-01-04", "2027-01-05", "2027-01-06"]
            m5_10 = list(m5_mon)
            for d in days10:
                m5_10 += m5_day(d, p_neutral)
            t4 = I.advance_trade(t1, m5_10, datetime(2027, 1, 6, 21, 2, tzinfo=timezone.utc), close_friday=False)
            if not (t4["status"] == "CLOSED" and t4["exit_kind"] == "TIME" and t4["hold_days"] == 10):
                errs.append(f"time: {t4['status']} {t4['exit_kind']} {t4['hold_days']}")
            # E. Friday guard (prop): Tue, Wed, Thu neutral, Friday neutral -> FRI
            fri_days = ["2026-12-22", "2026-12-23", "2026-12-24", "2026-12-25"]
            m5_fri = list(m5_mon)
            for d in fri_days:
                m5_fri += m5_day(d, p_neutral)
            t5 = I.advance_trade(t1, m5_fri, datetime(2026, 12, 25, 21, 2, tzinfo=timezone.utc), close_friday=True)
            if not (t5["status"] == "CLOSED" and t5["exit_kind"] == "FRI" and t5["hold_days"] == 4):
                errs.append(f"friday: {t5['status']} {t5['exit_kind']} {t5['hold_days']}")

            # F. open trade blocks a new entry on the next day
            sent2: list = []
            n3 = I.maybe_entry(st, now_tue, env, send=True, sender=sender_for(st, sent2),
                               m5=m5_mon + m5_day(tue, p_ibs_exit), daily=daily)
            if not (len(sent2) == 0 and len(n3) == 1 and "вже є відкрита угода" in n3[0]):
                errs.append(f"blocked by open: notes={n3} sent={len(sent2)}")

            # G. stats block and close message key
            st.save_ibs_trade(t2)
            sm = I.summary(st.list_ibs_trades(limit=50))
            txt = I.format_summary(sm, [])
            keys = [k for k, _, _ in I.required_messages(t2)]
            if not (sm["closed"] == 1 and sm["wins"] == 1 and sm["total_r"] > 0
                    and "IBS Nasdaq" in txt and "окремо від ALSR" in txt
                    and keys == [f"ibs-update:{t2['id']}:CLOSED"]):
                errs.append(f"summary: {sm} keys={keys}")

        # H. no signal when IBS >= threshold
        db2, st2 = fresh()
        banks.append(db2)
        sent3: list = []
        n4 = I.maybe_entry(st2, now_mon, env, send=True, sender=sender_for(st2, sent3),
                           m5=m5_day(mon, p_neutral), daily=daily)
        n5 = I.maybe_entry(st2, now_mon, env, send=True, sender=sender_for(st2, sent3),
                           m5=m5_day(mon, p_neutral), daily=daily)
        if not (len(sent3) == 0 and len(n4) == 1 and "умова входу не виконана" in n4[0] and len(n5) == 0):
            errs.append(f"ibs>=thr: notes={n4} second={len(n5)} sent={len(sent3)}")

        # I. no signal below SMA200
        db3, st3 = fresh()
        banks.append(db3)
        sent4: list = []
        falling = daily_bars("2026-12-18", step=-10.0, start=25000.0)
        n6 = I.maybe_entry(st3, now_mon, env, send=True, sender=sender_for(st3, sent4),
                           m5=m5_mon, daily=falling)
        if not (len(sent4) == 0 and len(n6) == 1 and "фільтр тренду" in n6[0]):
            errs.append(f"below sma200: notes={n6} sent={len(sent4)}")
    finally:
        for b in banks:
            try:
                os.remove(b)
            except OSError:
                pass
    return (not errs), ("; ".join(errs) if errs else
                        "вхід раз на день, IBS/SL/TIME/FRI-виходи, фільтри, блокування, /stats окремо")


def test_multi_instrument_scaling() -> tuple[bool, str]:
    """2.9.4: the five instruments are measured in their own pips and limits.

    EUR/USD keeps its numbers (pip 0.0001, k 1). Gold is quoted in 0.1 steps, BTC,
    ETH and the Nasdaq in whole points, and their limits are widened by k exactly as
    symK does in indicators/ALSR_BOT.pine. The test pins the table and the two places
    where the wrong pip used to hurt: the cost-widened stop and zone comparison.
    """
    from types import SimpleNamespace

    from config import DataCfg, instrument, scaled_data_cfg
    from notify import _f5, _pair, _pips_text
    from scan import _same_zone
    from signals import build_signal

    table = {"EURUSD=X": (0.0001, 1.0), "GC=F": (0.1, 1.0), "BTC-USD": (1.0, 10.0),
             "ETH-USD": (1.0, 10.0), "^NDX": (1.0, 4.0), "NQ=F": (1.0, 4.0)}
    bad = {k: (instrument(k).pip, instrument(k).k) for k, v in table.items()
           if (instrument(k).pip, instrument(k).k) != v}

    base = DataCfg()
    btc = scaled_data_cfg(base, "BTC-USD")
    ndx = scaled_data_cfg(base, "^NDX")
    fx = scaled_data_cfg(base, "EURUSD=X")
    cfg_ok = (btc.min_risk_pips == 50 and btc.max_risk_pips == 350 and btc.max_spread_pips == 24
              and ndx.max_risk_pips == 140 and fx == base)

    names = {"EURUSD=X": "EUR/USD", "GC=F": "GOLD", "BTC-USD": "BTC/USD",
             "ETH-USD": "ETH/USD", "^NDX": "NAS100"}
    names_bad = {k: _pair(k) for k, v in names.items() if _pair(k) != v}
    fmt_ok = (_f5(49324.26) == "49324.26" and _f5(3646.7) == "3646.70"
              and _f5(1.0995) == "1.09950" and _pips_text(50000.0, 49900.0, 1.0) == "100.0")

    now = datetime(2026, 11, 23, 10, 0, tzinfo=UTC)
    cand = Candidate(side="BUY", setup="FVG_PULLBACK", entry_low=49990.0, entry_high=50010.0,
                     trigger=50000.0, stop=49900.0, tp1=50200.0, tp2=50300.0, tp3=None,
                     rr=2.0, risk_pips=100.0, reward_pips=200.0, expected_hold_min=60,
                     max_hold_min=240, context={}, why=[], cancel_rules=[], invalidations=[],
                     score=90, grade="A")
    snap = SimpleNamespace(quote=None, symbol="BTC-USD")
    news = news_risk([], now, 60, 15)
    sig = build_signal(cand, snap, session_info(now), Risk(), now, "BTC-USD", news)
    # cost 1.2 x k 10 x pip 1.0 = 12 points, half of it on each side of the stop.
    # BUY fills at the upper edge of the zone (50010), stop 49894 -> 116 points.
    stop_ok = abs(sig["stop"] - (49900.0 - 6.0)) < 1e-6 and abs(sig["risk_pips"] - 116.0) < 1e-6
    # two adjacent BTC zones 3 points apart are the same zone in points, not in EUR pips.
    zone_ok = _same_zone(50000.0, 50002.0, 50003.0, 50005.0, pip=1.0) and not _same_zone(
        50000.0, 50002.0, 50003.0, 50005.0, pip=0.0001)

    ok = not bad and cfg_ok and not names_bad and fmt_ok and stop_ok and zone_ok
    note = (f"таблиця={not bad}, ліміти={cfg_ok}, назви={not names_bad}, формат={fmt_ok}, "
            f"стоп BTC={sig['stop']} ({sig['risk_pips']} pips)={stop_ok}, зона={zone_ok}")
    return ok, note


TESTS = [
    ("DST offsets (London/NY)", test_dst_offsets),
    ("Europe/Warsaw display", test_warsaw_display),
    ("DST boundary hour", test_dst_boundary_hours),
    ("Market closure", test_market_closure),
    ("Session windows", test_session_windows),
    ("News blackout gate", test_news_blackout),
    ("News feed down blocks entries", test_news_feed_down_blocks),
    ("Red calendar news blocks even without keyword", test_red_calendar_news_blocks_even_without_keyword),
    ("Pending order is cancelled before red news", test_pending_order_is_cancelled_before_red_news),
    ("False wick below stop does not close", test_wick_touching_stop_does_not_close_trade),
    ("Stop confirmed by close or deep wick", test_stop_confirmed_by_close_or_deep_wick),
    ("/reopen returns a false-stop trade", test_reopen_returns_false_stop_trade_to_work),
    ("News break-even is booked as 0R", test_news_breakeven_instruction_is_booked_as_be),
    ("News close closes the journal", test_news_close_instruction_closes_the_journal),
    ("/fix corrects the last closed trade", test_fix_corrects_the_last_closed_trade),
    ("Calendar events survive storage", test_events_roundtrip_with_offset),
    ("Calendar usable gate", test_calendar_usable_gate),
    ("Entry price geometry", test_entry_price_geometry),
    ("Telegram chat binding", test_chat_binding),
    ("Calendar XML fallback", test_calendar_xml_fallback),
    ("Scan token triggers a scan only", test_scan_token_accepted),
    ("Scheduled briefings stay quiet", test_scheduled_briefings_not_spammy),
    ("Trade messages survive when briefings are off", test_trade_messages_survive_when_briefings_are_off),
    ("Telegram commands advance offset", test_command_offset_advances),
    ("Instant command replies (webhook)", test_webhook_gives_instant_replies),
    ("Stale webhook is repaired", test_stale_webhook_is_repaired),
    ("Weak session is blocked", test_weak_session_is_blocked),
    ("Blocked setups are dropped", test_blocked_setups_are_dropped),
    ("Signal symbol attribution", test_signal_symbol_attribution),
    ("Reference rate follows the pair", test_reference_rate_follows_the_pair),
    ("Scan checks each pair separately", test_scan_checks_each_pair_separately),
    ("Harmonic Bat rules and trade plan", test_harmonic_bat_rules_and_plan),
    ("Harmonic card plan: market entry, 6-pip stop floor, 1.5R TP1", test_harmonic_trade_plan),
    ("Harmonic TP ladder: TP1/TP2/TP3, partial closes, LOCK", test_harmonic_tp_ladder),
    ("Harmonic alert card is sent once", test_harmonic_alert_card_and_once),
    ("Harmonic alert waits for the closed bar", test_harmonic_alert_waits_for_closed_bar),
    ("Harmonic trade lifecycle: TP1, BE, SL, 48h, messages once", test_harmonic_trade_lifecycle),
    ("Harmonic: no new trade while one is open", test_harmonic_no_trade_inside_trade),
    ("Harmonic: pause after 2 full stops in a row", test_harmonic_pause_after_stops),
    ("Harmonic: only reliable pattern families become cards", test_harmonic_reliable_patterns),
    ("Harmonic alerts follow the higher-timeframe trend", test_harmonic_trend_filter),
    ("Harmonic entry window: one ping when the entry is available again", test_harmonic_entry_window),
    ("Harmonic updates arrive without feed or after a failed card", test_harmonic_delivery_without_feed_or_crash),
    ("IBS Nasdaq: daily entry, filters, exits, own book", test_ibs_daily_strategy),
    ("Lifecycle: SL", test_lifecycle_sl),
    ("Lifecycle: TP1", test_lifecycle_tp1),
    ("Lifecycle: ambiguous candle → SL", test_lifecycle_ambiguous_candle),
    ("Lifecycle: cancel when entry not triggered", test_lifecycle_cancel),
    ("Lifecycle: late scan still honours a touched entry", test_lifecycle_late_scan_still_fills),
    ("Setups: liquidity sweep compares against earlier bars", test_liquidity_sweep_can_ever_fire),
    ("Lifecycle: max hold expiry", test_lifecycle_expiry),
    ("Lifecycle: ignore open bar", test_lifecycle_ignores_incomplete_bar),
    ("H4 aggregation", test_h4_aggregation),
    ("Candle validation", test_candle_validation),
    ("Weekend gap tolerance", test_weekend_gap_not_flagged),
    ("Previous day = Friday on Monday", test_prev_day_skips_empty_sunday),
    ("Signal template completeness", test_signal_template),
    ("Signal stays short", test_signal_stays_short),
    ("Card names the real exit rule", test_card_never_promises_an_absent_exit_rule),
    ("Trade messages use supported tags", test_trade_messages_use_only_supported_tags),
    ("Markup error falls back to plain text", test_markup_rejection_falls_back_to_plain_text),
    ("Exhausted queue unblocks on version change", test_exhausted_queue_is_unblocked_by_a_version_change),
    ("Health admits a stale scheduler", test_health_admits_a_stale_scheduler),
    ("Ping is public and store-free", test_ping_is_public_and_never_touches_the_store),
    ("Health counts restarts", test_health_counts_restarts),
    ("Daily status arrives once a day", test_daily_status_arrives_once_a_day),
    ("Daily status greets right after install", test_daily_status_sends_once_immediately_after_install),
    ("Daily status says the day was quiet", test_daily_status_says_the_day_was_quiet),
    ("Daily status lists today's news", test_daily_status_lists_todays_news),
    ("Daily status reports a problem", test_daily_status_reports_a_problem_in_the_same_message),
    ("Daily status shows an open trade", test_daily_status_shows_an_open_trade),
    ("Daily status agrees with /health", test_daily_status_and_health_agree_on_staleness),
    ("Status shows scan age, /scan exists", test_status_reports_scan_age_and_manual_scan_exists),
    ("Internal scheduler runs without cron", test_internal_scheduler_runs_without_an_external_cron),
    ("Catch-up only on a real gap", test_catch_up_only_when_the_gap_is_real),
    ("Tests never start the scheduler", test_tests_never_start_the_scheduler_thread),
    ("Expiry books the stop, not the close", test_expiry_books_the_stop_not_the_close),
    ("Expiry in profit keeps the close", test_expiry_in_profit_keeps_the_close),
    ("Lost message is queued and retried", test_lost_message_is_queued_and_retried),
    ("Card guard sends an unsent card", test_card_guard_sends_a_card_that_never_left),
    ("Card guard leaves a queued card alone", test_card_guard_leaves_a_queued_card_alone),
    ("Card guard ignores a sent card", test_card_guard_ignores_a_sent_card),
    ("Raising send is queued, not lost", test_raising_send_is_queued_not_lost),
    ("Guard restores a missing fill", test_guard_restores_a_missing_fill_message),
    ("Guard restores a close in order", test_guard_restores_a_missing_close_in_order),
    ("Guard never moves a stop after close", test_guard_never_moves_a_stop_after_the_trade_closed),
    ("Guard sends a missing break-even", test_guard_sends_a_missing_break_even),
    ("Recovered entry is not dressed as the exit", test_recovered_entry_is_not_dressed_as_the_exit),
    ("Claim: duplicate vs failure", test_claim_distinguishes_duplicate_from_failure),
    ("No probability claims", test_no_probability_claims),
    ("Position sizing", test_position_sizing),
    ("Store dedupe and state", test_store_dedupe),
    ("Score is not a win rate", test_score_is_not_winrate),
    ("Backtest thresholds hold", test_backtest_thresholds_hold),
    ("Counter-trend is refused", test_counter_trend_is_refused),
    ("Target must be far from fill", test_target_must_be_far_from_fill),
    ("Break-even is applied", test_break_even_turns_loss_into_scratch),
    ("Trailing stop lifts and never falls", test_trailing_stop_lifts_and_never_falls),
    ("Trailing waits for its start level", test_trailing_waits_for_its_start),
    ("Trailing starts only at +2.0R", test_trail_waits_until_two_r),
    ("Trailing gap beats the spread", test_trail_min_gap_beats_spread),
    ("Targets do not close the trade", test_improvement_is_not_a_target_hit),
    ("Live rule matches the backtest", test_trailing_matches_backtest),
    ("Stop move message is actionable", test_stop_move_message_is_actionable),
    ("Stop moves are not spammy", test_stop_moves_are_not_spammy),
    ("Zero result is still a trade", test_zero_result_trade_is_still_a_trade),
    ("Loss is exactly 1R, break-even is 0R", test_loss_is_exactly_one_r),
    ("Live and backtest book the same R", test_live_and_backtest_book_the_same_result),
    ("Old signal keeps its exit plan", test_old_signal_keeps_its_own_exit_plan),
    ("Legacy signal never trails", test_legacy_signal_never_trails),
    ("Exit rule wording is unambiguous", test_exit_rule_wording_is_unambiguous),
    ("Unfilled signal is not a trade", test_unfilled_signal_is_not_a_trade),
    ("Entry wait covers real fills", test_entry_wait_covers_real_fills),
    ("Expiry uses bar time, not scan clock", test_expiry_measures_bar_time_not_scan_clock),
    ("Week close ends the trade", test_week_close_ends_the_trade),
    ("Manual close is terminal", test_manual_close_is_a_status),
    ("Expiry time matches the decision", test_expiry_time_matches_the_decision),
    ("Card says it is a limit order", test_card_says_it_is_a_limit_order),
    ("Manual fill reports real risk", test_manual_fill_reports_real_risk),
    ("Fill is announced", test_fill_is_announced),
    ("Fill and stop on one bar", test_same_bar_fill_and_stop_is_announced),
    ("Break-even is announced", test_break_even_is_announced),
    ("Cancelled setup is not reissued", test_cancelled_setup_is_not_reissued),
    ("Closed trade is not reissued in the same zone", test_closed_trade_is_not_reissued_in_same_zone),
    ("Cancelled signal keeps the daily slot", test_cancelled_signal_does_not_use_daily_limit),
    ("Settings decode on both backends", test_settings_decode_on_both_backends),
    ("Calendar backs off after a 429", test_calendar_due_backs_off_after_failure),
    ("Dashboard obeys the calendar cooldown", test_dashboard_obeys_the_calendar_cooldown),
    ("Status shows the trading limits", test_status_shows_the_trading_limits),
    ("Daily limit is three, not four", test_daily_limit_is_three_and_blocks_the_fourth),
    ("Ticker rendered as pair", test_pair_label),
    ("Obstacle lies between entry and TP1", test_obstacle_must_lie_between_entry_and_tp1),
    ("Setup waits for the M5 close", test_setup_waits_for_the_m5_close),
    ("Breakout retest uses the pre-breakout edge", test_breakout_retest_uses_the_edge_before_the_breakout),
    ("Score is a share of all rule points", test_score_is_a_share_of_all_rule_points),
    ("Multi-instrument scaling 2.9.4", test_multi_instrument_scaling),
]


def run_all() -> dict:
    results = []
    for name, fn in TESTS:
        try:
            ok, note = fn()
        except Exception as exc:  # noqa: BLE001
            ok, note = False, f"exception: {exc}"
        results.append({"name": name, "ok": bool(ok), "note": note})
    passed = sum(1 for r in results if r["ok"])
    return {
        "total": len(results),
        "passed": passed,
        "failed": len(results) - passed,
        "ok": passed == len(results),
        "results": results,
        "ran_at": datetime.now(timezone.utc).isoformat(),
    }


if __name__ == "__main__":
    report = run_all()
    for r in report["results"]:
        print(("PASS " if r["ok"] else "FAIL ") + r["name"] + " — " + r["note"])
    print(f"\n{report['passed']}/{report['total']} passed")
    raise SystemExit(0 if report["ok"] else 1)
