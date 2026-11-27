# SPDX-License-Identifier: AGPL-3.0-or-later
"""SQLite persistence layer for pdf2audio.

Raw ``sqlite3`` (no ORM). Every call opens its own short-lived connection so
the module is safe to use from the Flask request threads and the background
worker thread at the same time. Rows come back as ``sqlite3.Row`` (dict-like).

Paths (``data/pdf2audio.db``) come from :mod:`config`.
"""

from __future__ import annotations

import sqlite3
import time
from typing import Any

import config

# --- schema -----------------------------------------------------------------

BOOK_STATUSES = ("queued", "extracting", "rendering", "done", "error")

_SCHEMA = """
CREATE TABLE IF NOT EXISTS books (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    title        TEXT    NOT NULL,
    filename     TEXT    NOT NULL DEFAULT '',
    language     TEXT    NOT NULL DEFAULT 'en',
    voice        TEXT    NOT NULL DEFAULT '',
    status       TEXT    NOT NULL DEFAULT 'queued'
               CHECK (status IN ('queued','extracting','rendering','done','error')),
    total_chunks INTEGER NOT NULL DEFAULT 0,
    done_chunks  INTEGER NOT NULL DEFAULT 0,
    duration_s   REAL    NOT NULL DEFAULT 0,
    created_at   REAL    NOT NULL,
    error_msg    TEXT
);

CREATE TABLE IF NOT EXISTS chapters (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    book_id    INTEGER NOT NULL REFERENCES books(id) ON DELETE CASCADE,
    idx        INTEGER NOT NULL,
    title      TEXT    NOT NULL DEFAULT '',
    start_page INTEGER NOT NULL DEFAULT 1,
    mp3_path   TEXT    NOT NULL DEFAULT '',
    duration_s REAL    NOT NULL DEFAULT 0,
    word_count INTEGER NOT NULL DEFAULT 0
);

CREATE UNIQUE INDEX IF NOT EXISTS idx_chapters_book_idx ON chapters(book_id, idx);

-- Generic outbound send-back log.  The table belongs to the optional send-back
-- plugin, which may also create it itself; the definition is repeated here so a
-- stock install has the schema ready.  It is destination-neutral: the plugin
-- chooses the ``delivery_status``/``detail`` strings.

CREATE TABLE IF NOT EXISTS positions (
    book_id     INTEGER PRIMARY KEY REFERENCES books(id) ON DELETE CASCADE,
    chapter_idx INTEGER NOT NULL DEFAULT 0,
    position_s  REAL    NOT NULL DEFAULT 0
);

CREATE TABLE IF NOT EXISTS bookmarks (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    book_id     INTEGER NOT NULL REFERENCES books(id) ON DELETE CASCADE,
    chapter_idx INTEGER NOT NULL,
    position_s  REAL    NOT NULL,
    note        TEXT    NOT NULL DEFAULT '',
    created_at  REAL    NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_bookmarks_book ON bookmarks(book_id);

CREATE TABLE IF NOT EXISTS send_log (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    book_id         INTEGER NOT NULL REFERENCES books(id) ON DELETE CASCADE,
    sent_at         REAL    NOT NULL,
    delivery_status TEXT    NOT NULL DEFAULT '',
    detail          TEXT    NOT NULL DEFAULT ''
);

CREATE INDEX IF NOT EXISTS idx_send_log_book ON send_log(book_id);
"""


# --- connection helpers -----------------------------------------------------


def _connect() -> sqlite3.Connection:
    """Open a fresh connection with row access by name and FK enforcement."""
    config.ensure_dirs()
    conn = sqlite3.connect(str(config.DB_PATH), timeout=30.0)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    return conn


def _now() -> float:
    return time.time()


def init_db() -> None:
    """Create the data dirs and every table if missing. Idempotent."""
    config.ensure_dirs()
    with _connect() as conn:
        conn.executescript(_SCHEMA)
        _migrate(conn)


def _migrate(conn: sqlite3.Connection) -> None:
    """Add columns introduced after the first release (idempotent)."""
    book_cols = {row["name"] for row in conn.execute("PRAGMA table_info(books)").fetchall()}
    if "resume_count" not in book_cols:
        conn.execute("ALTER TABLE books ADD COLUMN resume_count INTEGER NOT NULL DEFAULT 0")
    position_cols = {row["name"] for row in conn.execute("PRAGMA table_info(positions)").fetchall()}
    if "updated_at" not in position_cols:
        conn.execute("ALTER TABLE positions ADD COLUMN updated_at REAL")


# --- books ------------------------------------------------------------------


def create_book(title: str, filename: str, language: str, voice: str) -> int:
    """Insert a book row in ``queued`` status and return its id."""
    with _connect() as conn:
        cur = conn.execute(
            """
            INSERT INTO books (title, filename, language, voice, status,
                               total_chunks, done_chunks, duration_s, created_at, error_msg)
            VALUES (?, ?, ?, ?, 'queued', 0, 0, 0, ?, NULL)
            """,
            (str(title or ""), str(filename or ""), str(language or "en"), str(voice or ""), _now()),
        )
        return int(cur.lastrowid)


def get_book(book_id) -> dict[str, Any] | None:
    """The book row as a plain dict, or ``None`` when it does not exist."""
    with _connect() as conn:
        row = conn.execute("SELECT * FROM books WHERE id = ?", (book_id,)).fetchone()
    return dict(row) if row else None


def list_books() -> list[dict[str, Any]]:
    """All books, newest first."""
    with _connect() as conn:
        rows = conn.execute("SELECT * FROM books ORDER BY id DESC").fetchall()
    return [dict(r) for r in rows]


def set_book_status(book_id, status: str, error_msg: str | None = None) -> None:
    """Move a book to ``status`` (one of BOOK_STATUSES)."""
    if status not in BOOK_STATUSES:
        raise ValueError(f"invalid book status: {status!r}")
    with _connect() as conn:
        conn.execute(
            "UPDATE books SET status = ?, error_msg = ? WHERE id = ?",
            (status, error_msg, book_id),
        )


def set_book_progress(book_id, done: int, total: int) -> None:
    """Record chunk progress (``done`` of ``total``)."""
    with _connect() as conn:
        conn.execute(
            "UPDATE books SET done_chunks = ?, total_chunks = ? WHERE id = ?",
            (int(done or 0), int(total or 0), book_id),
        )


def finish_book(book_id, duration_s: float) -> None:
    """Mark the book ``done`` with its total audio duration."""
    with _connect() as conn:
        conn.execute(
            "UPDATE books SET status = 'done', duration_s = ?, error_msg = NULL, resume_count = 0 WHERE id = ?",
            (float(duration_s or 0.0), book_id),
        )


def fail_book(book_id, error_msg: str) -> None:
    """Mark the book ``error`` with a message."""
    set_book_status(book_id, "error", error_msg)


def requeue_interrupted(book_id) -> int:
    """Put an interrupted book back to ``queued`` and count the resume; returns the new count."""
    with _connect() as conn:
        conn.execute(
            "UPDATE books SET status = 'queued', error_msg = NULL, resume_count = resume_count + 1 WHERE id = ?",
            (book_id,),
        )
        row = conn.execute("SELECT resume_count FROM books WHERE id = ?", (book_id,)).fetchone()
    return int(row["resume_count"]) if row else 0


def stuck_books() -> list[dict[str, Any]]:
    """Rows a previous process left mid-flight (``extracting``/``rendering``).

    Nothing can legitimately be in these states at startup: the worker thread
    that sets them does not survive a restart. Whatever is here was interrupted.
    """
    with _connect() as conn:
        rows = conn.execute(
            "SELECT * FROM books WHERE status IN ('extracting', 'rendering') ORDER BY id"
        ).fetchall()
    return [dict(r) for r in rows]


def queued_books() -> list[dict[str, Any]]:
    """Books waiting for the worker (``queued``), oldest first so order holds."""
    with _connect() as conn:
        rows = conn.execute(
            "SELECT * FROM books WHERE status = 'queued' ORDER BY id"
        ).fetchall()
    return [dict(r) for r in rows]


# --- chapters ---------------------------------------------------------------


def add_chapter(
    book_id,
    idx: int,
    title: str,
    start_page: int,
    mp3_path: str,
    duration_s: float,
    word_count: int,
) -> int:
    """Insert (or replace) a chapter row; returns its id."""
    with _connect() as conn:
        cur = conn.execute(
            """
            INSERT INTO chapters (book_id, idx, title, start_page, mp3_path, duration_s, word_count)
            VALUES (?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(book_id, idx) DO UPDATE SET
                title      = excluded.title,
                start_page = excluded.start_page,
                mp3_path   = excluded.mp3_path,
                duration_s = excluded.duration_s,
                word_count = excluded.word_count
            """,
            (
                book_id,
                int(idx),
                str(title or ""),
                int(start_page or 0),
                str(mp3_path or ""),
                float(duration_s or 0.0),
                int(word_count or 0),
            ),
        )
        return int(cur.lastrowid)


def clear_chapters(book_id) -> None:
    """Forget every chapter row of a book (a re-render republishes them one by one)."""
    with _connect() as conn:
        conn.execute("DELETE FROM chapters WHERE book_id = ?", (book_id,))


def list_chapters(book_id) -> list[dict[str, Any]]:
    """The book's chapters ordered by ``idx``."""
    with _connect() as conn:
        rows = conn.execute(
            "SELECT * FROM chapters WHERE book_id = ? ORDER BY idx ASC", (book_id,)
        ).fetchall()
    return [dict(r) for r in rows]


# Alias matching the plan's naming; identical behaviour.
get_chapters = list_chapters


def get_chapter(book_id, idx: int) -> dict[str, Any] | None:
    with _connect() as conn:
        row = conn.execute(
            "SELECT * FROM chapters WHERE book_id = ? AND idx = ?", (book_id, int(idx))
        ).fetchone()
    return dict(row) if row else None


# --- playback position ------------------------------------------------------


def save_position(book_id, chapter_idx: int, position_s: float, updated_at: float | None = None) -> None:
    """UPSERT the reader's last position for a book (``updated_at`` defaults to now)."""
    stamp = _now() if updated_at is None else float(updated_at)
    with _connect() as conn:
        conn.execute(
            """
            INSERT INTO positions (book_id, chapter_idx, position_s, updated_at)
            VALUES (?, ?, ?, ?)
            ON CONFLICT(book_id) DO UPDATE SET
                chapter_idx = excluded.chapter_idx,
                position_s  = excluded.position_s,
                updated_at  = excluded.updated_at
            """,
            (book_id, int(chapter_idx or 0), float(position_s or 0.0), stamp),
        )


def get_position(book_id) -> tuple[int, float] | None:
    """``(chapter_idx, position_s)`` or ``None`` when nothing saved yet."""
    row = get_position_row(book_id)
    if not row:
        return None
    return (int(row["chapter_idx"]), float(row["position_s"]))


def get_position_row(book_id) -> dict[str, Any] | None:
    """The saved position as a dict with ``updated_at`` (``None`` for rows saved before it existed)."""
    with _connect() as conn:
        row = conn.execute(
            "SELECT chapter_idx, position_s, updated_at FROM positions WHERE book_id = ?", (book_id,)
        ).fetchone()
    return dict(row) if row else None


# --- bookmarks --------------------------------------------------------------


def add_bookmark(book_id, chapter_idx: int, position_s: float, note: str = "") -> dict[str, Any]:
    """Store a bookmark and return its row (the note is trimmed to 300 characters)."""
    with _connect() as conn:
        cur = conn.execute(
            "INSERT INTO bookmarks (book_id, chapter_idx, position_s, note, created_at) VALUES (?, ?, ?, ?, ?)",
            (book_id, int(chapter_idx), float(position_s), str(note or "").strip()[:300], _now()),
        )
        row = conn.execute("SELECT * FROM bookmarks WHERE id = ?", (cur.lastrowid,)).fetchone()
    return dict(row)


def list_bookmarks(book_id) -> list[dict[str, Any]]:
    """A book's bookmarks in reading order."""
    with _connect() as conn:
        rows = conn.execute(
            "SELECT * FROM bookmarks WHERE book_id = ? ORDER BY chapter_idx, position_s, id", (book_id,)
        ).fetchall()
    return [dict(r) for r in rows]


def delete_bookmark(book_id, bookmark_id) -> bool:
    """Delete one bookmark of ``book_id``; ``False`` when it is not that book's."""
    with _connect() as conn:
        cur = conn.execute("DELETE FROM bookmarks WHERE id = ? AND book_id = ?", (bookmark_id, book_id))
        return cur.rowcount > 0


# --- outbound send-back log -------------------------------------------------
#
# Destination-agnostic on purpose: the optional send-back plugin decides what
# the ``status`` strings mean and hands them over.


def log_send(book_id, status: str, detail: str = "") -> int:
    """Append an entry to the send-back log; returns its id."""
    with _connect() as conn:
        cur = conn.execute(
            "INSERT INTO send_log (book_id, sent_at, delivery_status, detail) VALUES (?, ?, ?, ?)",
            (book_id, _now(), str(status or ""), str(detail or "")),
        )
        return int(cur.lastrowid)


def list_send_log(book_id) -> list[dict[str, Any]]:
    """Send-back history for a book, newest first."""
    with _connect() as conn:
        rows = conn.execute(
            "SELECT * FROM send_log WHERE book_id = ? ORDER BY id DESC", (book_id,)
        ).fetchall()
    return [dict(r) for r in rows]


# --- maintenance ------------------------------------------------------------


def delete_book(book_id) -> None:
    """Drop a book and its chapters / position / log rows."""
    with _connect() as conn:
        conn.execute("DELETE FROM send_log WHERE book_id = ?", (book_id,))
        conn.execute("DELETE FROM positions WHERE book_id = ?", (book_id,))
        conn.execute("DELETE FROM bookmarks WHERE book_id = ?", (book_id,))
        conn.execute("DELETE FROM chapters WHERE book_id = ?", (book_id,))
        conn.execute("DELETE FROM books WHERE id = ?", (book_id,))
