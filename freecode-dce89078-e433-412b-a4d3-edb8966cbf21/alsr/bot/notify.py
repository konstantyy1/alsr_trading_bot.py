"""Telegram formatting and delivery.

Every outgoing message is deduplicated by a stable key (signal id + state), so the
bot can never repeat the same notice. Delivery is restricted to one chat id.
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone

import html as html_module
import re as _re
import urllib.error
import urllib.parse
import urllib.request
import json as _json

from markettime import WAW, warsaw_clock, warsaw_str
from config import SYMBOL, pip_for, pip_of

API = "https://api.telegram.org"
MAX_LEN = 3900


def _esc(text) -> str:
    return str(text).replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


def _f5(v) -> str:
    """Price with as many decimals as its magnitude needs (2.9.4).

    EUR/USD 1.09373 keeps its 5 decimals; gold 3646.70, BTC 49324.26 and Nasdaq
    28003.51 are whole-point markets, and five decimals there were noise.
    """
    try:
        x = float(v)
    except (TypeError, ValueError):
        return "—"
    ax = abs(x)
    if ax >= 100:
        return f"{x:.2f}"
    if ax >= 10:
        return f"{x:.3f}"
    if ax >= 1:
        return f"{x:.5f}"
    return f"{x:.6f}"


def _g(v, default: str = "—") -> str:
    """Short number for a rule description: 1.0 -> "1", 0.75 -> "0.75"."""
    try:
        return f"{float(v):g}"
    except (TypeError, ValueError):
        return default


def send(token: str, chat_id: str, text: str, *, disable_preview: bool = True) -> tuple[bool, str | None]:
    """Deliver one message, with a plain-text fallback that cannot be lost to markup.

    Telegram rejects the whole message with 400 "can't parse entities" if a single
    tag is unsupported - a <sub> line did exactly that on 2026-12-03, so every update
    about an open trade failed while signals (which had no such tag) arrived normally.
    Rejecting the message is right; losing it is not. On a parse error the same text is
    resent without parse_mode, with the tags stripped, so the owner still learns that
    his stop moved even if the formatting had to go.
    """
    if not token or not chat_id:
        return False, "Telegram не налаштовано"
    if len(text) > MAX_LEN:
        text = text[: MAX_LEN - 20] + "\n…"

    def post(body: str, html: bool) -> tuple[bool, str | None, int | None]:
        payload = _json.dumps({
            "chat_id": chat_id,
            "text": body,
            **({"parse_mode": "HTML"} if html else {}),
            "disable_web_page_preview": disable_preview,
        }).encode()
        req = urllib.request.Request(
            f"{API}/bot{token}/sendMessage",
            data=payload,
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        try:
            with urllib.request.urlopen(req, timeout=20) as res:
                data = _json.loads(res.read().decode())
            if not data.get("ok"):
                return False, str(data.get("description", "Telegram error")), None
            return True, None, None
        except urllib.error.HTTPError as exc:
            code = exc.code
            try:
                body_json = _json.loads(exc.read().decode())
                return False, str(body_json.get("description", f"HTTP {code}")), code
            except Exception:  # noqa: BLE001
                return False, f"HTTP {code}", code
        except Exception as exc:  # noqa: BLE001
            return False, str(exc), None

    ok, err, code = post(text, True)
    if ok:
        return True, None
    # 400 from a markup problem: retry once as plain text rather than drop the message.
    if code == 400 and "entit" in str(err or "").lower():
        plain = _strip_tags(text)
        ok2, err2, _ = post(plain, False)
        if ok2:
            return True, None
        return False, f"{err} (і без розмітки: {err2})"
    return False, err


_TAG_RE = _re.compile(r"</?[a-zA-Z][a-zA-Z0-9-]*(?:\s[^<>]*)?>")


def _strip_tags(text: str) -> str:
    """Remove HTML tags and unescape entities, for the plain-text fallback."""
    return html_module.unescape(_TAG_RE.sub("", text))


def api_get(token: str, method: str, timeout: int = 15, query: dict | None = None) -> tuple[bool, dict, str | None]:
    """Call a read-only Bot API method. Never logs or echoes the token."""
    if not token:
        return False, {}, "токен не заданий"
    url = f"{API}/bot{token}/{method}"
    if query:
        url += "?" + urllib.parse.urlencode({k: v for k, v in query.items() if v is not None})
    try:
        with urllib.request.urlopen(url, timeout=timeout) as res:
            data = _json.loads(res.read().decode())
    except urllib.error.HTTPError as exc:
        try:
            body = _json.loads(exc.read().decode())
            return False, body, str(body.get("description", f"HTTP {exc.code}"))
        except Exception:  # noqa: BLE001
            return False, {}, f"HTTP {exc.code}"
    except Exception as exc:  # noqa: BLE001
        return False, {}, str(exc)
    return bool(data.get("ok")), data, None if data.get("ok") else str(data.get("description"))


def get_me(token: str) -> tuple[bool, dict, str | None]:
    ok, data, err = api_get(token, "getMe")
    return ok, (data.get("result") or {}), err


def discover_chats(token: str) -> tuple[bool, list[dict], str | None, bool]:
    """List chats that messaged the bot while no webhook was set.

    Returns (ok, chats, error, webhook_blocking). Telegram only returns updates to
    getUpdates when no webhook is registered, so the flag tells the user what to do.
    """
    ok, info, _ = api_get(token, "getWebhookInfo")
    webhook_url = ((info.get("result") or {}).get("url") or "") if ok else ""

    ok, data, err = api_get(token, "getUpdates")
    if not ok:
        return False, [], err, bool(webhook_url)

    chats: dict[str, dict] = {}
    for update in data.get("result") or []:
        msg = update.get("message") or update.get("edited_message") or update.get("channel_post") or {}
        chat = msg.get("chat") or {}
        cid = chat.get("id")
        if cid is None:
            continue
        chats[str(cid)] = {
            "chat_id": str(cid),
            "type": chat.get("type"),
            "title": chat.get("title") or " ".join(
                filter(None, [chat.get("first_name"), chat.get("last_name")])
            ) or chat.get("username") or "",
            "username": chat.get("username"),
        }
    return True, list(chats.values()), None, bool(webhook_url)


def poll_updates(token: str, offset: int | None = None, timeout: int = 0) -> tuple[bool, list[dict], int | None, str | None]:
    """Read new messages sent to the bot, without a webhook.

    Telegram only hands updates to getUpdates when no webhook is registered, and
    only once per update. The caller must store the returned offset and pass it
    back, otherwise old commands would be replayed on every scan.
    """
    ok, data, err = api_get(token, "getUpdates", query={"offset": offset, "timeout": timeout, "limit": 20})
    if not ok:
        return False, [], offset, err
    updates = data.get("result") or []
    next_offset = offset
    for update in updates:
        uid = update.get("update_id")
        if isinstance(uid, int) and (next_offset is None or uid + 1 > next_offset):
            next_offset = uid + 1
    return True, updates, next_offset, None


def webhook_state(token: str) -> tuple[str, str | None]:
    """Return (webhook_url, error). A non-empty url blocks getUpdates."""
    ok, info, err = api_get(token, "getWebhookInfo")
    if not ok:
        return "", err
    return ((info.get("result") or {}).get("url") or ""), None


def webhook_info(token: str) -> dict:
    """Raw getWebhookInfo result: url, pending updates and the last delivery error.

    Exposed in the dashboard because a webhook still pointing at an old address is
    the one failure that leaves the bot silent while every other check looks fine:
    Telegram posts the command to the stale URL, gets a 403, and keeps retrying.
    """
    ok, data, _ = api_get(token, "getWebhookInfo")
    return (data.get("result") or {}) if ok else {}


def set_webhook(token: str, url: str, secret: str) -> tuple[bool, str | None]:
    if not token or not url:
        return False, "немає токена або URL"
    params = {"url": url, "secret_token": secret} if secret else {"url": url}
    req = urllib.request.Request(
        f"{API}/bot{token}/setWebhook?{urllib.parse.urlencode(params)}",
        headers={"Content-Type": "application/json"},
    )
    try:
        with urllib.request.urlopen(req, timeout=20) as res:
            data = _json.loads(res.read().decode())
        return bool(data.get("ok")), None if data.get("ok") else str(data)
    except Exception as exc:  # noqa: BLE001
        return False, str(exc)


def format_hello(env_ok: bool, chat_id: str, backend: str, interval_min: int) -> str:
    return "\n".join([
        "✅ <b>Термінал підключено</b>",
        "",
        "Це повідомлення підтверджує, що бот може писати в цей чат.",
        f"Chat ID: <code>{_esc(chat_id)}</code>",
        f"База даних: <b>{_esc(backend)}</b>",
        f"Розклад: кожні {interval_min} хв",
        "",
        "Напиши /start — побачиш список команд.",
        "",
        "<i>Це аналітика, не наказ брокеру.</i>",
    ])


_PAIR_NAMES = {
    "GC=F": "GOLD", "GC=FUT": "GOLD", "XAUUSD=X": "XAU/USD", "XAUUSD": "GOLD",
    "BTC-USD": "BTC/USD", "BTCUSD=X": "BTC/USD", "BTCUSD": "BTC/USD",
    "ETH-USD": "ETH/USD", "ETHUSD=X": "ETH/USD", "ETHUSD": "ETH/USD",
    "^NDX": "NAS100", "NQ=F": "NAS100", "NDX": "NAS100", "US100": "NAS100",
}


def _pair(symbol: str) -> str:
    """Render a vendor ticker as a human pair: EURUSD=X -> EUR/USD."""
    s = str(symbol or "").strip().upper()
    if s in _PAIR_NAMES:
        return _PAIR_NAMES[s]
    for suffix in ("=X", "=F", ":CUR"):
        if s.endswith(suffix):
            s = s[: -len(suffix)]
    s = s.replace("_", "/")
    if "/" not in s and len(s) == 6 and s.isalpha():
        s = f"{s[:3]}/{s[3:]}"
    return s


def _pips_text(a, b, pip: float = 0.0001) -> str:
    """Distance between two prices in pips, always with a sign-free magnitude."""
    try:
        return f"{abs(float(a) - float(b)) / pip:.1f}"
    except (TypeError, ValueError):
        return "—"


def _news_badge(raw: str) -> str:
    """Turn the internal news code into a sentence a person reads without decoding.

    The engine stores values like "NONE: чисто" or "BLOCKED: CPI за 12 хв". Sentinel
    words such as NONE never reach the reader, because a code in a trading message
    reads like an error instead of a state.
    """
    text = str(raw or "").strip()
    code, _, reason = text.partition(":")
    code = code.strip().upper()
    reason = reason.strip()
    if code == "NONE" or not code:
        return "✅ Новини: вільно" + (f" — {_esc(reason)}" if reason and reason.lower() != "чисто" else "")
    if code == "UNKNOWN":
        return "❔ Новини: календар недоступний, вхід заблоковано"
    if code == "ELEVATED":
        return f"⚠️ Новини: підвищений ризик — {_esc(reason)}"
    if code == "BLOCKED":
        return f"⛔ Новини: вхід заборонено — {_esc(reason)}"
    return f"⚠️ Новини: {_esc(text)}"


def _exit_plan_lines(sig: dict) -> list[str]:
    """The exit rule, written from the signal's own settings.

    Read from the signal instead of hardcoded text, so a signal stored by 2.6.x —
    which has no trailing fields — shows the rule it was actually issued under rather
    than a "—" placeholder it never had.
    """
    be = sig.get("break_even_at_r")
    start = sig.get("trail_start_r")
    mult = sig.get("trail_atr_mult")
    if start is None or mult is None:
        return [f"<b>План виходу:</b> стоп на вхід (беззбиток), коли ціна дійде до "
                f"+{_g(be, '0.75')}R. TP1 закриває позицію."]
    return [
        f"<b>План виходу:</b> коли ціна дійде до +{_g(be, '0.75')}R — стоп на вхід "
        f"(беззбиток, не в мінус). Далі трейлінг {_g(mult, '1')}×ATR з +{_g(start, '1.5')}R.",
        "TP1–TP3 — <b>орієнтири</b>, не команда закривати. Повну позицію тримаємо до стопу або трейлінгу.",
    ]


def _entry_wait_lines(sig: dict) -> list[str]:
    """Say plainly that this is a limit order, whether the entry is still ahead, and
    until when.

    The live case that caused the confusion: the card showed a zone, the price sat
    2.3 pips above it, and "Вхід: 1.09373 – 1.09457" read like "buy somewhere in here
    now". Nothing said the order only fills if price comes BACK down. The reader went
    in immediately at market, the planned limit never filled, and the bot closed a
    signal the owner thought was his open trade.

    The expiry is named as a clock time because the order sits in the broker, not in
    the bot. "тримати 45–240 хв" is a holding window for a filled trade; it is not an
    instruction when to pull an unfilled limit, and the reader had to compute it.
    """
    started = sig.get("quote_at_creation")
    low, high = sig.get("entry_low"), sig.get("entry_high")
    if started is None or low is None or high is None:
        return ["<i>Це лімітна заявка: вхід відкриється, коли ціна дійде до зони.</i>"]

    # Same constant lifecycle uses to cancel an unfilled signal. Imported lazily so
    # notify stays free of a cycle: lifecycle imports nothing from here.
    try:
        from lifecycle import ENTRY_WAIT_MIN
    except Exception:  # pragma: no cover - only if the module layout changes
        ENTRY_WAIT_MIN = 60
    created = _dt(sig.get("created_at"))
    expiry = ""
    if created is not None:
        from datetime import timedelta

        expiry = f" Лімітка діє до {warsaw_clock(created + timedelta(minutes=ENTRY_WAIT_MIN))} за Варшавою."

    started = float(started)
    out = []
    if low <= started <= high:
        out.append(f"<i>Ціна в зоні — вхід можна відкривати зараз.{expiry}</i>")
    else:
        away = abs(started - (high if started > high else low)) / pip_of(sig)
        where = "вище" if started > high else "нижче"
        edge = high if started > high else low
        out.append(f"<i>⚠️ Лімітна заявка, не «купити зараз»: ціна {_f5(started)}, "
                   f"{away:.1f} pips {where} зони. Вхід — коли повернеться до "
                   f"{_f5(edge)}.{expiry}</i>")
    return out


def _setup_name(code) -> str:
    """Human name for a setup code, so the reader sees the strategy, not a constant.

    The signal stores codes like FVG_PULLBACK. Printing the raw code was safe but
    useless: the owner asked to see WHICH strategy produced the trade. The mapping
    lives in signals.py (one source of truth for the engine too), and an unknown
    code falls back to the code itself rather than to a blank.
    """
    raw = str(code or "").strip()
    if not raw:
        return "—"
    try:
        from signals import SETUP_NAMES

        return SETUP_NAMES.get(raw, raw)
    except Exception:  # pragma: no cover - only if the module layout changes
        return raw


def _exit_rule_line(sig: dict) -> list[str]:
    """State the exit rule the ENGINE will actually follow, not the one we hope for.

    The card used to print "Беззбиток на +0.75R, далі трейлінг" from a hardcoded
    default, whatever the signal actually carried. A signal stored without the exit
    fields (or with them zeroed) has no break-even level and no trailing at all - the
    lifecycle reads 0 and None and simply never moves the stop - so the card promised
    a risk-free trade that would never happen and a trailing stop that did not exist.

    That is worse than missing information: the owner was told the bot would protect
    the position, so he stopped watching it. The live trade 20261202-24C8 ran to
    +2.21R, expired by time with the stop still at its original -1R distance, and gave
    back most of the move. Say what will happen, and say plainly when nothing will.
    """
    try:
        be = float(sig.get("break_even_at_r") or 0.0)
    except (TypeError, ValueError):
        be = 0.0
    trail = sig.get("trail_start_r")
    try:
        trail_on = trail is not None and float(trail) > 0
    except (TypeError, ValueError):
        trail_on = False

    if be <= 0 and not trail_on:
        # No protection at all. This must be loud, because the owner has to do the
        # whole job by hand: hold the stop where it is and decide the exit himself.
        return ["<i>⚠️ У цьому сигналі немає правила беззбитку чи трейлінгу — "
                "стоп ведеш ти. TP — орієнтири.</i>"]
    parts = []
    if be > 0:
        parts.append(f"Беззбиток на +{_g(be)}R")
    if trail_on:
        parts.append(f"далі трейлінг з +{_g(trail)}R" if be > 0 else f"трейлінг з +{_g(trail)}R")
    else:
        parts.append("без трейлінгу")
    return [f"<i>{', '.join(parts)}. TP — орієнтири.</i>"]


def _news_short(raw: str) -> str:
    """One honest line about news, or nothing at all.

    The full badge explained the calendar state in a sentence. In a short card that
    is wasted space when the answer is simply "clear", so the quiet case prints
    nothing and only a real warning survives.
    """
    text = str(raw or "").strip()
    code, _, reason = text.partition(":")
    code = code.strip().upper()
    reason = reason.strip()
    if code in ("", "NONE") or (code == "NONE" and not reason):
        return ""
    if code == "UNKNOWN":
        return "❔ Новини: календар недоступний"
    if code == "ELEVATED":
        return f"⚠️ Новини: {_esc(reason)}" if reason else "⚠️ Новини: підвищений ризик"
    if code == "BLOCKED":
        return f"⛔ Новини: {_esc(reason)}" if reason else "⛔ Новини: вхід заборонено"
    return f"⚠️ Новини: {_esc(text)}"


def format_signal(sig: dict) -> str:
    """One signal, short enough to read on a lock screen.

    The previous card printed every field the engine computed: H4/H1/M15/M5 context,
    liquidity, levels, why-list, invalidations, spread, provider, position note. That
    is four screens on a phone, and the two numbers the owner acts on - where to enter
    and where the stop is - were buried in the middle of it. The owner asked for the
    opposite: only what matters, the setup named, no wall of text.

    So the card is now an instruction, not a report:
      what and which setup -> where to enter -> where the risk ends -> where it pays.
    Everything that was cut is still stored on the signal and still visible in the
    dashboard; nothing is lost, it is just no longer pushed into the chat.
    """
    pos = sig.get("position_size", {})
    side = str(sig.get("side", "")).upper()
    arrow = "🟢 BUY" if side == "BUY" else "🔴 SELL"
    setup = _setup_name(sig.get("setup"))

    lines = [
        f"<b>{_esc(_pair(sig['symbol']))} · {arrow}</b>",
        "<i>🔔 Сигнал за стратегією ALSR · M5</i>",
        f"Сетап: <b>{_esc(setup)}</b>",
        f"Рейтинг <b>{sig['grade']}</b> · score {sig['score']}/100 · "
        f"{warsaw_clock(_dt(sig['created_at']))} за Варшавою",
        "",
        f"<b>Вхід {_f5(sig['entry_low'])} – {_f5(sig['entry_high'])}</b>",
        f"Стоп <b>{_f5(sig['stop'])}</b> (−{_g(sig.get('risk_pips'), '—')} pips) · "
        f"ризик {_g(pos.get('risk_amount'), '—')} USD",
        f"Цілі: {_f5(sig['tp1'])} / {_f5(sig['tp2'])}"
        + (f" / {_f5(sig['tp3'])}" if sig.get("tp3") else ""),
        "",
        # The one non-obvious thing about the plan, in a line: this is a limit order,
        # and where the stop goes once the trade has earned it.
        *_entry_wait_lines(sig),
        *_exit_rule_line(sig),
    ]

    news = _news_short(sig.get("news_risk", ""))
    if news:
        lines.append(news)
    lines.append(f"<code>{sig['id']}</code>")
    return "\n".join(lines)


def fill_note(sig: dict) -> str:
    """The message that says the trade now exists, and where the stop goes next.

    Before this, a filled trade was never announced: the card stayed "готовий" in the
    chat while the position was open, so the owner had to work out from the price alone
    whether he was in. This is the one message worth sending immediately.

    Plain text, no markup: format_update escapes the whole note as one string, so any
    tag written here would reach the reader as "&lt;b&gt;".
    """
    side = str(sig.get("side", "")).upper()
    is_buy = side == "BUY"
    entry = _fill_of(sig)
    stop = float(sig["stop"])
    risk_pips = abs(entry - stop) / pip_of(sig)
    be_r = float(sig.get("break_even_at_r") or 0)
    be_level = entry + (1 if is_buy else -1) * be_r * abs(entry - stop) if be_r > 0 else None
    trail_r = sig.get("trail_start_r")
    lines = [
        f"Вхід виконано на {_f5(entry)} — угода відкрита.",
        f"Стоп {_f5(stop)} · ризик {risk_pips:.1f} pips.",
    ]
    if be_level is not None:
        lines.append(f"Коли ціна дійде до {_f5(be_level)} (+{be_r:.2f}R) — "
                     f"переведи стоп на вхід {_f5(entry)} (беззбиток).")
    if trail_r:
        tp = entry + (1 if is_buy else -1) * float(trail_r) * abs(entry - stop)
        lines.append(f"З {_f5(tp)} (+{float(trail_r):.1f}R) стоп рухається за ціною.")
    tp1 = sig.get("tp1")
    if tp1 is not None:
        lines.append(f"TP1 {_f5(tp1)} — орієнтир, угоду не закриває.")
    return "\n".join(lines)

def stop_note(sig: dict, stop_now: float, kind: str) -> str:
    """Tell the owner exactly what to do with the stop, in plain words.

    "Пересунь стоп на 1.09385" is a price, not an instruction: on a SELL that number is
    below the entry, and nothing said it was break-even rather than a loss. The kind is
    known here, so say which of the three cases this is and what it protects.

    Plain text, no markup - see fill_note for why.
    """
    is_buy = str(sig.get("side", "")).upper() == "BUY"
    entry = _fill_of(sig)
    risk = abs(entry - float(sig["stop"]))
    r_now = ((stop_now - entry) if is_buy else (entry - stop_now)) / risk if risk > 0 else 0.0
    best = float(sig.get("best_r") or 0)
    if kind == "BE":
        head = (f"Переведи стоп на беззбиток: {_f5(stop_now)}\n"
                f"Ціна дійшла до +{float(sig.get('break_even_at_r') or 0.75):.2f}R. "
                f"Стоп став на ціну входу — тепер угода не може дати збиток.")
    else:
        # The icon lives in the message headline, so it is not repeated here.
        where = (f"стоп іде за нею на +{r_now:.2f}R"
                 if r_now > 0.001 else "стоп іде за нею в бік прибутку")
        head = (f"Пересунь стоп на {_f5(stop_now)}\n"
                f"Трейлінг: ціна пройшла +{best:.2f}R, {where}.")
    lines = [head]
    # No TP line here on purpose. Since 2.7.0 a target cannot close the trade, and the
    # owner is mid-position being told where to move the stop - repeating "TP1 is only
    # a reference" on every break-even and every trail step was pure noise. It read as
    # if the bot still managed three targets. The signal card keeps one reference line,
    # which is where it belongs.
    lines.append("Стоп рухається тільки в бік прибутку і ніколи назад.")
    return "\n".join(lines)


def _fill_of(sig: dict) -> float:
    """The price the position was opened at, as the lifecycle computes it."""
    if sig.get("fill_price") is not None:
        return float(sig["fill_price"])
    return float(sig["entry_high"] if str(sig.get("side", "")).upper() == "BUY" else sig["entry_low"])


# Releases that historically move EUR/USD enough to jump a stop: the ones that decide
# the rate path on either side. Kept separate from markettime.HIGH_IMPACT_WORDS, which
# also catches PMI and retail sales — those block new entries but are too routine to
# justify telling the owner to close a running trade.
TOP_TIER_WORDS = (
    "non-farm", "nonfarm", "nfp", "payroll", "unemployment rate",
    "cpi", "consumer price", "core inflation", "pce",
    "ppi", "producer price",
    "interest rate", "rate decision", "fomc", "federal funds",
    "monetary policy decision", "monetary policy statement",
    "main refinancing", "deposit facility rate",
    "ecb governing council", "ecb press conference",
    "gdp",
)


def is_top_tier(title: str) -> bool:
    low = str(title or "").lower()
    return any(w in low for w in TOP_TIER_WORDS)


def news_ahead_for_trade(sig: dict, events: list[dict], now: datetime,
                         warn_min: int, urgent_min: int) -> dict | None:
    """The next EUR/USD release that matters while this position is open.

    Returns None when nothing relevant is due before the trade's own time limit.
    Three levels, and the action differs for each:

      top   — NFP, CPI, rate decision, GDP: a 20-60 pip spike is normal, and the stop
              sits closer than that. Close the trade before it, don't try to be clever.
      high  — everything else markettime treats as high impact (PMI, retail sales):
              move the stop to break-even, keep the trade.
      watch — the same releases while still far away: a heads-up only, no action.

    The position's own deadline is the horizon: a release after the trade has already
    closed on time cannot hurt it, and warning about it would be noise.
    """
    if not events:
        return None
    entry = _fill_of(sig)
    stop = float(sig.get("stop") or entry)
    stop_now = float(sig.get("trail_stop") or stop)
    at_be = abs(stop_now - entry) < 1e-9

    # Horizon: now + the remaining holding time. max_hold_min is a cap from creation.
    created = _dt(sig.get("created_at"))
    if created is not None and created.tzinfo is None:
        # A record written before timestamps carried an offset would otherwise raise
        # TypeError when compared with a tz-aware release time, which would break the
        # whole warning loop for every trade in the list.
        created = created.replace(tzinfo=timezone.utc)
    horizon = now
    if created is not None:
        cap = int(sig.get("max_hold_min") or 240)
        horizon = created + timedelta(minutes=cap)
    if horizon <= now:
        return None

    cand = []
    for e in events:
        t = e.get("time_utc")
        if t is None or t <= now or t > horizon:
            continue
        if str(e.get("currency")) not in ("EUR", "USD"):
            continue
        title = str(e.get("title") or "")
        top = is_top_tier(title)
        # markettime's own gate decides what "high impact" means for entries; reuse it
        # so the warning can never disagree with the rule that blocks new trades.
        if not top and str(e.get("impact")) != "high":
            continue
        cand.append((t, title, top, str(e.get("currency"))))
    if not cand:
        return None
    # Several releases share one timestamp constantly — NFP, the unemployment rate and
    # average hourly earnings all land at 14:30. Sorting by time alone then picked
    # whichever title came first alphabetically ("Average Hourly Earnings"), so the
    # owner was told to move the stop to break-even while the payrolls print, which is
    # the one release that needs the trade closed. Order by time, then by severity.
    cand.sort(key=lambda x: (x[0], not x[2]))
    when, title, top, cur = cand[0]
    mins = int((when - now).total_seconds() // 60)

    if top and mins <= warn_min:
        level, action = "top", "close"
    elif top and mins <= warn_min * 6:
        level, action = "top", "prepare"
    elif mins <= urgent_min:
        level, action = "high", "breakeven"
    elif mins <= 120:
        # Far enough that nothing has to be done yet, but the owner asked to be told
        # plainly about anything that can move EUR/USD while his trade is open. This
        # used to fall through as "none", which the scan skipped, so a PMI an hour and
        # a half ahead produced no message at all — the warning existed only in theory.
        level, action = "watch", "watch"
    else:
        # Beyond two hours it is not news about *this* trade yet: the position may be
        # closed on its own long before then. Staying silent here is what keeps the
        # warning worth reading when it does arrive.
        return None

    # A stop already at break-even cannot lose money, so the urgent instruction to move
    # it is pointless — but the warning still has to reach the owner, because a spike can
    # take out a break-even stop and end a perfectly good trade.
    if level == "high" and at_be:
        action = "watch"

    return {"at": when, "title": title, "currency": cur, "mins": mins,
            "tier": "top" if top else "high", "level": level, "action": action,
            "at_be": at_be}


def news_ahead_note(sig: dict, ahead: dict) -> str:
    """Plain-language instruction for a release due while the trade is still open.

    Deliberately concrete: "move to break-even" and "close" are different acts and the
    owner has seconds to choose between them, so the price and the time are both named.
    """
    entry = _fill_of(sig)
    when = ahead["at"]
    what = f"{ahead['title']} ({ahead['currency']})"
    mins = ahead["mins"]
    if ahead["action"] == "close":
        return (f"Закрий угоду до релізу — {mins} хв.\n"
                f"О {warsaw_clock(when)} за Варшавою — {what}, через {mins} хв.\n"
                f"Це реліз, який рухає EUR/USD на 20-60 pips за секунди, а стоп стоїть "
                f"ближче. Краще вийти за поточною ціною, ніж ловити прослизання.")
    if ahead["action"] == "breakeven":
        return (f"Переведи стоп у беззбиток до релізу.\n"
                f"О {warsaw_clock(when)} за Варшавою — {what}, через {mins} хв.\n"
                f"Постав стоп на ціну входу {_f5(entry)}. Угоду не закривай: це не той "
                f"реліз, щоб жертвувати прибутком, але й не той, щоб віддавати ризик.")
    return (f"Попереду {what} о {warsaw_clock(when)} за Варшавою (через {mins} хв).\n"
            f"Стоп зараз {_f5(float(sig.get('trail_stop') or sig.get('stop') or 0))}. "
            f"Нічого робити не треба — це попередження.")


def format_update(sig: dict, note: str, label: str | None = None) -> str:
    """A state change on an open signal, short enough to read as a notification.

    `label` replaces the status headline. A stop move is not a status change - the
    trade is still ACTIVE - so without it every break-even and trailing message
    opened with "вхід виконано", which reads as if the entry had just happened.
    """
    r = sig.get("r_result")
    side = "🟢 BUY" if sig.get("side") == "BUY" else "🔴 SELL"
    status = str(sig.get("status", ""))
    icon = {
        "ACTIVE": "🔵 вхід виконано",
        "TP1_HIT": "✅ TP1 взято",
        "TP2_HIT": "✅ TP2 взято",
        "TP3_HIT": "🎯 TP3 взято",
        "SL_HIT": "🛑 стоп",
        "CANCELLED": "⚪ скасовано",
        "EXPIRED": "⌛ прострочено",
        "UNDETERMINED": "❔ результат неясний",
        "MANUAL_EXIT": "✅ закрито вручну",
    }.get(status, status)
    # A break-even exit is recorded as SL_HIT because that is where the stop sat, but
    # a red "stop" icon on a zero-result trade reads as a loss. Say what happened.
    if status == "SL_HIT" and str((sig.get("resolution") or {}).get("exit_kind")) == "BE":
        icon = "➖ беззбиток"
    elif status == "SL_HIT" and str((sig.get("resolution") or {}).get("exit_kind")) == "TRAIL":
        icon = "✅ трейлінг закрив у плюс"
    if label:
        icon = label

    # A cancelled signal that never filled is not "cancelled for a reason" - it simply
    # never became a trade. Say that, because "скасовано" reads like a decision.
    res_now = sig.get("resolution") or {}
    if status == "CANCELLED" and (str(res_now.get("exit_kind")) == "NO_ENTRY"
                                  # Signals stored before 2.7.1 carry no exit_kind and
                                  # only this sentence in the note. Recognise them too,
                                  # so the live trade 20261124-1733 reads correctly
                                  # without rewriting its history in the database.
                                  or "Вхід не активовано" in str(res_now.get("note") or "")):
        icon = "⚪ входу не було"

    r_line = ""
    if r is not None and status != "CANCELLED":
        r_line = f"Результат: <b>{r:+.2f}R</b>" if r else "Результат: <b>0.00R</b>"
    elif status == "CANCELLED":
        r_line = "Угода не відкривалась."

    # Where the stop stands now. This is the one number the owner has to act on when
    # a trade is open, so it is shown on every update rather than only at the start.
    res = sig.get("resolution") or {}
    kind = str(res.get("exit_kind") or "")
    # Records written before 2.7.1 carry no exit_kind at all, only the sentence in the
    # note. Without this they never reach the NO_ENTRY branch below, so the owner was
    # told "скасовано" with no instruction to pull his order — which is the one case
    # where an action is still pending. Recognise them by the text they do have.
    if not kind and status == "CANCELLED" and "Вхід не активовано" in str(res.get("note") or ""):
        kind = "NO_ENTRY"
    stop_now = sig.get("trail_stop")
    closed = status in ("SL_HIT", "CANCELLED", "EXPIRED", "UNDETERMINED", "MANUAL_EXIT",
                        "TP1_HIT", "TP2_HIT", "TP3_HIT")
    plan = []
    if stop_now is not None and not closed:
        # Where the stop is now, and how far it moved. Plain text, not markup: these
        # lines are escaped as a whole, so an inner tag would arrive as "&lt;b&gt;".
        if sig.get("stop") is not None:
            move = abs(float(stop_now) - float(sig["stop"])) / pip_of(sig)
            if move >= 0.05:
                plan.append(f"Стоп зараз: {_f5(stop_now)} "
                            f"({move:.1f} pips від початкового {_f5(sig['stop'])}).")
            else:
                plan.append(f"Стоп зараз: {_f5(stop_now)}.")
    # "Закрив трейлінг" only holds when the trade really is over. While it is open the
    # same exit_kind just means where the stop currently sits.
    if closed:
        if kind == "TRAIL":
            plan.append("Закрив трейлінг — прибуток зафіксовано.")
        elif kind == "BE":
            plan.append("Закрив беззбиток — нульовий результат.")
        elif kind in ("NO_ENTRY", "NEWS"):
            # The owner trades these by hand: he places a limit order when the card
            # arrives and keeps it until something tells him otherwise. The old text
            # said only "nothing was opened", which is true of the bot and false of
            # his account — his limit was still sitting in the market, unhedged and
            # invisible. Name the action. The note above already explains why there
            # was no entry, so only the action is added here.
            plan.append("Зніми лімітний ордер, якщо він ще стоїть — вікно входу закрилось.")
        elif kind == "NEWS_CLOSE":
            plan.append("Угоду закрито перед релізом — так вимагає правило новин.")
    elif status == "ACTIVE" and sig.get("trail_start_r") is not None:
        # Direction-neutral on purpose: for a SELL the stop travels downwards, so any
        # wording built on "above"/"below" would be wrong half the time. Skipped when
        # the note already explains the stop, otherwise the same sentence arrives twice.
        if "стоп" not in note.lower():
            plan.append("Стоп рухається за ціною в бік прибутку і ніколи не назад.")

    lines = [
        f"<b>{_esc(_pair(sig['symbol']))} {side}</b>",
        f"{icon}",
        r_line,
        "",
        _esc(note),
        *[f"<i>{_esc(p)}</i>" for p in plan],
        "",
        # .get(), not [], because records written by 2.7.0 and earlier carry no
        # updated_at at all. The news warning renders older open trades too, and a
        # KeyError here escaped into run_scan and killed the whole cycle — the same
        # failure mode as the trail_stop bug.
        #
        # NOT <sub>: Telegram's HTML parser does not support it. Every update about an
        # open trade therefore failed with 400 "can't parse entities", while a signal
        # (which never had this line) went through. That is exactly what the owner saw
        # on 2026-12-03: the signal arrived, then the trade went silent. <i> is used
        # instead, and the tag set is now limited to what Telegram documents.
        f"<i>{warsaw_clock(_dt(sig.get('updated_at')) or _dt(sig.get('created_at')))} · "
        f"<code>{sig['id']}</code></i>",
    ]
    return "\n".join([line for line in lines if line])


def format_now(snap, frames, session, news) -> str:
    q = snap.quote
    if q is None:
        head = "⛔ Ціна недоступна"
    else:
        head = f"Ціна: <b>{_f5(q.mid)}</b>\nBid / Ask: {_f5(q.bid)} / {_f5(q.ask)} · спред {q.spread_pips} pips"

    quality = {
        "VERIFIED": "✅ дані перевірені",
        "STALE": "⚠️ дані застарілі",
        "INSUFFICIENT": "⚠️ даних замало",
        "UNAVAILABLE": "⛔ даних немає",
    }.get(str(snap.quality.status), str(snap.quality.status))

    def struct(tf: str) -> str:
        f = frames[tf]
        return f"{tf} <b>{f.structure}</b>"

    kill = f" · {session.killzone_label}" if getattr(session, "in_killzone", False) else ""
    _sym = getattr(snap, "symbol", SYMBOL)
    lines = [
        f"<b>{_esc(_pair(_sym))} — стан ринку</b>",
        f"{warsaw_str()} за Варшавою",
        f"Сесія: <b>{session.active}</b>{kill} · {session.quality}",
        "",
        head,
        quality,
        "",
        "<b>Структура</b>",
        f"{struct('H4')} · {struct('H1')}",
        f"{struct('M15')} · {struct('M5')}",
        f"ATR M15 {frames['M15'].atr / pip_for(_sym):.1f} pips · RSI H1 {frames['H1'].rsi14:.0f}",
        "",
        _news_badge(news.level + ": " + news.reason),
        f"<i>{_esc(q.provider) if q else '—'}</i>",
    ]
    return "\n".join(lines)


def format_calendar(events: list[dict], now: datetime, limit: int = 10) -> str:
    upcoming = sorted([e for e in events if e["time_utc"] >= now], key=lambda e: e["time_utc"])[:limit]
    if not upcoming:
        return "Найближчих подій EUR/USD не знайдено."
    lines = ["<b>Найближчі події EUR/USD</b>", ""]
    for e in upcoming:
        mins = int((e["time_utc"] - now).total_seconds() // 60)
        when = f"через {mins} хв" if mins < 120 else f"через {mins / 60:.1f} год"
        badge = "🔴" if e["impact"] == "high" else "🟠" if e["impact"] == "medium" else "⚪"
        lines.append(f"{badge} <b>{_esc(e['title'])}</b>")
        lines.append(f"{warsaw_str(e['time_utc'])} · {when} · {e['currency']} · {_esc(e['source'])}")
        if any([e.get("actual"), e.get("forecast"), e.get("previous")]):
            lines.append(f"actual {e.get('actual') or '—'} / forecast {e.get('forecast') or '—'} / previous {e.get('previous') or '—'}")
        if e.get("url"):
            lines.append(_esc(e["url"]))
        lines.append("")
    return "\n".join(lines)


def format_brief(snap, frames, session, news, events, label: str, levels=None,
                 open_signals: list[dict] | None = None) -> str:
    """Session summary designed to be read on a phone, without opening the terminal.

    `open_signals` matters more than it looks. The label this is sent under is
    "… — сигналів немає", and without a block about positions already open that
    sentence is read as "nothing is happening at all". The owner had an open trade
    and every session note kept telling him there were no signals; the break-even
    instruction had been lost to a crash hours earlier, so he had no way to know the
    stop still needed moving. A position in flight is reported before the market
    context, because it is the only part that needs an action.
    """
    q = snap.quote
    now = snap.generated_at

    def upcoming(impact: str, limit: int) -> list[dict]:
        return [e for e in events
                if e["impact"] == impact and e["time_utc"] >= now][:limit]

    high = upcoming("high", 4)
    medium = upcoming("medium", 3)
    _bsym = getattr(snap, "symbol", SYMBOL)

    lines = [
        f"<b>{label}</b>",
        f"{warsaw_str(now)} · Europe/Warsaw",
        "",
        f"{_esc(_pair(_bsym))} <b>{_f5(q.mid)}</b> · {snap.quality.status}" if q else "<b>DATA UNAVAILABLE</b>",
        f"H4 {frames['H4'].structure} / H1 {frames['H1'].structure} / "
        f"M15 {frames['M15'].structure} / M5 {frames['M5'].structure}",
        f"RSI M15 {getattr(frames['M15'], 'rsi14', 0):.0f} · ATR M15 {getattr(frames['M15'], 'atr', 0) / pip_for(_bsym):.1f} pips",
        f"Сесія: {session.active} ({session.quality})"
        + (" · killzone" if getattr(session, "in_killzone", False) else ""),
        f"Новинний ризик: {news.level}",
    ]

    # An open trade is the only line here that asks for something. It goes above the
    # market context, and it says where the stop stands so the owner can compare it
    # with his own order without opening anything.
    if open_signals:
        block = ["", "<b>Відкриті угоди</b>"]
        for s in open_signals[:3]:
            side = "BUY" if str(s.get("side")) == "BUY" else "SELL"
            entry = float(s.get("fill_price") or s.get("trigger") or 0)
            stop = float(s.get("trail_stop") or s.get("stop") or 0)
            risk = abs(entry - float(s.get("stop") or entry)) or 1e-9
            live_r = 0.0
            if q is not None and entry:
                move = (q.mid - entry) if side == "BUY" else (entry - q.mid)
                live_r = move / risk
            at_be = abs(stop - entry) < 1e-9
            stop_txt = "стоп у беззбитку" if at_be else f"стоп {_f5(stop)}"
            block.append(f"• {side} {_f5(entry)} → <b>{live_r:+.2f}R</b> · {stop_txt}")
            if at_be:
                block.append("  <i>перевір, що в брокера стоп справді на вході</i>")
        lines += block

    if levels:
        pick: dict[str, object] = {}
        for z in levels:
            pick.setdefault(z.kind, z)
        parts = []
        for kind, name, attr in (("DAY_HIGH", "PDH", "high"), ("DAY_LOW", "PDL", "low"),
                                 ("WEEK_HIGH", "Тиж. max", "high"), ("WEEK_LOW", "Тиж. min", "low")):
            z = pick.get(kind)
            if z is not None:
                parts.append(f"{name} <b>{_f5(getattr(z, attr))}</b>")
        if parts:
            lines += ["", "<b>Рівні</b>", " · ".join(parts)]

    if high:
        lines += ["", "<b>High-impact сьогодні</b>"]
        lines += [f"• {warsaw_clock(e['time_utc'])} {_esc(e['title'])} ({e['currency']})" for e in high]
    elif medium:
        lines += ["", "<b>Найближчі події</b>"]
        lines += [f"• {warsaw_clock(e['time_utc'])} {_esc(e['title'])} ({e['currency']}, {e['impact']})"
                  for e in medium]
    else:
        lines += ["", "Подій EUR/USD у календарі немає."]

    lines += [
        "",
        "<i>Сигнал надійде лише за підтвердженням ціною. Відсутність сигналу — теж результат.</i>",
        "<i>Команди: /now /bias /calendar /session /setups /stats /history /why</i>",
    ]
    return "\n".join(lines)


def format_stats(signals: list[dict], equity: float, start_equity: float, risk_percent: float) -> str:
    """The report that answers "does this system actually work?".

    Honest by design: it separates signals still open, shows the sample size, and
    refuses to claim an edge from a handful of trades. Percentages on a small sample
    are misleading, so a warning appears until there is enough data to mean something.
    """
    final = [s for s in signals if s.get("resolved_at") and s.get("r_result") is not None
             and s.get("status") != "CANCELLED"]
    cancelled = [s for s in signals if s.get("status") == "CANCELLED"]
    # "Open" means "no result yet". Counting by status would double-count TP hits,
    # which stay listed in the open set while already carrying a result.
    open_now = [s for s in signals if not (s.get("resolved_at") and s.get("r_result") is not None)]
    wins = [s for s in final if s["r_result"] > 0]
    losses = [s for s in final if s["r_result"] < 0]
    flat = [s for s in final if s["r_result"] == 0]
    total_r = sum(s["r_result"] for s in final)
    decided = len(wins) + len(losses)
    win_rate = (len(wins) / decided * 100) if decided else 0.0

    def avg(rows: list[dict]) -> float:
        return sum(r["r_result"] for r in rows) / len(rows) if rows else 0.0

    lines = ["<b>📊 Статистика</b>", ""]

    if not signals:
        lines += [
            "Ще немає жодного сигналу.",
            "",
            "<i>Система мовчить, коли ринок не дає підтвердження. "
            "Це не помилка — це і є її правило.</i>",
        ]
        return "\n".join(lines)

    lines += [
        f"Усього сигналів: <b>{len(signals)}</b>",
        f"Завершено: <b>{len(final)}</b> · відкрито: <b>{len(open_now)}</b>"
        + (f" · скасовано до входу: {len(cancelled)}" if cancelled else ""),
        "",
        "<b>Результат</b>",
        f"Сумарно: <b>{total_r:+.2f}R</b>",
        f"Капітал: {start_equity} → <b>{equity:.2f} USD</b>",
        f"Виграшів: <b>{len(wins)}</b> · програшів: <b>{len(losses)}</b>"
        + (f" · без результату: {len(flat)}" if flat else ""),
    ]
    if decided:
        lines.append(f"Відсоток виграшів: <b>{win_rate:.0f}%</b> з {decided} вирішених")
        lines += [
            f"Середній виграш: {avg(wins):+.2f}R",
            f"Середній програш: {avg(losses):+.2f}R",
        ]
        if losses and wins:
            lines.append(f"Очікування на угоду: <b>{total_r / decided:+.2f}R</b>")

    by_grade: dict[str, list[dict]] = {}
    for s in final:
        by_grade.setdefault(str(s.get("grade", "?")), []).append(s)
    if by_grade:
        lines += ["", "<b>За рейтингом</b>"]
        for grade in sorted(by_grade, reverse=True):
            rows = by_grade[grade]
            good = len([r for r in rows if r["r_result"] > 0])
            lines.append(f"{grade}: {len(rows)} угод · {good} у плюс · {sum(r['r_result'] for r in rows):+.2f}R")

    by_session: dict[str, list[dict]] = {}
    for s in final:
        by_session.setdefault(str(s.get("session", "—")), []).append(s)
    if len(by_session) > 1:
        lines += ["", "<b>За сесією</b>"]
        for name, rows in sorted(by_session.items(), key=lambda kv: -sum(r["r_result"] for r in kv[1])):
            lines.append(f"{name}: {len(rows)} · {sum(r['r_result'] for r in rows):+.2f}R")

    hit = len([s for s in final
               if (s.get("resolution") or {}).get("status") in ("TP2_HIT", "TP3_HIT", "TP1_HIT")])
    if final:
        lines.append(f"\nДійшли до цілі: <b>{hit}</b> з {len(final)} · стоп: "
                     f"<b>{len([s for s in final if (s.get('resolution') or {}).get('status') == 'SL_HIT'])}</b>")

    if decided < 30:
        lines += [
            "",
            f"⚠️ <i>Лише {decided} вирішених угод. Для висновків потрібно мінімум 30–50. "
            "Поки це спостереження, а не доведена перевага.</i>",
        ]
    lines += ["", "<i>Віртуальний облік. Реальні накази не надсилались.</i>"]
    return "\n".join(lines)


def format_daily(day: str, signals: list[dict], equity: float, start_equity: float,
                 risk_percent: float, cancelled: int = 0) -> str:
    final = [s for s in signals if s.get("resolved_at")]
    wins = [s for s in final if (s.get("r_result") or 0) > 0]
    losses = [s for s in final if (s.get("r_result") or 0) < 0]
    total_r = sum(s.get("r_result") or 0 for s in final)
    lines = [
        f"<b>Підсумок дня {day}</b>",
        "",
        f"Завершено: {len(final)} · TP: {len(wins)} · SL: {len(losses)}",
        f"Сумарний результат: <b>{'+' if total_r > 0 else ''}{total_r:.2f}R</b>",
        f"Капітал: {start_equity} → <b>{equity:.2f} USD</b> (ризик {risk_percent}% на угоду)",
        "",
        ("<b>Угоди</b>\n" + "\n".join(f"• {s['side']} {s['grade']} → {s['status']} ({s.get('r_result') or 0:+.2f}R)" for s in final))
        if final else "Завершених угод сьогодні немає.",
    ]
    # A setup the price never reached is neither a win nor a loss, but leaving it out
    # silently would make a busy day look empty. One line, no R value, no percentage.
    if cancelled:
        lines += ["", f"Без входу: {cancelled} — ціна не зайшла в зону, угода не відкривалась."]
    lines += ["", "<i>Віртуальний облік. Реальні накази не надсилались.</i>"]
    return "\n".join(lines)


def format_hourly(snap, frames, session, news, events, *, open_signals: list[dict],
                  stats: dict, decision: dict | None, now: datetime,
                  next_scan_min: int, scan_health: str) -> str:
    """The once-an-hour check-in: where the market is, what is holding, what is next.

    Written for a phone in a few glances, and deliberately honest about absence:
    "no signal" is reported together with the reason, because a quiet channel is
    indistinguishable from a broken one without it. Every number here comes from the
    same objects the live engine uses - nothing is recomputed for display.
    """
    q = snap.quote
    local = now.astimezone(WAW)

    if q is None:
        price_line = "⛔ <b>Ціна недоступна</b>"
    else:
        price_line = (f"Ціна <b>{_f5(q.mid)}</b> · спред {_g(q.spread_pips)} pips"
                      f"{'' if getattr(q, 'live', True) else ' (остання відома)'}")

    quality = {
        "VERIFIED": "✅ дані свіжі",
        "STALE": "⚠️ дані застаріли",
        "INSUFFICIENT": "⚠️ даних замало",
        "UNAVAILABLE": "⛔ даних немає",
    }.get(str(snap.quality.status), str(snap.quality.status))

    struct = (f"H4 {frames['H4'].structure} · H1 {frames['H1'].structure} · "
              f"M15 {frames['M15'].structure} · M5 {frames['M5'].structure}")
    _hsym = getattr(snap, "symbol", SYMBOL)
    atr = getattr(frames["M15"], "atr", 0) / pip_for(_hsym)
    rsi = getattr(frames["M15"], "rsi14", 50.0)

    kill = f" · {session.killzone_label}" if getattr(session, "in_killzone", False) else ""
    lines = [
        f"🕐 <b>Годинний звіт · {local:%H:%M}</b>",
        f"{_esc(_pair(_hsym))} · сесія <b>{session.active}</b> ({session.quality}){kill}",
        "",
        price_line,
        quality,
        "",
        f"<b>Структура</b> {struct}",
        f"ATR M15 {atr:.1f} pips · RSI M15 {rsi:.0f}",
        _news_badge(f"{news.level}: {news.reason}"),
    ]

    # --- what is holding right now -----------------------------------------
    if open_signals:
        lines += ["", "<b>Відкриті угоди</b>"]
        for s in open_signals[:3]:
            side = "BUY" if str(s.get("side")) == "BUY" else "SELL"
            entry = float(s.get("fill_price") or s.get("trigger") or 0)
            stop = float(s.get("trail_stop") or s.get("stop") or 0)
            risk = abs(entry - float(s.get("stop") or entry)) or 1e-9
            live_r = 0.0
            if q is not None and entry:
                move = (q.mid - entry) if side == "BUY" else (entry - q.mid)
                live_r = move / risk
            be = "стоп у беззбитку" if abs(stop - entry) < 1e-9 else f"стоп {_f5(stop)}"
            lines.append(f"• {side} {_f5(entry)} → зараз <b>{live_r:+.2f}R</b> · {be}")
    else:
        lines += ["", "Відкритих угод немає."]

    # --- the day so far -----------------------------------------------------
    res = stats.get("results", {})
    sample = stats.get("sample", {})
    if sample.get("closed"):
        lines += [
            "",
            f"<b>Облік</b> {sample['closed']} угод · {res.get('total_r'):+.2f}R"
            + (f" · вінрейт {res['win_rate_pct']}%" if res.get("win_rate_pct") is not None else ""),
            f"Капітал {stats['equity']['now']:.2f} USD (віртуально)",
        ]
    else:
        lines += ["", "Облік: ще немає закритих угод."]

    # --- why the bot is silent ---------------------------------------------
    if decision:
        verdict = str(decision.get("verdict", ""))
        details = [str(d) for d in (decision.get("details") or [])][:2]
        if verdict == "SIGNAL":
            head = "🟡 Є активний сигнал — дивись картку вище."
        elif verdict == "BLOCKED":
            head = "⛔ Входи заблоковані:"
        else:
            head = "⚪ Сигналу немає:"
        lines += ["", f"<b>Чому зараз {verdict.lower()}</b>", head]
        lines += [f"• {_esc(d)}" for d in details]

    # --- what is coming -----------------------------------------------------
    ahead = [e for e in events if e["time_utc"] >= now][:3]
    high = [e for e in ahead if e["impact"] == "high"]
    if high:
        lines += ["", "<b>Далі high-impact</b>"]
        lines += [f"• через {_mins(e['time_utc'], now)} · {_esc(e['title'])} ({e['currency']})" for e in high]
    elif ahead:
        lines += ["", "<b>Далі в календарі</b>"]
        lines += [f"• через {_mins(e['time_utc'], now)} · {_esc(e['title'])} ({e['currency']}, {e['impact']})"
                  for e in ahead]
    else:
        lines += ["", "Подій у календарі більше немає."]

    lines += [
        "",
        f"<i>Дані: {scan_health}. Наступний скан через ~{next_scan_min} хв.</i>",
        "<i>Це віртуальний облік, не наказ брокеру. Команди: /now /why /stats</i>",
    ]
    return "\n".join(lines)


def _mins(when: datetime, now: datetime) -> str:
    delta = int((when - now).total_seconds() // 60)
    if delta <= 0:
        return "кілька хвилин"
    if delta < 60:
        return f"{delta} хв"
    hours, minutes = divmod(delta, 60)
    return f"{hours} год {minutes} хв" if minutes else f"{hours} год"


def _dt(value) -> datetime | None:
    if isinstance(value, datetime):
        return value
    try:
        return datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except (TypeError, ValueError):
        return None
