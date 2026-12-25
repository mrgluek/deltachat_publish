import os
import re
import sqlite3
import threading
import time
from datetime import datetime, timezone
from typing import Optional, Dict, Any, List

DB_PATH = os.getenv("DB_PATH", "publish.db")
_lock = threading.Lock()


def get_connection():
    conn = sqlite3.connect(DB_PATH, timeout=5.0)
    conn.execute("PRAGMA journal_mode = WAL;")
    conn.execute("PRAGMA synchronous = NORMAL;")
    conn.execute("PRAGMA busy_timeout = 5000;")
    return conn


# The admin fingerprint is read for every authorization check. The database value is cached for
# CACHE_TTL seconds (set_config in this process drops it at once; a change made by set_admin.py
# in another process is picked up within the TTL), so a message costs no database connection.
CACHE_TTL = 60.0
_cache_lock = threading.Lock()
_fp_cache: Dict[str, Any] = {"key": None, "expires": 0.0, "value": None}


def clear_cache():
    with _cache_lock:
        _fp_cache["key"] = None
        _fp_cache["expires"] = 0.0
        _fp_cache["value"] = None


def init_db():
    clear_cache()
    with _lock:
        conn = get_connection()
        try:
            cursor = conn.cursor()

            # Key-value config table
            cursor.execute('''
                CREATE TABLE IF NOT EXISTS config (
                    key TEXT PRIMARY KEY,
                    value TEXT
                )
            ''')

            # Published posts history
            cursor.execute('''
                CREATE TABLE IF NOT EXISTS published_posts (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    slug TEXT NOT NULL,
                    commit_sha TEXT,
                    title TEXT,
                    created_at INTEGER NOT NULL
                )
            ''')

            # Transport statistics table (Standard requirement)
            cursor.execute('''
                CREATE TABLE IF NOT EXISTS transport_stats (
                    addr TEXT PRIMARY KEY,
                    msgs_sent INTEGER DEFAULT 0,
                    msgs_received INTEGER DEFAULT 0,
                    last_sent_at INTEGER,
                    last_received_at INTEGER
                )
            ''')

            conn.commit()
        finally:
            conn.close()


def set_config(key: str, value: str):
    clear_cache()
    with _lock:
        conn = get_connection()
        try:
            cursor = conn.cursor()
            cursor.execute("INSERT OR REPLACE INTO config (key, value) VALUES (?, ?)", (key, value))
            conn.commit()
        finally:
            conn.close()


def get_config(key: str) -> Optional[str]:
    with _lock:
        conn = get_connection()
        try:
            cursor = conn.cursor()
            cursor.execute("SELECT value FROM config WHERE key = ?", (key,))
            row = cursor.fetchone()
            return row[0] if row else None
        finally:
            conn.close()


def get_admin_email() -> Optional[str]:
    db_val = get_config("admin_dc_email")
    if db_val and db_val.strip():
        return db_val.strip().lower()
    env_val = os.getenv("ADMIN_DC_EMAIL")
    return env_val.strip().lower() if env_val else None


def normalize_fingerprint(fp) -> Optional[str]:
    """Returns an OpenPGP fingerprint as uppercase hex without separators, or None if it is not one."""
    if not isinstance(fp, str):
        return None
    cleaned = re.sub(r"[\s:]", "", fp).upper()
    return cleaned if re.fullmatch(r"[0-9A-F]{32,64}", cleaned) else None


def _db_admin_fingerprint() -> Optional[str]:
    now = time.monotonic()
    with _cache_lock:
        if _fp_cache["key"] == DB_PATH and now < _fp_cache["expires"]:
            return _fp_cache["value"]
    value = get_config("admin_dc_fingerprint")
    with _cache_lock:
        _fp_cache.update(key=DB_PATH, expires=now + CACHE_TTL, value=value)
    return value


REVOKED = "revoked"  # stored by set_admin.py --reset; not a fingerprint, so it authorizes nobody


def get_admin_fingerprint() -> Optional[str]:
    """The configured admin key fingerprint (database first, then ADMIN_DC_FINGERPRINT), or None.

    A stored value that is not a fingerprint gives None (nobody is authorized), it does not fall
    back to the environment."""
    fp = _db_admin_fingerprint()
    if not fp:
        fp = os.getenv("ADMIN_DC_FINGERPRINT", "")
    return normalize_fingerprint(fp)


def set_admin_fingerprint(fp: str):
    """Stores the admin fingerprint; an empty value clears it. Raises ValueError for anything
    that is not a fingerprint, so a typo cannot silently switch key checking off."""
    if fp and fp.strip():
        cleaned = normalize_fingerprint(fp)
        if not cleaned:
            raise ValueError("not a valid key fingerprint (32 to 64 hex characters)")
        set_config("admin_dc_fingerprint", cleaned)
    else:
        set_config("admin_dc_fingerprint", "")


def revoke_admin_fingerprint():
    """Nobody is authorized until a new fingerprint is stored. Unlike an empty value, the stored
    marker also keeps ADMIN_DC_FINGERPRINT from being used."""
    set_config("admin_dc_fingerprint", REVOKED)


def is_authorized_sender(sender_addr: str = "", fingerprint: Optional[str] = None) -> bool:
    """True only if the sender's key fingerprint is the configured admin fingerprint.

    The address is never used: it is not proof of identity (a classic mail account accepts any
    From), and with several relays the admin's address changes while the key stays. With no valid
    admin fingerprint configured nobody is authorized (see /initadmin and set_admin.py).
    `sender_addr` is kept only for compatibility with older callers."""
    admin_fp = get_admin_fingerprint()
    if not admin_fp:
        return False
    return normalize_fingerprint(fingerprint) == admin_fp


def log_published_post(slug: str, title: str, commit_sha: str = ""):
    with _lock:
        conn = get_connection()
        try:
            cursor = conn.cursor()
            cursor.execute(
                "INSERT INTO published_posts (slug, title, commit_sha, created_at) VALUES (?, ?, ?, ?)",
                (slug, title, commit_sha, int(time.time()))
            )
            conn.commit()
        finally:
            conn.close()


def get_recent_posts(limit: int = 5) -> List[Dict[str, Any]]:
    with _lock:
        conn = get_connection()
        try:
            cursor = conn.cursor()
            cursor.execute(
                "SELECT slug, title, commit_sha, created_at FROM published_posts ORDER BY id DESC LIMIT ?",
                (limit,)
            )
            rows = cursor.fetchall()
            return [
                {"slug": r[0], "title": r[1], "commit_sha": r[2], "created_at": r[3]}
                for r in rows
            ]
        finally:
            conn.close()


def get_posts_count() -> int:
    with _lock:
        conn = get_connection()
        try:
            cursor = conn.cursor()
            cursor.execute("SELECT COUNT(*) FROM published_posts")
            row = cursor.fetchone()
            return row[0] if row else 0
        finally:
            conn.close()


# Transport statistics tracking (buffered in memory)
_transport_stats_buffer: Dict[str, Dict[str, Any]] = {}
_transport_stats_lock = threading.Lock()
_last_transport_flush = time.time()
TRANSPORT_FLUSH_INTERVAL = 30.0  # seconds


def update_transport_stats(addr: str, sent: bool = False, received: bool = False):
    """Increment the sent/received counter for a transport address (buffered in memory)."""
    if not addr or not isinstance(addr, str) or "@" not in addr:
        return
    now = int(time.time())
    should_flush = False
    with _transport_stats_lock:
        if addr not in _transport_stats_buffer:
            _transport_stats_buffer[addr] = {"sent": 0, "recv": 0, "last_sent": 0, "last_recv": 0}
        if sent:
            _transport_stats_buffer[addr]["sent"] += 1
            _transport_stats_buffer[addr]["last_sent"] = now
        if received:
            _transport_stats_buffer[addr]["recv"] += 1
            _transport_stats_buffer[addr]["last_recv"] = now
        global _last_transport_flush
        if now - _last_transport_flush >= TRANSPORT_FLUSH_INTERVAL:
            should_flush = True
    if should_flush:
        flush_transport_stats()


def flush_transport_stats():
    """Flush buffered transport stats to the database in a single transaction."""
    global _last_transport_flush
    with _transport_stats_lock:
        if not _transport_stats_buffer:
            _last_transport_flush = time.time()
            return
        pending = dict(_transport_stats_buffer)
        _transport_stats_buffer.clear()
        _last_transport_flush = time.time()

    with _lock:
        conn = get_connection()
        try:
            cursor = conn.cursor()
            for addr, counts in pending.items():
                if not isinstance(addr, str) or "@" not in addr:
                    continue
                sent_cnt = int(counts.get("sent", 0))
                recv_cnt = int(counts.get("recv", 0))
                last_s = counts.get("last_sent") or None
                last_r = counts.get("last_recv") or None
                cursor.execute('''
                    INSERT INTO transport_stats (addr, msgs_sent, msgs_received, last_sent_at, last_received_at)
                    VALUES (?, ?, ?, ?, ?)
                    ON CONFLICT(addr) DO UPDATE SET
                        msgs_sent = msgs_sent + excluded.msgs_sent,
                        msgs_received = msgs_received + excluded.msgs_received,
                        last_sent_at = COALESCE(excluded.last_sent_at, transport_stats.last_sent_at),
                        last_received_at = COALESCE(excluded.last_received_at, transport_stats.last_received_at)
                ''', (addr, sent_cnt, recv_cnt, last_s, last_r))
            conn.commit()
        finally:
            conn.close()


def get_all_transport_stats() -> List[Dict[str, Any]]:
    """Get statistics for all tracked transports."""
    flush_transport_stats()
    with _lock:
        conn = get_connection()
        try:
            cursor = conn.cursor()
            cursor.execute("SELECT addr, msgs_sent, msgs_received, last_sent_at, last_received_at FROM transport_stats ORDER BY msgs_sent + msgs_received DESC")
            rows = cursor.fetchall()
            return [
                {
                    "addr": r[0],
                    "msgs_sent": r[1],
                    "msgs_received": r[2],
                    "last_sent_at": r[3],
                    "last_received_at": r[4]
                }
                for r in rows
            ]
        finally:
            conn.close()


def cleanup_old_records(retention_days: int = 30) -> Dict[str, int]:
    """Clean up old published post logs and flush transport stats."""
    flush_transport_stats()
    now = int(time.time())
    cutoff = now - (retention_days * 86400)
    with _lock:
        conn = get_connection()
        try:
            cursor = conn.cursor()
            cursor.execute("DELETE FROM published_posts WHERE created_at < ?", (cutoff,))
            pruned = cursor.rowcount
            conn.commit()
            return {"posts": pruned}
        finally:
            conn.close()
