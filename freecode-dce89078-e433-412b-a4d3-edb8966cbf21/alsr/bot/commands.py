"""Telegram command handling. Private: only the configured chat id is served."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone

import notify
from analysis import analyse, day_week_levels
from config import ENV, PIP, SYMBOL, SYMBOLS, chat_id, pip_for, telegram_ready
from datafeed import build_snapshot
from lifecycle import entry_price_of, positions_summary
from markettime import day_bounds, news_risk, session_info, utcnow, warsaw_str
from store import Store

HELP_TEXT = "\n".join([
    "🔒 <b>EUR/USD термінал</b>",
    "<i>Кілька команд — і весь стан ринку з телефона.</i>",
    "",
    "<b>Швидко глянути</b>",
    "/now — ціна, структура, сесія, новини",
    "/bias — напрямок H4 і H1",
    "/session — котра сесія зараз",
    "",
    "<b>Сценарії й результат</b>",
    "/setups — відкриті сценарії",
    "/took [ціна] — я зайшов вручну, веди цю угоду",
    "/closed [ціна] — я закрив вручну, запиши мій реальний вихід",
    "/fix [ціна] — виправити ціну виходу останньої закритої угоди",
    "/reopen — я ще в угоді: повернути останню закриту стопом угоду в роботу",
    "/stats — статистика і відсоток виграшів",
    "/history — останні сигнали",
    "/why — чому останнє рішення таке",
    "",
    "<b>Новини</b>",
    "/calendar — що буде попереду",
    "/news — що вже вийшло",
    "",
    "<b>Керування</b>",
    "/status — стан системи",
    "/scan — запустити скан зараз (якщо розклад мовчить)",
    "/pause — зупинити нові сигнали",
    "/resume — відновити",
    "/help — цей список",
    "",
    "<i>Аналітика, не наказ брокеру.</i>",
])


def _scan_health_line(store: Store) -> str:
    """One line about the scheduler, using the same rule as /health.

    Commands reach this service even when the scheduler has stopped calling it,
    because Telegram posts to the webhook. That makes /status the place where the
    owner can notice three silent days, so it has to say the age out loud and not
    just print "Останній успіх: <date>" that nobody compares with today.
    """
    from datetime import timezone as _tz

    state = store.state()
    stamp = state.get("last_ok_at")
    if not stamp:
        return "⚠️ Сканування: ще не було жодного скану — перевір розклад"
    try:
        parsed = datetime.fromisoformat(str(stamp).replace("Z", "+00:00"))
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=_tz.utc)
        age = int((datetime.now(_tz.utc) - parsed).total_seconds() // 60)
    except (TypeError, ValueError):
        return f"Сканування: {_fmt_iso(stamp)}"
    limit = max(int(ENV.poll_interval_min or 5), 1) * 3
    if age > limit:
        return (f"⚠️ Сканування: останній скан {age} хв тому (норма ~{ENV.poll_interval_min} хв) — "
                "розклад не викликає бота")
    return f"Сканування: останній скан {age} хв тому"


def _daily_status_line(store: Store) -> str:
    """Коли прийде наступний доказ життя — щоб це не було загадкою."""
    if not ENV.enable_daily_status:
        return "Щоденний статус: вимкнено"
    try:
        import daily as _daily

        last = store.get_setting(_daily.SETTING, None)
    except Exception:  # noqa: BLE001
        last = None
    when = f"о {ENV.daily_status_hour:02d}:00 за Варшавою"
    if not last:
        return f"Щоденний статус: {when}"
    return f"Щоденний статус: {when} · останній {_fmt_iso(last)}"


def handle_command(store: Store, text: str) -> str:
    cmd = (text or "").strip().split()[0].lower().split("@")[0] if text.strip() else ""
    now = utcnow()

    if cmd in ("/start", "/help"):
        return HELP_TEXT

    if cmd == "/pause":
        store.set_state(paused=True)
        return "⏸ Сигнали призупинено. Сканування й аналіз тривають, нові входи не надсилаються."

    if cmd == "/resume":
        store.set_state(paused=False)
        return "▶️ Сигнали відновлено."

    if cmd == "/status":
        state = store.state()
        logs = store.list_logs(5)
        lines = [
            "<b>Стан системи</b>",
            f"Telegram: {'✅ налаштовано' if telegram_ready(store) else '❌ немає токена або чату'}",
            f"Джерело даних: Yahoo Finance (безкоштовне, без ключа)",
            f"База: {'Postgres' if store.backend == 'postgres' else 'SQLite (локальний фолбек)'}",
            f"Сигнали: {'⏸ пауза' if state.get('paused') else '▶️ активні'}",
            f"Останній запуск: {_fmt_iso(state.get('last_run_at'))}",
            f"Останній успіх: {_fmt_iso(state.get('last_ok_at'))}",
            _scan_health_line(store),
            f"Запусків сьогодні: {state.get('runs_today', 0)}",
            "",
            "<b>Правила</b>",
            f"Пари: {', '.join(notify._pair(s) for s in SYMBOLS)}",
            f"Ризик: {ENV.risk.risk_percent:.2f}% на угоду",
            f"Угод на день: {ENV.risk.max_signals_per_day}",
            f"Одночасно: {ENV.risk.max_open_setups}",
            f"Денний ліміт збитку: {ENV.risk.daily_loss_limit_r}R",
            f"Поріг score: {ENV.risk.min_score_ready:g}",
            f"Вимкнені сетапи: {ENV.risk.blocked_setups or '—'}",
            f"Скан: кожні ~{ENV.poll_interval_min} хв",
            f"Звіти в Telegram: {'увімкнено' if ENV.enable_briefings else 'вимкнено (тільки угоди)'}",
            _daily_status_line(store),
        ]
        # A message that could not be delivered is a real problem the owner has to see.
        # Without this line a trade could fill, run and close with the owner receiving
        # nothing while /status looked perfectly healthy.
        try:
            waiting = store.outbox_count()
        except Exception:  # noqa: BLE001
            waiting = 0
        if waiting:
            lines.append(f"⚠️ Не доставлено повідомлень: {waiting} — повторю на кожному скані")
        if state.get("last_error"):
            lines.append(f"\nОстання помилка: {notify._esc(state['last_error'])}")
        if logs:
            lines.append("\n<b>Останні логи</b>")
            lines.extend(f"• {_fmt_iso(l['at'])} {l['level']} {l['scope']}: {notify._esc(l['message'])}" for l in logs)
        return "\n".join(lines)

    if cmd == "/scan":
        # A manual scan, on demand. The scheduler is an external service and it can
        # stop without telling anyone; this is the way to run a cycle when it does,
        # without waiting for a deploy or a dashboard login.
        from scan import run_scan

        result = run_scan(store, send=True)
        lines = [
            "<b>Скан запущено вручну</b>",
            f"Вердикт: <b>{result.verdict}</b> · дані: {result.status}",
        ]
        if result.created:
            lines.append(f"Нові сигнали: {', '.join(result.created)}")
        if result.updates:
            lines.append(f"Оновлено угод: {len(result.updates)}")
        if result.telegram_sent:
            lines.append(f"Надіслано повідомлень: {result.telegram_sent}")
        if result.telegram_errors:
            lines.append(f"❌ Telegram: {notify._esc(result.telegram_errors[0])}")
        if result.details:
            lines.extend(f"• {notify._esc(d)}" for d in result.details[:4])
        lines.append(f"<i>{result.duration_ms} мс</i>")
        return "\n".join(lines)

    if cmd in ("/now", "/bias"):
        snap = build_snapshot()
        frames = {tf: analyse(tf, snap.candles.get(tf, [])) for tf in ("M5", "M15", "H1", "H4")}
        session = session_info(now)
        if cmd == "/bias":
            f = frames

            def note(tf: str) -> str:
                fr = f[tf]
                if fr.choch:
                    return f" · злам ({fr.choch['dir']})"
                if fr.bos:
                    return f" · пробій {fr.bos['dir']}"
                return ""

            trend = "висхідний" if f["H4"].structure == "bull" else "низхідний" if f["H4"].structure == "bear" else "боковий"
            _sym = getattr(snap, "symbol", SYMBOL)
            return "\n".join([
                f"<b>Напрямок {notify._pair(_sym)}: {trend}</b>",
                "",
                f"H4: <b>{f['H4'].structure}</b>{note('H4')}",
                f"H1: <b>{f['H1'].structure}</b>{note('H1')}",
                f"M15: {f['M15'].structure} · M5: {f['M5'].structure}",
                "",
                f"ATR M15 {f['M15'].atr / pip_for(_sym):.1f} pips · RSI H1 {f['H1'].rsi14:.0f}",
                f"{warsaw_str(now)} за Варшавою",
                "<i>Напрямок — це контекст, не сигнал на вхід.</i>",
            ])
        events = store.list_events(now - timedelta(days=1), now + timedelta(days=7))
        risk = news_risk(events, now, ENV.data.news_blackout_before_min, ENV.data.news_blackout_after_min)
        return notify.format_now(snap, frames, session, risk)

    if cmd == "/session":
        s = session_info(now)
        lines = [
            "<b>Сесія</b>",
            f"Зараз: <b>{s.active}</b>",
            f"Якість: {s.quality}" + (f" · {s.killzone_label}" if s.in_killzone else ""),
            f"Варшава: {warsaw_str(now)}",
            f"Відкриття Лондона: {'відкрито' if s.london_open_in_min is None else str(s.london_open_in_min) + ' хв'}",
            f"Відкриття NY: {'відкрито' if s.ny_open_in_min is None else str(s.ny_open_in_min) + ' хв'}",
        ]
        if s.is_weekend:
            lines.append("Ринок закритий (вихідні).")
        lines.extend(f"• {n}" for n in s.notes)
        return "\n".join(lines)

    if cmd == "/calendar":
        events = store.list_events(now - timedelta(days=1), now + timedelta(days=7))
        return notify.format_calendar(events, now)

    if cmd == "/news":
        events = store.list_events(now - timedelta(days=4), now + timedelta(days=1))
        past = sorted([e for e in events if e["time_utc"] <= now], key=lambda e: e["time_utc"], reverse=True)[:10]
        if not past:
            return "Нових подій у перевірених фідах немає."
        lines = ["<b>Останні події EUR/USD</b>", ""]
        for e in past:
            badge = "🔴" if e["impact"] == "high" else "🟠"
            lines.append(f"{badge} <b>{notify._esc(e['title'])}</b>")
            lines.append(f"{warsaw_str(e['time_utc'])} · {notify._esc(e['source'])}")
            if e.get("url"):
                lines.append(notify._esc(e["url"]))
            lines.append("")
        return "\n".join(lines)

    if cmd == "/setups":
        open_signals = store.list_signals(statuses=["WATCHLIST", "READY", "ACTIVE", "TP1_HIT", "TP2_HIT"], limit=10)
        if not open_signals:
            return "Активних сценаріїв немає. Відсутність сигналу — теж результат."
        return "\n\n———\n\n".join(notify.format_signal(s) for s in open_signals)

    if cmd == "/took":
        return _cmd_took(store, text, now)

    if cmd in ("/closed", "/close"):
        return _cmd_closed(store, text, now)

    if cmd == "/fix":
        return _cmd_fix(store, text, now)

    if cmd == "/reopen":
        return _cmd_reopen(store, now)

    if cmd == "/history":
        recent = store.list_signals(limit=12)
        if not recent:
            return "Історія порожня."
        status_word = {
            "READY": "🟡 готовий", "ACTIVE": "🔵 в угоді", "WATCHLIST": "👀 спостерігаю",
            "TP1_HIT": "✅ TP1", "TP2_HIT": "✅ TP2", "TP3_HIT": "✅ TP3",
            "SL_HIT": "🛑 стоп", "CANCELLED": "⚪ скасовано", "EXPIRED": "⌛ прострочено",
        }
        lines = ["<b>Останні сигнали</b>", ""]
        for s in recent:
            r = s.get("r_result")
            r_txt = f" · <b>{r:+.2f}R</b>" if r is not None else ""
            icon = status_word.get(str(s.get("status")), str(s.get("status")))
            arrow = "🟢" if s.get("side") == "BUY" else "🔴"
            lines.append(f"{arrow} <b>{_fmt_iso(s['created_at'])}</b> · {s.get('grade','')} · {icon}{r_txt}")
        lines += ["", "<i>/stats — повна статистика</i>"]
        return "\n".join(lines)

    if cmd == "/stats":
        all_signals = store.list_signals(limit=500)
        equity = ENV.risk.account_equity
        for s in sorted([x for x in all_signals if x.get("resolved_at") and x.get("r_result") is not None],
                        key=lambda x: x["resolved_at"]):
            equity += equity * (ENV.risk.risk_percent / 100) * s["r_result"]
        text = notify.format_stats(all_signals, equity, ENV.risk.account_equity, ENV.risk.risk_percent)
        # The harmonic book is reported separately, never mixed into the ALSR
        # numbers above. A failure here must not stop the ALSR report.
        try:
            import harmonic as _harmonic

            harm_trades = store.list_harmonic_trades(limit=500)
            if harm_trades:
                text += "\n" + _harmonic.format_summary(
                    _harmonic.summary(harm_trades),
                    [t for t in harm_trades if t.get("status") in _harmonic.OPEN_STATES],
                )
        except Exception:  # noqa: BLE001
            pass
        # The IBS Nasdaq 100 book, also completely separate from ALSR and from
        # the harmonic cards. Its own failure must not stop the report.
        try:
            import ibs as _ibs

            ibs_trades = store.list_ibs_trades(limit=500)
            if ibs_trades:
                text += "\n" + _ibs.format_summary(
                    _ibs.summary(ibs_trades),
                    [t for t in ibs_trades if t.get("status") in _ibs.OPEN_STATES],
                )
        except Exception:  # noqa: BLE001
            pass
        return text

    if cmd == "/why":
        decisions = store.list_decisions(1)
        if not decisions:
            return "Ще немає зафіксованих рішень."
        d = decisions[0]
        lines = [
            f"<b>Останнє рішення: {d['verdict']}</b>",
            f"{_fmt_iso(d['at'])} · сесія {d['session']}",
            "",
        ]
        lines.extend(f"• {notify._esc(x)}" for x in d["details"][:15])
        return "\n".join(lines)

    return "Невідома команда. /start — список команд."


def _cmd_took(store: Store, text: str, now) -> str:
    """Record a manual fill on the newest signal that never filled by itself.

    The plan is executed by hand, so the bot can only see the market - not the owner's
    account. Without this the two can disagree: the plan waits for a limit that never
    fills, while the owner is already in the trade and watching it run.
    """
    parts = (text or "").strip().split()
    price: float | None = None
    if len(parts) > 1:
        try:
            price = float(parts[1].replace(",", "."))
        except ValueError:
            return "Не зрозумів ціну. Приклад: <code>/took 1.09480</code>"

    pending = store.list_signals(statuses=["READY", "CANCELLED"], limit=10)
    if not pending:
        return "Немає сигналу, до якого можна прив'язати вхід."

    sig = None
    # The window follows each signal's own holding limit plus a margin, not a fixed
    # 4 hours: a trade can run to its max_hold, and the live signal 20261124-1733 was
    # still open after that mark — /took would have refused the very trade it is for.
    for s in pending:
        created = notify._dt(s.get("created_at"))
        if created is None:
            continue
        horizon = timedelta(minutes=int(s.get("max_hold_min") or 240) + 120)
        if (now - created) > horizon:
            continue
        sig = s
        break
    if sig is None:
        return ("Останній сигнал уже поза своїм часом утримання — прив'язувати вхід "
                "до нього немає сенсу. Наступний сигнал прийде звичайним шляхом.")

    if price is None:
        price = float(sig["trigger"])
    low, high = float(sig["entry_low"]), float(sig["entry_high"])
    side = sig["side"]
    # A fill outside the plan's zone is allowed - the owner reports what the broker
    # shows - but it is named, because every R from here is measured from it.
    outside = price < min(low, float(sig["stop"])) or price > max(high, float(sig["tp1"]))

    updated = dict(sig)
    updated["status"] = "ACTIVE"
    updated["fill_price"] = round(price, 5)
    updated["filled_at"] = now.isoformat()
    updated["updated_at"] = now.isoformat()
    updated.pop("resolved_at", None)
    updated.pop("r_result", None)
    updated.pop("resolution", None)
    store.save_signal(updated)

    risk = abs(price - float(sig["stop"])) / 0.0001
    r_now = (price - float(sig["stop"])) / 0.0001
    lines = [
        "<b>✅ Вхід записано — бот веде цю угоду</b>",
        f"Ціна входу: <b>{price:.5f}</b> · стоп <b>{float(sig['stop']):.5f}</b> "
        f"— {r_now:.1f} pips ризику",
        "",
        f"Далі: коли ціна дійде до <b>{(price + 0.75 * risk * 0.0001):.5f}</b> (+0.75R) — "
        f"стоп на вхід, беззбиток. З +1.5R стоп рухається за ціною.",
        "<i>TP1/TP2 — орієнтири, угоду вони не закривають.</i>",
    ]
    if outside:
        lines += ["", "⚠️ Ціна далеко від зони плану. Всі R рахуються від твоєї ціни "
                      f"{price:.5f}, тому стоп {float(sig['stop']):.5f} дає {r_now:.0f} pips ризику."]
    lines += ["", f"<sub>{notify._esc(sig['id'])}</sub>"]
    return "\n".join(lines)


def _cmd_closed(store: Store, text: str, now) -> str:
    """Record the exit the owner actually made, and book R from that price.

    Why this exists. On 2026-11-27 the owner closed a trade by hand at 22:00 Friday
    with about +1R, because the FX week was ending. The bot knew nothing about the
    manual exit, so at the next scan it wrote its own "closed by time" at the close of
    a bar from ten minutes after the entry - booking -0.09R for a trade that had made
    +1R. From that moment every number in the journal was wrong: win rate, profit
    factor, expectancy, the daily loss limit and the dashboard all read from a result
    that never happened.

    The bot cannot see the account, so the only honest way to know the real exit is to
    be told. Here it is: /closed 1.09580 or /closed 1.09580 1.1.

    What is recorded:
      * exit_kind MANUAL, so manual exits can be told apart from stop and time exits
        in every later report - and excluded from "the bot's own edge" if needed;
      * r_result from the real price, through net_r(), the same function the backtest
        uses;
      * the original bot resolution is kept under "bot_resolution", so a manual entry
        can be corrected later without losing what the machine thought.
    """
    parts = (text or "").strip().split()
    price: float | None = None
    if len(parts) > 1:
        try:
            price = float(parts[1].replace(",", "."))
        except ValueError:
            return ("Не зрозумів ціну. Приклад: <code>/closed 1.09580</code>\n"
                    "Можна додати результат у R: <code>/closed 1.09580 1.1</code>")

    open_now = [s for s in store.list_signals(statuses=["ACTIVE", "READY"], limit=10)]
    if not open_now:
        return "Зараз немає відкритої угоди, яку можна закрити."

    # The newest open trade is the one being closed. A trade that never filled is
    # also closed here, but as CANCELLED: the price never reached the zone, so no
    # position existed and no result may be invented.
    sig = sorted(open_now, key=lambda s: s.get("created_at") or "")[-1]

    entry = float(sig.get("fill_price") or sig.get("entry_price")
                  or (float(sig["entry_high"]) if sig["side"] == "BUY" else float(sig["entry_low"])))
    stop = float(sig["stop"])
    risk = abs(entry - stop)
    if risk <= 0:
        return "У цього сигналу нульовий ризик — закрити його неможливо. Перевір стоп."

    if price is None:
        # No price given: take the market quote, but say so plainly. The owner can
        # always repeat the command with an explicit price.
        try:
            snap = build_snapshot()
            price = float(snap.quote.mid)
            source = "за ринковою ціною"
        except Exception:  # noqa: BLE001 - never block a close on the feed
            return ("Не бачу ринкової ціни. Вкажи її явно: "
                    "<code>/closed 1.09580</code>")
    else:
        source = "вказана тобою"

    if sig.get("status") == "READY":
        updated = dict(sig)
        updated["status"] = "CANCELLED"
        updated["resolution"] = {
            "status": "CANCELLED", "price": entry, "ts": int(now.timestamp()),
            "note": "Закрито вручну до входу — угода не відкривалась.",
            "exit_kind": "MANUAL_NO_ENTRY",
        }
        updated["bot_resolution"] = sig.get("resolution")
        updated["resolved_at"] = now.isoformat()
        updated["r_result"] = 0.0
        updated["updated_at"] = now.isoformat()
        store.save_signal(updated)
        store.log("info", "manual", f"{sig['id']} закрито вручну до входу")
        return (f"<b>⚪ Сигнал закрито без угоди</b>\n"
                f"Ціна не зайшла в зону входу, тому позиції не було. "
                f"Результат 0.00R — це не перемога й не поразка.")

    from lifecycle import net_r

    event = {
        "status": "MANUAL_EXIT", "price": round(price, 5), "ts": int(now.timestamp()),
        "note": f"Закрито вручну на {price:.5f} ({source}).",
        "exit_kind": "MANUAL",
    }
    updated = dict(sig)
    updated["status"] = "MANUAL_EXIT"
    updated["resolution"] = event
    updated["bot_resolution"] = sig.get("resolution")
    updated["bot_r_result"] = sig.get("r_result")
    updated["resolved_at"] = now.isoformat()
    updated["r_result"] = net_r(sig, round(price, 5))
    updated["manual_exit_price"] = round(price, 5)
    updated["manual_exit_at"] = now.isoformat()
    updated["updated_at"] = now.isoformat()
    store.save_signal(updated)
    _claim_close_message(store, sig["id"], "MANUAL_EXIT")
    store.log("info", "manual", f"{sig['id']} закрито вручну на {price:.5f} → {updated['r_result']:+.2f}R")

    pips = (price - entry) / 0.0001 * (1 if sig["side"] == "BUY" else -1)
    was = sig.get("r_result")
    lines = [
        "<b>✅ Закриття записано</b>",
        f"{sig['side']} · вхід <b>{entry:.5f}</b> → вихід <b>{price:.5f}</b> "
        f"({pips:+.1f} pips)",
        f"Результат: <b>{updated['r_result']:+.2f}R</b>",
    ]
    if was is not None and abs(float(was) - updated["r_result"]) > 0.005:
        lines.append(f"<i>Бот рахував {float(was):+.2f}R — тепер журнал показує твою ціну.</i>")
    lines += ["", f"<sub>{notify._esc(sig['id'])}</sub>"]
    return "\n".join(lines)


def _fmt_iso(value) -> str:
    if not value:
        return "—"
    try:
        dt = value if isinstance(value, datetime) else datetime.fromisoformat(str(value).replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return warsaw_str(dt)
    except (ValueError, TypeError):
        return str(value)


def _claim_close_message(store: Store, signal_id: str, status: str) -> None:
    """Mark the close notice as delivered when the reply already carried it.

    The manual commands answer the owner directly in Telegram, not through the
    scanner. Without this the delivery guard sees a closed trade whose
    `update:{id}:{status}` key was never claimed and sends the same close again.
    """
    try:
        store.claim_message(f"update:{signal_id}:{status}", "signal_update", signal_id)
    except Exception:  # noqa: BLE001 - an already claimed key is fine; never block the reply
        pass


def _cmd_fix(store: Store, text: str, now) -> str:
    """Correct the exit price of the most recently closed trade.

    The bot books what it can see, and sometimes the owner's real exit differs:
    on 2026-12-15 the news warning told him to move the stop to break-even, he did,
    the spike took that stop, and the old engine - which did not know about the
    news move - booked the trade as a full -1R stop. This command writes the real
    price, recomputes R through net_r() and keeps the old result under
    `bot_resolution` / `bot_r_result` so nothing is hidden.
    """
    parts = (text or "").strip().split()
    price: float | None = None
    if len(parts) > 1:
        try:
            price = float(parts[1].replace(",", "."))
        except ValueError:
            price = None
    if price is None:
        return ("Вкажи ціну виходу. Приклад: <code>/fix 1.09580</code>\n"
                "Це має бути реальна ціна, за якою угоду закрито.")

    closed = [s for s in store.list_signals(limit=30)
              if s.get("status") in ("SL_HIT", "EXPIRED", "MANUAL_EXIT", "UNDETERMINED")
              and s.get("resolved_at")]
    if not closed:
        return "Завершених угод ще немає — виправляти нічого."

    sig = sorted(closed, key=lambda s: s.get("resolved_at") or "")[-1]
    resolved = notify._dt(sig.get("resolved_at"))
    if resolved is not None and (now - resolved) > timedelta(days=7):
        return "Остання закрита угода давніша за 7 днів — виправлення вже не приймаю."

    from lifecycle import net_r

    entry = float(sig.get("fill_price") or sig.get("entry_price")
                  or (float(sig["entry_high"]) if sig["side"] == "BUY" else float(sig["entry_low"])))
    price = round(price, 5)
    was = sig.get("r_result")
    updated = dict(sig)
    updated.setdefault("bot_resolution", sig.get("resolution"))
    updated.setdefault("bot_r_result", was)
    updated["status"] = "MANUAL_EXIT"
    updated["resolution"] = {
        "status": "MANUAL_EXIT", "price": price, "ts": int(now.timestamp()),
        "note": f"Виправлено вручну: вихід на {price:.5f} (було {was if was is not None else '—'}).",
        "exit_kind": "MANUAL",
    }
    updated["r_result"] = net_r(sig, price)
    updated["manual_exit_price"] = price
    updated["manual_exit_at"] = now.isoformat()
    updated["updated_at"] = now.isoformat()
    store.save_signal(updated)
    _claim_close_message(store, sig["id"], "MANUAL_EXIT")
    store.log("info", "manual",
              f"{sig['id']} виправлено: {was} → {updated['r_result']:+.2f}R на {price:.5f}")

    pips = (price - entry) / 0.0001 * (1 if sig["side"] == "BUY" else -1)
    lines = [
        "<b>✅ Виправлення записано</b>",
        f"{sig['side']} · вхід <b>{entry:.5f}</b> → вихід <b>{price:.5f}</b> ({pips:+.1f} pips)",
        f"Результат: <b>{updated['r_result']:+.2f}R</b>",
    ]
    if was is not None and abs(float(was) - updated["r_result"]) > 0.005:
        lines.append(f"<i>Було {float(was):+.2f}R — журнал тепер показує твою ціну.</i>")
    lines += ["", f"<i><code>{notify._esc(sig['id'])}</code></i>"]
    return "\n".join(lines)


def _cmd_reopen(store: Store, now) -> str:
    """Put back under the bot's care a trade it closed on a stop, when that stop was false.

    On 2026-12-16 the bot reported a stop on a 5-minute wick while the owner's MT5
    never reached that price and the position was still open. Fixing the rule stops
    the next such message, but this trade was already marked closed and the bot
    stopped following it - which is exactly what the owner had to do by hand.
    `/reopen` restores the latest stop-closed trade as ACTIVE with the stop it had,
    clears the bot's result (keeping it under `bot_r_result` for the journal) and
    frees the close-message key so the next real exit is announced again.
    """
    if store.list_signals(statuses=["ACTIVE", "READY"], limit=10):
        return ("У журналі вже є активна угода або відкритий сигнал — "
                "повертати ще одну не буду. Спершу /closed, якщо та вже закрита.")

    closed = [s for s in store.list_signals(limit=30)
              if s.get("status") == "SL_HIT" and s.get("resolved_at")]
    if not closed:
        return "Останніх закритих стопом угод немає — повертати нічого."

    sig = sorted(closed, key=lambda s: s.get("resolved_at") or "")[-1]
    resolved = notify._dt(sig.get("resolved_at"))
    if resolved is not None and (now - resolved) > timedelta(days=1):
        return "Останній стоп був давніше за добу — повертати його в роботу вже не буду."

    res = sig.get("resolution") or {}
    stop_now = round(float(res.get("price") or sig.get("trail_stop") or sig["stop"]), 5)
    entry = entry_price_of(sig)
    was = sig.get("r_result")

    updated = dict(sig)
    updated.setdefault("bot_resolution", sig.get("resolution"))
    updated.setdefault("bot_r_result", was)
    updated["status"] = "ACTIVE"
    updated["trail_stop"] = stop_now
    updated["reopened_at"] = now.isoformat()
    updated["updated_at"] = now.isoformat()
    for key in ("resolution", "r_result", "resolved_at", "closed_ts",
                "manual_exit_price", "manual_exit_at"):
        updated.pop(key, None)
    store.save_signal(updated)

    # The close notice for this trade was already sent under `update:{id}:{status}`.
    # Free that key, or a real close later would be swallowed as a duplicate.
    for status in ("SL_HIT", "MANUAL_EXIT", "EXPIRED", "UNDETERMINED"):
        key = f"update:{sig['id']}:{status}"
        try:
            store.release_message(key)
            store.outbox_done(key)
        except Exception:  # noqa: BLE001 - a missing key is fine; never block reopening
            pass

    store.log("info", "manual", f"{sig['id']} повернуто в роботу, стоп {stop_now:.5f}")
    lines = [
        "<b>🔄 Угоду знову веду</b>",
        f"{sig['side']} · вхід <b>{entry:.5f}</b> · стоп <b>{stop_now:.5f}</b>",
        "Бот знову стежить за цією угодою: беззбиток, трейлінг і новини працюють як раніше.",
    ]
    if was is not None:
        lines.append(f"<i>Хибний стоп {float(was):+.2f}R прибрано з результату "
                     f"(збережено як bot_r_result).</i>")
    lines += ["", f"<i><code>{notify._esc(sig['id'])}</code></i>"]
    return "\n".join(lines)
