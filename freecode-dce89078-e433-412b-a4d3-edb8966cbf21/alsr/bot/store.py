"""Persistence layer.

Production uses Postgres (Render free Postgres or Neon/Supabase free tier) via
DATABASE_URL. If no database is configured the service falls back to a local SQLite
file so it still runs, and the dashboard reports that state honestly. Render's
ephemeral disk must never hold the only copy of live history.
"""
from __future__ import annotations

import json
import os
import sqlite3
import threading
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone

SCHEMA_PG = """
CREATE TABLE IF NOT EXISTS signals (
  id TEXT PRIMARY KEY,
  symbol TEXT NOT NULL,
  side TEXT NOT NULL,
  status TEXT NOT NULL,
  grade TEXT NOT NULL,
  score INTEGER NOT NULL,
  setup TEXT NOT NULL,
  created_at TIMESTAMPTZ NOT NULL,
  updated_at TIMESTAMPTZ NOT NULL,
  origin TEXT NOT NULL DEFAULT 'live',
  payload JSONB NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_signals_created ON signals (created_at DESC);
CREATE INDEX IF NOT EXISTS idx_signals_status ON signals (status);

CREATE TABLE IF NOT EXISTS events (
  id TEXT PRIMARY KEY,
  title TEXT NOT NULL,
  currency TEXT NOT NULL,
  impact TEXT NOT NULL,
  time_utc TIMESTAMPTZ NOT NULL,
  source TEXT NOT NULL,
  url TEXT,
  actual TEXT,
  forecast TEXT,
  previous TEXT,
  fetched_at TIMESTAMPTZ NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_events_time ON events (time_utc);

CREATE TABLE IF NOT EXISTS decisions (
  id SERIAL PRIMARY KEY,
  at TIMESTAMPTZ NOT NULL,
  verdict TEXT NOT NULL,
  session TEXT NOT NULL,
  details JSONB NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_decisions_at ON decisions (at DESC);

CREATE TABLE IF NOT EXISTS logs (
  id SERIAL PRIMARY KEY,
  at TIMESTAMPTZ NOT NULL,
  level TEXT NOT NULL,
  scope TEXT NOT NULL,
  message TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS messages (
  key TEXT PRIMARY KEY,
  sent_at TIMESTAMPTZ NOT NULL,
  kind TEXT NOT NULL,
  signal_id TEXT
);

CREATE TABLE IF NOT EXISTS settings (
  key TEXT PRIMARY KEY,
  value JSONB NOT NULL,
  updated_at TIMESTAMPTZ NOT NULL
);

-- Telegram delivery queue. A message that failed to send must be retried, not lost:
-- the signal status is saved before the message goes out, so a failed send used to
-- disappear for good and the owner saw a trade with no messages at all.
CREATE TABLE IF NOT EXISTS outbox (
  key TEXT PRIMARY KEY,
  kind TEXT NOT NULL,
  signal_id TEXT,
  text TEXT NOT NULL,
  created_at TIMESTAMPTZ NOT NULL,
  attempts INTEGER NOT NULL DEFAULT 0,
  last_error TEXT,
  last_try_at TIMESTAMPTZ
);

-- Harmonic indicator trades. Separate from `signals` on purpose: an indicator card
-- is tracked like an ALSR trade (TP1 half, break-even, 48h limit, result in R) but
-- it is NOT an ALSR setup - it spends no daily slot, blocks no ALSR entry and is
-- counted only in its own block of /stats and the dashboard.
CREATE TABLE IF NOT EXISTS harmonic_trades (
  id TEXT PRIMARY KEY,
  symbol TEXT NOT NULL,
  status TEXT NOT NULL,
  updated_at TIMESTAMPTZ NOT NULL,
  payload JSONB NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_harmonic_status ON harmonic_trades (status);
CREATE INDEX IF NOT EXISTS idx_harmonic_updated ON harmonic_trades (updated_at DESC);

-- IBS Nasdaq 100 book. Separate from `signals` and `harmonic_trades` on purpose:
-- a daily swing setup on ^NDX with its own tracking and its own /stats block; it
-- never spends an ALSR daily slot or opens an ALSR journal trade.
CREATE TABLE IF NOT EXISTS ibs_trades (
  id TEXT PRIMARY KEY,
  symbol TEXT NOT NULL,
  status TEXT NOT NULL,
  updated_at TIMESTAMPTZ NOT NULL,
  payload JSONB NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_ibs_status ON ibs_trades (status);
CREATE INDEX IF NOT EXISTS idx_ibs_updated ON ibs_trades (updated_at DESC);
"""

SCHEMA_SQLITE = """
CREATE TABLE IF NOT EXISTS signals (id TEXT PRIMARY KEY, symbol TEXT, side TEXT, status TEXT, grade TEXT,
  score INTEGER, setup TEXT, created_at TEXT, updated_at TEXT, origin TEXT, payload TEXT);
CREATE INDEX IF NOT EXISTS idx_signals_created ON signals (created_at DESC);
CREATE TABLE IF NOT EXISTS events (id TEXT PRIMARY KEY, title TEXT, currency TEXT, impact TEXT,
  time_utc TEXT, source TEXT, url TEXT, actual TEXT, forecast TEXT, previous TEXT, fetched_at TEXT);
CREATE TABLE IF NOT EXISTS decisions (id INTEGER PRIMARY KEY AUTOINCREMENT, at TEXT, verdict TEXT, session TEXT, details TEXT);
CREATE TABLE IF NOT EXISTS logs (id INTEGER PRIMARY KEY AUTOINCREMENT, at TEXT, level TEXT, scope TEXT, message TEXT);
CREATE TABLE IF NOT EXISTS messages (key TEXT PRIMARY KEY, sent_at TEXT, kind TEXT, signal_id TEXT);
CREATE TABLE IF NOT EXISTS settings (key TEXT PRIMARY KEY, value TEXT, updated_at TEXT);
CREATE TABLE IF NOT EXISTS outbox (key TEXT PRIMARY KEY, kind TEXT, signal_id TEXT, text TEXT,
  created_at TEXT, attempts INTEGER DEFAULT 0, last_error TEXT, last_try_at TEXT);
CREATE TABLE IF NOT EXISTS harmonic_trades (id TEXT PRIMARY KEY, symbol TEXT, status TEXT, updated_at TEXT, payload TEXT);
CREATE INDEX IF NOT EXISTS idx_harmonic_updated ON harmonic_trades (updated_at DESC);
CREATE TABLE IF NOT EXISTS ibs_trades (id TEXT PRIMARY KEY, symbol TEXT, status TEXT, updated_at TEXT, payload TEXT);
CREATE INDEX IF NOT EXISTS idx_ibs_updated ON ibs_trades (updated_at DESC);
"""

_LOOP = threading.Lock()


def decode_setting(value, default, backend: str = "sqlite"):
    """Turn a stored settings value back into Python, for BOTH backends.

    The two backends store the same `json.dumps(value)` string in columns of
    different types, and that difference is the whole bug:

      * SQLite keeps the JSON TEXT, so `json.loads` is needed to unwrap it;
      * Postgres stores it in JSONB, which parses the JSON on the way in, so
        psycopg hands back an already-decoded Python value - str, int, bool,
        dict, list or None - and calling json.loads on it again is wrong.

    The old code ran json.loads() on anything that was not a dict or list, so on
    Postgres a stored date arrived as 2026-12-01T19:28:00+00:00 with no quotes,
    failed to parse, and was swallowed into `default`. Every string setting read as
    None on Postgres. That is not cosmetic: `calendar_attempt_at` and
    `calendar_failed_at` are strings, so the calendar cooldown never saw its own
    stamps and the rate-limited feed was read on every single scan - exactly the 429
    loop the cooldown was added to stop. Local tests passed because SQLite decodes
    correctly; production stayed broken because it runs Postgres. Live proof
    2026-12-01: "Недоступні фіди: Economic calendar" every two minutes.

    So the backend decides, rather than guessing from the value. Guessing is wrong
    in a way that is easy to miss: a stored string "false" would come back as the
    boolean False, and a stored "123" as the number 123 - the same unwrapping that
    fixed dates would silently corrupt text settings.
    """
    if backend == "postgres":
        # Already decoded by psycopg's JSONB support: this IS the value. A stored
        # null arrives as None here, and must stay None - returning `default` would
        # make an explicitly cleared setting look like a missing one, which is the
        # difference between "no pause recorded" and "pause cleared".
        return value
    if isinstance(value, (dict, list)):
        return value
    try:
        return json.loads(value)
    except (TypeError, json.JSONDecodeError):
        return default


class Store:
    """Small storage facade. Both backends expose the same methods."""

    def __init__(self, database_url: str = "", sqlite_path: str | None = None) -> None:
        self.url = database_url
        self.backend = "postgres" if database_url.startswith(("postgres://", "postgresql://")) else "sqlite"
        self._sqlite_path = sqlite_path or os.environ.get("SQLITE_PATH", "/tmp/alsr_state.db")
        self._ready = False
        self._lock = _LOOP

    # ---------- connections ----------
    @contextmanager
    def _conn(self):
        if self.backend == "postgres":
            import psycopg
            from psycopg.rows import dict_row

            # Two production details learned the hard way with hosted Postgres:
            #  * A serverless provider (Neon) hibernates an idle database, and the
            #    first connection after that can take several seconds. Without a
            #    connect timeout the request hangs until gunicorn's 120s limit.
            #  * The same provider accepts "require" sslmode but returns a channel
            #    binding that plain libpq rejects. psycopg needs sslmode=require only,
            #    which the URL already carries, so nothing is overridden here.
            # prepare_threshold=0 is required by Neon's pooled endpoint. It runs
            # PgBouncer in transaction mode, which hands each statement to a different
            # backend and cannot keep prepared statements. psycopg caches them after
            # five executions by default, so without this the bot would work for a few
            # minutes and then fail every write with "prepared statement does not
            # exist". Disabling the cache costs a parse per query and prevents that.
            with psycopg.connect(self.url, row_factory=dict_row, connect_timeout=15,
                                 prepare_threshold=0) as conn:
                yield conn
                conn.commit()
        else:
            conn = sqlite3.connect(self._sqlite_path, check_same_thread=False)
            conn.row_factory = sqlite3.Row
            try:
                yield conn
                conn.commit()
            finally:
                conn.close()

    def init(self) -> None:
        with self._lock:
            if self._ready:
                return
            with self._conn() as conn:
                cur = conn.cursor()
                for stmt in (SCHEMA_PG if self.backend == "postgres" else SCHEMA_SQLITE).split(";"):
                    if stmt.strip():
                        cur.execute(stmt)
                # Older databases were created without the real calendar values.
                # Add the columns in place so an existing deployment keeps its data.
                for col in ("actual", "forecast", "previous"):
                    try:
                        if self.backend == "postgres":
                            cur.execute(f"ALTER TABLE events ADD COLUMN IF NOT EXISTS {col} TEXT")
                        else:
                            cur.execute(f"ALTER TABLE events ADD COLUMN {col} TEXT")
                    except Exception:  # noqa: BLE001 - column already exists
                        pass
            self._ready = True

    @staticmethod
    def _now() -> datetime:
        return datetime.now(timezone.utc)

    # ---------- signals ----------
    def save_signal(self, signal: dict) -> None:
        self.init()
        with self._conn() as conn:
            cur = conn.cursor()
            payload = json.dumps(signal, ensure_ascii=False)
            if self.backend == "postgres":
                cur.execute(
                    """INSERT INTO signals (id,symbol,side,status,grade,score,setup,created_at,updated_at,origin,payload)
                       VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)
                       ON CONFLICT (id) DO UPDATE SET status=EXCLUDED.status, updated_at=EXCLUDED.updated_at, payload=EXCLUDED.payload""",
                    (signal["id"], signal["symbol"], signal["side"], signal["status"], signal["grade"], signal["score"],
                     signal["setup"], signal["created_at"], signal["updated_at"], signal.get("origin", "live"), payload),
                )
            else:
                cur.execute(
                    """INSERT INTO signals (id,symbol,side,status,grade,score,setup,created_at,updated_at,origin,payload)
                       VALUES (?,?,?,?,?,?,?,?,?,?,?)
                       ON CONFLICT(id) DO UPDATE SET status=excluded.status, updated_at=excluded.updated_at, payload=excluded.payload""",
                    (signal["id"], signal["symbol"], signal["side"], signal["status"], signal["grade"], signal["score"],
                     signal["setup"], signal["created_at"], signal["updated_at"], signal.get("origin", "live"), payload),
                )

    def list_signals(self, statuses: list[str] | None = None, limit: int = 50) -> list[dict]:
        self.init()
        with self._conn() as conn:
            cur = conn.cursor()
            if statuses:
                marks = ",".join(["%s"] * len(statuses)) if self.backend == "postgres" else ",".join(["?"] * len(statuses))
                cur.execute(f"SELECT payload FROM signals WHERE status IN ({marks}) ORDER BY created_at DESC LIMIT {int(limit)}", tuple(statuses))
            else:
                cur.execute(f"SELECT payload FROM signals ORDER BY created_at DESC LIMIT {int(limit)}")
            rows = cur.fetchall()
        return [r["payload"] if isinstance(r["payload"], dict) else json.loads(r["payload"]) for r in rows]

    def get_signal(self, signal_id: str) -> dict | None:
        self.init()
        with self._conn() as conn:
            cur = conn.cursor()
            cur.execute("SELECT payload FROM signals WHERE id = %s" if self.backend == "postgres" else "SELECT payload FROM signals WHERE id = ?", (signal_id,))
            row = cur.fetchone()
        if not row:
            return None
        return row["payload"] if isinstance(row["payload"], dict) else json.loads(row["payload"])

    # ---------- harmonic trades ----------
    def save_harmonic_trade(self, trade: dict) -> None:
        self.init()
        with self._conn() as conn:
            cur = conn.cursor()
            payload = json.dumps(trade, ensure_ascii=False)
            if self.backend == "postgres":
                cur.execute(
                    """INSERT INTO harmonic_trades (id,symbol,status,updated_at,payload)
                       VALUES (%s,%s,%s,%s,%s)
                       ON CONFLICT (id) DO UPDATE SET status=EXCLUDED.status, updated_at=EXCLUDED.updated_at, payload=EXCLUDED.payload""",
                    (trade["id"], trade["symbol"], trade["status"], trade["updated_at"], payload),
                )
            else:
                cur.execute(
                    """INSERT INTO harmonic_trades (id,symbol,status,updated_at,payload)
                       VALUES (?,?,?,?,?)
                       ON CONFLICT(id) DO UPDATE SET status=excluded.status, updated_at=excluded.updated_at, payload=excluded.payload""",
                    (trade["id"], trade["symbol"], trade["status"], trade["updated_at"], payload),
                )

    def list_harmonic_trades(self, statuses: list[str] | None = None, limit: int = 50) -> list[dict]:
        self.init()
        with self._conn() as conn:
            cur = conn.cursor()
            if statuses:
                marks = ",".join(["%s"] * len(statuses)) if self.backend == "postgres" else ",".join(["?"] * len(statuses))
                cur.execute(f"SELECT payload FROM harmonic_trades WHERE status IN ({marks}) ORDER BY updated_at DESC LIMIT {int(limit)}", tuple(statuses))
            else:
                cur.execute(f"SELECT payload FROM harmonic_trades ORDER BY updated_at DESC LIMIT {int(limit)}")
            rows = cur.fetchall()
        return [r["payload"] if isinstance(r["payload"], dict) else json.loads(r["payload"]) for r in rows]

    def get_harmonic_trade(self, trade_id: str) -> dict | None:
        self.init()
        with self._conn() as conn:
            cur = conn.cursor()
            cur.execute("SELECT payload FROM harmonic_trades WHERE id = %s" if self.backend == "postgres" else "SELECT payload FROM harmonic_trades WHERE id = ?", (trade_id,))
            row = cur.fetchone()
        if not row:
            return None
        return row["payload"] if isinstance(row["payload"], dict) else json.loads(row["payload"])

    # ---------- IBS trades ----------
    def save_ibs_trade(self, trade: dict) -> None:
        self.init()
        with self._conn() as conn:
            cur = conn.cursor()
            payload = json.dumps(trade, ensure_ascii=False)
            if self.backend == "postgres":
                cur.execute(
                    """INSERT INTO ibs_trades (id,symbol,status,updated_at,payload)
                       VALUES (%s,%s,%s,%s,%s)
                       ON CONFLICT (id) DO UPDATE SET status=EXCLUDED.status, updated_at=EXCLUDED.updated_at, payload=EXCLUDED.payload""",
                    (trade["id"], trade["symbol"], trade["status"], trade["updated_at"], payload),
                )
            else:
                cur.execute(
                    """INSERT INTO ibs_trades (id,symbol,status,updated_at,payload)
                       VALUES (?,?,?,?,?)
                       ON CONFLICT(id) DO UPDATE SET status=excluded.status, updated_at=excluded.updated_at, payload=excluded.payload""",
                    (trade["id"], trade["symbol"], trade["status"], trade["updated_at"], payload),
                )

    def list_ibs_trades(self, statuses: list[str] | None = None, limit: int = 50) -> list[dict]:
        self.init()
        with self._conn() as conn:
            cur = conn.cursor()
            if statuses:
                marks = ",".join(["%s"] * len(statuses)) if self.backend == "postgres" else ",".join(["?"] * len(statuses))
                cur.execute(f"SELECT payload FROM ibs_trades WHERE status IN ({marks}) ORDER BY updated_at DESC LIMIT {int(limit)}", tuple(statuses))
            else:
                cur.execute(f"SELECT payload FROM ibs_trades ORDER BY updated_at DESC LIMIT {int(limit)}")
            rows = cur.fetchall()
        return [r["payload"] if isinstance(r["payload"], dict) else json.loads(r["payload"]) for r in rows]

    def get_ibs_trade(self, trade_id: str) -> dict | None:
        self.init()
        with self._conn() as conn:
            cur = conn.cursor()
            cur.execute("SELECT payload FROM ibs_trades WHERE id = %s" if self.backend == "postgres" else "SELECT payload FROM ibs_trades WHERE id = ?", (trade_id,))
            row = cur.fetchone()
        if not row:
            return None
        return row["payload"] if isinstance(row["payload"], dict) else json.loads(row["payload"])

    # ---------- events ----------
    def save_events(self, events: list[dict]) -> None:
        if not events:
            return
        self.init()
        with self._conn() as conn:
            cur = conn.cursor()
            for e in events:
                if self.backend == "postgres":
                    cur.execute(
                        """INSERT INTO events (id,title,currency,impact,time_utc,source,url,actual,forecast,previous,fetched_at)
                           VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)
                           ON CONFLICT (id) DO UPDATE SET actual=EXCLUDED.actual, forecast=EXCLUDED.forecast,
                             previous=EXCLUDED.previous, fetched_at=EXCLUDED.fetched_at""",
                        (e["id"], e["title"], e["currency"], e["impact"], e["time_utc"], e["source"], e.get("url"),
                         e.get("actual"), e.get("forecast"), e.get("previous"), self._now()),
                    )
                else:
                    cur.execute(
                        """INSERT INTO events (id,title,currency,impact,time_utc,source,url,actual,forecast,previous,fetched_at)
                           VALUES (?,?,?,?,?,?,?,?,?,?,?)
                           ON CONFLICT(id) DO UPDATE SET actual=excluded.actual, forecast=excluded.forecast,
                             previous=excluded.previous, fetched_at=excluded.fetched_at""",
                        (e["id"], e["title"], e["currency"], e["impact"], e["time_utc"], e["source"], e.get("url"),
                         e.get("actual"), e.get("forecast"), e.get("previous"), self._now().isoformat()),
                    )

    def list_events(self, start: datetime, end: datetime) -> list[dict]:
        self.init()
        with self._conn() as conn:
            cur = conn.cursor()
            if self.backend == "postgres":
                cur.execute("SELECT * FROM events WHERE time_utc >= %s AND time_utc <= %s ORDER BY time_utc LIMIT 300", (start, end))
                rows = cur.fetchall()
            else:
                # SQLite stores timestamps as text, so a string comparison breaks as
                # soon as one row carries an offset ("03:15:00-05:00"). Compare real
                # datetimes in Python instead; the table only holds a few hundred rows.
                cur.execute("SELECT * FROM events ORDER BY time_utc DESC LIMIT 800")
                rows = cur.fetchall()
        out = []
        for r in rows:
            d = dict(r)
            t = d["time_utc"]
            try:
                d["time_utc"] = t if isinstance(t, datetime) else datetime.fromisoformat(str(t))
            except (ValueError, TypeError):
                continue
            if d["time_utc"].tzinfo is None:
                d["time_utc"] = d["time_utc"].replace(tzinfo=timezone.utc)
            if start <= d["time_utc"] <= end:
                out.append(d)
        out.sort(key=lambda e: e["time_utc"])
        return out

    # ---------- decisions & logs ----------
    def log_decision(self, decision: dict) -> None:
        self.init()
        with self._conn() as conn:
            cur = conn.cursor()
            payload = json.dumps(decision["details"], ensure_ascii=False)
            if self.backend == "postgres":
                cur.execute("INSERT INTO decisions (at,verdict,session,details) VALUES (%s,%s,%s,%s)",
                            (decision["at"], decision["verdict"], decision["session"], payload))
            else:
                cur.execute("INSERT INTO decisions (at,verdict,session,details) VALUES (?,?,?,?)",
                            (decision["at"].isoformat(), decision["verdict"], decision["session"], payload))

    def list_decisions(self, limit: int = 20) -> list[dict]:
        self.init()
        with self._conn() as conn:
            cur = conn.cursor()
            cur.execute(f"SELECT * FROM decisions ORDER BY at DESC LIMIT {int(limit)}")
            rows = cur.fetchall()
        out = []
        for r in rows:
            d = dict(r)
            details = d.get("details")
            d["details"] = details if isinstance(details, list) else json.loads(details or "[]")
            t = d.get("at")
            d["at"] = t if isinstance(t, datetime) else datetime.fromisoformat(t) if t else None
            out.append(d)
        return out

    def log(self, level: str, scope: str, message: str) -> None:
        try:
            self.init()
            with self._conn() as conn:
                cur = conn.cursor()
                if self.backend == "postgres":
                    cur.execute("INSERT INTO logs (at,level,scope,message) VALUES (%s,%s,%s,%s)", (self._now(), level, scope, message))
                else:
                    cur.execute("INSERT INTO logs (at,level,scope,message) VALUES (?,?,?,?)", (self._now().isoformat(), level, scope, message))
        except Exception:  # noqa: BLE001 - logging must never break a scan
            pass

    def list_logs(self, limit: int = 30) -> list[dict]:
        self.init()
        with self._conn() as conn:
            cur = conn.cursor()
            cur.execute(f"SELECT * FROM logs ORDER BY at DESC LIMIT {int(limit)}")
            rows = cur.fetchall()
        out = []
        for r in rows:
            d = dict(r)
            t = d.get("at")
            d["at"] = t if isinstance(t, datetime) else datetime.fromisoformat(t) if t else None
            out.append(d)
        return out

    # ---------- message dedupe ----------
    def claim_message(self, key: str, kind: str, signal_id: str | None = None) -> bool:
        """Atomically claim a message key. False means it was already sent.

        Every exception used to be read as "already claimed". That is right for a
        duplicate key and catastrophic for anything else: if the INSERT failed because
        the connection dropped, the table was missing or the transaction timed out,
        the caller was told "already sent" and the message was never sent at all -
        silently, with no log line. The live consequence is exactly what the owner
        saw on 2026-12-02: signal 20261202-24C8 filled, ran to +2.2R and closed, the
        status was saved each scan, and Telegram received no fill, no break-even and
        no close. A trade with no messages looks like a bot that stopped working.

        So only a real duplicate counts as "already sent". Anything else is raised,
        so _send_once reports an error the owner can see instead of swallowing it.
        """
        self.init()
        with self._conn() as conn:
            cur = conn.cursor()
            try:
                if self.backend == "postgres":
                    cur.execute("INSERT INTO messages (key,sent_at,kind,signal_id) VALUES (%s,%s,%s,%s)",
                                (key, self._now(), kind, signal_id))
                else:
                    cur.execute("INSERT INTO messages (key,sent_at,kind,signal_id) VALUES (?,?,?,?)",
                                (key, self._now().isoformat(), kind, signal_id))
                return True
            except Exception as exc:  # noqa: BLE001
                if self._is_duplicate_key(exc):
                    return False
                raise

    @staticmethod
    def _is_duplicate_key(exc: Exception) -> bool:
        """True only for a unique-violation, never for a broken connection.

        PostgreSQL reports SQLSTATE 23505; SQLite raises IntegrityError with
        "UNIQUE constraint failed". Both are matched narrowly on purpose: the previous
        catch-all turned every storage failure into a dropped message.
        """
        if isinstance(exc, sqlite3.IntegrityError):
            return "unique" in str(exc).lower()
        code = getattr(exc, "sqlstate", None) or getattr(exc, "pgcode", None)
        if code == "23505":
            return True
        text = str(exc).lower()
        return "duplicate key" in text or "unique constraint" in text

    # ---------- outbox: messages that failed to send ----------
    def outbox_add(self, key: str, kind: str, text: str, signal_id: str | None = None,
                   error: str | None = None) -> None:
        """Queue a message that could not be delivered, so it is retried and not lost.

        The signal status is written to the database before the message is sent. If
        the send then failed, nothing retried it: the next scan saw the new status,
        produced no new event, and the owner never learned about the fill, the
        break-even or the close. The queue makes the retry explicit.
        """
        self.init()
        with self._conn() as conn:
            cur = conn.cursor()
            if self.backend == "postgres":
                cur.execute(
                    """INSERT INTO outbox (key,kind,signal_id,text,created_at,attempts,last_error,last_try_at)
                       VALUES (%s,%s,%s,%s,%s,0,%s,%s)
                       ON CONFLICT (key) DO UPDATE SET text=EXCLUDED.text, last_error=EXCLUDED.last_error""",
                    (key, kind, signal_id, text, self._now(), error, self._now()),
                )
            else:
                cur.execute(
                    """INSERT INTO outbox (key,kind,signal_id,text,created_at,attempts,last_error,last_try_at)
                       VALUES (?,?,?,?,?,0,?,?)
                       ON CONFLICT(key) DO UPDATE SET text=excluded.text, last_error=excluded.last_error""",
                    (key, kind, signal_id, text, self._now().isoformat(), error, self._now().isoformat()),
                )

    def outbox_take(self, limit: int = 5, max_attempts: int = 20,
                    stale_hours: int = 1) -> list[dict]:
        """Messages waiting to be retried, oldest first, with an attempt cap.

        The cap exists so a permanently undeliverable message (a chat that blocked the
        bot, a deleted chat id) cannot be retried forever and crowd out new ones.

        A capped message is not lost, though: it is picked up again once its last
        attempt is older than ``stale_hours``. Without that, a message that exhausted
        the cap stayed in the table forever - invisible to _flush_outbox, yet counted
        by /health, so the owner saw "pending_messages: 2" that could never clear.
        That is exactly what happened to two live trade messages killed by the <sub>
        markup defect: they burned all 20 attempts against a broken formatter and then
        had no path back once the formatter was fixed.

        The quiet period started at six hours, which made a capped message arrive up to
        six hours late - and that is exactly what the owner saw: notices about a trade
        turning up long after the trade itself. One hour is long enough to stop a
        permanently broken chat from crowding out new messages, and short enough that
        a recovered queue is noticed while the trade is still open.
        """
        self.init()
        cutoff = self._now() - timedelta(hours=stale_hours)
        cutoff_value = cutoff.isoformat() if self.backend == "sqlite" else cutoff
        with self._conn() as conn:
            cur = conn.cursor()
            if self.backend == "postgres":
                cur.execute(f"SELECT * FROM outbox WHERE attempts < {int(max_attempts)} "
                            f"OR last_try_at IS NULL OR last_try_at < %s "
                            f"ORDER BY created_at LIMIT {int(limit)}", (cutoff_value,))
            else:
                cur.execute(f"SELECT * FROM outbox WHERE attempts < {int(max_attempts)} "
                            f"OR last_try_at IS NULL OR last_try_at < ? "
                            f"ORDER BY created_at LIMIT {int(limit)}", (cutoff_value,))
            rows = cur.fetchall()
        return [dict(r) for r in rows]

    def outbox_reset_attempts(self) -> int:
        """Give every queued message a fresh attempt budget; returns rows touched.

        A message can burn its whole budget against a defect that is fixed in the next
        release. Without a reset the fix never reaches it, because the scheduler no
        longer picks it up - the queue looks stuck while the code is already correct.
        """
        self.init()
        with self._conn() as conn:
            cur = conn.cursor()
            cur.execute("SELECT COUNT(*) AS n FROM outbox")
            row = cur.fetchone()
            count = 0
            if row is not None:
                try:
                    count = int(row["n"])
                except (TypeError, KeyError, IndexError):
                    count = int(row[0])
            cur.execute("UPDATE outbox SET attempts = 0, last_try_at = NULL")
        return count

    def outbox_done(self, key: str) -> None:
        self.init()
        with self._conn() as conn:
            cur = conn.cursor()
            cur.execute("DELETE FROM outbox WHERE key = %s" if self.backend == "postgres"
                        else "DELETE FROM outbox WHERE key = ?", (key,))

    def outbox_fail(self, key: str, error: str) -> None:
        self.init()
        with self._conn() as conn:
            cur = conn.cursor()
            cur.execute("UPDATE outbox SET attempts = attempts + 1, last_error = %s, last_try_at = %s WHERE key = %s"
                        if self.backend == "postgres" else
                        "UPDATE outbox SET attempts = attempts + 1, last_error = ?, last_try_at = ? WHERE key = ?",
                        (error, self._now(), key) if self.backend == "postgres"
                        else (error, self._now().isoformat(), key))

    def outbox_exists(self, key: str) -> bool:
        """Is this exact message already waiting in the retry queue?

        The delivery guard needs to tell three states apart for one message:
        already sent (a row in ``messages``), waiting to be sent (a row here), and
        never sent at all (neither). Only the third case means the owner may have
        been left without the message, so the guard must not resend in the second.
        """
        self.init()
        with self._conn() as conn:
            cur = conn.cursor()
            cur.execute("SELECT 1 FROM outbox WHERE key = %s" if self.backend == "postgres"
                        else "SELECT 1 FROM outbox WHERE key = ?", (key,))
            return cur.fetchone() is not None

    def outbox_count(self) -> int:
        self.init()
        with self._conn() as conn:
            cur = conn.cursor()
            cur.execute("SELECT COUNT(*) AS n FROM outbox")
            row = cur.fetchone()
        return int(row["n"] if isinstance(row, dict) else row[0]) if row else 0

    def release_message(self, key: str) -> None:
        """Roll a claim back so a failed send can be retried."""
        self.init()
        with self._conn() as conn:
            cur = conn.cursor()
            cur.execute("DELETE FROM messages WHERE key = %s" if self.backend == "postgres" else "DELETE FROM messages WHERE key = ?", (key,))

    # ---------- health ----------
    def probe(self) -> tuple[bool, str]:
        """Is the configured database actually reachable right now?

        Reporting "persistent: true" from the URL alone would tell the owner his
        history is safe while a wrong password or an expired free instance is
        silently losing every trade. So the claim is made only after a real query
        succeeds, and the failure reason is returned for the dashboard.
        """
        try:
            self.init()
            with self._conn() as conn:
                cur = conn.cursor()
                cur.execute("SELECT 1 AS ok")
                cur.fetchone()
            return True, ""
        except Exception as exc:  # noqa: BLE001 - any failure means not usable
            return False, f"{type(exc).__name__}: {exc}"[:300]

    # ---------- settings ----------
    def get_setting(self, key: str, default):
        self.init()
        with self._conn() as conn:
            cur = conn.cursor()
            cur.execute("SELECT value FROM settings WHERE key = %s" if self.backend == "postgres" else "SELECT value FROM settings WHERE key = ?", (key,))
            row = cur.fetchone()
        if not row:
            return default
        return decode_setting(row["value"], default, self.backend)

    def set_setting(self, key: str, value) -> None:
        self.init()
        with self._conn() as conn:
            cur = conn.cursor()
            payload = json.dumps(value, ensure_ascii=False)
            if self.backend == "postgres":
                cur.execute(
                    "INSERT INTO settings (key,value,updated_at) VALUES (%s,%s,%s) ON CONFLICT (key) DO UPDATE SET value=EXCLUDED.value, updated_at=EXCLUDED.updated_at",
                    (key, payload, self._now()),
                )
            else:
                cur.execute(
                    "INSERT INTO settings (key,value,updated_at) VALUES (?,?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value, updated_at=excluded.updated_at",
                    (key, payload, self._now().isoformat()),
                )

    # ---------- state helpers ----------
    DEFAULT_STATE = {
        "last_run_at": None,
        "last_ok_at": None,
        "last_error": None,
        "paused": False,
        "runs_today": 0,
        "runs_day": None,
    }

    def state(self) -> dict:
        state = dict(self.DEFAULT_STATE)
        state.update(self.get_setting("scan_state", {}) or {})
        return state

    def set_state(self, **changes) -> dict:
        state = self.state()
        state.update(changes)
        self.set_setting("scan_state", state)
        return state

    def message_exists(self, key: str) -> bool:
        self.init()
        with self._conn() as conn:
            cur = conn.cursor()
            cur.execute("SELECT key FROM messages WHERE key = %s" if self.backend == "postgres" else "SELECT key FROM messages WHERE key = ?", (key,))
            return cur.fetchone() is not None
