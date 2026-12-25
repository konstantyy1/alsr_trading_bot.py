"""Одне коротке повідомлення на день: «бот живий, ось факти».

Навіщо це існує. Правило власника було просте: у Telegram приходить тільки сетап
або новина про угоду. Воно добре працює, поки бот справді працює, і ламається в
одному випадку — коли він мовчить цілий день. Тоді тиша означає дві протилежні речі:
або на ринку не було сетапу, або сервіс спав / впав / замовк. 14 грудня власник
прожив такий день і не міг відрізнити одне від одного.

Щоденний рядок робить тишу однозначною: якщо повідомлення прийшло — система жива,
і далі вже зрозуміло, що сигналів просто не було; якщо не прийшло до обіду — щось
зламалось. Тому це не «звіт про ринок», а доказ життя з фактами, які легко звірити.

Навмисні обмеження:
  * одне повідомлення на добу, ключ `status:YYYY-MM-DD` — повторів не буде навіть
    після перезапуску;
  * без HTML-розмітки, щоб жоден тег не міг зірвати відправку;
  * якщо є проблема (старий скан, черга, помилка) — вона в тому самому
    повідомленні, а не окремою тривогою;
  * не залежить від успіху скану: викликається до нього, тому повідомлення прийде
    навіть тоді, коли ринок не завантажився.
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone

import notify
from config import ENV, SYMBOL, SYMBOLS
from markettime import WAW, day_bounds

KIND = "daily_status"
# Стан останнього надсилання, для /health і /status.
SETTING = "daily_status_at"

OPEN_STATUSES = ("ACTIVE", "TP1_HIT", "TP2_HIT")
_DAYS = ("понеділок", "вівторок", "середа", "четвер", "п’ятниця", "субота", "неділя")
_MONTHS = ("січня", "лютого", "березня", "квітня", "травня", "червня", "липня",
           "серпня", "вересня", "жовтня", "листопада", "грудня")


def _plural(n: int, one: str, few: str, many: str) -> str:
    """Українське число з іменником: 1 повідомлення, 3 повідомлення, 5 повідомлень."""
    if n % 10 == 1 and n % 100 != 11:
        return f"{n} {one}"
    if 2 <= n % 10 <= 4 and not 12 <= n % 100 <= 14:
        return f"{n} {few}"
    return f"{n} {many}"


def key_for(local_day: str, phase: str = "main") -> str:
    """Ключ одного повідомлення. Фаза дня входить у ключ навмисно.

    Перше повідомлення після заливки йде одразу, навіть якщо зараз ніч. Живий
    випадок: 2.8.12 залили о 00:28 за Варшавою, привітання пішло і зайняло слот
    15 грудня — а тоді ранкового статусу 15-го вже не було б, і власник знову
    дивився б у тишу до 16-го. Тому «привітання до години» і «звичайний статус
    після години» — різні слоти: нічне привітання не з'їдає ранкове.
    """
    return f"status:{local_day}:{phase}"


def _stale_after_min() -> int:
    """Той самий поріг, що в /health: три інтервали, але не менше 10 хв.

    Дубльовано навмисно: web імпортує scheduler, а scheduler імпортує цей модуль,
    тож звертатись до web звідси означало б цикл. Обидва місця закріплені тестом,
    який перевіряє, що вони дають однаковий вердикт на однаковому віці скану.
    """
    return max(max(int(ENV.poll_interval_min or 5), 1) * 3, 10)


def _age_minutes(state: dict, now: datetime) -> float | None:
    stamp = state.get("last_ok_at")
    if not stamp:
        return None
    try:
        parsed = datetime.fromisoformat(str(stamp).replace("Z", "+00:00"))
    except (TypeError, ValueError):
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return round((now - parsed).total_seconds() / 60.0, 1)


def _closed_r(store, start: datetime, end: datetime) -> tuple[int, float]:
    """Угоди, закриті у вікні [start, end): скільки і скільки R."""
    count, total = 0, 0.0
    try:
        rows = store.list_signals(limit=300)
    except Exception:  # noqa: BLE001 - статус не має падати через історію
        return 0, 0.0
    for s in rows:
        if s.get("status") == "CANCELLED" or s.get("r_result") is None:
            continue
        stamp = s.get("resolved_at")
        if not isinstance(stamp, str):
            continue
        try:
            ts = datetime.fromisoformat(stamp.replace("Z", "+00:00"))
        except ValueError:
            continue
        if ts.tzinfo is None:
            ts = ts.replace(tzinfo=timezone.utc)
        if start <= ts < end:
            count += 1
            total += float(s.get("r_result") or 0)
    return count, total


def _today_counts(store, now: datetime) -> dict:
    """Скільки сигналів видано сьогодні і скільки з них стали угодами."""
    import scan as scan_mod

    try:
        split = scan_mod._today_signals_split(store, now)
        traded, cancelled = len(split["traded"]), int(split["cancelled"])
    except Exception:  # noqa: BLE001
        return {"issued": 0, "traded": 0, "cancelled": 0}
    return {"issued": traded + cancelled, "traded": traded, "cancelled": cancelled}


def today_news(store, now: datetime) -> tuple[list[dict], bool]:
    """Події EUR/USD на сьогодні (high/medium) і чи календар взагалі відомий.

    Повертається саме те, що лежить у сховищі: жодних вигаданих подій. Другий
    елемент — «чи є календар узагалі»: порожній список подій сьогодні може
    означати і «справді тихо», і «календар жодного разу не завантажився». Це
    різні речі, і друге має звучати як попередження, а не як спокій.
    """
    from markettime import WAW

    start, end, _ = day_bounds(now)
    try:
        events = store.list_events(start, end)
    except Exception:  # noqa: BLE001 - статус не має падати через новини
        events = []
    rows = []
    for e in events:
        if e.get("currency") not in ("EUR", "USD"):
            continue
        if str(e.get("source", "")).startswith("Economic calendar"):
            rows.append(e)
        elif str(e.get("impact", "")).lower() in ("high", "medium"):
            rows.append(e)
    rows.sort(key=lambda e: e["time_utc"])
    try:
        week = store.list_events(start - timedelta(days=1), start + timedelta(days=7))
    except Exception:  # noqa: BLE001
        week = []
    has_calendar = any(str(e.get("source", "")).startswith("Economic calendar") for e in week)
    recent = [e for e in rows
              if str(e.get("impact", "")).lower() in ("high", "medium")]
    return recent, has_calendar


def format_news_today(events: list[dict], has_calendar: bool, limit: int = 10) -> str:
    """Ранковий список новин EUR/USD: час за Варшавою, важливість, валюта."""
    from markettime import WAW

    lines = ["Новини EUR/USD на сьогодні:"]
    if not events and not has_calendar:
        lines.append("Календар новин недоступний — новинний ризик невідомий, нові входи заблоковані.")
        return "\n".join(lines)
    if not events:
        lines.append("High/medium-impact подій у календарі немає.")
        return "\n".join(lines)
    for e in events[:limit]:
        impact = str(e.get("impact", "")).lower()
        badge = "🔴" if impact == "high" else "🟠"
        stamp = e["time_utc"].astimezone(WAW).strftime("%H:%M")
        line = f"{stamp} {badge} {e.get('title', '')} ({e.get('currency', '')})"
        if e.get("actual"):
            line += f" — факт {e['actual']}"
            if e.get("forecast"):
                line += f", прогноз {e['forecast']}"
        elif e.get("forecast"):
            line += f" — прогноз {e['forecast']}"
        lines.append(line)
    if len(events) > limit:
        lines.append(f"…і ще {len(events) - limit} подій у календарі.")
    return "\n".join(lines)


def facts(store, now: datetime | None = None) -> dict:
    """Усе, що потрібно сказати, зібране в одному місці — для повідомлення й /health."""
    now = now or datetime.now(timezone.utc)
    state = store.state()
    age = _age_minutes(state, now)
    stale_after = _stale_after_min()
    interval = max(int(ENV.poll_interval_min or 5), 1)

    try:
        pending = store.outbox_count()
    except Exception:  # noqa: BLE001
        pending = None

    try:
        active = store.list_signals(statuses=list(OPEN_STATUSES), limit=5)
    except Exception:  # noqa: BLE001
        active = []
    try:
        waiting = store.list_signals(statuses=["READY"], limit=5)
    except Exception:  # noqa: BLE001
        waiting = []

    start, end, _ = day_bounds(now)
    y_start, y_end = start - timedelta(days=1), start
    y_count, y_r = _closed_r(store, y_start, y_end)

    problems: list[str] = []
    if age is None:
        problems.append("жодного успішного скану ще не було")
    elif age > stale_after:
        problems.append(f"останній скан був {int(age)} хв тому (норма — кожні {interval} хв)")
    if pending:
        problems.append(f"у черзі {_plural(pending, 'повідомлення', 'повідомлення', 'повідомлень')}"
                        " — не дійшли до Telegram")
    if state.get("last_error"):
        problems.append(f"останній збій: {str(state['last_error'])[:120]}")

    news_today, news_calendar = today_news(store, now)
    return {
        "now": now, "age_min": age, "stale_after_min": stale_after,
        "interval_min": interval, "pending": pending,
        "active": active, "waiting": waiting,
        "today": _today_counts(store, now),
        "yesterday": {"n": y_count, "r": round(y_r, 2)},
        "news_today": news_today, "news_calendar": news_calendar,
        "problems": problems,
        "paused": bool(state.get("paused")),
    }


def format_status(f: dict) -> str:
    """Короткий текст: спершу вердикт, далі факти, які легко звірити."""
    local = f["now"].astimezone(WAW)
    day_name = f"{_DAYS[local.weekday()]}, {local.day} {_MONTHS[local.month - 1]}"
    stamp = local.strftime("%H:%M")
    head = "⚠️ Бот живий, але є проблема" if f["problems"] else "✅ Бот живий"
    lines = [f"{head} · {day_name}, {stamp}"]

    if f["problems"]:
        lines.extend(f"• {p}" for p in f["problems"])
    else:
        age = f["age_min"]
        scanned = "щойно" if age is not None and age < 2 else (
            f"{int(age)} хв тому" if age is not None else "—")
        lines.append(f"Скани кожні {f['interval_min']} хв · останній {scanned} · "
                     f"черга {f['pending'] if f['pending'] is not None else '—'}")

    today = f["today"]
    # Each scanned pair keeps its own daily allowance, so the day's total is the
    # per-pair limit times the number of pairs.
    per_pair = max(int(ENV.risk.max_signals_per_day or 3), 1)
    limit = per_pair * max(len(SYMBOLS), 1)
    per_note = f" (по {per_pair} на інструмент)" if len(SYMBOLS) > 1 else ""
    lines.append(f"Сигналів сьогодні: {today['issued']} із {limit}{per_note}"
                 + (f" (без входу {today['cancelled']})" if today["cancelled"] else ""))

    for sig in f["active"]:
        side = "🟢 BUY" if sig.get("side") == "BUY" else "🔴 SELL"
        entry = scan_entry(sig)
        pair = notify._pair(sig.get("symbol") or SYMBOL)
        lines.append(f"У роботі: {side} {pair}, вхід {entry}, стоп {notify._f5(sig.get('trail_stop') or sig.get('stop'))}")
    if f["waiting"] and not f["active"]:
        lines.append(f"Чекає входу: {len(f['waiting'])} сетап(ів) — лімітка попереду")
    if not f["active"] and not f["waiting"]:
        lines.append("Відкритих угод немає")

    y = f["yesterday"]
    lines.append("Вчора: без угод" if not y["n"]
                 else f"Вчора: {y['n']} угод, {y['r']:+.2f}R")

    if f["paused"]:
        lines.append("⏸ Сигнали призупинено командою /pause — нагадай /resume")
    # Ранковий звіт про новини — у тому самому повідомленні, не окремим: канал
    # власника має залишатися одним повідомленням на добу плюс угоди.
    lines.append("")
    lines.append(format_news_today(f.get("news_today", []), bool(f.get("news_calendar"))))
    lines.append(f"Версія {_version()}")
    return "\n".join(lines)


def scan_entry(sig: dict) -> str:
    """Ціна входу тієї угоди, яка вже відкрита."""
    from lifecycle import entry_price_of

    try:
        return notify._f5(entry_price_of(sig))
    except Exception:  # noqa: BLE001
        return "—"


def _version() -> str:
    import api

    return api.VERSION


def maybe_send(store, now: datetime | None = None, *, force: bool = False) -> bool:
    """Надіслати денний статус, якщо вже час і сьогодні ще не надсилали."""
    if not ENV.enable_daily_status:
        return False
    now = now or datetime.now(timezone.utc)
    local = now.astimezone(WAW)
    # The very first message of a new install does not wait for its hour: the owner
    # has just uploaded the version and wants proof that the thing works, not a
    # promise for tomorrow morning. Recorded once, so it never repeats.
    try:
        first_ever = store.get_setting(SETTING, None) is None
    except Exception:  # noqa: BLE001
        first_ever = False
    hour = max(int(ENV.daily_status_hour), 0)
    early = local.hour < hour
    # Before its hour there is exactly one allowed message: the very first one, as
    # proof the new version works. Every later day waits for the morning.
    if not force and early and not first_ever:
        return False
    key = key_for(local.strftime("%Y-%m-%d"), "early" if early else "main")
    try:
        if store.message_exists(key) or store.outbox_exists(key):
            return False
    except Exception as exc:  # noqa: BLE001
        try:
            store.log("warn", "status", f"Перевірка денного статусу: {exc}")
        except Exception:  # noqa: BLE001
            pass
        return False

    import scan as scan_mod

    if not scan_mod.telegram_ready(store):
        return False
    try:
        text = format_status(facts(store, now))
    except Exception as exc:  # noqa: BLE001 - краще без статусу, ніж зламаний скан
        try:
            store.log("error", "status", f"Не вдалось скласти денний статус: {exc}")
        except Exception:  # noqa: BLE001
            pass
        return False

    outcome, err = scan_mod._send_once(store, key, KIND, text, at=now)
    try:
        if outcome == "sent":
            store.set_setting(SETTING, now.isoformat())
            store.log("info", "status", "Надіслано денний статус")
        elif outcome == "error":
            store.log("warn", "status", f"Денний статус не пішов: {err}")
    except Exception:  # noqa: BLE001
        pass
    return outcome == "sent"
