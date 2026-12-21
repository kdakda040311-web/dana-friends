"""SQLite persistence layer for '단아와 친구들' single-app anonymous dining vote."""
import json
import secrets
import sqlite3
import threading
import time
import os
from pathlib import Path

_DEFAULT_DATA_DIR = Path(__file__).resolve().parent / "data"
DB_DIR = Path(os.environ.get("DATA_DIR", str(_DEFAULT_DATA_DIR)))
DB_PATH = DB_DIR / "menu_vote.db"
SESSION_ID = "dana-friends"

_LOCK = threading.RLock()


def _connect():
    global DB_DIR, DB_PATH
    try:
        DB_DIR.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(str(DB_PATH), check_same_thread=False)
    except OSError:
        # Fallback to /tmp if container root filesystem is mounted read-only
        DB_DIR = Path("/tmp/dana-friends-data")
        DB_DIR.mkdir(parents=True, exist_ok=True)
        DB_PATH = DB_DIR / "menu_vote.db"
        conn = sqlite3.connect(str(DB_PATH), check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL;")
    conn.execute("PRAGMA foreign_keys=ON;")
    return conn


def init_db():
    with _LOCK:
        conn = _connect()
        try:
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS session_state (
                    id TEXT PRIMARY KEY,
                    app_name TEXT NOT NULL DEFAULT '단아와 친구들',
                    status TEXT NOT NULL DEFAULT 'setup',
                    mode TEXT NOT NULL DEFAULT 'fortune',
                    poll_options_json TEXT,
                    host_token TEXT,
                    expected_count INTEGER,
                    max_choices INTEGER NOT NULL DEFAULT 3,
                    origin_name TEXT,
                    origin_lat REAL,
                    origin_lng REAL,
                    max_radius_km REAL,
                    round_num INTEGER NOT NULL DEFAULT 1,
                    result_json TEXT,
                    updated_at REAL NOT NULL
                );

                CREATE TABLE IF NOT EXISTS submissions (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    session_id TEXT NOT NULL,
                    round_num INTEGER NOT NULL,
                    voter_id TEXT NOT NULL,
                    choices_json TEXT NOT NULL,
                    created_at REAL NOT NULL,
                    updated_at REAL NOT NULL,
                    UNIQUE(session_id, round_num, voter_id),
                    FOREIGN KEY(session_id) REFERENCES session_state(id) ON DELETE CASCADE
                );
                """
            )
            # Safe auto-migration for existing SQLite databases
            cols = {r["name"] for r in conn.execute("PRAGMA table_info(session_state)").fetchall()}
            if "mode" not in cols:
                conn.execute("ALTER TABLE session_state ADD COLUMN mode TEXT NOT NULL DEFAULT 'fortune'")
            if "poll_options_json" not in cols:
                conn.execute("ALTER TABLE session_state ADD COLUMN poll_options_json TEXT")

            existing = conn.execute(
                "SELECT id FROM session_state WHERE id = ?", (SESSION_ID,)
            ).fetchone()
            if not existing:
                conn.execute(
                    """
                    INSERT INTO session_state (
                        id, app_name, status, mode, poll_options_json, host_token, expected_count,
                        max_choices, origin_name, origin_lat, origin_lng,
                        max_radius_km, round_num, result_json, updated_at
                    ) VALUES (?, '단아와 친구들', 'setup', 'fortune', NULL, NULL, NULL, 3, NULL, NULL, NULL, NULL, 1, NULL, ?)
                    """,
                    (SESSION_ID, time.time()),
                )
            conn.commit()
        finally:
            conn.close()


def _row_to_state(row):
    if not row:
        return None
    d = dict(row)
    d["mode"] = d.get("mode") or "fortune"
    d["poll_options"] = json.loads(d["poll_options_json"]) if d.get("poll_options_json") else []
    d.pop("poll_options_json", None)
    d["result"] = json.loads(d["result_json"]) if d.get("result_json") else None
    d.pop("result_json", None)
    return d


def get_session():
    with _LOCK:
        conn = _connect()
        try:
            row = conn.execute(
                "SELECT * FROM session_state WHERE id = ?", (SESSION_ID,)
            ).fetchone()
            return _row_to_state(row)
        finally:
            conn.close()


def start_session(
    expected_count,
    origin_name,
    origin_lat,
    origin_lng,
    max_radius_km,
    max_choices=3,
    host_token=None,
    mode="fortune",
    poll_options=None,
):
    now = time.time()
    token = host_token or secrets.token_hex(16)
    expected = max(2, min(30, int(expected_count)))
    radius = max(0.2, min(30.0, float(max_radius_km)))
    clean_mode = "poll" if mode == "poll" else "fortune"
    max_c = 2 if clean_mode == "poll" else max(1, min(5, int(max_choices or 3)))
    poll_json = (
        json.dumps(poll_options, ensure_ascii=False)
        if (clean_mode == "poll" and poll_options)
        else None
    )

    with _LOCK:
        conn = _connect()
        try:
            cur = conn.execute(
                "SELECT round_num FROM session_state WHERE id = ?", (SESSION_ID,)
            ).fetchone()
            next_round = (cur["round_num"] if cur else 0) + 1
            conn.execute("DELETE FROM submissions WHERE session_id = ?", (SESSION_ID,))
            conn.execute(
                """
                UPDATE session_state
                SET status = 'voting',
                    mode = ?,
                    poll_options_json = ?,
                    host_token = ?,
                    expected_count = ?,
                    max_choices = ?,
                    origin_name = ?,
                    origin_lat = ?,
                    origin_lng = ?,
                    max_radius_km = ?,
                    round_num = ?,
                    result_json = NULL,
                    updated_at = ?
                WHERE id = ?
                """,
                (
                    clean_mode,
                    poll_json,
                    token,
                    expected,
                    max_c,
                    origin_name,
                    float(origin_lat),
                    float(origin_lng),
                    radius,
                    next_round,
                    now,
                    SESSION_ID,
                ),
            )
            conn.commit()
            row = conn.execute(
                "SELECT * FROM session_state WHERE id = ?", (SESSION_ID,)
            ).fetchone()
            return _row_to_state(row)
        finally:
            conn.close()


def reset_session():
    """Clear ALL filters, mode, poll options, location, radius, headcount, votes, and results back to setup."""
    now = time.time()
    with _LOCK:
        conn = _connect()
        try:
            cur = conn.execute(
                "SELECT round_num FROM session_state WHERE id = ?", (SESSION_ID,)
            ).fetchone()
            next_round = (cur["round_num"] if cur else 0) + 1
            conn.execute("DELETE FROM submissions WHERE session_id = ?", (SESSION_ID,))
            conn.execute("DELETE FROM submissions WHERE session_id = ?", (SESSION_ID,))
            conn.execute(
                """
                UPDATE session_state
                SET status = 'setup',
                    mode = 'fortune',
                    poll_options_json = NULL,
                    host_token = NULL,
                    expected_count = NULL,
                    max_choices = 3,
                    origin_name = NULL,
                    origin_lat = NULL,
                    origin_lng = NULL,
                    max_radius_km = NULL,
                    round_num = ?,
                    result_json = NULL,
                    updated_at = ?
                WHERE id = ?
                """,
                (next_round, now, SESSION_ID),
            )
            conn.commit()
            row = conn.execute(
                "SELECT * FROM session_state WHERE id = ?", (SESSION_ID,)
            ).fetchone()
            return _row_to_state(row)
        finally:
            conn.close()


def revote_keep_settings():
    """Keep current headcount, location, and radius, but clear votes for a fresh round."""
    now = time.time()
    with _LOCK:
        conn = _connect()
        try:
            cur = conn.execute(
                "SELECT round_num FROM session_state WHERE id = ?", (SESSION_ID,)
            ).fetchone()
            next_round = (cur["round_num"] if cur else 0) + 1
            conn.execute("DELETE FROM submissions WHERE session_id = ?", (SESSION_ID,))
            conn.execute(
                """
                UPDATE session_state
                SET status = 'voting',
                    round_num = ?,
                    result_json = NULL,
                    updated_at = ?
                WHERE id = ?
                """,
                (next_round, now, SESSION_ID),
            )
            conn.commit()
            row = conn.execute(
                "SELECT * FROM session_state WHERE id = ?", (SESSION_ID,)
            ).fetchone()
            return _row_to_state(row)
        finally:
            conn.close()


def get_submission_count(round_num):
    with _LOCK:
        conn = _connect()
        try:
            row = conn.execute(
                "SELECT COUNT(*) AS c FROM submissions WHERE session_id = ? AND round_num = ?",
                (SESSION_ID, round_num),
            ).fetchone()
            return int(row["c"]) if row else 0
        finally:
            conn.close()


def get_voter_submission(round_num, voter_id):
    if not voter_id:
        return None
    with _LOCK:
        conn = _connect()
        try:
            row = conn.execute(
                """
                SELECT choices_json, created_at, updated_at
                FROM submissions
                WHERE session_id = ? AND round_num = ? AND voter_id = ?
                """,
                (SESSION_ID, round_num, voter_id),
            ).fetchone()
            if not row:
                return None
            return {
                "choices": json.loads(row["choices_json"]),
                "created_at": row["created_at"],
                "updated_at": row["updated_at"],
            }
        finally:
            conn.close()


def upsert_submission(round_num, voter_id, choices, expected_count=None):
    """Atomically insert or update a voter's ballot, enforcing max headcount cap for new voters."""
    now = time.time()
    payload = json.dumps(choices, ensure_ascii=False)
    with _LOCK:
        conn = _connect()
        try:
            existing = conn.execute(
                "SELECT id FROM submissions WHERE session_id = ? AND round_num = ? AND voter_id = ?",
                (SESSION_ID, round_num, voter_id),
            ).fetchone()
            if existing:
                conn.execute(
                    "UPDATE submissions SET choices_json = ?, updated_at = ? WHERE id = ?",
                    (payload, now, existing["id"]),
                )
                updated = True
            else:
                cur_count = get_submission_count(round_num)
                if expected_count is not None and cur_count >= int(expected_count):
                    return {"ok": False, "reason": "full", "submission_count": cur_count}
                conn.execute(
                    """
                    INSERT INTO submissions (session_id, round_num, voter_id, choices_json, created_at, updated_at)
                    VALUES (?, ?, ?, ?, ?, ?)
                    """,
                    (SESSION_ID, round_num, voter_id, payload, now, now),
                )
                updated = False
            conn.commit()
            return {
                "ok": True,
                "updated": updated,
                "submission_count": get_submission_count(round_num),
            }
        finally:
            conn.close()


def get_all_submissions(round_num):
    with _LOCK:
        conn = _connect()
        try:
            rows = conn.execute(
                """
                SELECT choices_json
                FROM submissions
                WHERE session_id = ? AND round_num = ?
                ORDER BY created_at ASC
                """,
                (SESSION_ID, round_num),
            ).fetchall()
            return [json.loads(r["choices_json"]) for r in rows]
        finally:
            conn.close()


def save_result(result_dict):
    now = time.time()
    with _LOCK:
        conn = _connect()
        try:
            conn.execute(
                """
                UPDATE session_state
                SET status = 'result', result_json = ?, updated_at = ?
                WHERE id = ?
                """,
                (json.dumps(result_dict, ensure_ascii=False), now, SESSION_ID),
            )
            conn.commit()
            row = conn.execute(
                "SELECT * FROM session_state WHERE id = ?", (SESSION_ID,)
            ).fetchone()
            return _row_to_state(row)
        finally:
            conn.close()
