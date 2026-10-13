import contextlib
import sqlite3
import time
from contextlib import closing
from pathlib import Path
from typing import Any

DATA_DIR = Path(__file__).parent / "data"
DB_PATH = DATA_DIR / "database.db"

_SCHEMA = """
CREATE TABLE IF NOT EXISTS users (
    user_id INTEGER PRIMARY KEY,
    lang TEXT NOT NULL DEFAULT '',
    prompted INTEGER NOT NULL DEFAULT 0,
    created_at REAL NOT NULL,
    updated_at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS blobs (
    scope TEXT PRIMARY KEY,
    data TEXT NOT NULL,
    updated_at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS business_connections (
    connection_id TEXT PRIMARY KEY,
    user_chat_id INTEGER NOT NULL DEFAULT 0,
    enabled INTEGER NOT NULL DEFAULT 0,
    updated_at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS roles (
    name TEXT PRIMARY KEY,
    prompt TEXT NOT NULL DEFAULT '',
    description TEXT NOT NULL DEFAULT '',
    author_id INTEGER NOT NULL DEFAULT 0,
    builtin INTEGER NOT NULL DEFAULT 0,
    created_at REAL NOT NULL,
    updated_at REAL NOT NULL
);
"""

_initialized: set[str] = set()


def reset_cache() -> None:
    _initialized.clear()


def _has_table(conn, name: str) -> bool:
    try:
        row = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (name,)
        ).fetchone()
    except sqlite3.Error:
        return False
    return row is not None


def _connect():
    if not DATA_DIR.is_dir():
        DATA_DIR.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(DB_PATH), timeout=10)
    conn.row_factory = sqlite3.Row
    key = str(DB_PATH)
    if key not in _initialized or not _has_table(conn, "users"):
        try:
            conn.execute("PRAGMA journal_mode=WAL")
            conn.execute("PRAGMA synchronous=NORMAL")
            conn.executescript(_SCHEMA)
        except sqlite3.Error:
            conn.close()
            raise
        _initialized.add(key)
    with contextlib.suppress(sqlite3.Error):
        conn.execute("PRAGMA busy_timeout=10000")
    return conn


def _now() -> float:
    return time.time()


def _int_id(user_id: Any) -> int | None:
    if user_id is None:
        return None
    try:
        return int(user_id)
    except (TypeError, ValueError):
        return None


def get_user_lang(user_id: Any) -> str | None:
    cid = _int_id(user_id)
    if cid is None:
        return None
    try:
        with closing(_connect()) as conn:
            row = conn.execute(
                "SELECT lang FROM users WHERE user_id=?", (cid,)
            ).fetchone()
    except sqlite3.Error:
        return None
    if row is None:
        return None
    lang = str(row["lang"] or "").strip()
    return lang or None


def set_user_lang(user_id: Any, lang: str) -> bool:
    cid = _int_id(user_id)
    if cid is None:
        return False
    value = str(lang or "").strip()
    now = _now()
    try:
        with closing(_connect()) as conn:
            conn.execute(
                "INSERT INTO users (user_id, lang, prompted, created_at, updated_at) "
                "VALUES (?, ?, 1, ?, ?) "
                "ON CONFLICT(user_id) DO UPDATE SET "
                "lang=excluded.lang, prompted=1, updated_at=excluded.updated_at",
                (cid, value, now, now),
            )
            conn.commit()
    except sqlite3.Error:
        return False
    return True


def clear_user_lang(user_id: Any) -> bool:
    cid = _int_id(user_id)
    if cid is None:
        return False
    now = _now()
    try:
        with closing(_connect()) as conn:
            conn.execute(
                "INSERT INTO users (user_id, lang, prompted, created_at, updated_at) "
                "VALUES (?, '', 1, ?, ?) "
                "ON CONFLICT(user_id) DO UPDATE SET "
                "lang='', prompted=1, updated_at=excluded.updated_at",
                (cid, now, now),
            )
            conn.commit()
    except sqlite3.Error:
        return False
    return True


def was_prompted(user_id: Any) -> bool:
    cid = _int_id(user_id)
    if cid is None:
        return True
    try:
        with closing(_connect()) as conn:
            row = conn.execute(
                "SELECT prompted FROM users WHERE user_id=?", (cid,)
            ).fetchone()
    except sqlite3.Error:
        return True
    return bool(row and row["prompted"])


def mark_prompted(user_id: Any) -> bool:
    cid = _int_id(user_id)
    if cid is None:
        return False
    now = _now()
    try:
        with closing(_connect()) as conn:
            conn.execute(
                "INSERT INTO users (user_id, lang, prompted, created_at, updated_at) "
                "VALUES (?, '', 1, ?, ?) "
                "ON CONFLICT(user_id) DO UPDATE SET "
                "prompted=1, updated_at=excluded.updated_at",
                (cid, now, now),
            )
            conn.commit()
    except sqlite3.Error:
        return False
    return True


def load_blob(scope: str) -> str | None:
    name = str(scope or "").strip()
    if not name:
        return None
    try:
        with closing(_connect()) as conn:
            row = conn.execute(
                "SELECT data FROM blobs WHERE scope=?", (name,)
            ).fetchone()
    except sqlite3.Error:
        return None
    if row is None:
        return None
    return str(row["data"])


def save_blob(scope: str, data: str) -> bool:
    name = str(scope or "").strip()
    if not name:
        return False
    now = _now()
    try:
        with closing(_connect()) as conn:
            conn.execute(
                "INSERT INTO blobs (scope, data, updated_at) VALUES (?, ?, ?) "
                "ON CONFLICT(scope) DO UPDATE SET "
                "data=excluded.data, updated_at=excluded.updated_at",
                (name, str(data), now),
            )
            conn.commit()
    except (sqlite3.Error, TypeError, ValueError):
        return False
    return True


def delete_blob(scope: str) -> bool:
    name = str(scope or "").strip()
    if not name:
        return False
    try:
        with closing(_connect()) as conn:
            conn.execute("DELETE FROM blobs WHERE scope=?", (name,))
            conn.commit()
    except sqlite3.Error:
        return False
    return True


def save_business_connection(
    connection_id: str, user_chat_id: int, enabled: bool
) -> bool:
    cid = str(connection_id or "").strip()
    if not cid:
        return False
    now = _now()
    try:
        with closing(_connect()) as conn:
            conn.execute(
                "INSERT INTO business_connections "
                "(connection_id, user_chat_id, enabled, updated_at) VALUES (?, ?, ?, ?) "
                "ON CONFLICT(connection_id) DO UPDATE SET "
                "user_chat_id=excluded.user_chat_id, enabled=excluded.enabled, "
                "updated_at=excluded.updated_at",
                (cid, int(user_chat_id or 0), 1 if enabled else 0, now),
            )
            conn.commit()
    except (sqlite3.Error, TypeError, ValueError):
        return False
    return True


def load_business_connections() -> dict[str, int]:
    try:
        with closing(_connect()) as conn:
            rows = conn.execute(
                "SELECT connection_id, user_chat_id FROM business_connections "
                "WHERE enabled=1"
            ).fetchall()
    except sqlite3.Error:
        return {}
    out: dict[str, int] = {}
    for row in rows:
        out[str(row["connection_id"])] = int(row["user_chat_id"] or 0)
    return out


def _role_row(row):
    return {
        "name": str(row["name"]),
        "prompt": str(row["prompt"] or ""),
        "description": str(row["description"] or ""),
        "author_id": int(row["author_id"] or 0),
        "builtin": bool(row["builtin"]),
        "updated_at": float(row["updated_at"] or 0.0),
    }


def get_role(name):
    key = str(name or "").strip().lower()
    if not key:
        return None
    try:
        with closing(_connect()) as conn:
            row = conn.execute(
                "SELECT name, prompt, description, author_id, builtin, updated_at "
                "FROM roles WHERE name=?",
                (key,),
            ).fetchone()
    except sqlite3.Error:
        return None
    if row is None:
        return None
    return _role_row(row)


def list_roles():
    try:
        with closing(_connect()) as conn:
            rows = conn.execute(
                "SELECT name, prompt, description, author_id, builtin, updated_at "
                "FROM roles ORDER BY builtin DESC, name ASC"
            ).fetchall()
    except sqlite3.Error:
        return []
    return [_role_row(row) for row in rows]


def save_role(name, prompt, description="", author_id=0, builtin=False):
    key = str(name or "").strip().lower()
    if not key:
        return False
    now = _now()
    try:
        with closing(_connect()) as conn:
            conn.execute(
                "INSERT INTO roles "
                "(name, prompt, description, author_id, builtin, created_at, updated_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?) "
                "ON CONFLICT(name) DO UPDATE SET "
                "prompt=excluded.prompt, description=excluded.description, "
                "updated_at=excluded.updated_at",
                (
                    key,
                    str(prompt or ""),
                    str(description or ""),
                    int(author_id or 0),
                    1 if builtin else 0,
                    now,
                    now,
                ),
            )
            conn.commit()
    except (sqlite3.Error, TypeError, ValueError):
        return False
    return True


def delete_role(name):
    key = str(name or "").strip().lower()
    if not key:
        return False
    try:
        with closing(_connect()) as conn:
            conn.execute("DELETE FROM roles WHERE name=? AND builtin=0", (key,))
            conn.commit()
    except sqlite3.Error:
        return False
    return True


def wipe() -> bool:
    try:
        with closing(_connect()) as conn:
            conn.execute("DELETE FROM users")
            conn.execute("DELETE FROM blobs")
            conn.execute("DELETE FROM business_connections")
            conn.commit()
    except sqlite3.Error:
        return False
    return True
