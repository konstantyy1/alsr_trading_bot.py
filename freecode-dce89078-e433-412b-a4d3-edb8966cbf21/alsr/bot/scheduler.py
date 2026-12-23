"""Scan scheduling that does not depend on one external cron.

The bot went silent for three days on 2026-12-06 because its only trigger was a
cron-job.org task: when that task stopped calling POST /api/scan, nothing else ran a
cycle and nothing said so. Depending on a single third-party job with no fallback is
the defect, not the job.

Two mechanisms replace it:

  * An internal daemon thread that runs a scan every SCAN_INTERVAL_MIN while the
    process is awake. It cannot stop a free Render instance from spinning down -
    only an outside request does that - but as long as anything touches the service,
    scans keep their real cadence instead of waiting for the next cron tick.
  * A catch-up scan on the first authenticated interaction after a gap. A Telegram
    message reaches this service through the webhook, so writing /status to the bot
    revives a silent system immediately.

Starting is tied to a real WSGI server (SERVER_SOFTWARE is present). Tests call the
application directly, so they never spawn a scanning thread.
"""
from __future__ import annotations

import os
import threading
import time
from datetime import datetime, timezone

from config import ENV

_LOCK = threading.Lock()
_THREAD: threading.Thread | None = None
_CATCH_UP: threading.Thread | None = None
_STOP = threading.Event()

_STATE: dict = {
    "started_at": None,
    "last_tick": None,
    "last_scan_at": None,
    "last_error": None,
    "runs": 0,
    "skipped": 0,
}


def enabled() -> bool:
    """The internal scheduler is on unless someone turns it off.

    A variable rather than a constant so a rolling deployment can fall back to the
    external cron alone without a code change.
    """
    return os.environ.get("ENABLE_INTERNAL_SCHEDULER", "true").strip().lower() == "true"


def interval_min() -> int:
    return max(int(ENV.poll_interval_min or 5), 1)


def is_running() -> bool:
    return _THREAD is not None and _THREAD.is_alive()


def status() -> dict:
    """What the scheduler is doing, for /health and /status."""
    last = _STATE.get("last_scan_at")
    age = None
    if last:
        try:
            age = round((datetime.now(timezone.utc)
                         - datetime.fromisoformat(last)).total_seconds() / 60.0, 1)
        except (TypeError, ValueError):
            age = None
    return {
        "enabled": enabled(),
        "running": is_running(),
        "interval_min": interval_min(),
        "started_at": _STATE.get("started_at"),
        "last_tick": _STATE.get("last_tick"),
        "last_scan_at": last,
        "runs": _STATE.get("runs", 0),
        "skipped": _STATE.get("skipped", 0),
        "last_error": _STATE.get("last_error"),
        "age_min": age,
    }


def _one_scan(store) -> None:
    """Run a single cycle, unless one is already running.

    run_scan holds its own lock, so two triggers (this thread and an external cron)
    cannot corrupt state; the check here only avoids queueing pointless work.
    """
    import scan as scan_mod

    # The daily proof-of-life goes out BEFORE the scan, so a broken market fetch
    # cannot silence it: the whole point is to report that something is wrong.
    try:
        import daily as daily_mod

        daily_mod.maybe_send(store)
    except Exception as exc:  # noqa: BLE001 - a status message must never stop scanning
        try:
            store.log("warn", "status", f"Денний статус: {exc}")
        except Exception:  # noqa: BLE001
            pass

    try:
        if scan_mod.is_running():
            _STATE["skipped"] = _STATE.get("skipped", 0) + 1
            return
        result = scan_mod.run_scan(store, send=True)
        _STATE["last_scan_at"] = result.at.isoformat()
        _STATE["runs"] = _STATE.get("runs", 0) + 1
        _STATE["last_error"] = None
    except Exception as exc:  # noqa: BLE001 - a background cycle must never kill the thread
        _STATE["last_error"] = str(exc)
        try:
            store.log("error", "scheduler", f"Внутрішній планувальник: {exc}")
        except Exception:  # noqa: BLE001
            pass


def _loop(store, interval: int) -> None:
    # A short initial delay keeps the first request of a cold start fast; the catch-up
    # path handles the case where the gap was long.
    _STOP.wait(10)
    while not _STOP.is_set():
        _STATE["last_tick"] = datetime.now(timezone.utc).isoformat()
        _one_scan(store)
        _STOP.wait(interval * 60)


def start(store) -> bool:
    """Start the background loop once per process. Safe to call on every request."""
    if not enabled() or is_running():
        return False
    global _THREAD
    with _LOCK:
        if is_running():
            return False
        _STATE["started_at"] = datetime.now(timezone.utc).isoformat()
        _THREAD = threading.Thread(target=_loop, args=(store, interval_min()),
                                   name="alsr-scheduler", daemon=True)
        _THREAD.start()
        try:
            store.log("info", "scheduler",
                      f"Внутрішній планувальник запущено: кожні {interval_min()} хв")
        except Exception:  # noqa: BLE001
            pass
    return True


def catch_up(store, stale_min: int | None = None) -> bool:
    """Run a scan now if the last success is older than one interval.

    Called from authenticated requests, so the first sign of life after the service
    woke up also catches up on the gap instead of waiting for the next tick.
    """
    if not enabled():
        return False
    limit = stale_min if stale_min is not None else interval_min() * 2
    try:
        last = store.state().get("last_ok_at")
    except Exception:  # noqa: BLE001 - an unreadable state must not crash a wake-up
        last = None
    if not last:
        # Never scanned yet: that is a fresh start, not a gap. The scheduler's first
        # tick handles it (and tests calling the WSGI app must not start a live scan).
        return False
    try:
        parsed = datetime.fromisoformat(str(last).replace("Z", "+00:00"))
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=timezone.utc)
        if (datetime.now(timezone.utc) - parsed).total_seconds() / 60.0 < limit:
            return False
    except (TypeError, ValueError):
        pass  # an unreadable stamp is itself a reason to catch up
    global _CATCH_UP
    if _CATCH_UP is not None and _CATCH_UP.is_alive():
        return False
    _CATCH_UP = threading.Thread(target=_one_scan, args=(store,), name="alsr-catch-up",
                                 daemon=True)
    _CATCH_UP.start()
    return True
