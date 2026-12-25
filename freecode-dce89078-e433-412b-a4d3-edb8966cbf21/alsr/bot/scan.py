"""Scan orchestration. One function does a full cycle, safely and idempotently.

Order matters: resolve what already exists first, then read news, then look for a new
setup. A new signal is stored BEFORE it is sent, so a Telegram failure can never
create a duplicate setup on the next run.
"""
from __future__ import annotations

import threading
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone

import notify
from analysis import analyse, day_week_levels
from config import ENV, PIP, SYMBOL, SYMBOLS, chat_id, pip_for, scaled_data_cfg, telegram_ready

# Smallest stop move worth a Telegram message. A fifth of the median trade risk
# (~6.8 pips), so the number follows the market instead of being a fixed pip guess.
TRAIL_NOTIFY_PIPS = 1.5

# A setup that was just cancelled is not re-issued in the same direction within this
# window and distance. Measured on the live pair 20261125-106B -> 20261125-A8E4: the
# same SELL came back 4.8 pips away and 70 minutes after the alert, 10 after the
# cancellation, right after the owner was told the first one never filled.
DUPLICATE_COOLDOWN_MIN = 120
DUPLICATE_COOLDOWN_PIPS = 8.0

# No repeated alert for the same idea right after it played out. The owner's
# complaint on 2026-12-19: stop or trailing closes were followed within minutes by
# the same FVG_PULLBACK alert, sometimes every scan. Backtested with
# tools/fvg_spam_test.py on three frozen windows (bars59, 12.12, 18.12), live slot
# accounting, spread 1.2:
#
#   rule                                   bars59      12.12       18.12
#   no rule (current)                     +30.06R     +23.46R     +22.32R
#   no repeat at all for 24h              +28.13R     +24.85R     +23.71R  (worse on bars59)
#   no repeat after a LOSING trade 24h    +30.06R     +23.46R     +22.32R  (same on all three)
#
# A blanket 24h ban looks attractive on the two recent windows but costs 1.93R on
# the 59-day reference: re-entering a zone after a WINNING close was a net plus
# (+1.61R on 18.11, +1.65R on 08.10). After a losing close the repeat only ever
# produced 0.00R or -1.00R, so that is what gets blocked for a day. Every close,
# win or loss, also gets a short pause so the next scan cannot re-send the same
# setup in the same zone immediately - the exact "spam" the owner described.
SAME_ZONE_INSTANT_MIN = 8
SAME_ZONE_LOSS_COOLDOWN_MIN = 24 * 60
SAME_ZONE_PIPS = 4.0
SAME_ZONE_OVERLAP = 0.5

# How often the free weekly calendar may be READ, and how long to wait after it
# refuses. The host rate-limits by IP (HTTP 429) and blocks whole ranges, so the
# second number matters more than the first: backing off after a failure is what
# stops a failed fetch from becoming a failed fetch on every scan.
CALENDAR_REFRESH_MIN = 30
CALENDAR_FAIL_BACKOFF_MIN = 90

# How old the newest stored release may get before the calendar counts as stale.
# The feed publishes one week ahead, so a gap this size means the week has ended
# and nothing replaced it - the point where entry blocking becomes inevitable.
CALENDAR_STALE_DAYS = 10
from datafeed import Quality, Snapshot, build_snapshot
from lifecycle import OPEN_STATUSES, apply, entry_price_of, evaluate_signal
from markettime import day_bounds, news_risk, session_info, utcnow
from signals import build_signal, evaluate
from store import Store


@dataclass
class ScanResult:
    at: datetime
    verdict: str = "NO_TRADE"
    status: str = "UNKNOWN"
    details: list[str] = field(default_factory=list)
    created: list[str] = field(default_factory=list)
    updates: list[str] = field(default_factory=list)
    telegram_sent: int = 0
    telegram_skipped: int = 0
    telegram_errors: list[str] = field(default_factory=list)
    duration_ms: int = 0


_RUN_LOCK = threading.Lock()
# Set while a cycle is executing, so a second trigger (internal scheduler, external
# cron, a manual /scan) can see that work is already under way.
_RUNNING = threading.Event()


def is_running() -> bool:
    """True while a scan cycle is in progress in this process."""
    return _RUNNING.is_set()


def snapshot_frames(snap: Snapshot) -> dict:
    return {tf: analyse(tf, snap.candles.get(tf, [])) for tf in ("M5", "M15", "H1", "H4")}


def _send_once(store: Store, key: str, kind: str, text: str, signal_id: str | None = None,
               at: datetime | None = None) -> tuple[str, str | None]:
    """Return ('sent'|'skipped'|'error', message).

    A storage failure while claiming the key must not end the scan. It used to be
    indistinguishable from "already sent"; now that claim_message raises, it is caught
    here, logged and reported as an error so the owner sees it in /status and the
    dashboard instead of wondering why a trade produced no messages.
    """
    try:
        claimed = store.claim_message(key, kind, signal_id)
    except Exception as exc:  # noqa: BLE001
        store.log("error", "telegram", f"Не вдалось зарезервувати повідомлення {kind}: {exc}")
        return "error", f"сховище повідомлень: {exc}"
    if not claimed:
        return "skipped", None
    try:
        ok, err = notify.send(ENV.telegram_token, chat_id(store), text)
    except Exception as exc:  # noqa: BLE001
        # A raise is a failed send, not a reason to abandon the cycle. Before this,
        # an exception here escaped to run_scan's handler AFTER the claim row had been
        # written, so the message was never queued and every later scan read the claim
        # as "already sent" - the card was lost with no trace beyond one error line.
        ok, err = False, f"помилка відправки: {exc}"
    if not ok:
        try:
            store.release_message(key)
        except Exception:  # noqa: BLE001 - a broken store must not hide the send error
            pass
        # Queue it. The status is already saved, so a lost message is never retried by
        # the lifecycle - the trade simply goes silent from here on.
        try:
            store.outbox_add(key, kind, text, signal_id, err)
        except Exception:  # noqa: BLE001
            pass
        return "error", err
    store.set_setting("last_message_at", (at or utcnow()).isoformat())
    return "sent", None


def _flush_outbox(store: Store, result: "ScanResult", limit: int = 5) -> None:
    """Retry messages that failed to send on an earlier scan.

    Order matters: these are updates about trades that are already open, so they are
    flushed BEFORE a new signal is issued, otherwise the owner can hear about a fresh
    setup while the fill of the previous one is still unsent.
    """
    if not telegram_ready(store):
        return
    # A message can spend its whole attempt budget against a defect that is fixed in
    # the next release. On a version change, hand every queued message a fresh budget,
    # otherwise the fix silently never reaches it and /health shows a pending count
    # that cannot go down.
    try:
        from api import VERSION as _running
        if store.state().get("outbox_version") != _running:
            reset = store.outbox_reset_attempts()
            store.set_state(outbox_version=_running)
            if reset:
                store.log("info", "telegram", f"Нова версія {_running}: {reset} повідомлень у черзі отримали нові спроби")
    except Exception as exc:  # noqa: BLE001
        store.log("warn", "telegram", f"Не вдалось скинути лічильник спроб черги: {exc}")
    try:
        pending = store.outbox_take(limit=limit)
    except Exception as exc:  # noqa: BLE001
        store.log("warn", "telegram", f"Черга повідомлень недоступна: {exc}")
        return
    for item in pending:
        try:
            ok, err = notify.send(ENV.telegram_token, chat_id(store), item["text"])
        except Exception as exc:  # noqa: BLE001
            # One undeliverable queued message must not abort the whole cycle: the
            # cycle still has to manage open trades, and a raise here would skip them.
            ok, err = False, f"помилка відправки: {exc}"
        if ok:
            store.outbox_done(item["key"])
            result.telegram_sent += 1
            continue
        store.outbox_fail(item["key"], err or "невідома помилка")
        result.telegram_errors.append(err or "невідома помилка Telegram")
    if pending:
        store.log("info", "telegram", f"Повторна відправка: {len(pending)} повідомлень")


# Delivery keys. A message is claimed under one of these strings when it is first
# attempted, so the guard below must use exactly the same ones or it would resend
# everything on every scan.
CARD_KEY = "signal:{sid}:READY"
FILL_KEY = "fill:{sid}"
TRAIL_KEY = "trail:{sid}:{stop}"
CLOSE_KEY = "update:{sid}:{status}"

# How far back the guard looks. Long enough to survive an overnight gap, short enough
# that a trade from before this guard existed is not announced again days later.
MESSAGE_GUARD_HOURS = 24
MESSAGE_GUARD_LIMIT = 6

# Statuses that end a trade and therefore need a closing message. CANCELLED is absent
# on purpose: a setup the price never reached is history, and announcing it after the
# fact would tell the owner about an order the bot already abandoned.
CLOSED_STATUSES = ("SL_HIT", "EXPIRED", "MANUAL_EXIT", "UNDETERMINED",
                   "TP1_HIT", "TP2_HIT", "TP3_HIT")


def _required_messages(sig: dict) -> list[tuple[str, str]]:
    """Every message this signal's state says must exist, in the order to read them.

    The bot used to decide what to send from the *event of this scan* only: a fill was
    announced when the fill was detected, a break-even when the stop crossed the level,
    a close when the trade ended. That is fine while every scan succeeds, and it fails
    in exactly the two ways the owner has now seen live:

      * a scan that never ran. On a free instance the process is asleep between
        requests, so a whole bar can pass unseen. The event is never re-derived from
        the saved state, so the message is never sent - not late, never;
      * a scan that ran but could not deliver. Before 2.8.9 the claim was written
        first, so a raised error left the message marked as sent while Telegram had
        never seen it.

    A signal carries everything needed to say what should have been announced: the
    card while it is waiting, `filled_at` for the entry, `trail_stop` for the stop
    moves, and `resolution` for the end. Deriving the list from that state instead of
    from the event makes a missed message recoverable instead of lost.
    """
    sid = str(sig.get("id") or "")
    status = str(sig.get("status") or "")
    if not sid:
        return []
    out: list[tuple[str, str]] = []

    # The card is only right while the entry is still ahead: it describes a limit order
    # and names the minute the limit expires. Re-sending it for a trade that already
    # filled would tell the owner to wait for an entry he is already in, with an expiry
    # in the past. The fill note below carries the same numbers that matter - entry,
    # stop, risk, break-even, trailing and the first target.
    if status == "READY":
        out.append((CARD_KEY.format(sid=sid), notify.format_signal(sig)))

    if sig.get("filled_at"):
        # The message is about the moment the position appeared, so it is built from
        # the trade as it was then: the original stop, no result yet, no resolution.
        # A closed trade still carries SL_HIT and its r_result, and without this reset
        # the recovered entry notice arrived headed "🛑 стоп · Результат: -1.00R" -
        # the exit wearing the entry's clothes. Order matters too: _ensure_messages
        # sends the entry before the exit, so the owner reads what happened, in order.
        opened = {**sig, "status": "ACTIVE", "trail_stop": sig.get("stop"),
                  "r_result": None, "resolution": None}
        out.append((FILL_KEY.format(sid=sid),
                    notify.format_update(opened, notify.fill_note(opened))))

    # Stop moves are only actionable while the trade is open. Replaying "move your
    # stop" after it closed would ask for something that no longer exists.
    if status == "ACTIVE" and sig.get("trail_stop") is not None:
        stop_now = float(sig["trail_stop"])
        original = float(sig["stop"])
        _pip = pip_for(sig.get("symbol"))
        if abs(stop_now - original) / _pip >= 0.05:
            entry = entry_price_of(sig)
            is_be = abs(stop_now - entry) / _pip < 0.05
            kind = "BE" if is_be else "TRAIL"
            out.append((
                TRAIL_KEY.format(sid=sid, stop=stop_now),
                notify.format_update({**sig, "status": "ACTIVE"},
                                     notify.stop_note(sig, stop_now, kind),
                                     label="➖ беззбиток" if is_be else "📈 трейлінг стопу"),
            ))

    if status in CLOSED_STATUSES:
        note = str((sig.get("resolution") or {}).get("note") or "")
        out.append((CLOSE_KEY.format(sid=sid, status=status),
                    notify.format_update(sig, note)))

    return out


def _ensure_messages(store: Store, result: "ScanResult", *,
                     limit: int = MESSAGE_GUARD_LIMIT,
                     hours: int = MESSAGE_GUARD_HOURS) -> None:
    """Send any message a recent signal needs but never had confirmed.

    Runs at the start of every cycle, right after the retry queue. Three states per
    message, one right answer each:

      * claim in ``messages`` -> already delivered, never repeat it;
      * row in ``outbox``     -> already queued, the flush owns it, do not send twice;
      * neither               -> the gap this exists for: send it now.

    Signals are handled oldest first, because that is the order the owner needs them:
    a trade that filled an hour ago and closed before he was told is repaired by
    sending the entry, then the exit - not the other way round.
    """
    if not telegram_ready(store):
        return
    cutoff = datetime.now(timezone.utc) - timedelta(hours=hours)
    recent: list[tuple[datetime, dict]] = []
    try:
        stored = store.list_signals(limit=60)
    except Exception as exc:  # noqa: BLE001 - a broken store must not end the scan
        store.log("warn", "telegram", f"Перевірка доставки недоступна: {exc}")
        return
    for sig in stored:
        stamp = _ts(sig.get("updated_at")) or _ts(sig.get("created_at"))
        if stamp is None or stamp < cutoff:
            continue
        recent.append((stamp, sig))
    recent.sort(key=lambda pair: pair[0])

    sent = 0
    for _, sig in recent:
        sid = str(sig.get("id") or "")
        for key, text in _required_messages(sig):
            try:
                if store.message_exists(key) or store.outbox_exists(key):
                    continue
            except Exception as exc:  # noqa: BLE001
                store.log("warn", "telegram", f"Перевірка доставки {sid}: {exc}")
                break
            outcome, err = _send_once(store, key, "signal_update", text, sid)
            _tally(result, outcome, err)
            if outcome == "sent":
                sent += 1
                store.log("info", "telegram",
                          f"Непідтверджене повідомлення {key} — надіслано зараз")
                result.details.append(
                    f"Відновлено повідомлення {sid}: {key.split(':')[0]}.")
            if sent >= limit:
                return


def _ts(value) -> datetime | None:
    """Parse a stored timestamp, or None when it is missing or unreadable."""
    if not value:
        return None
    try:
        stamp = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except (ValueError, TypeError):
        return None
    return stamp.replace(tzinfo=timezone.utc) if stamp.tzinfo is None else stamp


def calendar_due(store: Store, now: datetime) -> bool:
    """Should the free calendar be READ on this scan?

    The cooldown has to count ATTEMPTS, not successes.

    This used to store `calendar_fetched_at` only when the request succeeded. When
    the feed answered 429 - which it does, by IP, after too many reads - the stamp
    was never written, so the next scan saw "no fresh fetch" and called the host
    again. Every scan therefore hammered the host that was already throttling us,
    and the harder it throttled the more often we asked: a loop that could only end
    with the calendar permanently blocked and every new entry refused. Live
    evidence on 2026-11-30: 266 scans in a day and "Недоступні фіди: Economic
    calendar" every few minutes at a 2-minute scan interval.

    So an attempt is stamped whatever the outcome, and a failure backs off for
    CALENDAR_FAIL_BACKOFF_MIN instead of CALENDAR_REFRESH_MIN. That is the
    difference between asking twice an hour and thirty times an hour when
    something is wrong.
    """
    failed_at = _ts(store.get_setting("calendar_failed_at", None))
    if failed_at and (now - failed_at) < timedelta(minutes=CALENDAR_FAIL_BACKOFF_MIN):
        return False
    attempt = _ts(store.get_setting("calendar_attempt_at", None)) \
        or _ts(store.get_setting("calendar_fetched_at", None))
    if attempt and (now - attempt) < timedelta(minutes=CALENDAR_REFRESH_MIN):
        return False
    return True


def calendar_usable(calendar_ok: bool | None, stored_events: list[dict], news_enabled: bool) -> bool:
    """Can release risk be judged from what we have?

    A successful fetch that happens to contain no EUR/USD releases is a valid
    answer. A failed fetch is only acceptable if earlier cycles already stored a
    calendar. Anything else means "unknown", and unknown must block new entries.
    """
    if not news_enabled:
        return True
    if calendar_ok is True:
        return True
    return bool([e for e in stored_events if str(e.get("source", "")).startswith("Economic calendar")])


def _today_signals(store: Store, now: datetime) -> list[dict]:
    """Signals created today that actually became a trade.

    A signal the price never reached is not a trade and must not use up the daily
    allowance. Live proof on 2026-11-25: 20261125-106B was cancelled at 09:20 with
    "входу не було", and the bot then blocked the rest of the day with "Денний ліміт
    сигналів 2 вичерпано" - after exactly one real trade. Half the limit was spent on
    a setup that never opened.
    """
    return _today_signals_split(store, now)["traded"]


def _today_signals_split(store: Store, now: datetime) -> dict:
    """Today's traded signals, plus how many setups the price never reached.

    One pass, two answers: the daily limit needs the traded list, the evening summary
    also needs the count of setups that expired unfilled so a quiet day does not look
    like an empty one.
    """
    start, end, _ = day_bounds(now)
    traded: list[dict] = []
    cancelled = 0
    for s in store.list_signals(limit=300):
        created = s.get("created_at")
        ts = datetime.fromisoformat(created.replace("Z", "+00:00")) if isinstance(created, str) else created
        if not (ts and start <= ts.astimezone(timezone.utc) < end):
            continue
        if _never_filled(s):
            cancelled += 1
        else:
            traded.append(s)
    return {"traded": traded, "cancelled": cancelled}


def _never_filled(s: dict) -> bool:
    """True when the price never reached the zone, so no position ever existed.

    Recognises both the current `exit_kind: NO_ENTRY` and the older wording that
    predates it, because signals stored by 2.7.0 and earlier carry only the sentence.
    A setup cancelled ahead of red news (`exit_kind: NEWS`) never filled either and
    must not spend one of the day's three trade slots.
    """
    res = s.get("resolution") or {}
    if s.get("status") != "CANCELLED":
        return False
    return (str(res.get("exit_kind")) in ("NO_ENTRY", "NEWS")
            or "Вхід не активовано" in str(res.get("note") or ""))


def _news_breakeven(store: Store, sig: dict, now: datetime) -> dict:
    """Record that the stop now sits at the entry because of an upcoming release.

    Returns the updated signal. Idempotent: a signal already carrying `news_be_at`
    is returned unchanged, so the replay and the message key stay stable.
    """
    if sig.get("news_be_at"):
        return sig
    updated = {**sig, "news_be_at": now.isoformat(),
               "trail_stop": round(entry_price_of(sig), 5),
               "updated_at": now.isoformat()}
    store.save_signal(updated)
    return updated


def _news_close(store: Store, sig: dict, price: float, ahead: dict, now: datetime) -> dict:
    """Book the exit the bot just instructed before a top-tier release.

    The bot is analytics-only: the owner executes by hand. When it says "close
    before the release", the journal has to follow that instruction at the market
    price seen now; otherwise a minute later it would report a stop on a trade the
    owner had already closed, or keep a position the plan no longer holds.
    """
    px = round(float(price), 5)
    note = (f"Закрито перед релізом «{ahead['title']}» ({ahead['currency']}) — "
            f"правило новин вимагає вийти заздалегідь. Вихід записано за ринковою "
            f"ціною {px:.5f}. Якщо твоя ціна інша — /fix <ціна>.")
    event = {"status": "MANUAL_EXIT", "price": px,
             "ts": int(now.timestamp()), "note": note,
             "exit_kind": "NEWS_CLOSE"}
    updated = apply(sig, event, now)
    updated["news_closed_at"] = now.isoformat()
    store.save_signal(updated)
    return updated


def _cancel_ready_for_news(store: Store, risk, now: datetime, result: ScanResult,
                           send: bool) -> None:
    """Withdraw a limit order still waiting when the news gate closes.

    New entries are blocked around red news, but a READY setup created before the
    blackout could still fill during the release. The card already promises
    "high-impact новина до входу" cancels the scenario; this is the code that
    actually keeps that promise. The signal never became a trade, so it is saved as
    CANCELLED with exit_kind NEWS and does not consume a daily trade slot.
    """
    if risk.level not in ("BLOCKED", "UNKNOWN"):
        return
    try:
        ready = store.list_signals(statuses=["READY"], limit=10)
    except Exception as exc:  # noqa: BLE001
        store.log("warn", "news", f"Не вдалось перевірити READY перед новинами: {exc}")
        return
    if not ready:
        return
    note = f"Скасовано до входу: {risk.reason}"
    for sig in ready:
        event = {
            "status": "CANCELLED",
            "price": sig["trigger"],
            "ts": int(now.timestamp()),
            "note": note,
            "exit_kind": "NEWS",
        }
        updated = apply(sig, event, now)
        store.save_signal(updated)
        result.updates.append(sig["id"])
        result.details.append(f"Скасовано до входу {sig['id']}: {risk.reason}")
        if send and telegram_ready(store):
            outcome, err = _send_once(
                store,
                f"update:{sig['id']}:CANCELLED",
                "signal_update",
                notify.format_update(updated, note),
                sig["id"],
                at=now,
            )
            _tally(result, outcome, err)
        store.log("info", "lifecycle", f"{sig['id']} → CANCELLED (news: {risk.reason})")


def run_scan(store: Store, *, send: bool = True) -> ScanResult:
    now = utcnow()
    result = ScanResult(at=now)
    started = datetime.now(timezone.utc)

    with _RUN_LOCK:
        _RUNNING.set()
        try:
            # Market data, one snapshot per scanned pair. A feed failure on one pair
            # must not stop the other pair from being advanced and scanned.
            symbols = list(SYMBOLS)
            snaps: dict[str, Snapshot | None] = {}
            for symbol in symbols:
                try:
                    snaps[symbol] = build_snapshot(symbol=symbol)
                except Exception as exc:  # noqa: BLE001
                    store.log("warn", "scan", f"{symbol}: дані не зібрано — {exc}")
                    snaps[symbol] = None
            snap = snaps.get(symbols[0])
            if snap is None:
                snap = Snapshot(quote=None, candles={},
                                quality=Quality(ok=False, status="DATA UNAVAILABLE",
                                                notes=["дані не зібрано"]),
                                validator=None, generated_at=now)
            result.status = snap.quality.status
            frames = snapshot_frames(snap)
            session = session_info(now)
            _, _, day_key = day_bounds(now)

            state = store.state()
            runs_today = state.get("runs_today", 0) + 1 if state.get("runs_day") == day_key else 1
            store.set_state(last_run_at=now.isoformat(), runs_day=day_key, runs_today=runs_today)

            # 0) Anything Telegram refused last time goes out first, so an open
            # trade's update is never behind a brand-new signal.
            if send:
                _flush_outbox(store, result)
                # Then the other direction: a message that was never delivered at all,
                # not even queued - a scan that never ran, or a crash between saving
                # the state and sending. The flush cannot see those, because nothing
                # ever queued them.
                _ensure_messages(store, result)

            # 1) Advance existing signals with real closed candles of their own pair.
            for symbol in symbols:
                _advance_symbol(store, symbol, snaps.get(symbol), now, result, send)

            # 1b) Harmonic & Chart Patterns on M5 (EUR/USD): closed-bar confirmed
            # patterns only. Runs on the snapshot the ALSR scan already loaded; its
            # own failure must never break the ALSR cycle.
            #
            # 2.8.28: the first tracked harmonic trade is advanced BEFORE any new card
            # is considered. While it is open (ACTIVE or TP1_HIT) no new harmonic card
            # is sent on that pair - one trade at a time, like ALSR - and the updates
            # (TP1, close) come from the saved state, so a missed scan does not lose them.
            harm_symbol = next((s for s in symbols if s.upper() == ENV.harmonic_symbol), None)
            if harm_symbol and ENV.enable_harmonic:
                try:
                    import harmonic as _harmonic

                    # advance_open also runs when the snapshot is missing: TP1/CLOSED
                    # texts come from the saved trade state and must go out even if
                    # the market feed is down. Only a new card needs live bars.
                    harm_snap = snaps.get(harm_symbol)
                    harm_send = send and telegram_ready(store)
                    harm_sender = lambda key, kind, text: _send_once(store, key, kind, text, at=now)
                    result.details.extend(_harmonic.advance_open(
                        store, harm_symbol, harm_snap, now,
                        send=harm_send, sender=harm_sender,
                        chase_pips=ENV.harmonic_chase_pips,
                        window_hours=ENV.harmonic_entry_window_hours))
                    if harm_snap is not None:
                        notes = _harmonic.notify_confirmed(
                            store, harm_symbol, harm_snap, now, ENV.risk,
                            send=harm_send,
                            sender=harm_sender,
                            frames=snapshot_frames(harm_snap),
                            trend_tfs=ENV.harmonic_trend_tfs.split(","),
                            require_trend=ENV.harmonic_trend,
                            open_trade=_harmonic.open_trade_for(store, harm_symbol),
                            patterns=ENV.harmonic_patterns.split(","),
                        )
                        result.details.extend(notes)
                except Exception as exc:  # noqa: BLE001
                    store.log("warn", "harmonic", f"помилка: {exc}")

            # 1c) IBS Nasdaq 100 (^NDX): a daily swing setup with its own book.
            # It fetches ^NDX itself (M5 only while a trade is open, daily only
            # inside the 15:55 NY window), spends no ALSR slot and its failure
            # must never break the ALSR cycle.
            if ENV.enable_ibs:
                try:
                    import ibs as _ibs

                    ibs_send = send and telegram_ready(store)
                    ibs_sender = lambda key, kind, text: _send_once(store, key, kind, text, at=now)
                    result.details.extend(_ibs.advance_open(
                        store, now, send=ibs_send, sender=ibs_sender))
                    result.details.extend(_ibs.maybe_entry(
                        store, now, ENV, send=ibs_send, sender=ibs_sender))
                except Exception as exc:  # noqa: BLE001
                    store.log("warn", "ibs", f"помилка: {exc}")

            # 2) News + calendar.
            events: list[dict] = []
            # Whether the release calendar could actually be read this cycle. Starts
            # as "unknown" so a crash inside the block can never look like success.
            calendar_ok: bool | None = None
            if ENV.enable_news:
                try:
                    from newsfeed import fetch_calendar, fetch_news

                    # The free calendar host rate-limits hard (HTTP 429). Events are
                    # weekly, so re-reading them every cycle is both wasteful and
                    # risky: calendar_due() decides when one read is allowed.
                    cal: list[dict] = []
                    cal_status = None
                    have_cal = [
                        e for e in store.list_events(now - timedelta(days=1), now + timedelta(days=7))
                        if str(e.get("source", "")).startswith("Economic calendar")
                    ]
                    # Read at most every CALENDAR_REFRESH_MIN, and back off after a
                    # refusal. The decision lives in calendar_due() so it can be
                    # tested without a network: the defect it replaces was invisible
                    # until the feed started refusing every scan.
                    #
                    # The skip applies even with NO stored calendar. Otherwise the
                    # back-off only worked while a cached week still existed, and a
                    # first-run 429 would be retried on every single scan - exactly
                    # the loop this is meant to stop.
                    if not calendar_due(store, now):
                        cal = have_cal
                        calendar_ok = bool(have_cal) if have_cal else None
                    else:
                        cal, cal_status = fetch_calendar()
                        store.set_setting("calendar_attempt_at", now.isoformat())
                        if cal_status.ok:
                            store.set_setting("calendar_fetched_at", now.isoformat())
                            store.set_setting("calendar_failed_at", None)
                            # A successful empty answer is a valid "no releases this
                            # week"; only a failed request means we cannot judge risk.
                            calendar_ok = True
                        else:
                            # Keep using what we already stored rather than dropping it.
                            store.set_setting("calendar_failed_at", now.isoformat())
                            cal = have_cal
                            calendar_ok = bool(have_cal)

                    press, press_statuses = fetch_news()
                    store.save_events(cal + press)
                    events = cal + press
                    failed = [s for s in [cal_status, *press_statuses] if s is not None and not s.ok]
                    if failed:
                        store.log("warn", "news", f"Недоступні фіди: {', '.join(s.source for s in failed)}")

                    # A stale calendar is the dangerous case, and it used to pass in
                    # silence: the feed could be unreachable for days while the stored
                    # week quietly aged out, and the only trace was a warn line nobody
                    # reads. Say it once, in words that name the consequence, so the
                    # owner knows his entries are about to be refused and why.
                    if have_cal:
                        newest = max((e["time_utc"] for e in have_cal
                                      if e.get("time_utc")), default=None)
                        if newest and (now - newest) > timedelta(days=CALENDAR_STALE_DAYS):
                            store.log("warn", "news",
                                      f"Календар застарів: остання подія {newest:%d.%m}. "
                                      f"Нові входи блокуються, поки фід не відновиться.")
                except Exception as exc:  # noqa: BLE001
                    store.log("warn", "news", f"Помилка новин: {exc}")

            window_start = now - timedelta(days=1)
            window_end = now + timedelta(days=7)
            stored_events = store.list_events(window_start, window_end) or events
            # "Feed unreachable" is not the same as "no releases this week". Entries
            # are blocked only when the request failed and nothing was cached before.
            usable = calendar_usable(calendar_ok, stored_events, ENV.enable_news)
            risk = news_risk(
                stored_events,
                now,
                ENV.data.news_blackout_before_min,
                ENV.data.news_blackout_after_min,
                feed_ok=usable,
            )
            if not usable:
                store.log("warn", "news", "Календар недоступний — нові входи заблоковано до відновлення фіду.")

            # 2a) A pending limit order must not stay in the market through the
            # blackout: the new-entry gate cannot stop a READY signal created before
            # it opened, but the scenario itself is cancelled before the release.
            _cancel_ready_for_news(store, risk, now, result, send)

            # 2b) A release due while a position is still open.
            #
            # New entries are already blocked around high-impact events, but an open
            # trade was never warned about them: the trade was entered before the
            # blackout began, and then a spike could take the stop out while it was
            # already in profit. This is the one warning that can save a good trade,
            # so it runs on every cycle, not only when a new signal is considered.
            #
            # Deduplicated per trade, release and action, so the same release produces
            # at most one "move to break-even" and one "close" notice.
            open_now_news = store.list_signals(statuses=list(OPEN_STATUSES), limit=10)
            can_send_news = bool(send and telegram_ready(store))
            if open_now_news:
                for sig in open_now_news:
                    if sig.get("status") not in ("READY", "ACTIVE", "TP1_HIT", "TP2_HIT"):
                        continue
                    # Only a live position: READY means the limit has not filled, so
                    # there is nothing to protect yet.
                    if sig.get("status") == "READY":
                        continue
                    try:
                        ahead = notify.news_ahead_for_trade(
                            sig, stored_events, now,
                            ENV.data.news_close_before_min,
                            ENV.data.news_blackout_after_min,
                        )
                    except Exception as exc:  # noqa: BLE001
                        store.log("warn", "news", f"news-ahead {sig.get('id')}: {exc}")
                        continue
                    if not ahead or ahead["action"] == "none":
                        continue
                    sid = sig.get("id")
                    action = ahead["action"]

                    # The instruction has to change the recorded trade, not only the
                    # text in Telegram. Otherwise the bot says "move the stop to
                    # break-even", the owner does it, the market touches entry - and
                    # the bot later books that as a full -1R "stop". Seen live on
                    # 2026-12-15 after the PPI warning.
                    if action == "breakeven" and sig.get("status") == "ACTIVE":
                        if sig.get("news_be_at"):
                            continue
                        updated = _news_breakeven(store, sig, now)
                        be_price = updated["trail_stop"]
                        result.updates.append(sid)
                        if can_send_news:
                            # Same key the regular break-even message uses, so the
                            # stop-move guard cannot send a second copy of it.
                            key = TRAIL_KEY.format(sid=sid, stop=be_price)
                            outcome, err = _send_once(
                                store, key, "signal_update",
                                notify.format_update(
                                    updated, notify.news_ahead_note(updated, ahead),
                                    label="⚠️ новини"),
                                sid, at=now,
                            )
                            _tally(result, outcome, err)
                        store.log("info", "news",
                                  f"{sid}: стоп переведено в беззбиток перед «{ahead['title']}»")
                        continue

                    if action == "close" and sig.get("status") == "ACTIVE":
                        if sig.get("news_closed_at"):
                            continue
                        px = None
                        try:
                            sig_snap = snaps.get(_sig_symbol(sig, symbols[0]))
                            if sig_snap is not None and sig_snap.quote is not None:
                                px = round(float(sig_snap.quote.mid), 5)
                        except Exception:  # noqa: BLE001
                            px = None
                        if px is not None:
                            updated = _news_close(store, sig, px, ahead, now)
                            note = updated["resolution"]["note"]
                            result.updates.append(sid)
                            if can_send_news:
                                key = CLOSE_KEY.format(sid=sid, status="MANUAL_EXIT")
                                outcome, err = _send_once(
                                    store, key, "signal_update",
                                    notify.format_update(updated, note), sid, at=now,
                                )
                                _tally(result, outcome, err)
                            store.log("info", "news",
                                      f"{sid}: закрито перед «{ahead['title']}» на {px:.5f}")
                            continue

                    if not can_send_news:
                        continue
                    key = (f"newsahead:{sid}:"
                           f"{int(ahead['at'].timestamp())}:{action}")
                    outcome, err = _send_once(
                        store, key, "signal_update",
                        notify.format_update(sig, notify.news_ahead_note(sig, ahead),
                                             label="⚠️ новини"),
                        sid,
                    )
                    _tally(result, outcome, err)

            # 3) Decide, and 4) emit a new signal - per pair, each with its own daily
            # counters, so N pairs keep the same per-pair limits as a single-pair bot.
            levels = day_week_levels(snap.candles.get("H1", []), int(now.timestamp()))
            verdicts: list[str] = []
            for symbol in symbols:
                sym_snap = snaps.get(symbol)
                if sym_snap is None:
                    verdicts.append("BLOCKED")
                    continue
                verdicts.append(_scan_symbol(store, symbol, sym_snap, session, risk, now,
                                             result, send, multi=len(symbols) > 1))
            if len(symbols) > 1 and "SIGNAL" in verdicts:
                result.verdict = "SIGNAL"
            else:
                result.verdict = verdicts[0] if verdicts else "NO_TRADE"

            # 5) Scheduled messages, then commands. Both are idempotent: each
            # notification is claimed by a date key and each command by update id.
            if send and telegram_ready(store):
                _scheduled_briefings(store, snap, frames, session, risk, stored_events, now, result, levels,
                                     decision={"verdict": result.verdict, "details": result.details})
                _release_pending_commands(store, result)

            store.set_state(last_ok_at=now.isoformat(), last_error=None)
            result.duration_ms = int((datetime.now(timezone.utc) - started).total_seconds() * 1000)
            return result

        except Exception as exc:  # noqa: BLE001
            store.log("error", "scan", str(exc))
            store.set_state(last_error=str(exc))
            result.verdict = "BLOCKED"
            result.details = [f"Помилка сканування: {exc}"]
            result.duration_ms = int((datetime.now(timezone.utc) - started).total_seconds() * 1000)
            return result
        finally:
            _RUNNING.clear()


def _sig_symbol(sig: dict, default: str | None = None) -> str:
    """Ticker a stored signal belongs to. Rows written before SYMBOLS existed carry
    the single SYMBOL; a row without one is attributed to the primary pair."""
    return str(sig.get("symbol") or default or SYMBOL).upper()


def _advance_symbol(store: Store, symbol: str, snap: Snapshot | None, now: datetime,
                    result: ScanResult, send: bool) -> None:
    """Advance every open signal of one pair with that pair's own closed candles."""
    if snap is None:
        return
    open_signals = [s for s in store.list_signals(statuses=list(OPEN_STATUSES), limit=40)
                    if _sig_symbol(s, symbol) == symbol]
    for sig in open_signals:
        state_now = evaluate_signal(sig, snap.candles.get("M5", []), now,
                                    m15=snap.candles.get("M15"),
                                    h1=snap.candles.get("H1"))
        event = state_now["event"]
        if event is None:
            _advance_open(sig, state_now, store, now, result, send)
            continue
        updated = apply(sig, event, now)
        updated["trail_stop"] = round(event["price"], 5)
        updated["best_r"] = round(state_now["best_r"], 2)
        store.save_signal(updated)
        result.updates.append(updated["id"])
        if send and telegram_ready(store):
            # A close that happened on the same bar as the fill must still say the
            # trade was opened: otherwise the owner gets "стоп" for a position he was
            # never told existed. Two messages, fill first.
            filled = state_now.get("filled")
            if filled and sig.get("status") == "READY":
                opened = {**sig,
                          "status": "ACTIVE",
                          "filled_at": datetime.fromtimestamp(
                              filled["ts"], tz=timezone.utc).isoformat(),
                          "trail_stop": round(filled["price"], 5),
                          "updated_at": now.isoformat()}
                outcome, err = _send_once(
                    store, f"fill:{sig['id']}", "signal_update",
                    notify.format_update(opened, notify.fill_note(opened)), sig["id"],
                )
                _tally(result, outcome, err)
            outcome, err = _send_once(
                store,
                f"update:{updated['id']}:{updated['status']}",
                "signal_update",
                notify.format_update(updated, event["note"]),
                updated["id"],
            )
            _tally(result, outcome, err)
        store.log("info", "lifecycle", f"{updated['id']} → {updated['status']} ({event['note']})")


def _scan_symbol(store: Store, symbol: str, snap: Snapshot, session, risk, now: datetime,
                 result: ScanResult, send: bool, multi: bool = False) -> str:
    """Decide for one pair and emit its signal. Returns that pair's verdict.

    The daily counters (open setups, signals today, realised R today) and the
    duplicate check are filtered to this pair, so each pair keeps the limits it had
    as a single-pair bot: GBP/USD at 1.25 is not in the same price zone as EUR/USD at
    1.16, and a GBP/USD setup must not spend a EUR/USD slot.
    """
    frames = snapshot_frames(snap)
    prefix = f"{notify._pair(symbol)}: " if multi else ""
    todays = [s for s in _today_signals(store, now) if _sig_symbol(s, symbol) == symbol]
    daily_r = sum((s.get("r_result") or 0) for s in todays if s.get("resolved_at"))
    levels = day_week_levels(snap.candles.get("H1", []), int(now.timestamp()))
    open_now = [s for s in store.list_signals(statuses=["READY", "ACTIVE", "TP1_HIT", "TP2_HIT"], limit=20)
                if _sig_symbol(s, symbol) == symbol]

    decision = evaluate(
        snap, frames, levels, session, risk,
        open_count=len(open_now),
        signals_today=len(todays),
        daily_r=daily_r,
        risk=ENV.risk,
        data_cfg=scaled_data_cfg(ENV.data, symbol),
    )
    # Keep what was already reported this cycle - a delivered card, a drained queue -
    # instead of overwriting it with the decision's own notes.
    result.details = list(result.details) + [prefix + d for d in decision.details]

    log_details = ([f"Пара: {notify._pair(symbol)}"] + list(decision.details)) if multi else decision.details
    store.log_decision({
        "at": now,
        "verdict": decision.verdict,
        "session": session.active,
        "details": log_details[:25],
    })

    if decision.verdict == "SIGNAL" and decision.candidate and ENV.enable_signals:
        if store.state().get("paused"):
            result.details.append(prefix + "Сигнали призупинено командою /pause.")
        else:
            # A cancelled setup is not "open", so it is passed separately: without it
            # the bot re-issued the same idea minutes after telling the owner it was
            # off (106B -> A8E4 on 2026-11-25). Only this pair's history counts.
            recent = [s for s in store.list_signals(limit=60 * max(len(SYMBOLS), 1))
                      if _sig_symbol(s, symbol) == symbol]
            dupe = _duplicate(decision.candidate, open_now, recent, now, pip=pip_for(symbol))
            if dupe:
                result.details.append(prefix + dupe)
            else:
                sig = build_signal(decision.candidate, snap, session, ENV.risk, now, symbol, risk)
                store.save_signal(sig)          # persist BEFORE sending
                result.created.append(sig["id"])
                if send and telegram_ready(store):
                    # Same key the delivery guard checks: one constant, so the sender
                    # and the checker can never drift apart.
                    outcome, err = _send_once(store, CARD_KEY.format(sid=sig["id"]),
                                              "signal_new", notify.format_signal(sig), sig["id"])
                    _tally(result, outcome, err)
                store.log("info", "signal", f"Створено {sig['id']} {sig['side']} {sig['grade']} score={sig['score']}")
    return decision.verdict


def _quiet_for_minutes(store: Store, minutes: int, now: datetime | None = None) -> bool:
    """True when no outgoing message was recorded within the last `minutes`."""
    from datetime import timezone as _tz

    last = store.get_setting("last_message_at", None)
    if not last:
        return True
    try:
        ts = datetime.fromisoformat(str(last).replace("Z", "+00:00"))
    except ValueError:
        return True
    if ts.tzinfo is None:
        ts = ts.replace(tzinfo=_tz.utc)
    return ((now or utcnow()) - ts).total_seconds() >= minutes * 60


def _release_pending_commands(store: Store, result: ScanResult) -> None:
    """Answer Telegram commands left in the bot's queue.

    Render runs without a webhook, so nothing pushes updates to us: the bot would
    stay silent on /status and /now forever. Every scan drains the queue instead,
    which makes commands work with the same five-minute scheduler. The offset is
    stored so a command is never answered twice.
    """
    token = ENV.telegram_token
    target = chat_id(store)
    if not token or not target:
        return

    url, err = notify.webhook_state(token)
    if err is None and url:
        # A webhook is registered: Telegram delivers to it and getUpdates is closed.
        return

    offset = store.get_setting("telegram_offset", None)
    ok, updates, next_offset, perr = notify.poll_updates(token, offset)
    if not ok:
        store.log("warn", "telegram", f"getUpdates: {perr}")
        return

    from commands import handle_command

    for update in updates:
        message = update.get("message") or update.get("edited_message") or {}
        chat = str((message.get("chat") or {}).get("id", ""))
        text = (message.get("text") or "").strip()
        if not text:
            continue
        if chat != target:
            store.log("warn", "telegram", f"Відхилено команду з чужого чату {chat}")
            continue
        try:
            reply = handle_command(store, text)
        except Exception as exc:  # noqa: BLE001
            reply = f"Помилка обробки команди: {notify._esc(exc)}"
        outcome, serr = _send_once(store, f"cmd:{update.get('update_id')}", "command", reply)
        _tally(result, outcome, serr)

    if next_offset and next_offset != offset:
        store.set_setting("telegram_offset", next_offset)


def _scheduled_briefings(store: Store, snap: Snapshot, frames: dict, session, risk,
                          events: list[dict], now: datetime, result: ScanResult,
                          levels=None, decision: dict | None = None) -> None:
    """Morning brief, evening summary, and a heartbeat when nothing else was sent.

    All three already had formatters but nothing ever called them, so the terminal
    could be silent for a whole day. They are keyed by date, so each is sent once.

    OFF BY DEFAULT (ENABLE_BRIEFINGS). The owner asked for a channel where every
    message is a setup or news about one, so this whole family of scheduled reports
    is silenced unless that variable is set to true. The code is untouched and the
    formatters still exist - one variable brings all of it back.
    """
    if not ENV.enable_briefings:
        return

    from markettime import WAW

    local = now.astimezone(WAW)
    day_key = local.strftime("%Y-%m-%d")
    sent_any = bool(result.created or result.updates)

    # Morning brief belongs to the morning only: an evening "morning brief" would be
    # both confusing and a duplicate of the daily summary.
    if store.state().get("brief_sent") != day_key and 6 <= local.hour < 11:
        text = notify.format_brief(snap, frames, session, risk, events, "Ранковий огляд EUR/USD", levels=levels)
        outcome, err = _send_once(store, f"brief:{day_key}", "brief", text, at=now)
        _tally(result, outcome, err)
        if outcome == "sent":
            store.set_state(brief_sent=day_key)
            sent_any = True

    if store.state().get("daily_sent") != day_key and local.hour >= 21:
        from api import stats_payload

        stats = stats_payload(store)
        todays_all = _today_signals_split(store, now)
        text = notify.format_daily(
            day_key,
            todays_all["traded"],
            stats["equity"]["now"],
            ENV.risk.account_equity,
            ENV.risk.risk_percent,
            cancelled=todays_all["cancelled"],
        )
        outcome, err = _send_once(store, f"daily:{day_key}", "daily", text, at=now)
        _tally(result, outcome, err)
        if outcome == "sent":
            store.set_state(daily_sent=day_key)
            sent_any = True

    if not sent_any:
        # One report per hour, on the hour, plus the three session opens. The hourly
        # check-in replaced the old three-a-day silent check-ins: the owner asked to
        # see the pair's state every hour, and separate session notes on top of that
        # would just repeat the same numbers twice inside one hour.
        block = None
        label = ""
        if local.minute < ENV.poll_interval_min:
            block, label = f"{day_key}-{local.hour:02d}", "Годинний звіт"
        elif local.hour == 8 and local.minute < 20:
            block, label = f"{day_key}-0800-open", "London відкривається"
        elif local.hour == 13 and local.minute < 20:
            block, label = f"{day_key}-1300-open", "NY / overlap початок"

        quiet = _quiet_for_minutes(store, 40, now)
        if block and quiet and store.state().get("heartbeat_sent") != block:
            if label == "Годинний звіт":
                from api import stats_payload

                open_now = store.list_signals(statuses=list(OPEN_STATUSES), limit=10)
                last_dec = store.list_decisions(1)
                text = notify.format_hourly(
                    snap, frames, session, risk, events,
                    open_signals=open_now,
                    stats=stats_payload(store),
                    decision=last_dec[0] if last_dec else decision,
                    now=now,
                    next_scan_min=ENV.poll_interval_min,
                    scan_health="дані свіжі" if snap.quality.status == "VERIFIED" else snap.quality.status,
                )
            else:
                # Pass the open positions in: the label says "немає сигналів", which
                # reads as "nothing is happening", while a trade may be running and
                # needing its stop moved.
                text = notify.format_brief(
                    snap, frames, session, risk, events,
                    f"{label} — сигналів немає", levels=levels,
                    open_signals=store.list_signals(statuses=list(OPEN_STATUSES), limit=5),
                )
            outcome, err = _send_once(store, f"beat:{block}", "heartbeat", text, at=now)
            _tally(result, outcome, err)
            if outcome == "sent":
                store.set_state(heartbeat_sent=block)
                sent_any = True


def _duplicate(candidate, open_signals: list[dict],
               recent_signals: list[dict] | None = None,
               now: datetime | None = None, pip: float = PIP) -> str | None:
    """Why this setup must not become a new signal, or None when it is fresh.

    Two separate checks, because they catch different mistakes:

    * An open setup in the same direction within 5 pips is the same trade twice.
    * A *cancelled* setup is the case that actually happened: 20261125-106B (SELL
      1.09433) expired at 09:20 because price never came back, and ten minutes later
      the bot issued 20261125-A8E4 (SELL 1.09385) - the same idea, 4.8 pips away,
      right after telling the owner the first one was off. Re-issuing it looks like a
      contradiction and doubles the risk on one market move, so a cancelled setup is
      given a cooldown before the same direction may speak again.
    """
    for s in open_signals:
        if s.get("side") != candidate.side:
            continue
        if abs(float(s["trigger"]) - candidate.trigger) / pip < 5:
            return "схожий сценарій уже відкритий — повтор не надсилаємо"

    if not recent_signals or now is None:
        return None
    for s in recent_signals:
        if s.get("side") != candidate.side:
            continue
        if str(s.get("status")) != "CANCELLED":
            continue
        if abs(float(s["trigger"]) - candidate.trigger) / pip >= DUPLICATE_COOLDOWN_PIPS:
            continue
        created = s.get("created_at")
        try:
            since = datetime.fromisoformat(str(created).replace("Z", "+00:00"))
        except (TypeError, ValueError):
            continue
        if since.tzinfo is None:
            since = since.replace(tzinfo=timezone.utc)
        if (now - since) < timedelta(minutes=DUPLICATE_COOLDOWN_MIN):
            return (f"той самий сетап щойно скасовано ({s.get('id')}) — "
                    f"чекаємо {DUPLICATE_COOLDOWN_MIN} хв, щоб не видавати його вдруге")

    # The same idea after it already played out. Only a setup that closed as a real
    # trade counts: a cancelled setup is handled above with its shorter window.
    for s in recent_signals:
        if s.get("side") != candidate.side or s.get("setup") != candidate.setup:
            continue
        if str(s.get("status")) not in CLOSED_STATUSES:
            continue
        closed = _ts(s.get("resolved_at")) or _ts(s.get("updated_at")) or _ts(s.get("created_at"))
        if closed is None or now < closed:
            continue
        age_min = (now - closed).total_seconds() / 60.0
        try:
            r_result = float(s.get("r_result") or 0.0)
        except (TypeError, ValueError):
            r_result = 0.0
        if age_min < SAME_ZONE_INSTANT_MIN:
            pass
        elif r_result < 0 and age_min < SAME_ZONE_LOSS_COOLDOWN_MIN:
            pass
        else:
            continue
        try:
            lo, hi = float(s["entry_low"]), float(s["entry_high"])
        except (KeyError, TypeError, ValueError):
            continue
        if not _same_zone(candidate.entry_low, candidate.entry_high, lo, hi, pip):
            continue
        if r_result < 0:
            return (f"той самий сетап {s.get('setup')} {s.get('side')} уже закрито "
                    f"збитком ({s.get('status')}, {s.get('id')}) у цій зоні — повторно не "
                    f"видаємо {SAME_ZONE_LOSS_COOLDOWN_MIN // 60} год, щоб не входити двічі "
                    f"в одну й ту саму ідею")
        return (f"той самий сетап {s.get('setup')} {s.get('side')} щойно закрито "
                f"({s.get('id')}) у цій зоні — пауза {SAME_ZONE_INSTANT_MIN} хв, "
                f"щоб не слати повтор одразу після закриття")
    return None


def _same_zone(alo: float, ahi: float, blo: float, bhi: float, pip: float = PIP) -> bool:
    """Чи це та сама зона входу: перекриття хоча б половини меншої або центри близько."""
    try:
        alo, ahi, blo, bhi = float(alo), float(ahi), float(blo), float(bhi)
    except (TypeError, ValueError):
        return False
    width = min(ahi - alo, bhi - blo)
    overlap = min(ahi, bhi) - max(alo, blo)
    if width > 0 and overlap / width >= SAME_ZONE_OVERLAP:
        return True
    return abs((alo + ahi) / 2 - (blo + bhi) / 2) / pip <= SAME_ZONE_PIPS


def _advance_open(sig: dict, state_now: dict, store: Store, now: datetime,
                  result: ScanResult, send: bool) -> None:
    """An open signal that has not closed: record the fill, and keep the stop current.

    Three things were missing here, and all three were visible on live trades:

    1. The fill was never saved. A trade whose stop had not yet moved stayed at
       "READY" forever - the dashboard said "готовий" while the position was open -
       and Telegram never announced "вхід виконано" (signal 20261125-A8E4).
    2. Break-even was silent. The stop jumped to entry at +0.75R and nothing was sent,
       so the owner had to move it by hand without being told (same signal: the stop
       went 1.09463 -> 1.09385 and no message arrived).
    3. The trailing message carried a raw status code and no plan, because it passed
       only "resolution" while format_update reads "status".
    """
    patch: dict = {}
    stop_now = round(state_now["stop"], 5)
    if state_now["moved"] and sig.get("trail_stop") != stop_now:
        patch["trail_stop"] = stop_now
    best = round(state_now["best_r"], 2)
    if sig.get("best_r") != best:
        patch["best_r"] = best

    filled = state_now.get("filled")
    is_new_fill = bool(filled) and sig.get("status") == "READY"

    if is_new_fill:
        patch["status"] = "ACTIVE"
        patch["filled_at"] = datetime.fromtimestamp(filled["ts"], tz=timezone.utc).isoformat()
    if not patch:
        return
    patch["updated_at"] = now.isoformat()
    updated = {**sig, **patch}
    store.save_signal(updated)
    result.updates.append(sig["id"])

    if not (send and telegram_ready(store)):
        return

    if is_new_fill:
        # The one message the owner acts on before anything else: the trade exists.
        # It shows the stop the trade was opened with, not one already moved on the
        # same bar - the card would read "стоп 1.09385" while the text says "Стоп
        # 1.09463", which is two different numbers for one trade.
        outcome, err = _send_once(
            store, f"fill:{sig['id']}", "signal_update",
            notify.format_update({**updated, "trail_stop": updated["stop"]},
                                 notify.fill_note(updated)),
            sig["id"],
        )
        _tally(result, outcome, err)
        # No early return: a fast move can fill the trade and reach break-even inside
        # the same scan. Returning here swallowed the break-even instruction - the
        # stop was saved at entry and the owner was never told to move it.
        # The guard that used to sit here tested patch and then fell through to the
        # line that dereferences patch["trail_stop"], so it protected nothing. The
        # real guard is below, before the step is measured.
    old_stop = sig.get("trail_stop") or sig["stop"]
    # A trade that is open and whose best_r moved, but whose stop has not moved yet,
    # reaches here without a trail_stop key. Reading it directly raised KeyError
    # inside run_scan, which aborts the whole cycle: the hourly report, news refresh
    # and every later signal in the same scan were silently lost. A bar that merely
    # sets a new high without reaching the next stop level is the most common bar
    # there is, so this happened constantly.
    if "trail_stop" not in patch:
        return
    step_pips = abs(patch["trail_stop"] - float(old_stop)) / pip_for(sig.get("symbol"))
    # Break-even is the exception to the distance filter: the owner must move the
    # stop even if the step looks small, because the trade stops losing money there.
    kind = state_now["kind"]
    if step_pips < TRAIL_NOTIFY_PIPS and kind != "BE":
        return
    outcome, err = _send_once(
        store,
        f"trail:{sig['id']}:{patch['trail_stop']}",
        "signal_update",
        notify.format_update(
            {**updated, "status": "ACTIVE"},
            notify.stop_note(updated, patch["trail_stop"], kind),
            # The headline must name the action, not repeat "вхід виконано": the trade
            # is still open, and saying the entry just happened on a +4R trailing
            # message is wrong twice over.
            label="➖ беззбиток" if kind == "BE" else "📈 трейлінг стопу",
        ),
        sig["id"],
    )
    _tally(result, outcome, err)


def _tally(result: ScanResult, outcome: str, err: str | None) -> None:
    if outcome == "sent":
        result.telegram_sent += 1
    elif outcome == "skipped":
        result.telegram_skipped += 1
    else:
        result.telegram_errors.append(err or "невідома помилка Telegram")
