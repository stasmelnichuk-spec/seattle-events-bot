"""SQLite storage: events, user preferences, user-added sources, bookkeeping."""
import difflib
import hashlib
import json
import re
import sqlite3
from datetime import datetime, timedelta

from . import config

_conn: sqlite3.Connection | None = None


def conn() -> sqlite3.Connection:
    global _conn
    if _conn is None:
        config.DATA_DIR.mkdir(parents=True, exist_ok=True)
        _conn = sqlite3.connect(config.DB_PATH, check_same_thread=False)
        _conn.row_factory = sqlite3.Row
        _conn.execute("PRAGMA journal_mode=WAL")
        _init(_conn)
    return _conn


def _init(c: sqlite3.Connection) -> None:
    c.executescript(
        """
        CREATE TABLE IF NOT EXISTS events (
            id TEXT PRIMARY KEY,
            title TEXT NOT NULL,
            start TEXT NOT NULL,          -- local ISO, e.g. 2026-10-25T19:00
            end TEXT,
            all_day INTEGER DEFAULT 0,
            venue TEXT,
            address TEXT,
            zone TEXT,
            categories TEXT,              -- comma-separated keys
            price TEXT,
            url TEXT,
            summary TEXT,
            source TEXT,
            created_at TEXT DEFAULT (datetime('now'))
        );
        CREATE INDEX IF NOT EXISTS idx_events_start ON events(start);

        CREATE TABLE IF NOT EXISTS seen_items (
            key TEXT PRIMARY KEY,
            created_at TEXT DEFAULT (datetime('now'))
        );

        CREATE TABLE IF NOT EXISTS users (
            chat_id INTEGER PRIMARY KEY,
            zones TEXT DEFAULT '[]',
            interests TEXT DEFAULT '[]',
            digest_on INTEGER DEFAULT 1,
            digest_hour INTEGER,
            last_digest TEXT
        );

        CREATE TABLE IF NOT EXISTS sources (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            name TEXT,
            type TEXT,
            url TEXT,
            zone TEXT,
            enabled INTEGER DEFAULT 1
        );

        CREATE TABLE IF NOT EXISTS source_state (
            source_id TEXT PRIMARY KEY,
            last_run TEXT,
            last_status TEXT
        );
        """
    )
    c.commit()


# ---------------------------------------------------------------- events

def _norm(s: str | None) -> str:
    return re.sub(r"[^a-z0-9]+", " ", (s or "").lower()).strip()


def event_id(title: str, start: str, venue: str | None) -> str:
    key = f"{_norm(title)[:40]}|{start[:10]}|{_norm(venue)[:20]}"
    return hashlib.sha1(key.encode()).hexdigest()[:16]


def add_event(ev: dict, source: str) -> bool:
    """Insert an event unless it (or a near-duplicate) already exists. Returns True if new."""
    c = conn()
    eid = event_id(ev["title"], ev["start"], ev.get("venue"))
    if c.execute("SELECT 1 FROM events WHERE id=?", (eid,)).fetchone():
        return False
    # Fuzzy duplicate: same day, similar title (the same event posted on FB and IG, say)
    day = ev["start"][:10]
    for row in c.execute("SELECT title, venue FROM events WHERE substr(start,1,10)=?", (day,)):
        t_ratio = difflib.SequenceMatcher(None, _norm(row["title"]), _norm(ev["title"])).ratio()
        same_venue = _norm(row["venue"]) and _norm(row["venue"]) == _norm(ev.get("venue"))
        if t_ratio > 0.85 or (same_venue and t_ratio > 0.55):
            return False
    c.execute(
        """INSERT INTO events (id,title,start,end,all_day,venue,address,zone,categories,price,url,summary,source)
           VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)""",
        (
            eid, ev["title"], ev["start"], ev.get("end"), int(bool(ev.get("all_day"))),
            ev.get("venue"), ev.get("address"), ev.get("zone"),
            ",".join(ev.get("categories") or []), ev.get("price"), ev.get("url"),
            ev.get("summary"), source,
        ),
    )
    c.commit()
    return True


def query_events(date_from: str, date_to: str, zones: list[str], interests: list[str],
                 text: str | None = None, limit: int = 40) -> list[sqlite3.Row]:
    """Events whose start date is in [date_from, date_to] (YYYY-MM-DD, inclusive)."""
    sql = "SELECT * FROM events WHERE substr(start,1,10) BETWEEN ? AND ?"
    args: list = [date_from, date_to]
    if zones:
        sql += f" AND zone IN ({','.join('?' * len(zones))})"
        args += zones
    if interests:
        sql += " AND (" + " OR ".join("(',' || categories || ',') LIKE ?" for _ in interests) + ")"
        args += [f"%,{i},%" for i in interests]
    if text:
        sql += " AND (title LIKE ? OR venue LIKE ? OR summary LIKE ?)"
        args += [f"%{text}%"] * 3
    sql += " ORDER BY start LIMIT ?"
    args.append(limit)
    return conn().execute(sql, args).fetchall()


def prune_old_events(days: int = 14) -> None:
    cutoff = (datetime.now(config.TZ) - timedelta(days=days)).strftime("%Y-%m-%d")
    c = conn()
    c.execute("DELETE FROM events WHERE substr(start,1,10) < ?", (cutoff,))
    c.execute("DELETE FROM seen_items WHERE created_at < datetime('now', '-90 days')")
    c.commit()


def purge(is_noise) -> int:
    """Delete stored events that a filter function marks as noise. Returns how many."""
    c = conn()
    ids = [r["id"] for r in c.execute("SELECT * FROM events") if is_noise(dict(r))]
    c.executemany("DELETE FROM events WHERE id=?", [(i,) for i in ids])
    c.commit()
    return len(ids)


def count_events() -> int:
    today = datetime.now(config.TZ).strftime("%Y-%m-%d")
    return conn().execute("SELECT COUNT(*) FROM events WHERE substr(start,1,10) >= ?", (today,)).fetchone()[0]


# ---------------------------------------------------------- seen items

def is_seen(key: str) -> bool:
    return conn().execute("SELECT 1 FROM seen_items WHERE key=?", (key,)).fetchone() is not None


def mark_seen(key: str) -> None:
    conn().execute("INSERT OR IGNORE INTO seen_items(key) VALUES (?)", (key,))
    conn().commit()


# ----------------------------------------------------------------- users

def get_user(chat_id: int) -> dict:
    c = conn()
    row = c.execute("SELECT * FROM users WHERE chat_id=?", (chat_id,)).fetchone()
    if not row:
        c.execute("INSERT INTO users(chat_id, digest_hour) VALUES (?, ?)", (chat_id, config.DEFAULT_DIGEST_HOUR))
        c.commit()
        row = c.execute("SELECT * FROM users WHERE chat_id=?", (chat_id,)).fetchone()
    u = dict(row)
    u["zones"] = json.loads(u["zones"] or "[]")
    u["interests"] = json.loads(u["interests"] or "[]")
    return u


def save_user(u: dict) -> None:
    conn().execute(
        "UPDATE users SET zones=?, interests=?, digest_on=?, digest_hour=?, last_digest=? WHERE chat_id=?",
        (json.dumps(u["zones"]), json.dumps(u["interests"]), int(u["digest_on"]),
         u["digest_hour"], u.get("last_digest"), u["chat_id"]),
    )
    conn().commit()


def all_users() -> list[dict]:
    return [get_user(r["chat_id"]) for r in conn().execute("SELECT chat_id FROM users")]


# --------------------------------------------------------------- sources

def db_sources() -> list[dict]:
    rows = conn().execute("SELECT * FROM sources WHERE enabled=1").fetchall()
    return [dict(r, id=f"d{r['id']}") for r in rows]


def add_source(name: str, type_: str, url: str, zone: str) -> int:
    cur = conn().execute("INSERT INTO sources(name,type,url,zone) VALUES (?,?,?,?)", (name, type_, url, zone))
    conn().commit()
    return cur.lastrowid


def remove_source(num: int) -> bool:
    cur = conn().execute("DELETE FROM sources WHERE id=?", (num,))
    conn().commit()
    return cur.rowcount > 0


def source_last_run(source_id: str) -> datetime | None:
    row = conn().execute("SELECT last_run FROM source_state WHERE source_id=?", (source_id,)).fetchone()
    return datetime.fromisoformat(row["last_run"]) if row and row["last_run"] else None


def source_status(source_id: str) -> str | None:
    row = conn().execute("SELECT last_status FROM source_state WHERE source_id=?", (source_id,)).fetchone()
    return row["last_status"] if row else None


def set_source_run(source_id: str, status: str) -> None:
    conn().execute(
        "INSERT INTO source_state(source_id,last_run,last_status) VALUES (?,?,?) "
        "ON CONFLICT(source_id) DO UPDATE SET last_run=excluded.last_run, last_status=excluded.last_status",
        (source_id, datetime.now(config.TZ).isoformat(), status),
    )
    conn().commit()
