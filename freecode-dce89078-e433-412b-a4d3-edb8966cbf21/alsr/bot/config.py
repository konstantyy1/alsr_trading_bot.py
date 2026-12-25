"""Runtime configuration. Secrets come from environment variables only."""
from __future__ import annotations

import os
from dataclasses import dataclass, field, replace

INTERNAL_TZ = "Europe/Warsaw"
LONDON_TZ = "Europe/London"
NY_TZ = "America/New_York"

SYMBOL = os.environ.get("SYMBOL", "EURUSD=X")
# 2.9.4: the five instruments the owner asked for on M5 — EUR/USD, gold (COMEX
# futures, Yahoo has no XAUUSD=X), bitcoin, ether and the Nasdaq 100 index. They are
# scanned when SYMBOLS is not set; SYMBOLS="A,B,C" still replaces the list, and
# SYMBOLS="EURUSD=X" keeps the old single-pair mode. Each symbol is its own stream:
# its own open-setup slot, daily signal allowance and daily loss stop.
DEFAULT_SYMBOLS = ["EURUSD=X", "GC=F", "BTC-USD", "ETH-USD", "^NDX"]
SYMBOLS = [s.strip().upper() for s in os.environ.get("SYMBOLS", "").split(",") if s.strip()] or list(DEFAULT_SYMBOLS)


def _f(name: str, default: float) -> float:
    try:
        return float(os.environ.get(name, default))
    except (TypeError, ValueError):
        return default


def _i(name: str, default: int) -> int:
    try:
        return int(os.environ.get(name, default))
    except (TypeError, ValueError):
        return default


@dataclass(frozen=True)
class Risk:
    """Conservative defaults. This is an analytics system, not an executor."""
    risk_percent: float = _f("RISK_PERCENT", 0.35)
    daily_loss_limit_r: float = _f("DAILY_LOSS_LIMIT_R", 1.5)
    max_open_setups: int = _i("MAX_OPEN_SETUPS", 3)
    min_rr: float = _f("MIN_RR", 1.6)
    # Thresholds raised from 70/85 after the 30-day backtest. Score >= 87 produced 18
    # trades at a 79% win rate and +14.86R, profitable in both halves of the month and
    # at 1.0/1.5/2.0 pips spread. Score 85-86 was already thin, and below 80 the win
    # rate dropped to ~33% in the first half. A+ moved to 92 so the top grade keeps
    # meaning "rarest", not "everything above the floor".
    #
    # WARNING (score scale fixed after 2.8.17): back then the parts could add up to
    # 115 and the total was clamped at 100, so a routine setup - aligned H4/H1, normal
    # ATR, no spike, assumed spread, no news - already collected about 90 points and
    # the 87 floor barely filtered anything. Since the fix 100 = every rule point met,
    # so the SAME numbers now mean a much stricter bar (87 = 87% of all 115 points).
    # These two values were chosen on the old inflated scale and are NOT re-validated
    # on the new one; do not tune them by eye - re-run the backtest with the fixed
    # engine first, and treat fewer signals as the expected consequence.
    min_score_ready: float = _f("MIN_SCORE_READY", 87)
    min_score_ap_lus: float = _f("MIN_SCORE_A_PLUS", 92)
    cost_pips: float = _f("COST_PIPS", 1.2)
    account_equity: float = _f("ACCOUNT_EQUITY", 10000)
    # Raised from 2 to 3 in 2.7.6 at the owner's request, and confirmed AFTER the R
    # accounting fix. On 59 days: 35 trades and +16.57R at a cap of 2, 40 trades and
    # +19.41R at a cap of 3. On the last 30 days: +7.84R at 2 and +6.84R at 3, so the
    # third slot is not uniformly better - it depends on whether the extra setups land
    # in a trending stretch. It still binds: without a cap the same period offers 51
    # signals, so this is a brake on a clustered day, not a target.
    # The 1.5R daily loss stop keeps the downside in check: it already ends the day
    # after two full losses, so a third setup only matters on a day that starts well.
    max_signals_per_day: int = _i("MAX_SIGNALS_PER_DAY", 3)
    # Backtest evidence for the default: over 30 days of real bars the Asia session
    # produced 20 trades and -13.11R, while every other session combined made +9.64R.
    # A 20,000-shuffle test put the chance of that being luck at 0.7%, and it held in
    # both halves of the month. Comma-separated names as shown by markettime.
    blocked_sessions: str = os.environ.get("BLOCKED_SESSIONS", "Asia")
    # Setups switched off by name, comma-separated, e.g. "FVG_PULLBACK". Empty = all
    # five setups are allowed. Measured on 154 trading days with the fixed 2.8.18
    # engine (two independent halves, EUR/USDT 5m proxy, bot's own trade lifecycle):
    # FVG_PULLBACK lost 7-9R in BOTH halves at every threshold 80-87, while
    # BREAKOUT_RETEST made money in both. With "FVG_PULLBACK" blocked at
    # MIN_SCORE_READY=77 the sample nearly doubled (97 signals vs 58) and went from
    # +4.3R to +28.8R, positive in both halves (WR 50%, PF 1.7, max DD -6R).
    # Names are matched case-insensitively against the setup keys in signals.SETUP_NAMES.
    blocked_setups: str = os.environ.get("BLOCKED_SETUPS", "")
    # Position management, measured on 59 days and then re-tested on 30:
    #   TP1 10% further than the structural target: +0.132R per trade,
    #   5th percentile of the paired bootstrap +0.015 — real, not noise.
    #   Break-even once 0.75R is banked: losers stop turning into full -1R losses.
    #
    # TP1_SCALE lived here until 2.7.6 and was removed: since 2.7.0 no target closes
    # a trade, so shifting TP1 changed nothing at all. Measured 1.0 / 1.1 / 1.2 on the
    # same bars - byte-identical results (+5.58R each). A setting that looks like it
    # does something but cannot is worse than no setting.
    break_even_at_r: float = _f("BREAK_EVEN_AT_R", 0.75)
    # Trailing stop since 2.7.0; start +2.0R and distance 0.75xATR since 2.7.6.
    #
    # Every number below was re-measured AFTER the R accounting was corrected
    # (2.7.6). Until then the backtest charged the spread a second time on top of a
    # result already expressed in R, which produced -1.18R stop-outs and -0.16R
    # break-evens. Those figures invalidated every earlier comparison, so this is a
    # fresh measurement on 59 days of real EUR/USD M5, 40 trades, with the live
    # lifecycle doing the replay:
    #
    #   rule                total R   30 days   spread 2.0   thirds all up?
    #   +1.5R / 1.0xATR     +16.79      -          -            no
    #   +2.0R / 1.0xATR     +19.41    +6.84      +9.39          no
    #   +2.0R / 0.75xATR    +21.07    +7.76     +10.47          no
    #
    # The third of the period in the middle is negative for every rule tried, so
    # "all thirds positive" is not a bar any variant passes - it is a property of
    # the sample, not a defect of one setting. The choice is made on the spread
    # column instead: 0.75xATR keeps the most when trading costs double.
    #
    # Why 0.75xATR is now accepted, after being rejected in 2.7.0: the earlier
    # rejection rested on numbers produced by the broken accounting, and the D13
    # artefact it was likened to was a 1-pip trail. A median 0.75xATR gap is 7.5
    # pips against a 1.2 pip spread, so a real stop order can sit there. The gain
    # is also not one lucky trade: the largest is +4.11R and the total without it
    # is still +16.96R.
    trail_start_r: float = _f("TRAIL_START_R", 2.0)
    trail_atr_mult: float = _f("TRAIL_ATR_MULT", 0.75)
    trail_min_pips: float = _f("TRAIL_MIN_PIPS", 1.5)


@dataclass(frozen=True)
class DataCfg:
    max_quote_age_sec: int = _i("MAX_QUOTE_AGE_SEC", 240)
    max_cross_deviation_pips: float = _f("MAX_CROSS_DEVIATION_PIPS", 12.0)
    max_spread_pips: float = _f("MAX_SPREAD_PIPS", 2.4)
    assumed_spread_pips: float = _f("ASSUMED_SPREAD_PIPS", 1.2)
    # An hour before a red release, not 20 minutes: a setup issued 40 minutes early
    # could already be filled and stopped out by the spike before the old window
    # even opened. The owner asked for this after the 2026-12-15 PPI signal.
    news_blackout_before_min: int = _i("NEWS_BLACKOUT_BEFORE_MIN", 60)
    news_blackout_after_min: int = _i("NEWS_BLACKOUT_AFTER_MIN", 15)
    # How early an already-open trade is told to close before a top-tier release.
    # Kept separate from the 60-minute entry blackout: blocking a new entry is cheap,
    # but closing a running position an hour ahead would give up too much of the move.
    news_close_before_min: int = _i("NEWS_CLOSE_BEFORE_MIN", 20)
    atr_spike_multiple: float = _f("ATR_SPIKE_MULTIPLE", 3.2)
    max_atr_m15_pips: float = _f("MAX_ATR_M15_PIPS", 45.0)
    min_risk_pips: float = _f("MIN_RISK_PIPS", 5.0)
    max_risk_pips: float = _f("MAX_RISK_PIPS", 35.0)


@dataclass(frozen=True)
class Env:
    telegram_token: str = os.environ.get("TELEGRAM_BOT_TOKEN", "")
    telegram_chat_id: str = os.environ.get("TELEGRAM_CHAT_ID", "")
    database_url: str = os.environ.get("DATABASE_URL", "")
    scan_token: str = os.environ.get("SCAN_TOKEN", "")
    dashboard_token: str = os.environ.get("DASHBOARD_TOKEN", "")
    webhook_secret: str = os.environ.get("TELEGRAM_WEBHOOK_SECRET", "")
    public_url: str = os.environ.get("PUBLIC_URL", "").rstrip("/")
    port: int = _i("PORT", 10000)
    poll_interval_min: int = _i("SCAN_INTERVAL_MIN", 5)
    enable_signals: bool = os.environ.get("ENABLE_SIGNALS", "true").lower() == "true"
    enable_news: bool = os.environ.get("ENABLE_NEWS", "true").lower() == "true"

    # Anything the bot sends that is NOT about a trade is off by default.
    #
    # The owner's rule, in his own words: if a message arrives on Telegram it must
    # be either a setup or news about one - nothing else. The channel had grown a
    # morning brief, an hourly check-in, three session-open notes and a daily
    # summary, all sending on their own schedule, so a real instruction about a live
    # trade could arrive between two market-colour paragraphs and be missed.
    #
    # The formatters are kept and the switch is one variable, so the reports can
    # come back without a code change if the owner ever wants them.
    enable_briefings: bool = os.environ.get("ENABLE_BRIEFINGS", "false").lower() == "true"

    # ONE proof-of-life message a day. The rule above still holds for everything else:
    # no briefings, no hourly colour, no session notes. This is the single deliberate
    # exception, asked for on 2026-12-14 after a silent Monday: with no message at all
    # he could not tell "no setup" from "the bot died". One short line a day makes
    # silence meaningful - if it does not arrive, something is wrong, and the message
    # itself says what. Sent on the first scan after this hour, Warsaw time, once per
    # day; if the instance was asleep it arrives late instead of not at all.
    enable_daily_status: bool = os.environ.get("ENABLE_DAILY_STATUS", "true").lower() == "true"
    daily_status_hour: int = _i("DAILY_STATUS_HOUR", 9)
    # Harmonic & Chart Patterns on M5 (EUR/USD): a port of the TradingView indicator
    # "Harmonic & Chart Patterns [AI-AlgoCode]" that the owner watches. Separate from
    # the ALSR setups - its cards are informational and never open a journal trade or
    # spend a daily signal slot. Works only if the ticker is one of the scanned pairs.
    enable_harmonic: bool = os.environ.get("ENABLE_HARMONIC", "true").lower() == "true"
    harmonic_symbol: str = os.environ.get("HARMONIC_SYMBOL", "EURUSD=X").strip().upper()
    # Only cards that trade WITH the higher-timeframe trend (the ALSR structure on
    # H4, falling back to H1 when H4 has no direction). Counter-trend patterns and a
    # market with no trend at all are skipped. false = send every confirmed pattern.
    harmonic_trend: bool = os.environ.get("HARMONIC_TREND", "true").lower() == "true"
    harmonic_trend_tfs: str = os.environ.get("HARMONIC_TREND_TF", "H4,H1")
    # 2.8.30: only these pattern families may become cards (substring match on the
    # pattern name: "Shark", "Bat", "5-0" = Bear/Bull Shark, Bat, 5-0 and ALT Bat).
    # On the 60-day EUR/USD sample these three families were the only ones with
    # drawdown of 1-2.5R each and a positive expectancy (+33.5R over 30 SELL trades
    # vs +27.4R over 128 trades for the whole book) - but the sample is small
    # (8-14 trades per family), so this is a filter to validate forward, not a
    # guarantee. "all" or an empty string sends every pattern again.
    harmonic_patterns: str = os.environ.get("HARMONIC_PATTERNS", "Shark,Bat,5-0")
    # 2.9.1: entry window ping. The card is sent with the market entry at
    # confirmation; if price has already left the entry when the owner reads it, a
    # limit order at the entry is never filled. While the trade is ACTIVE the bot
    # watches for price to move HARMONIC_CHASE_PIPS away from the entry (either
    # direction) and then touch the entry again within HARMONIC_ENTRY_WINDOW_HOURS of
    # the card, and then sends ONE "entry open again" message per trade. 0 = off.
    harmonic_chase_pips: float = _f("HARMONIC_CHASE_PIPS", 2.0)
    harmonic_entry_window_hours: float = _f("HARMONIC_ENTRY_WINDOW_HOURS", 12.0)
    # 2.9.0: IBS Nasdaq 100 (^NDX) - daily swing setup from the owner's screenshot
    # (15:55 NY, IBS = (Close-Low)/(High-Low) < 0.10 -> BUY), completed with rules
    # tested on 40 years of daily bars (backtest/ibs_results.md): stop 2xATR14,
    # exit when IBS > 0.9 or after 10 sessions, only above SMA200. Separate book:
    # its own table, /stats block and dashboard section, no ALSR slot spent.
    enable_ibs: bool = os.environ.get("ENABLE_IBS", "true").lower() == "true"
    ibs_symbol: str = os.environ.get("IBS_SYMBOL", "^NDX").strip().upper()
    ibs_threshold: float = _f("IBS_THRESHOLD", 0.10)
    ibs_exit_threshold: float = _f("IBS_EXIT_THRESHOLD", 0.90)
    ibs_max_hold: int = _i("IBS_MAX_HOLD", 10)
    ibs_stop_atr: float = _f("IBS_STOP_ATR", 2.0)
    ibs_trend_filter: bool = os.environ.get("IBS_TREND_FILTER", "true").lower() == "true"
    ibs_cost_pct: float = _f("IBS_COST_PCT", 0.05)
    ibs_window_min: int = _i("IBS_WINDOW_MIN", 10)
    # Prop guard: close an open IBS trade at Friday's 15:55 NY exit instead of
    # carrying it over the weekend (firms that forbid weekend holds). false = hold.
    ibs_close_friday: bool = os.environ.get("IBS_CLOSE_FRIDAY", "true").lower() == "true"
    risk: Risk = field(default_factory=Risk)
    data: DataCfg = field(default_factory=DataCfg)

    @property
    def telegram_ready(self) -> bool:
        return bool(self.telegram_token and self.telegram_chat_id)


ENV = Env()

_SETTING_CHAT = "telegram_chat_id"


def chat_id(store) -> str:
    """The chat to deliver to: the dashboard binding first, then the environment.

    Binding from the dashboard keeps the setup to one button and survives restarts
    once a database is attached, without editing service settings.
    """
    try:
        saved = store.get_setting(_SETTING_CHAT, None)
    except Exception:  # noqa: BLE001 - a broken store must not break the dashboard
        saved = None
    return str(saved or ENV.telegram_chat_id or "")


def bind_chat(store, value: str) -> str:
    """Remember the chat id. An empty value unbinds it."""
    store.set_setting(_SETTING_CHAT, value or None)
    return chat_id(store)


def telegram_ready(store) -> bool:
    return bool(ENV.telegram_token and chat_id(store))

PIP = 0.0001


@dataclass(frozen=True)
class Instrument:
    """Per-symbol pip size and limit multiplier (2.9.4).

    The ALSR numbers — risk 5-35 pips, ATR M15 <= 45 pips, spread/cost 1.2 pips —
    were calibrated on EUR/USD. Other markets quote in different units: gold moves
    in dollars (pip 0.1), BTC/ETH and Nasdaq in whole points (pip 1.0) with an ATR
    tens of times wider, so the same numbers would reject every setup there. `k`
    multiplies the pip limits, exactly as symK does in indicators/ALSR_BOT.pine.

    HONEST LIMIT: this scaling is an assumption. Nothing here was backtested on
    gold, BTC, ETH or the Nasdaq — the EUR/USD calibration is the only measured one.
    """
    symbol: str
    pip: float
    k: float
    kind: str


def instrument(symbol: str | None) -> Instrument:
    s = str(symbol or "").upper()
    if "XAU" in s or "GOLD" in s or s.startswith("GC="):
        return Instrument(s, 0.1, 1.0, "gold")
    if "BTC" in s or "ETH" in s:
        return Instrument(s, 1.0, 10.0, "crypto")
    if "NDX" in s or "NAS" in s or "US100" in s or s.startswith("NQ="):
        return Instrument(s, 1.0, 4.0, "nasdaq")
    return Instrument(s, PIP, 1.0, "fx")


def pip_for(symbol: str | None) -> float:
    return instrument(symbol).pip


def scale_for(symbol: str | None) -> float:
    return instrument(symbol).k


def pip_of(sig: dict | None) -> float:
    """Pip size of the instrument a stored signal/trade belongs to."""
    return instrument((sig or {}).get("symbol")).pip


def scaled_data_cfg(cfg: "DataCfg", symbol: str | None) -> "DataCfg":
    """DataCfg with every pip-denominated limit multiplied by the symbol's k."""
    k = scale_for(symbol)
    if k == 1.0:
        return cfg
    return replace(
        cfg,
        max_spread_pips=cfg.max_spread_pips * k,
        assumed_spread_pips=cfg.assumed_spread_pips * k,
        max_cross_deviation_pips=cfg.max_cross_deviation_pips * k,
        max_atr_m15_pips=cfg.max_atr_m15_pips * k,
        min_risk_pips=cfg.min_risk_pips * k,
        max_risk_pips=cfg.max_risk_pips * k,
    )
