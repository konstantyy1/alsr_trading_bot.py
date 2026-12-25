"""WSGI application: JSON API, dashboard and the Telegram webhook.

Deliberately built on the standard library only (no Flask, no Jinja). Gunicorn serves
this as `app:application` on any WSGI host, including the existing Render service, and
every route can be exercised locally without installing anything.

Security model:
  * The whole terminal is private. The dashboard and API are protected by a single
    access token (DASHBOARD_TOKEN, falling back to SCAN_TOKEN) sent as a cookie or a
    `?token=` query once, then stored in a session cookie.
  * /api/scan is the scheduler endpoint and additionally accepts a Bearer token, so
    cron-job.org can call it without a browser session.
  * /telegram/<secret> answers Telegram only when X-Telegram-Bot-Api-Secret-Token
    matches TELEGRAM_WEBHOOK_SECRET.
"""
from __future__ import annotations

import hashlib
import hmac
import json
import threading
import time
import urllib.parse
import warnings
from datetime import datetime, timedelta, timezone
from http.cookies import SimpleCookie
from pathlib import Path
from wsgiref.simple_server import make_server

from config import ENV, bind_chat, chat_id, telegram_ready
from store import Store

import api
import daily
import notify
import scheduler
from selftest import run_all

BASE_DIR = Path(__file__).resolve().parent
COOKIE_NAME = "alsr_access"

_STORE = Store(ENV.database_url)
_STORE_LOCK = threading.Lock()
_SELF_TEST_CACHE: dict = {"at": 0.0, "report": None}
_SCANNING = threading.Lock()
# The scheduler is started at most once per process, from the first real request.
_SCHEDULER_NOTE: dict = {"announced": False}
# When this process first served a request, and whether that has been recorded yet.
# A free instance is recycled often; counting restarts is the only way to tell "the
# scheduler is broken" from "nobody is calling the service" (see /health).
_PROCESS: dict = {"boot_at": None, "recorded": False}
# True only when requests are served by a real WSGI server. Tests call the application
# directly, so this stays False and no background scan is ever started from a test.
_REAL_SERVER: dict = {"seen": False}
_WEBHOOK_CHECKED_AT: float = 0.0


def get_store() -> Store:
    return _STORE


# --------------------------------------------------------------------------- auth
def _valid_tokens() -> list[str]:
    """Tokens that may open the terminal and read its data.

    Only the dashboard password belongs here. The scan token is deliberately
    excluded: it lives in a scheduler URL, so it must never grant access to the
    signal history or the Telegram controls.

    One fallback: if nobody set a dashboard password, the scan token is used
    instead, so the owner can never lock themselves out of their own terminal.
    """
    valid = [t for t in (ENV.dashboard_token,) if t]
    return valid or _scan_tokens()


def _scan_tokens() -> list[str]:
    """Tokens that may only trigger a scan (and open nothing else)."""
    return [t for t in (ENV.scan_token, ENV.dashboard_token) if t]


def _parse_cookies(environ) -> dict:
    raw = environ.get("HTTP_COOKIE", "")
    jar = SimpleCookie()
    try:
        jar.load(raw)
    except Exception:  # noqa: BLE001
        return {}
    return {k: v.value for k, v in jar.items()}


def _secure_eq(a: str, b: str) -> bool:
    if not a or not b:
        return False
    return hmac.compare_digest(a.encode(), b.encode())


def _bearer(environ) -> str:
    header = environ.get("HTTP_AUTHORIZATION", "")
    if header.lower().startswith("bearer "):
        return header[7:].strip()
    return ""


def token_matches(candidates, valid) -> bool:
    """Pure check: does any presented token match any configured token?

    Kept free of globals on purpose so it can be tested without touching the
    running process. Any configured token is accepted, because the scheduler
    token must not require the dashboard password.
    """
    valid = [t for t in valid if t]
    if not valid:
        return False
    return any(_secure_eq(c or "", e) for c in candidates for e in valid)


def _presented(environ, query: dict) -> list:
    """Every place a token may arrive, in one list."""
    return [
        _bearer(environ),
        (query.get("token") or [""])[0],
        _parse_cookies(environ).get(COOKIE_NAME, ""),
        environ.get("HTTP_X_SCAN_TOKEN", ""),
    ]


def _authorized(environ, query: dict) -> bool:
    return token_matches(_presented(environ, query), _valid_tokens())


def _scan_authorized(environ, query: dict) -> bool:
    return token_matches(_presented(environ, query), _scan_tokens())


def effective_webhook_secret(env=None) -> str:
    """Secret for the Telegram webhook.

    Falls back to a value derived from the dashboard token, so instant command
    replies work with no extra setup: the URL contains only a hash, and Telegram
    echoes the same string back in a header for route_telegram to verify.
    """
    env = env or ENV
    if env.webhook_secret:
        return env.webhook_secret
    seed = env.dashboard_token or env.scan_token
    if not seed:
        return ""
    return hashlib.sha256(f"tg-webhook:{seed}".encode()).hexdigest()[:40]


def _service_base(environ=None, env=None) -> str:
    """Public base URL of this service.

    Render exposes the external host in X-Forwarded-Host, so the webhook can be
    registered without the owner copying a URL into a setting. PUBLIC_URL always
    wins when set.
    """
    env = env or ENV
    if env.public_url:
        return env.public_url
    if environ:
        host = (environ.get("HTTP_X_FORWARDED_HOST") or environ.get("HTTP_HOST") or "").split(",")[0].strip()
        if host:
            return f"https://{host}"
    return ""


def ensure_webhook(store=None, environ=None, env=None, force: bool = False) -> str:
    """Register the webhook and keep it pointing at this service.

    Two failure modes make the bot look dead while every other check passes:
    no webhook at all (Telegram queues the command until the next scan), and a
    webhook left over from an earlier deploy pointing at a stale address (Telegram
    posts there, gets an error and retries forever). Both are repaired here, and
    the last Telegram delivery error is treated as proof the address is wrong.
    """
    env = env or ENV
    token = env.telegram_token
    base = _service_base(environ, env)
    secret = effective_webhook_secret(env)
    if not token or not base or not secret:
        return "skip:немає URL або токена"

    target = f"{base}/telegram/{secret}"
    info = notify.webhook_info(token)
    url = info.get("url") or ""
    broken = bool(info.get("last_error_message"))
    if not force and url == target and not broken:
        return "ok:вже налаштовано"

    ok, serr = notify.set_webhook(token, target, secret)
    if not ok:
        return f"error:{serr}"
    if store is not None:
        store.set_setting("webhook_url", target)
    return "ok:виправлено" if url and url != target else "ok:зареєстровано"


def register_webhook_if_needed(environ=None) -> None:
    """Best effort, throttled to one Telegram check every few minutes."""
    global _WEBHOOK_CHECKED_AT
    now = time.time()
    if now - _WEBHOOK_CHECKED_AT < 180:
        return
    _WEBHOOK_CHECKED_AT = now
    try:
        status = ensure_webhook(_STORE, environ, ENV)
        if status.startswith("error"):
            _STORE.log("warn", "telegram", f"Вебхук не зареєстровано: {status}")
    except Exception as exc:  # noqa: BLE001
        _STORE.log("warn", "telegram", f"Вебхук: {exc}")


# --------------------------------------------------------------------------- helpers
def _json(environ, start_response, status_code: int, payload, extra_headers=None):
    body = json.dumps(payload, ensure_ascii=False, default=str).encode("utf-8")
    headers = [
        ("Content-Type", "application/json; charset=utf-8"),
        ("Content-Length", str(len(body))),
        ("Cache-Control", "no-store"),
        ("X-Content-Type-Options", "nosniff"),
    ]
    if extra_headers:
        headers.extend(extra_headers)
    start_response(f"{status_code} OK" if status_code == 200 else f"{status_code} ERROR", headers)
    return [body]


def _html(start_response, status_code: int, body: str, extra_headers=None):
    data = body.encode("utf-8")
    headers = [
        ("Content-Type", "text/html; charset=utf-8"),
        ("Content-Length", str(len(data))),
        ("X-Content-Type-Options", "nosniff"),
        ("Referrer-Policy", "no-referrer"),
    ]
    if extra_headers:
        headers.extend(extra_headers)
    start_response(f"{status_code} OK" if status_code == 200 else f"{status_code} ERROR", headers)
    return [data]


def _read_body(environ) -> bytes:
    try:
        length = int(environ.get("CONTENT_LENGTH") or 0)
    except (TypeError, ValueError):
        length = 0
    return environ["wsgi.input"].read(length) if length else b""


def _self_test(force: bool = False) -> dict:
    now = time.time()
    if not force and _SELF_TEST_CACHE["report"] and now - _SELF_TEST_CACHE["at"] < 600:
        return _SELF_TEST_CACHE["report"]
    report = run_all()
    _SELF_TEST_CACHE.update({"at": now, "report": report})
    return report


# --------------------------------------------------------------------------- routes
def _scan_age_minutes(state: dict, now: datetime | None = None) -> float | None:
    """How long ago the last successful scan finished, in minutes.

    None means no scan has ever completed. Anything above three intervals means the
    scheduler has stopped calling this service, which is a different failure from the
    bot being wrong: on 2026-12-06 the service answered every request while its last
    successful scan was three days old, and /health still said "ok": true. That made a
    dead scheduler look exactly like a quiet market.
    """
    stamp = state.get("last_ok_at")
    if not stamp:
        return None
    try:
        parsed = datetime.fromisoformat(str(stamp).replace("Z", "+00:00"))
    except (TypeError, ValueError):
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return round(((now or datetime.now(timezone.utc)) - parsed).total_seconds() / 60.0, 1)


def _record_boot(store, now: datetime | None = None) -> None:
    """Remember this process start, once, so restarts are visible from outside.

    A sleeping instance and a dead scheduler look identical in one reading: the scan
    is old. They need different actions, though - one needs a ping, the other needs a
    look at the code. Counting restarts separates them: many restarts with fresh scans
    mean the free instance is being recycled and the pings work; many restarts with a
    stale scan mean the pings are not arriving at all.
    """
    if _PROCESS["recorded"]:
        return
    _PROCESS["recorded"] = True
    now = now or datetime.now(timezone.utc)
    _PROCESS["boot_at"] = now.isoformat()
    try:
        history = store.get_setting("boots", []) or []
        if not isinstance(history, list):
            history = []
        history = [str(x) for x in history if isinstance(x, str)][-49:]
        history.append(now.isoformat())
        store.set_setting("boots", history)
    except Exception:  # noqa: BLE001 - diagnostics must never block a request
        pass


def _boots_summary(store, now: datetime) -> dict:
    """How often this service has started, and when it last did."""
    try:
        history = store.get_setting("boots", []) or []
    except Exception:  # noqa: BLE001
        history = []
    stamps = []
    for item in history if isinstance(history, list) else []:
        parsed = None
        try:
            parsed = datetime.fromisoformat(str(item).replace("Z", "+00:00"))
        except (TypeError, ValueError):
            parsed = None
        if parsed is None:
            continue
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=timezone.utc)
        stamps.append(parsed)
    day_ago = now - timedelta(hours=24)
    return {
        "last_boot_at": _PROCESS["boot_at"] or (max(stamps).isoformat() if stamps else None),
        "boots_24h": sum(1 for st in stamps if st >= day_ago),
        "boots_total": len(stamps),
    }


def _today_block(store, now: datetime) -> dict:
    """Був день тихий чи бот мертвий — відповідь в одному місці.

    14 грудня власник прожив день без жодного повідомлення і не міг зрозуміти, чи
    на ринку не було сетапу, чи сервіс замовк. Тепер це видно без Telegram.
    """
    try:
        info = daily.facts(store, now)
    except Exception:  # noqa: BLE001 - health must answer even with a broken store
        return {"signals": None, "trades": None, "cancelled": None,
                "open": None, "waiting": None, "problems": []}
    return {
        "signals": info["today"]["issued"],
        "trades": info["today"]["traded"],
        "cancelled": info["today"]["cancelled"],
        "open": len(info["active"]),
        "waiting": len(info["waiting"]),
        "problems": info["problems"],
    }


def _daily_status_block(store) -> dict:
    """Коли пішов денний статус і коли наступний — щоб це не було загадкою."""
    try:
        last = store.get_setting(daily.SETTING, None)
    except Exception:  # noqa: BLE001
        last = None
    return {
        "enabled": bool(ENV.enable_daily_status),
        "hour_warsaw": int(ENV.daily_status_hour),
        "last_sent_at": last,
    }


def _health_report(store=None, now: datetime | None = None) -> dict:
    """The truth about this service, in a shape both a human and a monitor can read.

    "ok" has been split in two on purpose. `alive` says the process answers requests;
    `status` says whether the thing the bot is for - scheduled scans - is actually
    happening. They were the same field before, so a dead cron looked healthy.
    """
    store = store or _STORE
    now = now or datetime.now(timezone.utc)
    # 2.9.4: on 2026-12-24/25 this endpoint answered a blank gunicorn 500 for two days
    # while the process itself was up (/ping said ok). The cause was store.state()
    # raising because the hosted Postgres was gone - and nothing in the response said
    # so. Now an unreadable store is a named state, not an empty error page.
    db_error = None
    try:
        state = store.state()
    except Exception as exc:  # noqa: BLE001 - health must answer even with a broken store
        db_error = f"{type(exc).__name__}: {str(exc)[:300]}"
        state = {}
    age = _scan_age_minutes(state, now)
    interval = max(int(ENV.poll_interval_min or 5), 1)
    # Three intervals is the honest threshold, but a free instance legitimately loses
    # a few minutes to a cold start: the request wakes the process, the scheduler waits
    # ten seconds, then the first scan runs. A six-minute limit on a two-minute cadence
    # therefore reported "stale" for an ordinary restart. Ten minutes keeps the alarm
    # meaningful without crying wolf on every deploy.
    stale_after = max(interval * 3, 10)

    if db_error:
        status = "db_error"
        if "Network is unreachable" in db_error:
            # 2026-12-25: the live service could not reach its Postgres because the
            # host resolved to an IPv6-only address that Render has no route to.
            # On Neon/Supabase the fix is the "pooled" connection string (it has IPv4).
            hint = ("Процес живий, але база недоступна: адреса бази — лише IPv6, а Render "
                    "до неї не дістає (Network is unreachable). Візьми в панелі бази "
                    "рядок «Pooled connection» / IPv4 (у Neon це хост із «-pooler») і "
                    "встав його в DATABASE_URL у Render → Environment. Або прибери "
                    "DATABASE_URL зовсім — тоді бот працює на тимчасовій SQLite.")
        else:
            hint = ("Процес живий, але база даних недоступна: скан, журнал і Telegram-черга "
                    "не можуть працювати. Перевір у Render змінну DATABASE_URL і чи живий "
                    "сам Postgres (безкоштовна база Render видаляється через 30 днів). "
                    "Точний текст помилки — у полі db_error і в Logs сервісу.")
    elif age is None:
        status = "never"
        hint = ("Жодного скану ще не було. Перевір cron-job.org: завдання має викликати "
                "GET /ping — це будить сервіс, і скан запускається сам. POST /api/scan "
                "теж працює, але потребує Bearer-токена.")
    elif age > stale_after:
        status = "stale"
        hint = (f"Останній скан був {int(age)} хв тому (норма — кожні {interval} хв). "
                "Сервіс живий, але його ніхто не будить: перевір у cron-job.org, чи "
                "завдання увімкнене, чи не вимкнене після невдалих спроб і чи воно "
                "викликає GET /ping (а не POST /api/scan).")
    else:
        status = "ok"
        hint = ""

    if db_error:
        # Do not touch the store again: with a slow timeout every extra call would
        # add another wait, and Render's health check reads this answer.
        pending_messages = None
        boots = {"last_boot_at": _PROCESS["boot_at"] or None, "boots_24h": None, "boots_total": None}
        today = {"signals": None, "trades": None, "cancelled": None,
                 "open": None, "waiting": None, "problems": []}
        daily_status = {"enabled": bool(ENV.enable_daily_status),
                        "hour_warsaw": int(ENV.daily_status_hour), "last_sent_at": None}
    else:
        try:
            pending_messages = store.outbox_count()
        except Exception:  # noqa: BLE001 - health must answer even with a broken store
            pending_messages = None
        boots = _boots_summary(store, now)
        today = _today_block(store, now)
        daily_status = _daily_status_block(store)

    return {
        "alive": True,
        "status": status,
        "scan_age_min": age,
        "stale_after_min": stale_after,
        "last_ok_at": state.get("last_ok_at"),
        "last_error": state.get("last_error"),
        "db_error": db_error,
        "pending_messages": pending_messages,
        "scheduler": scheduler.status(),
        "boots": boots,
        "today": today,
        "daily_status": daily_status,
        "hint": hint,
    }


def route_ping(environ, start_response):
    """The cheapest possible liveness answer, for an external keep-alive.

    A free Render instance sleeps after about fifteen minutes without inbound
    requests, and only a real request wakes it. That request should be as small as
    possible: this one reads no database, computes nothing and returns in a few
    milliseconds once the process is up.

    It exists because POST /api/scan was being used as the wake-up call, and that is a
    full market fetch that can take seconds. A keep-alive service with a short timeout
    reads a slow answer as a failure, disables the job after enough of them, and then
    nothing wakes the instance at all - which is exactly how the bot went quiet. Waking
    the process is all that is needed: `_boot` starts the scheduler and (2.9.2) kicks a
    catch-up scan immediately when the last success is stale, so the answer stays
    instant while the scan runs in the background.
    """
    body = b"ok"
    start_response("200 OK", [
        ("Content-Type", "text/plain; charset=utf-8"),
        ("Content-Length", str(len(body))),
        ("Cache-Control", "no-store"),
    ])
    return [body]


def route_health(environ, start_response):
    """Liveness for Render, freshness for the owner.

    Always HTTP 200 for the plain path: Render's health check restarts the service on
    any error code, and restarting cannot fix a scheduler that is not calling. The
    truthful state is in the body, and `?strict=1` returns 503 for external monitoring
    that would rather be paged than read JSON.
    """
    query = urllib.parse.parse_qs(environ.get("QUERY_STRING", ""))
    report = _health_report()
    strict = (query.get("strict") or [""])[0].lower() in ("1", "true", "yes")
    body = {
        "ok": report["status"] == "ok",
        "service": "alsr-terminal",
        "version": api.VERSION,
        "time": datetime.now(timezone.utc).isoformat(),
        **report,
    }
    code = 503 if strict and report["status"] != "ok" else 200
    return _json(environ, start_response, code, body)


def route_root(environ, start_response):
    page = (BASE_DIR / "template.html").read_text(encoding="utf-8")
    # A one-off ?token= lands in a cookie so the URL can then be forgotten.
    query = urllib.parse.parse_qs(environ.get("QUERY_STRING", ""))
    headers = []
    token = (query.get("token") or [""])[0]
    if any(_secure_eq(token, e) for e in _valid_tokens()):
        headers.append((
            "Set-Cookie",
            f"{COOKIE_NAME}={token}; Path=/; HttpOnly; SameSite=Lax; Max-Age=2592000; Secure",
        ))
    return _html(start_response, 200, page, headers)


def route_locked(environ, start_response):
    body = """<!doctype html><html lang="uk"><meta charset="utf-8">
<title>Приватний термінал</title>
<style>
:root{color-scheme:dark}
body{margin:0;min-height:100vh;display:grid;place-items:center;background:#0b0f14;
color:#e6edf3;font:15px/1.6 ui-sans-serif,system-ui,-apple-system,Segoe UI,Roboto,sans-serif}
.card{max-width:440px;padding:32px;border:1px solid #222d3a;border-radius:14px;background:#111823}
h1{font-size:19px;margin:0 0 10px}
p{color:#93a4b8;margin:0 0 18px}
code{background:#0b0f14;border:1px solid #222d3a;border-radius:6px;padding:2px 6px;color:#7fd1a8}
</style>
<div class="card"><h1>Приватний термінал</h1>
<p>Доступ лише за токеном. Відкрий адресу з параметром <code>?token=…</code> один раз —
далі сесія зберігається в cookie.</p>
<p>Якщо це твій перший запуск: перевір, що змінна <code>DASHBOARD_TOKEN</code> (або
<code>SCAN_TOKEN</code>) задана в налаштуваннях сервісу.</p></div></html>"""
    return _html(start_response, 401, body)


def route_status(environ, start_response):
    payload = api.status_payload(_STORE)
    # A webhook pointing at a stale address is invisible from every other check:
    # Telegram keeps retrying, nothing arrives, and the bot looks dead. Show it.
    try:
        info = notify.webhook_info(ENV.telegram_token)
        if info:
            payload["webhook"] = {
                "url": info.get("url") or "",
                "pending": info.get("pending_update_count", 0),
                "last_error": info.get("last_error_message") or "",
                "last_error_at": info.get("last_error_date"),
                "expected": f"{_service_base(environ)}/telegram/{effective_webhook_secret()}",
            }
    except Exception:  # noqa: BLE001
        pass
    return _json(environ, start_response, 200, payload)


def route_webhook_repair(environ, start_response):
    """Force the webhook back to this service's own address and report the truth."""
    status = ensure_webhook(_STORE, environ, ENV, force=True)
    info = notify.webhook_info(ENV.telegram_token)
    _STORE.log("info" if status.startswith("ok") else "warn", "telegram", f"вебхук: {status}")
    return _json(environ, start_response, 200, {
        "status": status,
        "url": info.get("url") or "",
        "pending": info.get("pending_update_count", 0),
        "last_error": info.get("last_error_message") or "",
        "expected": f"{_service_base(environ)}/telegram/{effective_webhook_secret()}",
    })


def route_market(environ, start_response):
    try:
        return _json(environ, start_response, 200, api.market_payload(_STORE))
    except Exception as exc:  # noqa: BLE001
        _STORE.log("error", "api", f"market: {exc}")
        return _json(environ, start_response, 503, {"error": f"Дані недоступні: {exc}"})


def route_chart(environ, start_response):
    query = urllib.parse.parse_qs(environ.get("QUERY_STRING", ""))
    tf = (query.get("tf") or ["M15"])[0]
    bars = (query.get("bars") or ["180"])[0]
    try:
        return _json(environ, start_response, 200, api.chart_payload(_STORE, tf, int(bars)))
    except Exception as exc:  # noqa: BLE001
        _STORE.log("error", "api", f"chart: {exc}")
        return _json(environ, start_response, 503, {"error": f"Графік недоступний: {exc}"})


def route_signals(environ, start_response):
    return _json(environ, start_response, 200, api.signals_payload(_STORE))


def route_stats(environ, start_response):
    return _json(environ, start_response, 200, api.stats_payload(_STORE))


def route_calendar(environ, start_response):
    return _json(environ, start_response, 200, api.calendar_payload(_STORE, self_heal=True))


def route_decisions(environ, start_response):
    return _json(environ, start_response, 200, api.decisions_payload(_STORE))


def route_selftest(environ, start_response):
    query = urllib.parse.parse_qs(environ.get("QUERY_STRING", ""))
    force = (query.get("force") or ["0"])[0] in ("1", "true", "yes")
    return _json(environ, start_response, 200, _self_test(force))


def route_telegram_discover(environ, start_response):
    """Show which chats have messaged the bot, so the user can copy the real chat id."""
    ok_bot, me, err = notify.get_me(ENV.telegram_token)
    if not ok_bot:
        return _json(environ, start_response, 200, {
            "bot_token_ok": False,
            "error": err,
            "hint": "Перевір TELEGRAM_BOT_TOKEN у налаштуваннях сервісу.",
        })
    ok, chats, err2, webhook_blocking = notify.discover_chats(ENV.telegram_token)
    bound = chat_id(_STORE)
    return _json(environ, start_response, 200, {
        "bot_token_ok": True,
        "bot": {"username": me.get("username"), "name": me.get("first_name"), "id": me.get("id")},
        "chats": chats,
        "chat_bound": bound or None,
        "webhook_blocking_updates": webhook_blocking,
        "hint": (
            "Webhook уже встановлено, тому Telegram не віддає старі повідомлення. "
            "Напиши боту /start і натисни «Перевірити» ще раз."
            if webhook_blocking else
            "Напиши боту будь-яке повідомлення, потім натисни «Перевірити» — chat id зʼявиться тут."
        ),
        "error": err2,
    })


def route_telegram_hello(environ, start_response):
    """Send one confirmation message to the bound chat."""
    target = chat_id(_STORE)
    if not telegram_ready(_STORE):
        return _json(environ, start_response, 200, {"sent": False, "error": "Немає TELEGRAM_BOT_TOKEN або привʼязаного чату."})
    text = notify.format_hello(True, target, _STORE.backend, ENV.poll_interval_min)
    ok, err = notify.send(ENV.telegram_token, target, text)
    _STORE.log("info" if ok else "error", "telegram", "hello sent" if ok else f"hello failed: {err}")
    return _json(environ, start_response, 200, {"sent": ok, "error": err, "chat_id": target})


def route_telegram_bind(environ, start_response):
    """Bind (or clear) the delivery chat without editing service settings."""
    try:
        body = json.loads(_read_body(environ) or b"{}")
    except (ValueError, TypeError):
        return _json(environ, start_response, 400, {"error": "Некоректний JSON."})
    value = str(body.get("chat_id") or "").strip()
    if value and not (value.lstrip("-").isdigit()):
        return _json(environ, start_response, 400, {"error": "chat_id має бути числом."})
    bound = bind_chat(_STORE, value)
    _STORE.log("info", "telegram", f"chat bound: {bound}" if bound else "chat unbound")
    return _json(environ, start_response, 200, {"chat_id": bound or None, "telegram_ready": telegram_ready(_STORE)})


def route_scan(environ, start_response):
    if environ.get("REQUEST_METHOD", "GET").upper() != "POST":
        return _json(environ, start_response, 405, {"error": "Use POST"})
    if not _SCANNING.acquire(blocking=False):
        return _json(environ, start_response, 429, {"error": "Скан уже виконується."})
    try:
        from scan import run_scan

        result = run_scan(_STORE, send=True)
        return _json(environ, start_response, 200, {
            "at": result.at.isoformat(),
            "verdict": result.verdict,
            "data": result.status,
            "created": result.created,
            "updates": result.updates,
            "details": result.details[:12],
            "telegram": {
                "sent": result.telegram_sent,
                "skipped": result.telegram_skipped,
                "errors": result.telegram_errors[:3],
            },
            "duration_ms": result.duration_ms,
        })
    finally:
        _SCANNING.release()


def route_telegram(environ, start_response, secret: str) -> list:
    expected = effective_webhook_secret()
    supplied = environ.get("HTTP_X_TELEGRAM_BOT_API_SECRET_TOKEN", "")
    if not expected or not _secure_eq(secret, expected) or not _secure_eq(supplied, expected):
        return _json(environ, start_response, 403, {"ok": False})
    if environ.get("REQUEST_METHOD", "GET").upper() != "POST":
        return _json(environ, start_response, 405, {"ok": False})

    try:
        update = json.loads(_read_body(environ) or b"{}")
    except json.JSONDecodeError:
        return _json(environ, start_response, 400, {"ok": False})

    message = update.get("message") or update.get("edited_message") or {}
    incoming_chat = str((message.get("chat") or {}).get("id", ""))
    text = (message.get("text") or "").strip()
    bound = chat_id(_STORE)

    if not text:
        return _json(environ, start_response, 200, {"ok": True})
    if incoming_chat and bound and not _secure_eq(incoming_chat, bound):
        _STORE.log("warn", "telegram", f"Відхилено команду з чужого чату {incoming_chat}")
        return _json(environ, start_response, 200, {"ok": True})

    from commands import handle_command

    _STORE.log("info", "telegram", f"команда {text[:40]}")
    try:
        reply = handle_command(_STORE, text)
    except Exception as exc:  # noqa: BLE001
        reply = f"Помилка обробки команди: {notify._esc(exc)}"
    ok, err = notify.send(ENV.telegram_token, incoming_chat or bound, reply)
    if not ok:
        _STORE.log("error", "telegram", f"відповідь не пішла: {err}")
    return _json(environ, start_response, 200, {"ok": True})


# --------------------------------------------------------------------------- dispatch
GET_ROUTES = {
    "/ping": route_ping,
    "/health": route_health,
    "/api/status": route_status,
    "/api/market": route_market,
    "/api/chart": route_chart,
    "/api/signals": route_signals,
    "/api/stats": route_stats,
    "/api/calendar": route_calendar,
    "/api/decisions": route_decisions,
    "/api/selftest": route_selftest,
}

PUBLIC_ROUTES = {"/health", "/ping"}


def _boot(environ) -> None:
    """Start the internal scheduler and catch up on a gap, once per process.

    Tied to a real WSGI server rather than to import time: `SERVER_SOFTWARE` is set by
    wsgiref, gunicorn and every other server, and is absent when tests call the
    application directly, so a test run never spawns a scanning thread.

    The catch-up matters more than the thread. On a free instance that sleeps, the
    process is only awake while a request is in flight; a scan fired from the first
    authenticated request means writing /status to the bot revives a silent system
    instead of waiting for an external cron that may already be dead.
    """
    if not environ.get("SERVER_SOFTWARE"):
        return
    _REAL_SERVER["seen"] = True
    _record_boot(_STORE)
    try:
        started = scheduler.start(_STORE)
        if started and not _SCHEDULER_NOTE["announced"]:
            _SCHEDULER_NOTE["announced"] = True
            _STORE.log("info", "scheduler", "Планувальник піднявся разом із сервісом")
    except Exception as exc:  # noqa: BLE001 - never block a request on the scheduler
        _STORE.log("warn", "scheduler", f"Не вдалось запустити планувальник: {exc}")
    # 2.9.2: any request can be the one that woke a sleeping instance - including the
    # external keep-alive GET /ping and /health. The scheduler thread waits before its
    # first tick; a catch-up here scans at once when the last success is stale, so a
    # missed TP1/CLOSED notice goes out within seconds of the wake-up, not minutes
    # later (or never, if the wake-up request was the only one for a while).
    try:
        scheduler.catch_up(_STORE)
    except Exception:  # noqa: BLE001 - catch-up must never block a request
        pass


def application(environ, start_response):
    path = environ.get("PATH_INFO", "/") or "/"
    method = environ.get("REQUEST_METHOD", "GET").upper()
    query = urllib.parse.parse_qs(environ.get("QUERY_STRING", ""))

    # Any request may be the first after a cold start, so the scheduler is booted here
    # and not only on the paths that happen to be authenticated.
    _boot(environ)

    if path.startswith("/telegram/"):
        # Telegram already proved it is the real bot (secret token checked inside), and
        # a command means the owner is looking at the system: a good moment to catch up.
        if _REAL_SERVER["seen"]:
            try:
                scheduler.catch_up(_STORE)
            except Exception:  # noqa: BLE001
                pass
        return route_telegram(environ, start_response, path[len("/telegram/"):])

    # Self-heal: keep the webhook pointing at this service. Telegram queues commands
    # when none is set, and keeps posting to a stale address after a deploy, so this
    # runs on the first authenticated request instead of trusting the last setup.
    if path in ("/api/status", "/api/scan") and _authorized(environ, query):
        try:
            register_webhook_if_needed(environ)
        except Exception:  # noqa: BLE001 - never block a request on this
            pass
        # An authenticated visit is proof the owner is here; use it to close a gap.
        if _REAL_SERVER["seen"]:
            try:
                scheduler.catch_up(_STORE)
            except Exception:  # noqa: BLE001
                pass

    if path == "/":
        if _authorized(environ, query):
            return route_root(environ, start_response)
        return route_locked(environ, start_response)

    if path in PUBLIC_ROUTES:
        return GET_ROUTES[path](environ, start_response)

    if path == "/api/scan":
        if not _scan_authorized(environ, query):
            return _json(environ, start_response, 401, {"error": "Невірний або відсутній токен."})
        return route_scan(environ, start_response)

    POST_ROUTES = {
        "/api/telegram/discover": route_telegram_discover,
        "/api/telegram/hello": route_telegram_hello,
        "/api/telegram/bind": route_telegram_bind,
        "/api/telegram/webhook-fix": route_webhook_repair,
    }
    if path in POST_ROUTES:
        if not _authorized(environ, query):
            return _json(environ, start_response, 401, {"error": "Невірний або відсутній токен."})
        if method != "POST":
            return _json(environ, start_response, 405, {"error": "Use POST"})
        return POST_ROUTES[path](environ, start_response)

    handler = GET_ROUTES.get(path)
    if handler is None:
        return _json(environ, start_response, 404, {"error": "Not found"})

    if method not in ("GET", "HEAD"):
        return _json(environ, start_response, 405, {"error": "Method not allowed"})
    if not _authorized(environ, query):
        return _json(environ, start_response, 401, {"error": "Невірний або відсутній токен."})
    return handler(environ, start_response)


def init_app() -> None:
    """Create the schema once at boot so the first request never pays for it."""
    try:
        _STORE.init()
    except Exception:  # noqa: BLE001
        pass


init_app()


if __name__ == "__main__":
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        port = ENV.port
        print(f"alsr-terminal on http://0.0.0.0:{port} · db={_STORE.backend}")
        make_server("0.0.0.0", port, application).serve_forever()
