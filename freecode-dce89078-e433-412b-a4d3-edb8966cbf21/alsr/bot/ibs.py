"""IBS (Internal Bar Strength) - a daily Nasdaq 100 (^NDX) strategy.

Base idea from the screenshot the owner sent (Instagram reel): at 15:55 New York,
if price is in the bottom 10% of the day's range -> BUY. That is
IBS = (Close - Low) / (High - Low) of the day below 0.10. The reel showed only
the entry; the rules below complete it into a full, tradeable setup:

  entry   weekday, 15:55 New York (= close of the 15:50-15:55 M5 bar).
          The day's range is measured from the 09:30 open to that bar.
          IBS < IBS_THRESHOLD (0.10) -> BUY at the 15:55 price.
          Trend filter (IBS_TREND_FILTER, default on): the 15:55 price must be
          above the 200-day moving average - only buy dips in an uptrend.
  stop    entry - IBS_STOP_ATR x ATR14 (2.0 by default), ATR from daily bars
          with today's range up to 15:55. A real stop order at the broker; the
          bot checks every closed M5 bar of the following sessions and books
          the exit at the stop price (or at the open if a bar gaps below it).
  exit    at 15:55 New York on every following session: IBS > IBS_EXIT_THRESHOLD
          (0.90) -> close at the 15:55 price. Otherwise hold, but no longer than
          IBS_MAX_HOLD sessions (10) - then close at the 15:55 price regardless.
  costs   IBS_COST_PCT of price per round trip (0.05% by default) is taken off
          every trade in R, wins and losses alike.

All numbers are configurable through config.Env (ENABLE_IBS, IBS_SYMBOL,
IBS_THRESHOLD, IBS_EXIT_THRESHOLD, IBS_MAX_HOLD, IBS_STOP_ATR,
IBS_TREND_FILTER, IBS_COST_PCT, IBS_WINDOW_MIN).

The IBS book is separate from ALSR: its own table (`ibs_trades`), its own block
in /stats and the dashboard. It spends no ALSR daily slot, blocks no ALSR entry
and never opens an ALSR journal trade.
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from urllib.parse import quote as _urlquote

import notify
from markettime import NY, warsaw_str

BAR_SEC = 300
OPEN_STATES = ("ACTIVE",)
SESSION_OPEN = (9, 30)         # New York
ENTRY_BAR = (15, 50)           # bar 15:50-15:55 NY; its close is the 15:55 price
ENTRY_HHMM = (15, 55)
DEFAULT_WINDOW_MIN = 10
DEFAULT_THRESHOLD = 0.10
DEFAULT_EXIT_THRESHOLD = 0.9
DEFAULT_MAX_HOLD = 10
DEFAULT_STOP_ATR = 2.0
DEFAULT_COST_PCT = 0.05
SMA_DAYS = 200
ATR_DAYS = 14
MAX_TRADE_AGE_DAYS = 45
_EPS = 1e-9
_YAHOO = "https://query1.finance.yahoo.com/v8/finance/chart/{sym}"


# ------------------------------------------------------------ time helpers
def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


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


def _ny(ts: int) -> datetime:
    return datetime.fromtimestamp(int(ts), tz=timezone.utc).astimezone(NY)


def _hms(loc: datetime) -> int:
    return loc.hour * 60 + loc.minute


def _env():
    try:
        from config import ENV
        return ENV
    except Exception:  # noqa: BLE001 - a broken config must not stop the scan
        return None


# ------------------------------------------------------------ data
def _fetch(symbol: str, interval: str, rng: str) -> dict:
    from datafeed import http_json

    data = http_json(_YAHOO.format(sym=_urlquote(str(symbol), safe="")),
                     {"interval": interval, "range": rng}, timeout=20)
    res = (data.get("chart") or {}).get("result") or []
    if not res:
        raise RuntimeError("Yahoo: порожня відповідь")
    return res[0]


def fetch_m5(symbol: str = "^NDX", rng: str = "1mo") -> list:
    """M5 candles of the index (regular session bars only), newest last."""
    from datafeed import Candle

    r = _fetch(symbol, "5m", rng)
    q = ((r.get("indicators") or {}).get("quote") or [{}])[0]
    out: list = []
    for i, t in enumerate(r.get("timestamp") or []):
        try:
            o, h, l, c = q["open"][i], q["high"][i], q["low"][i], q["close"][i]
        except (KeyError, IndexError, TypeError):
            continue
        if None in (o, h, l, c):
            continue
        out.append(Candle(int(t), float(o), float(h), float(l), float(c), 0.0, True))
    out.sort(key=lambda b: int(b.t))
    now = int(_utcnow().timestamp())
    if out:
        out[-1].complete = (int(out[-1].t) + BAR_SEC) <= now
    return out


def fetch_daily(symbol: str = "^NDX", rng: str = "1y") -> list[dict]:
    """Daily bars keyed by the New York calendar date, oldest first."""
    r = _fetch(symbol, "1d", rng)
    q = ((r.get("indicators") or {}).get("quote") or [{}])[0]
    out: list[dict] = []
    for i, t in enumerate(r.get("timestamp") or []):
        try:
            o, h, l, c = q["open"][i], q["high"][i], q["low"][i], q["close"][i]
        except (KeyError, IndexError, TypeError):
            continue
        if None in (o, h, l, c):
            continue
        out.append({"date": _ny(int(t)).strftime("%Y-%m-%d"), "o": float(o), "h": float(h),
                    "l": float(l), "c": float(c)})
    out.sort(key=lambda d: d["date"])
    return out


# ------------------------------------------------------------ pure rules
def ibs_of(price: float, hi: float, lo: float) -> float:
    """Internal Bar Strength: 0 = close at the low of the range, 1 = at the high."""
    hi, lo = float(hi), float(lo)
    return (float(price) - lo) / (hi - lo) if hi > lo else 0.5


def session_stats(m5, day: str) -> dict | None:
    """IBS at 15:55 New York for the given NY calendar day.

    Uses the completed regular-session bars from 09:30 to the 15:50 bar inclusive
    (its close is the 15:55 price). Returns None when the 15:50 bar is absent -
    a weekend/holiday, an early close, or a feed that has not reached 15:55 yet.
    """
    rows = []
    for b in m5 or []:
        if not getattr(b, "complete", True):
            continue
        loc = _ny(int(b.t))
        if loc.strftime("%Y-%m-%d") != day:
            continue
        m = _hms(loc)
        if m < SESSION_OPEN[0] * 60 + SESSION_OPEN[1] or m > ENTRY_BAR[0] * 60 + ENTRY_BAR[1]:
            continue
        rows.append((loc, b))
    if not rows:
        return None
    rows.sort(key=lambda x: int(x[1].t))
    loc, last = rows[-1]
    if (loc.hour, loc.minute) != ENTRY_BAR:
        return None
    hi = max(float(b.h) for _, b in rows)
    lo = min(float(b.l) for _, b in rows)
    close = float(last.c)
    return {"date": day, "hi": hi, "lo": lo, "close": close, "ibs": ibs_of(close, hi, lo),
            "bar_t": int(last.t), "ts": int(last.t) + BAR_SEC}


def daily_context(daily, today: str, price: float, today_hi: float | None = None,
                  today_lo: float | None = None) -> dict:
    """SMA200 and Wilder ATR14 as they stand at 15:55 New York today.

    Uses only daily bars BEFORE today plus today's partial bar (today's high/low up
    to 15:55 and the 15:55 price as the close), so nothing after the entry is used.
    """
    prior = [d for d in (daily or []) if str(d.get("date", "")) < today]
    out = {"sma200": None, "atr": None, "prior_n": len(prior)}
    if len(prior) < ATR_DAYS + 20:
        return out
    if len(prior) >= SMA_DAYS - 1:
        tail = prior[-(SMA_DAYS - 1):]
        out["sma200"] = (sum(float(d["c"]) for d in tail) + float(price)) / SMA_DAYS
    hi = float(today_hi) if today_hi is not None else float(price)
    lo = float(today_lo) if today_lo is not None else float(price)
    seq = prior + [{"h": hi, "l": lo, "c": float(price)}]
    trs: list[float] = []
    prev_c = None
    for d in seq:
        h, l, c = float(d["h"]), float(d["l"]), float(d["c"])
        tr = (h - l) if prev_c is None else max(h - l, abs(h - prev_c), abs(l - prev_c))
        trs.append(tr)
        prev_c = c
    if len(trs) >= ATR_DAYS + 1:
        atr = sum(trs[:ATR_DAYS]) / ATR_DAYS
        for tr in trs[ATR_DAYS:]:
            atr = (atr * (ATR_DAYS - 1) + tr) / ATR_DAYS
        out["atr"] = atr
    return out


def trade_id(symbol: str, day: str) -> str:
    return f"IBS-{str(symbol).upper()}:{day}"


def make_plan(*, entry: float, atr: float, stop_atr: float, ibs: float, threshold: float,
              exit_threshold: float, max_hold: int, sma200: float | None, trend_ok: bool,
              day: str, bar_t: int, ts: int, cost_pct: float) -> dict:
    entry = round(float(entry), 2)
    risk_pts = float(stop_atr) * float(atr)
    stop = round(entry - risk_pts, 2)
    return {"entry": entry, "stop": stop, "atr": float(atr), "stop_atr": float(stop_atr),
            "risk_points": round(entry - stop, 2) or risk_pts, "ibs": float(ibs),
            "threshold": float(threshold), "exit_threshold": float(exit_threshold),
            "max_hold": int(max_hold), "cost_pct": float(cost_pct),
            "sma200": sma200, "trend_ok": bool(trend_ok), "day": day,
            "bar_t": int(bar_t), "ts": int(ts)}


def new_trade(plan: dict, *, symbol: str, now: datetime) -> dict:
    now_dt = _parse_dt(now) or _utcnow()
    return {
        "id": trade_id(symbol, plan["day"]),
        "symbol": str(symbol).upper(),
        "side": "BUY",
        "status": "ACTIVE",
        "session_date": plan["day"],
        "opened_at": now_dt.isoformat(),
        "bar_t": int(plan["bar_t"]),
        "entry_ts": int(plan["ts"]),
        "entry": round(float(plan["entry"]), 2),
        "stop": round(float(plan["stop"]), 2),
        "atr": round(float(plan["atr"]), 2),
        "stop_atr": float(plan["stop_atr"]),
        "risk_points": round(float(plan["risk_points"]), 2),
        "ibs": round(float(plan["ibs"]), 4),
        "threshold": float(plan["threshold"]),
        "exit_threshold": float(plan["exit_threshold"]),
        "max_hold": int(plan["max_hold"]),
        "cost_pct": float(plan["cost_pct"]),
        "sma200": None if plan.get("sma200") is None else round(float(plan["sma200"]), 2),
        "trend_ok": bool(plan.get("trend_ok", True)),
        "hold_days": 0,
        "exit_price": None,
        "exit_kind": None,
        "closed_at": None,
        "r_gross": None,
        "r_result": None,
        "updated_at": now_dt.isoformat(),
    }


def net_r(gross: float, entry: float, risk_points: float, cost_pct: float) -> float:
    """R after the round-trip cost in % of price, taken off wins and losses alike."""
    gross = float(gross)
    if risk_points <= 0:
        return round(gross, 2)
    cost_r = (float(entry) * float(cost_pct) / 100.0) / float(risk_points)
    return round(gross - cost_r, 2)


def _finish(t: dict, exit_price: float, exit_kind: str, exit_ts: int, held: int,
            now: datetime) -> dict:
    entry = float(t["entry"])
    risk = float(t.get("risk_points") or (entry - float(t["stop"]))) or 1.0
    gross = (float(exit_price) - entry) / risk
    t["status"] = "CLOSED"
    t["hold_days"] = int(held)
    t["exit_price"] = round(float(exit_price), 2)
    t["exit_kind"] = exit_kind
    t["closed_at"] = _iso_ts(exit_ts)
    t["r_gross"] = round(gross, 4)
    t["r_result"] = net_r(gross, entry, risk, float(t.get("cost_pct", DEFAULT_COST_PCT)))
    t["updated_at"] = now.isoformat()
    return t


def _is_friday(day: str) -> bool:
    try:
        return datetime.strptime(str(day), "%Y-%m-%d").weekday() == 4
    except (TypeError, ValueError):
        return False


def advance_trade(trade: dict, m5, now, close_friday: bool = True) -> dict:
    """Advance one IBS trade with closed M5 bars. Pure: returns a copy.

    Only bars starting at or after the entry bar's close act on the trade:
      * stop first: a bar whose low reaches the stop closes the trade at the stop
        price (or at the bar's open when it gapped below the stop);
      * then, at each later session's 15:55 New York (the 15:50 bar close): IBS of
        that session above exit_threshold -> close at the 15:55 price; otherwise
        on the max_hold-th session -> close at the 15:55 price (TIME).
      * close_friday (prop guard): a Friday session closes at its 15:55 price even
        when IBS is neutral, so the position is flat before the weekend.
    """
    t = dict(trade)
    if t.get("status") not in OPEN_STATES:
        return t
    now_dt = _parse_dt(now) or _utcnow()
    now_ts = int(now_dt.timestamp())
    entry = float(t["entry"])
    stop = float(t["stop"])
    risk = float(t.get("risk_points") or 0.0) or max(entry - stop, 0.0)
    exit_thr = float(t.get("exit_threshold", DEFAULT_EXIT_THRESHOLD))
    max_hold = int(t.get("max_hold", DEFAULT_MAX_HOLD))
    entry_day = str(t.get("session_date") or "")
    after = int(t.get("bar_t") or 0) + BAR_SEC
    bars = sorted((b for b in (m5 or [])
                   if getattr(b, "complete", True) and int(b.t) >= after
                   and int(b.t) + BAR_SEC <= now_ts), key=lambda b: int(b.t))

    sessions = sorted({_ny(int(b.t)).strftime("%Y-%m-%d") for b in bars
                       if _ny(int(b.t)).strftime("%Y-%m-%d") > entry_day})
    # bars of the entry session itself, after the 15:55 entry: stop can still be hit
    entry_tail = [b for b in bars if _ny(int(b.t)).strftime("%Y-%m-%d") == entry_day]
    held = 0
    exited = None
    for b in entry_tail:
        if float(b.l) <= stop + _EPS:
            px = stop if float(b.o) >= stop else float(b.o)
            exited = (px, "SL", int(b.t) + BAR_SEC)
            break
    if exited is None:
        for idx, day in enumerate(sessions, start=1):
            held = idx
            day_bars = [b for b in bars
                        if _ny(int(b.t)).strftime("%Y-%m-%d") == day
                        and _hms(_ny(int(b.t))) <= ENTRY_BAR[0] * 60 + ENTRY_BAR[1]]
            for b in day_bars:
                if float(b.l) <= stop + _EPS:
                    px = stop if float(b.o) >= stop else float(b.o)
                    exited = (px, "SL", int(b.t) + BAR_SEC)
                    break
            if exited is not None:
                break
            st = session_stats(bars, day)
            if st is None:
                continue
            if st["ibs"] > exit_thr:
                exited = (st["close"], "IBS", st["ts"])
                break
            if close_friday and _is_friday(day):
                exited = (st["close"], "FRI", st["ts"])
                break
            if idx >= max_hold:
                exited = (st["close"], "TIME", st["ts"])
                break
    if exited is not None:
        px, kind, ts = exited
        t["hold_days"] = held
        return _finish(t, px, kind, ts, held, now_dt)

    # Safety net: the M5 window (about a month) no longer reaches the trade.
    opened = _parse_dt(t.get("opened_at")) or now_dt
    if now_dt - opened > timedelta(days=MAX_TRADE_AGE_DAYS):
        if bars:
            ts = int(bars[-1].t) + BAR_SEC
            px = float(bars[-1].c)
        else:
            ts, px = now_ts, entry
        return _finish(t, px, "TIME", ts, held, now_dt)

    changed = False
    if held != int(t.get("hold_days") or 0):
        t["hold_days"] = held
        changed = True
    if changed:
        t["updated_at"] = now_dt.isoformat()
    return t


# ------------------------------------------------------------ messages
def _px(v) -> str:
    try:
        return f"{float(v):,.2f}".replace(",", " ")
    except (TypeError, ValueError):
        return "—"


def _r_txt(r) -> str:
    try:
        return f"{float(r):+.2f}R"
    except (TypeError, ValueError):
        return "—"


def _pair(symbol: str) -> str:
    s = str(symbol or "").upper()
    if s in ("^NDX", "NDX"):
        return "Nasdaq 100"
    if s in ("^IXIC", "IXIC"):
        return "Nasdaq Composite"
    return notify._pair(symbol)


def format_alert(trade: dict, risk) -> str:
    """The Telegram card for a new IBS buy signal (HTML, like the ALSR cards)."""
    entry = float(trade["entry"])
    stop = float(trade["stop"])
    pts = float(trade["risk_points"])
    amount = float(risk.account_equity) * float(risk.risk_percent) / 100.0
    per_point = amount / pts if pts > 0 else 0.0
    when = warsaw_str(datetime.fromtimestamp(int(trade["entry_ts"]), tz=timezone.utc))
    lines = [
        f"<b>{notify._esc(_pair(trade['symbol']))} · денна · IBS</b>",
        f"🟢 <b>BUY</b> — IBS {float(trade['ibs']):.3f} < {float(trade['threshold']):.2f}: "
        f"ціна в нижніх {float(trade['threshold']) * 100:.0f}% денного діапазону",
        "",
        f"Вхід по ринку ≈ <b>{_px(entry)}</b> (15:55 за Нью-Йорком · {notify._esc(when)} за Варшавою)",
        f"Стоп <b>{_px(stop)}</b> (−{pts:.1f} п. · {float(trade['stop_atr']):g}×ATR14 {_px(trade['atr'])})",
        f"Вихід: щодня о 15:55 NY — закрити, коли IBS > {float(trade['exit_threshold']):.2f}; "
        f"не довше {int(trade['max_hold'])} сесій; стоп-ордер обов'язково.",
    ]
    if trade.get("sma200") is not None:
        mark = "✓" if trade.get("trend_ok") else "✗"
        lines.append(f"Тренд: ціна вище SMA200 {_px(trade['sma200'])} {mark}")
    lines += [
        "",
        f"Ризик {float(risk.risk_percent):g}% = {amount:.2f} USD на {pts:.1f} п. → "
        f"≈{per_point:.2f} USD за 1 пункт індексу",
        f"<i>Окрема стратегія IBS (Yahoo ^NDX), у ліміти й журнал ALSR не входить. "
        f"Не наказ брокеру.</i>",
    ]
    return "\n".join(lines)


def _duration(trade: dict) -> str:
    a, b = _parse_dt(trade.get("opened_at")), _parse_dt(trade.get("closed_at"))
    if a is None or b is None:
        return ""
    days = max(0, (b.date() - a.date()).days)
    return f"{days} дн." if days else "менше дня"


def format_trade_update(trade: dict, kind: str) -> str:
    """Telegram message when a tracked IBS trade closes."""
    side = "🟢 BUY"
    entry = _px(trade.get("entry"))
    r_txt = _r_txt(trade.get("r_result"))
    ek = str(trade.get("exit_kind") or "")
    px = _px(trade.get("exit_price"))
    held = int(trade.get("hold_days") or 0)
    lines = [
        f"<b>{notify._esc(_pair(trade.get('symbol')))} {side} · IBS</b>",
        "<i>IBS Nasdaq · окремо від ALSR</i>",
        "",
    ]
    if ek == "SL":
        lines += [
            f"🛑 <b>Стоп {px} — угоду закрито</b>",
            "",
            f"Ціна зачепила стоп-ордер. Результат: <b>{r_txt}</b>.",
            f"Вхід {entry} · стоп {px} · ризик {float(trade.get('risk_points') or 0):.1f} п.",
        ]
    elif ek == "IBS":
        lines += [
            f"✅ <b>Вихід за IBS {px} — угоду закрито</b>",
            "",
            f"IBS дня перевищив {float(trade.get('exit_threshold', 0.9)):.2f} о 15:55 NY — "
            f"закрийте позицію. Результат: <b>{r_txt}</b>.",
            f"Вхід {entry} · утримання {held} сес.",
        ]
    elif ek == "FRI":
        lines += [
            f"📅 <b>Перед вихідними — закриття по ринку {px}</b>",
            "",
            f"П'ятниця, 15:55 NY: позицію закрито, щоб не тримати через вихідні. Результат: <b>{r_txt}</b>.",
            f"Вхід {entry} · утримання {held} сес.",
        ]
    else:  # TIME
        lines += [
            f"⌛ <b>{int(trade.get('max_hold', DEFAULT_MAX_HOLD))} сесій — вихід по ринку {px}</b>",
            "",
            f"Максимальний час утримання вийшов, закрийте позицію за ринком. Результат: <b>{r_txt}</b>.",
            f"Вхід {entry} · утримання {held} сес.",
        ]
    dur = _duration(trade)
    tail = " · ".join(x for x in (f"Вхід {entry}", f"тривалість {dur}" if dur else "") if x)
    if tail:
        lines += ["", f"<i>{notify._esc(tail)} · {notify._esc(str(trade.get('id') or ''))}</i>"]
    return "\n".join(lines)


def required_messages(trade: dict) -> list[tuple[str, str, str]]:
    """Every update this trade's saved state requires, as (key, kind, text)."""
    tid = str(trade.get("id") or "")
    out: list[tuple[str, str, str]] = []
    if trade.get("status") == "CLOSED":
        out.append((f"ibs-update:{tid}:CLOSED", "CLOSED", format_trade_update(trade, "CLOSED")))
    return out


def trade_summary_line(trade: dict) -> str:
    tid = trade.get("id")
    head = f"IBS Nasdaq: BUY {tid}"
    status = trade.get("status")
    if status == "CLOSED":
        return (f"{head} — закрито ({trade.get('exit_kind')}) по {float(trade.get('exit_price') or 0):.2f}, "
                f"результат {_r_txt(trade.get('r_result'))}, сесій {int(trade.get('hold_days') or 0)}")
    return f"{head} — відкрита, сесій {int(trade.get('hold_days') or 0)}, стоп {float(trade.get('stop') or 0):.2f}"


# ------------------------------------------------------------ store glue
def _mark_day(store, today: str, key: str) -> None:
    try:
        store.set_setting(key, today)
    except Exception:  # noqa: BLE001 - a broken store must not stop the scan
        pass


def open_trade_for(store, symbol: str = "^NDX") -> dict | None:
    """The tracked IBS trade currently open on this symbol, if any."""
    try:
        rows = store.list_ibs_trades(statuses=list(OPEN_STATES), limit=20)
    except Exception:  # noqa: BLE001 - a broken store must not stop the scan
        return None
    sym = str(symbol).upper()
    for t in rows:
        if str(t.get("symbol", "")).upper() == sym:
            return t
    return None


def advance_open(store, now, send: bool = True, sender=None) -> list[str]:
    """Advance every open IBS trade and send the close message.

    Fetches ^NDX M5 only when an IBS trade is open, so a quiet book costs nothing.
    Never raises into the ALSR scan; storage/network errors are caught and logged.
    """
    notes: list[str] = []
    try:
        rows = store.list_ibs_trades(statuses=list(OPEN_STATES), limit=20)
    except Exception as exc:  # noqa: BLE001
        store.log("warn", "ibs", f"журнал IBS недоступний: {exc}")
        return notes
    if not rows:
        return notes
    now_dt = _parse_dt(now) or _utcnow()
    env = _env()
    close_friday = bool(getattr(env, "ibs_close_friday", True)) if env is not None else True
    cache: dict[str, list | None] = {}
    for old in rows:
        sym = str(old.get("symbol") or "^NDX")
        if sym not in cache:
            try:
                cache[sym] = fetch_m5(sym)
            except Exception as exc:  # noqa: BLE001
                store.log("warn", "ibs", f"{sym}: M5 не завантажено — {exc}")
                cache[sym] = None
        m5 = cache[sym]
        if not m5:
            continue
        t = advance_trade(old, m5, now_dt, close_friday=close_friday)
        if t != old:
            try:
                store.save_ibs_trade(t)
            except Exception as exc:  # noqa: BLE001
                store.log("error", "ibs", f"угоду {t.get('id')} не збережено: {exc}")
                continue
            line = trade_summary_line(t)
            notes.append(line)
            if t.get("status") == "CLOSED" or t.get("hold_days") != old.get("hold_days"):
                store.log("info", "ibs", line)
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
                outcome, err = sender(key, "ibs_update", text)
            except Exception as exc:  # noqa: BLE001
                outcome, err = "error", str(exc)
            if outcome == "sent":
                line = f"IBS Nasdaq: оновлення ({kind}) надіслано"
                store.log("info", "ibs", line)
                notes.append(line)
            elif outcome == "error":
                store.log("error", "ibs", f"оновлення {t.get('id')} ({kind}): {err}")
    return notes


def maybe_entry(store, now, env=None, send: bool = True, sender=None,
                m5=None, daily=None) -> list[str]:
    """Check the 15:55 New York IBS condition once per day and send the BUY card.

    Runs on every scan, but does anything only inside the entry window
    (15:55-16:05 New York by default) on a weekday and only once per NY date
    (setting `ibs_check_day`). `m5`/`daily` can be passed in tests; otherwise the
    module fetches ^NDX from Yahoo itself.
    """
    notes: list[str] = []
    env = env or _env()
    if env is None or not bool(getattr(env, "enable_ibs", False)):
        return notes
    now_dt = _parse_dt(now) or _utcnow()
    local = now_dt.astimezone(NY)
    if local.weekday() >= 5:
        return notes
    minutes = local.hour * 60 + local.minute
    start = ENTRY_HHMM[0] * 60 + ENTRY_HHMM[1]
    window = int(getattr(env, "ibs_window_min", DEFAULT_WINDOW_MIN) or DEFAULT_WINDOW_MIN)
    if not (start <= minutes < start + window):
        return notes
    today = local.strftime("%Y-%m-%d")
    try:
        if store.get_setting("ibs_check_day", "") == today:
            return notes
    except Exception:  # noqa: BLE001
        pass
    symbol = str(getattr(env, "ibs_symbol", "^NDX") or "^NDX").upper()
    open_t = open_trade_for(store, symbol)
    if open_t is not None:
        _mark_day(store, today, "ibs_check_day")
        note = f"IBS Nasdaq: пропущено — вже є відкрита угода {open_t.get('id')}"
        notes.append(note)
        try:
            store.log("info", "ibs", note)
        except Exception:  # noqa: BLE001
            pass
        return notes
    if m5 is None:
        try:
            m5 = fetch_m5(symbol)
        except Exception as exc:  # noqa: BLE001
            try:
                store.log("warn", "ibs", f"{symbol}: M5 не завантажено — {exc}")
            except Exception:  # noqa: BLE001
                pass
            return notes
    st = session_stats(m5, today)
    if st is None:
        # Before 16:00 NY the feed may just be a minute short of the 15:50 bar -
        # try again on the next scan. After 16:00 the session is over: no entry.
        if minutes >= 16 * 60:
            _mark_day(store, today, "ibs_check_day")
            note = (f"IBS Nasdaq: {today} — немає бара 15:50 NY "
                    f"(вихідний, коротка сесія або дані із запізненням), входу немає")
            notes.append(note)
            try:
                store.log("info", "ibs", note)
            except Exception:  # noqa: BLE001
                pass
        return notes
    thr = float(getattr(env, "ibs_threshold", DEFAULT_THRESHOLD))
    if st["ibs"] >= thr - _EPS:
        _mark_day(store, today, "ibs_check_day")
        note = f"IBS Nasdaq: {today} IBS {st['ibs']:.3f} ≥ {thr:.2f} — умова входу не виконана"
        notes.append(note)
        try:
            store.log("info", "ibs", note)
        except Exception:  # noqa: BLE001
            pass
        return notes
    if daily is None:
        try:
            daily = fetch_daily(symbol)
        except Exception as exc:  # noqa: BLE001
            try:
                store.log("warn", "ibs", f"{symbol}: денні дані не завантажено — {exc}")
            except Exception:  # noqa: BLE001
                pass
            return notes
    ctx = daily_context(daily, today, st["close"], st["hi"], st["lo"])
    trend_on = bool(getattr(env, "ibs_trend_filter", True))
    sma200 = ctx.get("sma200")
    atr = ctx.get("atr")
    if atr is None or atr <= 0 or (trend_on and sma200 is None):
        _mark_day(store, today, "ibs_check_day")
        note = f"IBS Nasdaq: {today} — мало денних даних для ATR14/SMA200, пропущено"
        notes.append(note)
        try:
            store.log("warn", "ibs", note)
        except Exception:  # noqa: BLE001
            pass
        return notes
    trend_ok = (sma200 is not None and st["close"] > sma200) if trend_on else True
    if not trend_ok:
        _mark_day(store, today, "ibs_check_day")
        note = (f"IBS Nasdaq: {today} IBS {st['ibs']:.3f}, але ціна {st['close']:.2f} ≤ "
                f"SMA200 {sma200:.2f} — фільтр тренду, пропущено")
        notes.append(note)
        try:
            store.log("info", "ibs", note)
        except Exception:  # noqa: BLE001
            pass
        return notes
    plan = make_plan(
        entry=st["close"], atr=atr,
        stop_atr=float(getattr(env, "ibs_stop_atr", DEFAULT_STOP_ATR)),
        ibs=st["ibs"], threshold=thr,
        exit_threshold=float(getattr(env, "ibs_exit_threshold", DEFAULT_EXIT_THRESHOLD)),
        max_hold=int(getattr(env, "ibs_max_hold", DEFAULT_MAX_HOLD)),
        sma200=sma200, trend_ok=trend_ok, day=today, bar_t=st["bar_t"], ts=st["ts"],
        cost_pct=float(getattr(env, "ibs_cost_pct", DEFAULT_COST_PCT)),
    )
    trade = new_trade(plan, symbol=symbol, now=now_dt)
    summary_line = (f"IBS Nasdaq: {today} BUY {trade['entry']:.2f}, стоп {trade['stop']:.2f} "
                    f"(−{trade['risk_points']:.1f} п.), IBS {trade['ibs']:.3f}, ATR {trade['atr']:.1f}")
    if not send or sender is None:
        notes.append(summary_line)
        return notes
    text = format_alert(trade, env.risk)
    key = f"ibs:{symbol}:{today}"
    try:
        outcome, err = sender(key, "ibs", text)
    except Exception as exc:  # noqa: BLE001
        outcome, err = "error", str(exc)
    if outcome == "sent":
        try:
            if store.get_ibs_trade(trade["id"]) is None:
                store.save_ibs_trade(trade)
        except Exception as exc:  # noqa: BLE001
            store.log("warn", "ibs", f"угоду {trade['id']} не збережено: {exc}")
        _mark_day(store, today, "ibs_check_day")
        notes.append(summary_line)
        try:
            store.log("info", "ibs", summary_line)
        except Exception:  # noqa: BLE001
            pass
    elif outcome == "skipped":
        _mark_day(store, today, "ibs_check_day")
    else:
        try:
            store.log("error", "ibs", f"{summary_line}: {err}")
        except Exception:  # noqa: BLE001
            pass
    return notes


# ------------------------------------------------------------ stats
def summary(trades: list[dict]) -> dict:
    """Stats for the IBS book only (never mixed with the ALSR journal)."""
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
    """Short Telegram block for /stats: the IBS book, separate from ALSR."""
    s = summary_now
    lines = [
        "",
        "<b>IBS Nasdaq (окремо від ALSR, у ліміти й статистику ALSR не входить)</b>",
    ]
    for t in (open_trades or [])[:3]:
        lines.append(
            f"• {notify._esc(_pair(str(t.get('symbol', ''))))} 🟢 BUY — відкрита · "
            f"вхід {_px(t.get('entry'))}, стоп {_px(t.get('stop'))} · "
            f"сесія {notify._esc(str(t.get('session_date') or ''))}, "
            f"утримання {int(t.get('hold_days') or 0)} сес."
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
