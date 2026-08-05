"""
SQLite persistence for MiniSlack.

Everything durable lives here: channels, messages, and agent API tokens. The
rest of the app never touches sqlite3 directly.

Message ids are SQLite autoincrement rowids, which makes them monotonic. That
is what lets an agent say "give me everything after id 41" and resume exactly
where it left off after a crash or restart.
"""

import json
import os
import sqlite3
import threading
from datetime import datetime, timezone

DB_PATH = os.environ.get(
    "MINISLACK_DB",
    os.path.join(os.path.dirname(os.path.abspath(__file__)), "minislack.db"),
)

DEFAULT_CHANNELS = ["general", "random", "dev"]

# Flask-SocketIO's threading mode serves each request on its own thread, and a
# sqlite3 connection may only be used by the thread that created it. Keeping
# one connection per thread avoids "SQLite objects created in a thread can only
# be used in that same thread" without serialising every query behind a lock.
_local = threading.local()

SCHEMA = """
CREATE TABLE IF NOT EXISTS channels (
    name        TEXT PRIMARY KEY,
    created_at  TEXT NOT NULL,
    created_by  TEXT
);

CREATE TABLE IF NOT EXISTS messages (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    channel         TEXT    NOT NULL REFERENCES channels(name),
    "user"          TEXT    NOT NULL,
    user_type       TEXT    NOT NULL DEFAULT 'human',
    text            TEXT    NOT NULL DEFAULT '',
    thread_id       INTEGER REFERENCES messages(id),
    created_at      TEXT    NOT NULL,
    attachment_json TEXT
);

CREATE INDEX IF NOT EXISTS idx_messages_channel_id ON messages(channel, id);
CREATE INDEX IF NOT EXISTS idx_messages_thread     ON messages(thread_id);

CREATE TABLE IF NOT EXISTS tokens (
    token_hash   TEXT PRIMARY KEY,
    name         TEXT NOT NULL,
    created_at   TEXT NOT NULL,
    last_used_at TEXT
);
"""


def utcnow():
    """Current UTC time as ISO 8601 with a trailing Z."""
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def connect():
    """Return this thread's connection, opening it on first use."""
    conn = getattr(_local, "conn", None)
    if conn is None:
        conn = sqlite3.connect(DB_PATH)
        conn.row_factory = sqlite3.Row
        # WAL lets readers proceed while a write is in flight, which matters
        # because SSE streams read history while messages are being posted.
        conn.execute("PRAGMA journal_mode=WAL")
        # SQLite ships with foreign key enforcement OFF; without this the
        # channel and thread references above are decorative.
        conn.execute("PRAGMA foreign_keys=ON")
        _local.conn = conn
    return conn


def close():
    """Close this thread's connection (used by tests)."""
    conn = getattr(_local, "conn", None)
    if conn is not None:
        conn.close()
        _local.conn = None


def init_db():
    """Create the schema if needed and seed the default channels."""
    conn = connect()
    conn.executescript(SCHEMA)
    for name in DEFAULT_CHANNELS:
        conn.execute(
            "INSERT OR IGNORE INTO channels (name, created_at, created_by) VALUES (?, ?, ?)",
            (name, utcnow(), "system"),
        )
    conn.commit()


# --------------------------------------------------------------------------
# Channels
# --------------------------------------------------------------------------


def list_channels():
    """Channel names in creation order.

    Ordered by rowid, not created_at: the three defaults are seeded within the
    same second, so a created_at sort falls back to alphabetical and the UI
    shows "dev" before "general".
    """
    rows = connect().execute("SELECT name FROM channels ORDER BY rowid").fetchall()
    return [r["name"] for r in rows]


def channel_exists(name):
    row = connect().execute(
        "SELECT 1 FROM channels WHERE name = ?", (name,)
    ).fetchone()
    return row is not None


def create_channel(name, created_by):
    """Create a channel. Returns False if it already existed."""
    conn = connect()
    cur = conn.execute(
        "INSERT OR IGNORE INTO channels (name, created_at, created_by) VALUES (?, ?, ?)",
        (name, utcnow(), created_by),
    )
    conn.commit()
    return cur.rowcount > 0


# --------------------------------------------------------------------------
# Messages
# --------------------------------------------------------------------------


def _row_to_message(row):
    """Convert a DB row into the canonical wire shape.

    `ts` is kept for the browser UI, which renders it directly. It is derived
    from created_at rather than stored, so the two can never disagree.
    """
    created_at = row["created_at"]
    local = datetime.fromisoformat(created_at.replace("Z", "+00:00")).astimezone()
    return {
        "id": row["id"],
        "channel": row["channel"],
        "user": row["user"],
        "user_type": row["user_type"],
        "text": row["text"],
        "ts": local.strftime("%H:%M:%S"),
        "created_at": created_at,
        "thread_id": row["thread_id"],
        "attachment": json.loads(row["attachment_json"]) if row["attachment_json"] else None,
    }


def insert_message(channel, user, text, user_type="human", thread_id=None, attachment=None):
    """Persist a message and return it in canonical form, with its new id."""
    conn = connect()
    created_at = utcnow()
    cur = conn.execute(
        """INSERT INTO messages (channel, "user", user_type, text, thread_id, created_at, attachment_json)
           VALUES (?, ?, ?, ?, ?, ?, ?)""",
        (
            channel,
            user,
            user_type,
            text,
            thread_id,
            created_at,
            json.dumps(attachment) if attachment else None,
        ),
    )
    conn.commit()
    return get_message(cur.lastrowid)


def get_message(message_id):
    row = connect().execute(
        "SELECT * FROM messages WHERE id = ?", (message_id,)
    ).fetchone()
    return _row_to_message(row) if row else None


def get_messages(channel, after=None, limit=100, user_type=None):
    """Messages in a channel, oldest first.

    `after` is an exclusive cursor: pass the last id you processed and you get
    only what came later. This is the whole resume story for agents.
    """
    sql = 'SELECT * FROM messages WHERE channel = ?'
    params = [channel]
    if after is not None:
        sql += " AND id > ?"
        params.append(after)
    if user_type is not None:
        sql += " AND user_type = ?"
        params.append(user_type)
    sql += " ORDER BY id LIMIT ?"
    params.append(limit)
    return [_row_to_message(r) for r in connect().execute(sql, params).fetchall()]


def get_messages_across(channels=None, after=None, limit=500, user_type=None):
    """Messages from several channels at once, oldest first, ordered by id.

    Used by the SSE stream to replay everything an agent missed across all the
    channels it subscribes to, in the same global order it would have seen live.
    """
    sql = "SELECT * FROM messages WHERE 1=1"
    params = []
    if channels:
        sql += f" AND channel IN ({','.join('?' * len(channels))})"
        params.extend(channels)
    if after is not None:
        sql += " AND id > ?"
        params.append(after)
    if user_type is not None:
        sql += " AND user_type = ?"
        params.append(user_type)
    sql += " ORDER BY id LIMIT ?"
    params.append(limit)
    return [_row_to_message(r) for r in connect().execute(sql, params).fetchall()]


def get_recent(channel, limit=200):
    """The newest `limit` messages, returned oldest-first for display.

    Used to replay history to a browser that just joined a channel.
    """
    rows = connect().execute(
        "SELECT * FROM messages WHERE channel = ? ORDER BY id DESC LIMIT ?",
        (channel, limit),
    ).fetchall()
    return [_row_to_message(r) for r in reversed(rows)]


def get_thread(root_id, limit=200):
    """The root message plus its replies, oldest first."""
    rows = connect().execute(
        "SELECT * FROM messages WHERE id = ? OR thread_id = ? ORDER BY id LIMIT ?",
        (root_id, root_id, limit),
    ).fetchall()
    return [_row_to_message(r) for r in rows]


def max_message_id():
    row = connect().execute("SELECT COALESCE(MAX(id), 0) AS m FROM messages").fetchone()
    return row["m"]


# --------------------------------------------------------------------------
# Tokens
# --------------------------------------------------------------------------


def add_token(token_hash, name):
    conn = connect()
    conn.execute(
        "INSERT INTO tokens (token_hash, name, created_at) VALUES (?, ?, ?)",
        (token_hash, name, utcnow()),
    )
    conn.commit()


def lookup_token(token_hash):
    """Return the token row for a hash, or None. Records last-used on hit."""
    conn = connect()
    row = conn.execute(
        "SELECT token_hash, name, created_at, last_used_at FROM tokens WHERE token_hash = ?",
        (token_hash,),
    ).fetchone()
    if row is None:
        return None
    conn.execute(
        "UPDATE tokens SET last_used_at = ? WHERE token_hash = ?", (utcnow(), token_hash)
    )
    conn.commit()
    return dict(row)


def list_tokens():
    rows = connect().execute(
        "SELECT name, created_at, last_used_at FROM tokens ORDER BY created_at"
    ).fetchall()
    return [dict(r) for r in rows]


def revoke_token(name):
    """Delete every token issued under `name`. Returns how many were removed."""
    conn = connect()
    cur = conn.execute("DELETE FROM tokens WHERE name = ?", (name,))
    conn.commit()
    return cur.rowcount
