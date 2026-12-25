"""SQLite persistence: events, send queue, device registry, recordings,
target run history, hourly values for the daily summary and error log.

A single connection guarded by a lock makes it safe for the worker threads
(dispatcher, scheduler, targets) that all write concurrently.
"""
from __future__ import annotations

import json
import logging
import sqlite3
import threading
import time
from pathlib import Path
from typing import Any, Iterable

from .events import Event, PRIO_EMERGENCY

SCHEMA = """
CREATE TABLE IF NOT EXISTS events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts REAL NOT NULL,
    event_type TEXT NOT NULL,
    category TEXT NOT NULL,
    target TEXT,
    freq_mhz REAL,
    summary TEXT,
    body TEXT,
    priority INTEGER DEFAULT 5,
    duration_s REAL,
    signal TEXT,
    signal_value REAL,
    lat REAL, lon REAL,
    photos INTEGER DEFAULT 0,
    audio INTEGER DEFAULT 0,
    extra TEXT,
    sent_at REAL
);
CREATE INDEX IF NOT EXISTS idx_events_ts ON events(ts);
CREATE INDEX IF NOT EXISTS idx_events_cat ON events(category, ts);

CREATE TABLE IF NOT EXISTS queue (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    priority INTEGER NOT NULL,
    ts REAL NOT NULL,
    event_json TEXT NOT NULL,
    attempts INTEGER DEFAULT 0,
    last_error TEXT,
    next_try REAL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS idx_queue_order ON queue(priority, ts);

CREATE TABLE IF NOT EXISTS registry (
    kind TEXT NOT NULL,
    key TEXT NOT NULL,
    first_seen REAL NOT NULL,
    last_seen REAL NOT NULL,
    count INTEGER DEFAULT 1,
    data TEXT,
    PRIMARY KEY (kind, key)
);
CREATE INDEX IF NOT EXISTS idx_registry_seen ON registry(kind, last_seen);

CREATE TABLE IF NOT EXISTS recordings (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts REAL NOT NULL,
    target TEXT,
    freq_mhz REAL,
    channel TEXT,
    duration_s REAL,
    path TEXT,
    signal TEXT,
    transcript TEXT,
    event_id INTEGER
);
CREATE INDEX IF NOT EXISTS idx_rec_ts ON recordings(ts);

CREATE TABLE IF NOT EXISTS target_runs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    target TEXT NOT NULL,
    started REAL NOT NULL,
    ended REAL,
    reason TEXT,
    events INTEGER DEFAULT 0,
    error TEXT
);
CREATE INDEX IF NOT EXISTS idx_runs_started ON target_runs(started);

CREATE TABLE IF NOT EXISTS errors (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts REAL NOT NULL,
    target TEXT,
    message TEXT
);
CREATE TABLE IF NOT EXISTS kv (key TEXT PRIMARY KEY, value TEXT);
CREATE TABLE IF NOT EXISTS tallies (
    hour INTEGER NOT NULL,
    key TEXT NOT NULL,
    keep TEXT NOT NULL,
    value REAL NOT NULL,
    info TEXT,
    PRIMARY KEY (hour, key)
);
"""


class ErrorThrottle:
    """Logs the same error at most once per `every_s`: a full disk or a locked database fails
    again every few seconds, and the log is on the same disk. Only the first report of an
    error that does not come from the database carries a traceback."""

    def __init__(self, logger, every_s: float = 60.0):
        self.log = logger
        self.every_s = every_s
        self._last: dict[str, float] = {}

    def report(self, where: str, e: BaseException) -> None:
        text = f"{where}: {type(e).__name__}: {e}"
        now = time.monotonic()
        last = self._last.get(text)
        if last is not None and now - last < self.every_s:
            return
        if len(self._last) > 100:
            self._last.clear()
        self._last[text] = now
        trace = e if last is None and not isinstance(e, sqlite3.Error) else None
        self.log.error("%s", text, exc_info=trace)


def _join(keep: str, old: tuple[float, str], new: tuple[float, str]) -> tuple[float, str]:
    """Join two (value, info) pairs by the keep rule of Storage.tally()."""
    if keep == "sum":
        return old[0] + new[0], new[1] or old[1]
    if keep == "min":
        return old if old[0] <= new[0] else new
    if keep == "max":
        return old if old[0] >= new[0] else new
    return new


class Storage:
    def __init__(self, path: str | Path):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._errors = ErrorThrottle(logging.getLogger("rtlsdr.db"))
        self._conn = sqlite3.connect(str(self.path), check_same_thread=False, timeout=30)
        self._conn.row_factory = sqlite3.Row
        with self._lock:
            self._conn.executescript("PRAGMA journal_mode=WAL; PRAGMA synchronous=NORMAL;")
            self._conn.executescript(SCHEMA)
            self._conn.commit()

    def close(self) -> None:
        with self._lock:
            self._conn.close()

    def migrate_categories(self, mapping: dict[str, str]) -> int:
        """Rewrite legacy (Turkish) category names to language-neutral keys."""
        n = 0
        with self._lock:
            for old, new in mapping.items():
                cur = self._conn.execute("UPDATE events SET category=? WHERE category=?", (new, old))
                n += cur.rowcount or 0
            self._conn.commit()
        muted = self.kv_get("muted_categories", [])
        if isinstance(muted, list) and any(m in mapping for m in muted):
            self.kv_set("muted_categories", [mapping.get(m, m) for m in muted])
            n += 1
        return n

    def _exec(self, sql: str, params: Iterable = ()) -> sqlite3.Cursor:
        with self._lock:
            try:
                cur = self._conn.execute(sql, tuple(params))
                self._conn.commit()
                return cur
            except sqlite3.Error:
                # a write whose commit failed would go in with the next one, and the caller tries again
                try:
                    self._conn.rollback()
                except sqlite3.Error:
                    pass
                raise

    def _query(self, sql: str, params: Iterable = ()) -> list[sqlite3.Row]:
        with self._lock:
            return self._conn.execute(sql, tuple(params)).fetchall()

    # ------------------------------------------------------------------ events
    def insert_event(self, ev: Event) -> int:
        cur = self._exec(
            "INSERT INTO events (ts,event_type,category,target,freq_mhz,summary,body,priority,duration_s,"
            "signal,signal_value,lat,lon,photos,audio,extra) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (ev.time_utc.timestamp(), ev.event_type, ev.category.value, ev.target, ev.freq_mhz,
             ev.summary, ev.body, ev.priority, ev.duration_s, ev.signal, ev.signal_value, ev.lat, ev.lon,
             ev.has_photos, sum(1 for a in ev.attachments if a.kind in ("voice", "audio")),
             json.dumps(ev.extra, ensure_ascii=False, default=str) if ev.extra else None),
        )
        ev.db_id = int(cur.lastrowid)
        return ev.db_id

    def mark_sent(self, event_id: int | None) -> None:
        if event_id:
            self._exec("UPDATE events SET sent_at=? WHERE id=?", (time.time(), event_id))

    def update_event_transcript(self, event_id: int | None, transcript: str | None, summary: str | None) -> None:
        if event_id:
            self._exec("UPDATE events SET summary=COALESCE(?, summary), body=body WHERE id=?", (summary, event_id))
            if transcript is not None:
                self._exec("UPDATE recordings SET transcript=? WHERE event_id=?", (transcript, event_id))

    def events_between(self, t0: float, t1: float) -> list[sqlite3.Row]:
        return self._query("SELECT * FROM events WHERE ts>=? AND ts<? ORDER BY ts", (t0, t1))

    def count_by(self, column: str, t0: float, t1: float) -> list[tuple[str, int]]:
        assert column in ("category", "target", "event_type")
        rows = self._query(f"SELECT {column} AS k, COUNT(*) AS n FROM events WHERE ts>=? AND ts<? "
                           f"AND category!='system' GROUP BY {column} ORDER BY n DESC", (t0, t1))
        return [(r["k"] or "—", r["n"]) for r in rows]

    def top_events(self, t0: float, t1: float, n: int = 5) -> list[sqlite3.Row]:
        """Notable events: emergencies first, then at most one row per event type."""
        order = "priority ASC, COALESCE(signal_value,-999) DESC, ts DESC"
        return self._query(
            f"SELECT * FROM (SELECT *, ROW_NUMBER() OVER (PARTITION BY event_type ORDER BY {order}) AS nth "
            "FROM events WHERE ts>=? AND ts<? AND category!='system') "
            f"WHERE priority<=? OR nth=1 ORDER BY {order} LIMIT ?", (t0, t1, PRIO_EMERGENCY, n))

    def audio_total_s(self, t0: float, t1: float) -> float:
        rows = self._query("SELECT COALESCE(SUM(duration_s),0) AS s FROM recordings WHERE ts>=? AND ts<?", (t0, t1))
        return float(rows[0]["s"] or 0.0)

    def photos_total(self, t0: float, t1: float) -> int:
        rows = self._query("SELECT COALESCE(SUM(photos),0) AS s FROM events WHERE ts>=? AND ts<?", (t0, t1))
        return int(rows[0]["s"] or 0)

    def events_count(self, t0: float, t1: float) -> int:
        rows = self._query("SELECT COUNT(*) AS n FROM events WHERE ts>=? AND ts<? AND category!='system'", (t0, t1))
        return int(rows[0]["n"])

    # ------------------------------------------------------------------- queue
    def queue_push(self, ev: Event) -> int:
        cur = self._exec("INSERT INTO queue (priority, ts, event_json) VALUES (?,?,?)",
                         (ev.priority, time.time(), ev.to_json()))
        return int(cur.lastrowid)

    def queue_pop(self) -> tuple[int, Event, int] | None:
        """Return the highest-priority item ready to send as (id, event, attempts) without removing it."""
        now = time.time()
        rows = self._query("SELECT id, event_json, attempts FROM queue WHERE next_try<=? "
                           "ORDER BY priority ASC, ts ASC LIMIT 1", (now,))
        if not rows:
            return None
        r = rows[0]
        try:
            ev = Event.from_json(r["event_json"])
        except Exception:
            self._exec("DELETE FROM queue WHERE id=?", (r["id"],))
            return None
        return int(r["id"]), ev, int(r["attempts"])

    def queue_ack(self, qid: int) -> None:
        self._exec("DELETE FROM queue WHERE id=?", (qid,))

    def queue_fail(self, qid: int, error: str, delay_s: float) -> None:
        self._exec("UPDATE queue SET attempts=attempts+1, last_error=?, next_try=? WHERE id=?",
                   (error[:500], time.time() + delay_s, qid))

    def queue_len(self) -> int:
        return int(self._query("SELECT COUNT(*) AS n FROM queue")[0]["n"])

    def queue_next_time(self) -> float | None:
        rows = self._query("SELECT MIN(next_try) AS t FROM queue")
        return rows[0]["t"] if rows and rows[0]["t"] is not None else None

    # ---------------------------------------------------------------- registry
    def registry_touch(self, kind: str, key: str, data: dict | None = None) -> tuple[bool, float, int]:
        """Create or update a registry row; returns (is_new, first_seen, count)."""
        now = time.time()
        with self._lock:
            row = self._conn.execute("SELECT first_seen, count, data FROM registry WHERE kind=? AND key=?",
                                     (kind, key)).fetchone()
            if row is None:
                self._exec("INSERT INTO registry (kind,key,first_seen,last_seen,count,data) VALUES (?,?,?,?,1,?)",
                           (kind, key, now, now, json.dumps(data or {}, ensure_ascii=False, default=str)))
                return True, now, 1
            merged = {}
            try:
                merged = json.loads(row["data"] or "{}")
            except json.JSONDecodeError:
                merged = {}
            if data:
                merged.update({k: v for k, v in data.items() if v is not None})
            self._exec("UPDATE registry SET last_seen=?, count=count+1, data=? WHERE kind=? AND key=?",
                       (now, json.dumps(merged, ensure_ascii=False, default=str), kind, key))
            return False, float(row["first_seen"]), int(row["count"]) + 1

    def registry_get(self, kind: str, key: str) -> dict | None:
        rows = self._query("SELECT * FROM registry WHERE kind=? AND key=?", (kind, key))
        if not rows:
            return None
        r = rows[0]
        try:
            data = json.loads(r["data"] or "{}")
        except json.JSONDecodeError:
            data = {}
        return {"first_seen": r["first_seen"], "last_seen": r["last_seen"], "count": r["count"], "data": data}

    def registry_set_data(self, kind: str, key: str, data: dict) -> None:
        self._exec("UPDATE registry SET data=? WHERE kind=? AND key=?",
                   (json.dumps(data, ensure_ascii=False, default=str), kind, key))

    def registry_count(self, kind: str, t0: float, t1: float, new_only: bool = False) -> int:
        col = "first_seen" if new_only else "last_seen"
        rows = self._query(f"SELECT COUNT(*) AS n FROM registry WHERE kind=? AND {col}>=? AND {col}<?", (kind, t0, t1))
        return int(rows[0]["n"])

    def registry_new(self, kind: str, t0: float, t1: float, limit: int = 20) -> list[sqlite3.Row]:
        return self._query("SELECT * FROM registry WHERE kind=? AND first_seen>=? AND first_seen<? "
                           "ORDER BY first_seen DESC LIMIT ?", (kind, t0, t1, limit))

    def registry_kinds(self) -> list[str]:
        return [r["kind"] for r in self._query("SELECT DISTINCT kind FROM registry")]

    # -------------------------------------------------------------- recordings
    def add_recording(self, ts: float, target: str, freq_mhz: float, channel: str | None, duration_s: float,
                      path: str, signal: str | None, event_id: int | None) -> int:
        cur = self._exec("INSERT INTO recordings (ts,target,freq_mhz,channel,duration_s,path,signal,event_id) "
                         "VALUES (?,?,?,?,?,?,?,?)", (ts, target, freq_mhz, channel, duration_s, path, signal, event_id))
        return int(cur.lastrowid)

    def update_recording_path(self, rec_id: int, path: str) -> None:
        self._exec("UPDATE recordings SET path=? WHERE id=?", (path, rec_id))

    def recent_recordings(self, n: int) -> list[sqlite3.Row]:
        return self._query("SELECT * FROM recordings ORDER BY ts DESC LIMIT ?", (n,))

    # ------------------------------------------------------------- target runs
    def run_start(self, target: str, reason: str) -> int:
        cur = self._exec("INSERT INTO target_runs (target, started, reason) VALUES (?,?,?)", (target, time.time(), reason))
        return int(cur.lastrowid)

    def run_end(self, run_id: int, events: int, error: str | None) -> None:
        self._exec("UPDATE target_runs SET ended=?, events=?, error=? WHERE id=?", (time.time(), events, error, run_id))

    def runtime_by_target(self, t0: float, t1: float) -> list[tuple[str, float, int]]:
        """(target, seconds, events) of the finished runs. A run without an end was cut off by a
        crash or is still going; counting it up to now would add hours of listening."""
        rows = self._query("SELECT target, SUM(ended-started) AS s, SUM(events) AS e FROM target_runs "
                           "WHERE ended IS NOT NULL AND started>=? AND started<? GROUP BY target ORDER BY s DESC", (t0, t1))
        return [(r["target"], float(r["s"] or 0), int(r["e"] or 0)) for r in rows]

    # ------------------------------------------- hourly values (daily summary)
    def tally(self, key: str, value: float, info: str = "", keep: str = "last") -> None:
        """Keep one value per hour and key. Never raises: a statistic must not stop a target.

        `keep` joins the value with the one already there: "last" | "min" | "max" | "sum".
        With min/max `info` stays the text of the winning value."""
        try:
            if keep not in ("last", "min", "max", "sum"):
                raise ValueError(f"unknown keep rule {keep!r} for {key!r}")
            new = (float(value), str(info or ""))
            hour = int(time.time() // 3600)
            with self._lock:
                row = self._conn.execute("SELECT value, info FROM tallies WHERE hour=? AND key=?", (hour, key)).fetchone()
                if row is not None:
                    new = _join(keep, (row["value"], row["info"]), new)
                self._exec("INSERT OR REPLACE INTO tallies (hour,key,keep,value,info) VALUES (?,?,?,?,?)",
                           (hour, key, keep, *new))
        except Exception as e:
            self._errors.report("tally not stored", e)

    def tallies(self, since: float, until: float | None = None) -> dict[str, tuple[float, str]]:
        """{key: (value, info)} of the hours between `since` and `until` (None: no end), joined by
        each key's keep rule. Hours are whole: one that is partly inside counts in full."""
        rows = self._query("SELECT * FROM tallies WHERE hour>=? AND hour*3600<? ORDER BY hour",
                           (int(since // 3600), float("inf") if until is None else until))
        out: dict[str, tuple[float, str]] = {}
        for r in rows:
            new = (float(r["value"]), r["info"] or "")
            out[r["key"]] = _join(r["keep"], out[r["key"]], new) if r["key"] in out else new
        return out

    # ------------------------------------------------------------------ errors
    def log_error(self, target: str, message: str) -> None:
        self._exec("INSERT INTO errors (ts, target, message) VALUES (?,?,?)", (time.time(), target, message[:1000]))

    def errors_between(self, t0: float, t1: float) -> list[tuple[str, int]]:
        rows = self._query("SELECT target, COUNT(*) AS n FROM errors WHERE ts>=? AND ts<? GROUP BY target ORDER BY n DESC",
                           (t0, t1))
        return [(r["target"] or "—", r["n"]) for r in rows]

    def error_count(self, t0: float, t1: float) -> int:
        return int(self._query("SELECT COUNT(*) AS n FROM errors WHERE ts>=? AND ts<?", (t0, t1))[0]["n"])

    # ---------------------------------------------------------------------- kv
    def kv_get(self, key: str, default: Any = None) -> Any:
        rows = self._query("SELECT value FROM kv WHERE key=?", (key,))
        if not rows:
            return default
        try:
            return json.loads(rows[0]["value"])
        except json.JSONDecodeError:
            return rows[0]["value"]

    def kv_set(self, key: str, value: Any) -> None:
        self._exec("INSERT INTO kv (key, value) VALUES (?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                   (key, json.dumps(value, ensure_ascii=False, default=str)))

    # ----------------------------------------------------------------- cleanup
    def cleanup(self, retention_days: int, registry_multiplier: int = 3) -> tuple[int, list[str]]:
        """Circular retention: delete rows older than `retention_days`.

        Returns (count, file paths) of recordings to remove from disk. The device/
        aircraft/vessel registry is kept `registry_multiplier` times longer so that
        "new device" notifications are not repeated after each cleanup."""
        cutoff = time.time() - retention_days * 86400
        rows = self._query("SELECT path FROM recordings WHERE ts<?", (cutoff,))
        paths = [r["path"] for r in rows if r["path"]]
        self._exec("DELETE FROM recordings WHERE ts<?", (cutoff,))
        self._exec("DELETE FROM events WHERE ts<?", (cutoff,))
        self._exec("DELETE FROM target_runs WHERE started<?", (cutoff,))
        self._exec("DELETE FROM errors WHERE ts<?", (cutoff,))
        self._exec("DELETE FROM tallies WHERE hour<?", (int(cutoff // 3600),))
        # 20 attempts are over after half an hour without internet: only age makes a message worthless
        self._exec("DELETE FROM queue WHERE attempts>=20 AND ts<?", (cutoff,))
        reg_cutoff = time.time() - retention_days * max(1, registry_multiplier) * 86400
        self._exec("DELETE FROM registry WHERE last_seen<? AND kind IN "
                   "('aircraft','ship','ism_device','aprs_station','acars_ac','vdl2_ac',"
                   "'spectrum_anom','sonde_carrier','adsb_emerg','ais_sart','gsm_cell','sonde')",
                   (reg_cutoff,))
        return len(paths), paths

    def vacuum(self) -> None:
        """Reclaim disk space after deletions and truncate the WAL file."""
        with self._lock:
            try:
                self._conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
                self._conn.execute("VACUUM")
                self._conn.commit()
            except sqlite3.Error:
                pass

    def db_size_bytes(self) -> int:
        try:
            total = self.path.stat().st_size
            wal = self.path.with_name(self.path.name + "-wal")
            if wal.exists():
                total += wal.stat().st_size
            return total
        except OSError:
            return 0
