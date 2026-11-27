# SPDX-License-Identifier: AGPL-3.0-or-later
"""pdf2audio -- Flask app and HTTP API.

Routes (spec): ``GET /`` library + drop zone, ``GET /book/<id>`` player +
read-along, ``POST /api/upload``, ``GET /api/books``, ``GET /api/jobs/<id>``,
``POST /api/position``, ``GET /audio/<book_id>/<file>`` (Range-enabled),
``GET /download/<book_id>`` and ``POST /api/send/<book_id>``.

Two conventions the rest of the app relies on:

* **Templates are the pages.**  Page routes render ``templates/<name>.html``
  directly; a missing or broken template is a real error that must surface, not
  something to replace with a generated stub.
* **Read-along data prepared server-side.**  The book page gets chapters that
  already carry their audio file name, start offset, word timings from
  ``align.json`` and the paragraph/word spans built from ``text.json``, so the
  template only has to emit markup (step 10).

Send-back is an optional ``notify`` plugin module (see docs/PLUGINS.md): it is
imported at startup in a ``try``/``ImportError`` (so its route exists before Flask
serves a request, which Flask 2.3+ requires) and again lazily inside
:func:`api_send`, which answers a plain 501 when no plugin is installed.
"""

from __future__ import annotations

import mimetypes
import os
import re
import shutil
import unicodedata
import urllib.parse
from pathlib import Path
from typing import Any

import config  # noqa: F401  (import for side effect: data dirs + env config)
import api_v1
import auth
import extract as extract_mod
import pipeline
import store
import tts
from flask import Flask, abort, jsonify, redirect, render_template, request, url_for
from markupsafe import escape

mimetypes.add_type("audio/mpeg", ".mp3")

__all__ = ["app"]

#: uploads bigger than this are refused before a single byte is written
MAX_CONTENT_LENGTH = int(config.PDF2AUDIO_MAX_UPLOAD_MB) * 1024 * 1024
_SAFE_NAME_RE = re.compile(r"[^A-Za-z0-9._ -]+")
_MULTI_WS_RE = re.compile(r"\s+")

app = Flask(__name__)
app.config["MAX_CONTENT_LENGTH"] = MAX_CONTENT_LENGTH
app.json.sort_keys = False  # Flask 3: JSON_SORT_KEYS in app.config is ignored

#: DB path the schema was already created for (tests reload ``config``, so the
#: path can change after this module is imported).
_READY_DB: str | None = None

#: Optional ``notify`` plugin module.  Imported here, at import time, because Flask 2.3+
#: refuses ``add_url_rule`` once the app has handled its first request — a lazy
#: import inside the handler would 500 on the very first send.  Without the
#: module the ImportError below leaves the feature off.
try:  # pragma: no cover - import-time wiring
    import notify as _send_plugin

    _send_plugin.register_routes(app)
except ImportError:  # pragma: no cover - plugin deliberately absent
    _send_plugin = None


# --- startup ----------------------------------------------------------------


@app.before_request
def _prepare() -> None:
    """Every request may touch the DB or a data dir: make sure both exist.

    ``config`` resolves its paths at import time, so a test/CLI that sets
    ``PDF2AUDIO_DATA`` before importing still lands its dirs and schema on the
    first request rather than at import of a module nobody ran.
    """
    global _READY_DB
    config.ensure_dirs()
    db_path = str(config.DB_PATH)
    if db_path != _READY_DB:
        store.init_db()
        _READY_DB = db_path


def _cors_origins() -> set[str]:
    """Exact origins from ``PDF2AUDIO_CORS_ORIGINS`` (empty by default; a bare wildcard is never honoured)."""
    raw = str(getattr(config, "PDF2AUDIO_CORS_ORIGINS", "") or "")
    return {o.strip() for o in raw.split(",") if o.strip() and o.strip() != "*"}


def _cors_allowed() -> bool:
    """True for an ``/api/v1`` request whose ``Origin`` is on the allowlist."""
    origin = request.headers.get("Origin")
    return bool(origin) and request.path.startswith("/api/v1/") and origin in _cors_origins()


@app.before_request
def _same_origin_writes():
    """Refuse cross-site writes (there is no auth yet, so a form post must not do damage)."""
    if request.method not in ("POST", "PUT", "PATCH", "DELETE"):
        return None
    if auth.has_valid_bearer():  # a bearer token is no ambient credential, so it cannot be forged cross-site
        return None
    if _cors_allowed():  # an explicitly allowlisted origin may call the versioned API
        return None
    refused = (jsonify({"error": "cross-site request refused"}), 403)
    if request.headers.get("Sec-Fetch-Site") == "cross-site":
        return refused
    origin = request.headers.get("Origin")
    if origin and urllib.parse.urlsplit(origin).netloc != request.host:
        return refused
    return None


# --- small helpers ----------------------------------------------------------


def _int(value: Any, default: int = 0) -> int:
    try:
        return int(float(str(value).strip()))
    except (TypeError, ValueError):
        return int(default)


def _float(value: Any, default: float = 0.0) -> float:
    try:
        number = float(str(value).strip())
    except (TypeError, ValueError):
        return float(default)
    return number if number == number else float(default)  # NaN -> default


def _safe_name(text: str, fallback: str = "readalong") -> str:
    stem = _MULTI_WS_RE.sub(" ", str(text or "")).strip()
    stem = _SAFE_NAME_RE.sub("_", stem).strip(" ._") or fallback
    return stem[:120]


def _payload() -> dict[str, Any]:
    """Request body as a dict: JSON first, then form fields."""
    data = request.get_json(silent=True)
    if isinstance(data, dict):
        return data
    if request.form:
        return request.form.to_dict()
    return {}


def _load_notify():
    """Import the optional send-back plugin; returns the module or an ImportError.

    The seam is a plain lazy import: when no ``notify`` module is installed this
    raises ``ImportError`` and the caller degrades to a 501 instead of taking
    the app down at import time.
    """
    try:
        import notify  # noqa: PLC0415  (optional module by design)

        return notify
    except ImportError as exc:
        return exc


def _book_or_404(book_id: int) -> dict[str, Any]:
    book = store.get_book(book_id)
    if book is None:
        abort(404, description=f"unknown book id: {book_id}")
    return book  # type: ignore[return-value]


def _page(title: str, body: str) -> str:
    """Minimal styled stand-alone document — used only by the 404 handler."""
    safe_title = str(escape(title))
    return (
        "<!doctype html><html lang='en'><head><meta charset='utf-8'>"
        "<meta name='viewport' content='width=device-width, initial-scale=1'>"
        f"<title>{safe_title}</title></head><body><h1>{safe_title}</h1>{body}"
        "<p>pdf2audio</p></body></html>"
    )


# --- read-along view model --------------------------------------------------


def _align_chapters(book_id: int) -> dict[int, list[dict[str, Any]]]:
    """``{chapter_idx: words}`` from the book's ``align.json``."""
    align = pipeline.load_align(book_id)
    out: dict[int, list[dict[str, Any]]] = {}
    for entry in align.get("chapters") or []:
        if not isinstance(entry, dict):
            continue
        words = [
            {
                "w": str(word.get("w", "")),
                "t": _float(word.get("t")),
                "d": _float(word.get("d")),
            }
            for word in (entry.get("words") or [])
            if isinstance(word, dict)
        ]
        out[_int(entry.get("idx"))] = words
    return out


def _paragraphs(blocks: list[str]) -> list[list[str]]:
    """Split cleaned blocks into paragraphs of words for the read-along."""
    paragraphs: list[list[str]] = []
    for block in blocks or []:
        text = str(block).strip()
        if not text:
            continue
        for part in re.split(r"\n\s*\n", text):
            words = [word for word in _MULTI_WS_RE.split(part.strip()) if word]
            if words:
                paragraphs.append(words)
    return paragraphs


def _view_model(book_id: int) -> dict[str, Any]:
    """Everything ``book.html`` needs: chapters + audio + words + paragraphs."""
    book = _book_or_404(book_id)
    chapters = store.list_chapters(book_id)
    align = _align_chapters(book_id)
    text_data = pipeline.load_text(book_id)
    blocks_by_idx = {
        _int(entry.get("idx")): [str(b) for b in (entry.get("blocks") or [])]
        for entry in (text_data.get("chapters") or [])
        if isinstance(entry, dict)
    }

    items: list[dict[str, Any]] = []
    offset = 0.0
    for idx, chapter in enumerate(chapters):
        filename = str(chapter.get("mp3_path") or pipeline.chapter_filename(idx))
        duration = _float(chapter.get("duration_s"))
        words = align.get(idx) or []
        blocks = blocks_by_idx.get(idx, [])
        paragraphs = _paragraphs(blocks)
        if not paragraphs:  # nothing extracted for this chapter: one empty shell
            paragraphs = [[]]
        items.append(
            {
                "idx": idx,
                "title": str(chapter.get("title") or f"Chapter {idx + 1}"),
                "start_page": _int(chapter.get("start_page"), 1),
                "file": filename,
                "url": url_for("audio_file", book_id=book_id, filename=filename),
                "duration_s": round(duration, 3),
                "start_s": round(offset, 3),
                "word_count": _int(chapter.get("word_count"), len(words)),
                "words": words,
                "paragraphs": paragraphs,
            }
        )
        offset += duration

    position = store.get_position(book_id) or (0, 0.0)
    return {
        "book": book,
        "book_id": book["id"],
        "chapters": items,
        "chapter_count": len(items),
        "duration_s": _float(book.get("duration_s"), offset),
        "position_chapter": _int(position[0]),
        "position_s": round(_float(position[1]), 3),
        "language": str(book.get("language") or config.PDF2AUDIO_LANG_DEFAULT),
        "voice": str(book.get("voice") or config.voice_for(book.get("language"))),
        "voices": config.VOICE_CATALOG.get(str(book.get("language") or config.PDF2AUDIO_LANG_DEFAULT), []),
        "align_url": url_for("audio_file", book_id=book_id, filename=pipeline.ALIGN_NAME),
        "full_url": url_for("audio_file", book_id=book_id, filename=pipeline.FULL_MP3_NAME),
        "download_url": url_for("download_book", book_id=book_id),
        "m4b_url": url_for("download_book_m4b", book_id=book_id),
        "has_m4b": (config.book_audio_dir(book_id) / pipeline.M4B_NAME).is_file(),
        "send_url": url_for("api_send", book_id=book_id),
        # the send-back plugin owns its own route path, so the view model asks
        # *it* for the URL; empty (no button) when no plugin is installed
        "send_plugin_url": (
            _send_plugin.ROUTE_PATH.replace("<int:book_id>", str(book_id))
            if _send_plugin is not None and getattr(_send_plugin, "ROUTE_PATH", None)
            else ""
        ),
        "position_api_url": url_for("api_position"),
        # book.html shows a failure panel (reason + Retry) instead of an empty reader
        "status": str(book.get("status") or ""),
        "error_msg": str(book.get("error_msg") or ""),
        # books rendered before empty chapters were dropped still exist: point the
        # preloaded <audio> at the first chapter with real audio, not at index 0.
        "first_playable": next(
            (item for item in items if _float(item.get("duration_s")) > 0),
            items[0] if items else None,
        ),
    }


# --- pages ------------------------------------------------------------------


@app.get("/")
def home() -> str:
    """Library + drop zone."""
    books = []
    for row in store.list_books():
        position = store.get_position(row["id"])
        pos_row = store.get_position_row(row["id"]) if position else None
        total = _int(row.get("total_chunks"))
        done = _int(row.get("done_chunks"))
        books.append(
            {
                **row,
                "chapter_count": len(store.list_chapters(row["id"])),
                "position_chapter": _int(position[0]) if position else 0,
                "position_s": _float(position[1]) if position else 0.0,
                "has_position": position is not None,
                "listened_at": _float((pos_row or {}).get("updated_at")),
                "progress": (done / total) if total and done < total else (1.0 if row.get("status") == "done" else 0.0),
            }
        )
    context = {
        "books": books,
        "languages": list(config.LANGUAGES),
        "voice_catalog": config.VOICE_CATALOG,
        "default_voices": dict(config.VOICES),
        "default_language": config.PDF2AUDIO_LANG_DEFAULT,
        "upload_url": url_for("api_upload"),
        "books_url": url_for("api_books"),
    }
    # Render the template directly: a missing or broken home.html is a bug to
    # surface, not something to paper over with a generated list (the old
    # placeholder path made a deleted template look like an unstyled page).
    return render_template("home.html", **context)


@app.get("/book/<int:id>")
def book_page(id: int) -> str:
    """Player + read-along for one book."""
    return render_template("book.html", **_view_model(id))


@app.post("/book/<int:id>/reprocess")
def book_reprocess(id: int):
    """Re-queue a render (UI button; the API surface stays upload-driven)."""
    book = _book_or_404(id)
    body = request.get_json(silent=True) or {}
    fresh = bool(body.get("fresh")) or request.form.get("fresh", "").lower() in ("1", "true", "on", "yes")
    try:
        state = start_render(book, fresh)
    except ServiceError as exc:
        return jsonify({"error": exc.message}), exc.status
    accept_html = "text/html" in (request.accept_mimetypes or "")
    if accept_html and not request.is_json:
        return redirect(url_for("book_page", id=id))
    return jsonify(state)


# --- JSON API ---------------------------------------------------------------


def _doc_title(path) -> str:
    """``title`` for an upload: metadata title (pdf/epub), first ``# `` heading (md), else ``''``.

    pymupdf is imported lazily (same convention as :mod:`extract`), and a broken
    or unreadable file must never fail an upload that already landed — the
    filename stem is a fine title.
    """
    suffix = os.path.splitext(str(path))[1].lower()
    try:
        if suffix == ".md":
            with open(str(path), "r", encoding="utf-8", errors="replace") as fh:
                for line in fh:
                    if line.startswith("# "):
                        return line[2:].strip()
            return ""
        if suffix == ".txt":
            return ""
        import pymupdf  # noqa: PLC0415  (lazy, like extract.py)

        doc = pymupdf.open(str(path))
        try:
            return str((doc.metadata or {}).get("title") or "").strip()
        finally:
            doc.close()
    except Exception:  # noqa: BLE001 - title is cosmetic, never fatal
        return ""


class ServiceError(Exception):
    """A failed shared operation; the unversioned routes show ``message``, ``/api/v1`` also uses ``code``."""

    def __init__(self, code: str, message: str, status: int = 400, extra: dict[str, Any] | None = None):
        super().__init__(message)
        self.code, self.message, self.status, self.extra = code, message, status, extra or {}


RUNNING_STATUSES = ("queued", "extracting", "rendering")


def ingest_upload(file_storage, language_raw: str | None, voice_raw: str | None) -> tuple[int, dict[str, Any]]:
    """Validate, file and enqueue an uploaded book; returns ``(book_id, job_state)``."""
    if file_storage is None or not (file_storage.filename or "").strip():
        raise ServiceError("no_file", "no file uploaded (multipart field 'file')", 400)
    filename = os.path.basename(file_storage.filename)
    if not filename.lower().endswith(extract_mod.SUPPORTED_EXTS):
        raise ServiceError("unsupported_format", "unsupported file type (supported: PDF, EPUB, TXT, MD)", 400)
    language = str(language_raw or config.PDF2AUDIO_LANG_DEFAULT).strip().lower()[:2]
    if language not in config.LANGUAGES:
        raise ServiceError("unsupported_language", f"unsupported language: {language!r}", 400)
    voice = str(voice_raw or "").strip()
    if voice and not config.is_valid_voice(language, voice):
        raise ServiceError("unknown_voice", f"unknown voice {voice!r} for language {language!r}", 400)

    config.ensure_dirs()
    store.init_db()
    book_id = store.create_book("", filename, language, voice or config.voice_for(language))

    # the row exists first, so the upload gets the canonical <id>-<name>.<ext> name
    target = Path(pipeline.source_path(book_id, filename))
    try:
        target.parent.mkdir(parents=True, exist_ok=True)
        file_storage.save(str(target))
    except OSError as exc:
        store.delete_book(book_id)  # never leave a row pointing at nothing
        raise ServiceError("save_failed", f"could not save upload: {exc}", 500) from exc

    stored = os.path.basename(str(target))
    title = _doc_title(str(target)) or os.path.splitext(filename)[0]
    with store._connect() as conn:  # one tidy update of the row we just made
        conn.execute("UPDATE books SET title = ?, filename = ? WHERE id = ?", (title, stored, book_id))
    return book_id, pipeline.enqueue(book_id)


def update_book(book: dict[str, Any], data: dict[str, Any]) -> dict[str, str]:
    """Apply ``title`` and/or ``voice`` from ``data``; returns what changed."""
    updates: dict[str, str] = {}
    if "title" in data:
        title = _MULTI_WS_RE.sub(" ", str(data.get("title") or "")).strip()
        if not title:
            raise ServiceError("bad_title", "title must not be empty", 400)
        updates["title"] = title[:200]
    if "voice" in data:
        voice = str(data.get("voice") or "").strip()
        if not config.is_valid_voice(book.get("language"), voice):
            raise ServiceError("unknown_voice", f"unknown voice {voice!r} for language {book.get('language')!r}", 400)
        updates["voice"] = voice
    if not updates:
        raise ServiceError("nothing_to_update", "nothing to update: send title and/or voice", 400)
    with store._connect() as conn:
        for column, value in updates.items():  # column names come from the two literals above
            conn.execute(f"UPDATE books SET {column} = ? WHERE id = ?", (value, book["id"]))
    return updates


def remove_book(book: dict[str, Any]) -> None:
    """Delete a finished book's rows, audio and upload (refused while it is running)."""
    book_id = int(book["id"])
    if book.get("status") in RUNNING_STATUSES:
        raise ServiceError("book_busy", "book is still rendering; wait for it to finish", 409)
    shutil.rmtree(config.book_audio_dir(book_id), ignore_errors=True)
    for source in config.UPLOAD_DIR.glob(f"{book_id}-*"):
        if source.suffix.lower() in extract_mod.SUPPORTED_EXTS:
            source.unlink(missing_ok=True)
    store.delete_book(book_id)


def start_render(book: dict[str, Any], fresh: bool) -> dict[str, Any]:
    """Queue a (re-)render; ``fresh`` forgets the chapter checkpoints first."""
    if book["status"] in RUNNING_STATUSES:
        raise ServiceError("book_busy", "already queued or rendering", 409)
    if fresh:  # plain reprocess resumes from the chapter checkpoints; fresh forgets them
        pipeline.clear_checkpoints(book["id"])
    return pipeline.enqueue(book["id"])


@app.post("/api/upload")
def api_upload():
    """``multipart/form-data`` with ``file`` (+ ``language`` en|es, ``voice``) → 201."""
    try:
        book_id, state = ingest_upload(
            request.files.get("file"),
            request.form.get("language") or _payload().get("language"),
            request.form.get("voice") or _payload().get("voice"),
        )
    except ServiceError as exc:
        return jsonify({"error": exc.message}), exc.status
    return jsonify({"id": book_id, "status": state.get("status", "queued")}), 201


@app.get("/api/books")
def api_books():
    """All books, newest first."""
    return jsonify(store.list_books())


@app.get("/api/books/<int:id>")
def api_book(id: int):
    """One book with its chapters and saved position."""
    _book_or_404(id)
    return jsonify(_view_model(id))


@app.patch("/api/books/<int:id>")
def api_book_rename(id: int):
    """Rename a book and/or change its voice (at least one of ``title``, ``voice``)."""
    book = _book_or_404(id)
    try:
        updates = update_book(book, _payload())
    except ServiceError as exc:
        return jsonify({"error": exc.message}), exc.status
    return jsonify({"id": id, **updates})


@app.get("/api/books/<int:id>/bookmarks")
def api_bookmarks(id: int):
    """A book's bookmarks in reading order."""
    _book_or_404(id)
    return jsonify({"bookmarks": store.list_bookmarks(id)})


@app.post("/api/books/<int:id>/bookmarks")
def api_bookmark_add(id: int):
    """Add ``{chapter_idx, position_s, note}``; the chapter must belong to the book."""
    _book_or_404(id)
    data = _payload()
    try:
        chapter_idx = int(data.get("chapter_idx"))
        position_s = float(data.get("position_s"))
    except (TypeError, ValueError):
        return jsonify({"error": "chapter_idx and position_s are required numbers"}), 400
    if position_s < 0 or position_s != position_s:
        return jsonify({"error": "position_s must be >= 0"}), 400
    if chapter_idx not in {int(c["idx"]) for c in store.list_chapters(id)}:
        return jsonify({"error": f"unknown chapter {chapter_idx} for this book"}), 400
    row = store.add_bookmark(id, chapter_idx, position_s, str(data.get("note") or ""))
    return jsonify(row), 201


@app.delete("/api/books/<int:id>/bookmarks/<int:bookmark_id>")
def api_bookmark_delete(id: int, bookmark_id: int):
    """Remove one bookmark (404 when it belongs to another book)."""
    _book_or_404(id)
    if not store.delete_bookmark(id, bookmark_id):
        return jsonify({"error": "unknown bookmark"}), 404
    return jsonify({"deleted": bookmark_id})


@app.get("/api/voices")
def api_voices():
    """The voice catalog per language, plus the defaults."""
    return jsonify({"voices": config.VOICE_CATALOG, "defaults": dict(config.VOICES)})


_PREVIEW_TEXT = {"en": "This is how this voice sounds.", "es": "Así suena esta voz."}


@app.get("/api/voices/<voice>/preview.mp3")
def api_voice_preview(voice: str):
    """A one-sentence sample of ``voice``, rendered once and cached under ``data/previews/``."""
    language = next(
        (lang for lang, entries in config.VOICE_CATALOG.items() if any(e["id"] == voice for e in entries)), None
    )
    if language is None:
        abort(404, description=f"unknown voice: {voice}")
    target = config.DATA_DIR / "previews" / f"{voice}.mp3"
    if not target.is_file():
        backend = tts.get_backend()
        if getattr(backend, "name", "") == "kokoro" and any(
            row.get("status") == "rendering" for row in store.list_books()
        ):
            return jsonify({"error": "busy rendering"}), 409  # KPipeline is not safe to share across threads
        pcm, rate = backend.synthesize(_PREVIEW_TEXT[language], voice, language)
        target.parent.mkdir(parents=True, exist_ok=True)
        part = target.with_suffix(".mp3.part")
        tts.write_mp3(part, pcm, rate)
        os.replace(str(part), str(target))
    return _range_response(target)


@app.delete("/api/books/<int:id>")
def api_book_delete(id: int):
    """Remove the rows, rendered audio and upload of a book (409 while rendering)."""
    book = _book_or_404(id)
    try:
        remove_book(book)
    except ServiceError as exc:
        return jsonify({"error": exc.message}), exc.status
    return jsonify({"deleted": id})


@app.get("/api/jobs/<int:id>")
def api_job(id: int):
    """Progress for the background render of ``id``."""
    return jsonify(pipeline.job_state(id))


@app.get("/api/queue")
def api_queue():
    """The render queue: the running book, the waiting ones in order, and the running ETA."""
    return jsonify(pipeline.queue_summary())


@app.post("/api/position")
def api_position():
    """Autosave playback position: ``{book_id, chapter_idx, position_s}``."""
    data = _payload()
    if "book_id" not in data:
        return jsonify({"ok": False, "error": "book_id is required"}), 400
    book_id = _int(data.get("book_id"), -1)
    if store.get_book(book_id) is None:
        return jsonify({"ok": False, "error": f"unknown book id: {book_id}"}), 404
    store.save_position(book_id, _int(data.get("chapter_idx")), _float(data.get("position_s")))
    return jsonify({"ok": True})


@app.post("/api/send/<int:book_id>")
def api_send(book_id: int):
    """Hand the finished book to the (optional) send-back plugin.

    The optional ``notify`` plugin module is imported lazily and may be absent
    entirely, so nothing here hard-depends on it.
    """
    _book_or_404(int(book_id))
    notify = _load_notify()
    if isinstance(notify, ImportError):
        return jsonify({"ok": False, "reason": f"send-back not available: {notify}"}), 501
    result = notify.send_book(int(book_id))
    if not isinstance(result, dict):  # broken seam: report, never 500 with a half-body
        return jsonify({"ok": False, "result": result}), 502
    return jsonify(result), 200


# --- audio / download -------------------------------------------------------


@app.get("/audio/<int:book_id>/<path:filename>")
def audio_file(book_id: int, filename: str):
    """Serve a book's rendered file (mp3 / align.json / text.json)."""
    _book_or_404(int(book_id))
    directory = config.book_audio_dir(book_id)
    safe = os.path.basename(str(filename).replace("\\", "/"))
    if not safe or safe.startswith("."):
        abort(404)
    path = directory / safe
    if not path.is_file():
        abort(404)
    return _range_response(path)


def _download_response(book: dict[str, Any], path: Path, ext: str):
    """``path`` as an attachment named after the title (accents kept via RFC 5987)."""
    title = _MULTI_WS_RE.sub(" ", str(book.get("title") or "")).strip() or "book"
    real = re.sub(r'[\\/:*?"<>|\x00-\x1f]+', " ", title).strip(" .") or "book"
    ascii_name = unicodedata.normalize("NFKD", real).encode("ascii", "ignore").decode("ascii")
    ascii_name = _safe_name(ascii_name or "book")
    response = _range_response(path)
    response.headers["Content-Disposition"] = (
        f'attachment; filename="{ascii_name}.{ext}"; '
        f"filename*=UTF-8''{urllib.parse.quote(real[:120], safe='')}.{ext}"
    )
    return response


@app.get("/download/<int:book_id>")
def download_book(book_id: int):
    """The full-book MP3 as an attachment named after the title."""
    book = _book_or_404(int(book_id))
    path = config.book_audio_dir(book_id) / pipeline.FULL_MP3_NAME
    if not path.is_file():
        abort(404, description="this book has no rendered audio yet")
    return _download_response(book, path, "mp3")


@app.get("/download/<int:book_id>/m4b")
def download_book_m4b(book_id: int):
    """The chaptered M4B audiobook (only present when ffmpeg was available at render time)."""
    book = _book_or_404(int(book_id))
    path = config.book_audio_dir(book_id) / pipeline.M4B_NAME
    if not path.is_file():
        abort(404, description="this book has no M4B export")
    return _download_response(book, path, "m4b")


# --- Range support (seeking in <audio>) -------------------------------------

_ACCEPT_RANGES = "bytes"


def _range_response(path: Path):
    """Send ``path`` with Range, ETag, Last-Modified and conditional-request support.

    Flask's own ``send_file`` supports ranges, but doing it here keeps the
    behaviour identical for every asset (mp3 seeking is the whole point) and
    lets the byte units be validated rather than trusted. Offline clients rely
    on the validators: ``If-None-Match`` / ``If-Modified-Since`` answer 304, and
    ``If-Range`` falls back to the whole file when the file changed under them.
    """
    try:
        st = path.stat()
    except OSError:
        abort(404)
    size = st.st_size
    mimetype = (
        "audio/mp4" if path.suffix.lower() == ".m4b" else mimetypes.guess_type(str(path))[0]
    ) or "application/octet-stream"
    etag = pipeline.media_etag(path)
    last_modified = _http_date(path)

    def stamp(response):
        response.headers["Accept-Ranges"] = _ACCEPT_RANGES
        response.headers["ETag"] = etag
        response.headers["Last-Modified"] = last_modified
        response.headers["Cache-Control"] = "private, no-cache"
        return response

    # --- validators (If-None-Match wins over If-Modified-Since) -------------
    none_match = request.headers.get("If-None-Match")
    if none_match:
        tags = [t.strip() for t in none_match.split(",")]
        if "*" in tags or etag in tags or ("W/" + etag) in tags:
            return stamp(app.response_class(status=304))
    elif _not_modified_since(request.headers.get("If-Modified-Since"), st.st_mtime):
        return stamp(app.response_class(status=304))

    range_header = request.headers.get("Range")
    if_range = request.headers.get("If-Range")
    if range_header and if_range and if_range.strip() not in (etag, last_modified):
        range_header = None  # the file is not the one the client started: send all of it
    start, end = _parse_range(range_header, size)
    head_only = request.method == "HEAD"  # read now: the body generator runs outside the request context

    def build(s: int, e: int, partial: bool):
        length = max(e - s + 1, 0) if size else 0

        def source():
            if head_only or not length:
                return
            with open(str(path), "rb") as fh:
                fh.seek(s)
                remaining = length
                while remaining > 0:
                    chunk = fh.read(min(64 * 1024, remaining))
                    if not chunk:
                        break
                    remaining -= len(chunk)
                    yield chunk

        response = app.response_class(source(), mimetype=mimetype, status=206 if partial else 200)
        response.headers["Content-Length"] = length
        if partial:
            response.headers["Content-Range"] = f"bytes {s}-{e}/{size}"
        return stamp(response)

    if start is None:
        return build(0, max(size - 1, 0), False)
    if size == 0 or start >= size or start > end:
        response = app.response_class(status=416, mimetype="text/plain")
        response.headers["Content-Range"] = f"bytes */{size}"
        return response
    return build(start, end, True)


def _not_modified_since(header: str | None, mtime: float) -> bool:
    """True when ``If-Modified-Since`` is at or after the file's mtime (whole seconds)."""
    if not header:
        return False
    from email.utils import parsedate_to_datetime

    try:
        since = parsedate_to_datetime(header).timestamp()
    except (TypeError, ValueError):
        return False
    return int(mtime) <= int(since)


def _http_date(path: Path) -> str:
    """``Last-Modified`` for a file (RFC 7231 IMF-fixdate)."""
    from email.utils import formatdate  # noqa: PLC0415  (only needed for headers)

    try:
        mtime = path.stat().st_mtime
    except OSError:  # pragma: no cover - vanished mid-request
        mtime = 0.0
    return formatdate(mtime, usegmt=True)


def _parse_range(header: str | None, size: int) -> tuple[int | None, int]:
    """``(start, end)`` for a single byte range, or ``(None, size - 1)``."""
    if not header:
        return (None, max(size - 1, 0))
    unit, _, specs = str(header).partition("=")
    if unit.strip().lower() != _ACCEPT_RANGES or "," in specs:
        return (None, max(size - 1, 0))  # multi-range: serve the whole thing
    first, _, last = specs.strip().partition("-")
    try:
        if not first:  # suffix range: last N bytes
            count = int(last)
            if count <= 0:
                return (None, max(size - 1, 0))
            start = max(size - count, 0)
            return (start, max(size - 1, 0))
        start = int(first)
        end = int(last) if last else size - 1
    except ValueError:
        return (None, max(size - 1, 0))
    return (start, min(end, size - 1))


auth.init_app(app)  # registered after the origin guard so both always run
api_v1.register(app)


@app.context_processor
def _footer_context():
    """Version and source link for the page footer (AGPL section 13: offer the source to network users)."""
    return {"version": config.VERSION, "source_url": config.PDF2AUDIO_SOURCE_URL}


@app.after_request
def _cors_headers(response):
    """CORS for ``/api/v1`` only, and only for allowlisted origins (never a wildcard, never credentials)."""
    if not _cors_allowed():
        return response
    origin = request.headers["Origin"]
    response.headers["Access-Control-Allow-Origin"] = origin
    response.headers.add("Vary", "Origin")
    response.headers["Access-Control-Allow-Headers"] = "Authorization, Content-Type, If-None-Match, If-Range, Range"
    response.headers["Access-Control-Allow-Methods"] = "GET, HEAD, POST, PUT, PATCH, DELETE"
    response.headers["Access-Control-Expose-Headers"] = "ETag, Content-Range, Content-Length, Location, X-API-Version"
    if request.method == "OPTIONS":
        response.status_code = 204
        response.set_data(b"")
        response.headers.pop("Content-Type", None)
    return response


#: Sent with every response. No inline script or style anywhere in the app, so nothing needs 'unsafe-inline'.
_SECURITY_HEADERS = {
    "X-Content-Type-Options": "nosniff",
    "Referrer-Policy": "same-origin",
    "X-Frame-Options": "DENY",
    "Content-Security-Policy": (
        "default-src 'self'; img-src 'self' data:; media-src 'self' blob:; style-src 'self'; script-src 'self'; "
        "frame-ancestors 'none'; base-uri 'self'; form-action 'self'"
    ),
}


@app.after_request
def _security_headers(response):
    for name, value in _SECURITY_HEADERS.items():
        response.headers.setdefault(name, value)
    return response


# --- PWA shell --------------------------------------------------------------


@app.get("/manifest.webmanifest")
def web_manifest():
    """The install manifest, served with its own media type."""
    response = app.response_class(
        (Path(app.static_folder) / "manifest.webmanifest").read_bytes(), mimetype="application/manifest+json"
    )
    response.headers["Cache-Control"] = "no-cache"
    return response


@app.get("/sw.js")
def service_worker():
    """The service worker must be served from the root so its scope is ``/``."""
    response = app.response_class(
        (Path(app.static_folder) / "js" / "sw.js").read_bytes(), mimetype="application/javascript"
    )
    response.headers["Cache-Control"] = "no-cache"
    return response


# --- errors -----------------------------------------------------------------


@app.errorhandler(404)
def _not_found(error):
    if request.path.startswith("/api/v1/"):
        return api_v1.error_response("not_found", str(getattr(error, "description", "not found")), 404)
    if request.path.startswith("/api/"):
        return jsonify({"error": str(getattr(error, "description", "not found"))}), 404
    return _page("Not found", "<p>Nothing here.</p>"), 404


@app.errorhandler(405)
def _method_not_allowed(error):
    if request.path.startswith("/api/v1/"):
        return api_v1.error_response("method_not_allowed", "method not allowed", 405)
    return error


@app.errorhandler(413)
def _too_large(error):
    limit = int(app.config.get("MAX_CONTENT_LENGTH") or MAX_CONTENT_LENGTH)
    message = f"upload too large (limit {limit // (1024 * 1024)} MB)"
    if request.path.startswith("/api/v1/"):
        return api_v1.error_response("too_large", message, 413)
    if request.path.startswith("/api/"):
        return jsonify({"error": message}), 413
    return _page("Upload too large", f"<p>{message}</p>"), 413


# --- entry point ------------------------------------------------------------


def self_check() -> list[str]:
    """One line per boot fact (Python, backend, worker health, kokoro, ffmpeg, disk). Never raises."""
    import importlib.util
    import sys
    import urllib.request

    lines = [f"python {sys.version.split()[0]}"]
    name = str(config.PDF2AUDIO_TTS or "dummy").strip().lower()
    url = ""
    if name in ("remote",):
        url = str(getattr(config, "PDF2AUDIO_TTS_URL", "") or "")
    elif name == "openai":
        url = str(getattr(config, "PDF2AUDIO_OPENAI_TTS_URL", "") or "")
    lines.append(f"backend {name}" + (f" at {url}" if url else ""))
    if name == "remote" and url:
        try:
            with urllib.request.urlopen(url.rstrip("/") + "/health", timeout=3) as resp:
                lines.append(f"worker health: HTTP {resp.status}")
        except Exception as exc:  # a down worker is a warning, never fatal
            lines.append(f"worker health: unreachable ({type(exc).__name__}: {exc})")
    if name in ("kokoro", "koko"):
        try:
            kokoro_ok = importlib.util.find_spec("kokoro") is not None
            model_ok = importlib.util.find_spec("en_core_web_sm") is not None
        except Exception:
            kokoro_ok = model_ok = False
        lines.append(f"kokoro importable: {'yes' if kokoro_ok else 'NO'}; en_core_web_sm: {'yes' if model_ok else 'NO'}")
    if auth.enabled():
        lines.append(f"auth on (token from {auth.token_source or 'env'}): bearer token or /login required")
        if auth.token_source == "file":
            lines.append(f"sign-in token file: {config.TOKEN_FILE} (read it with cat; the value is never logged)")
    else:
        lines.append("auth OFF (loopback bind or PDF2AUDIO_AUTH=off): do not expose this port to untrusted networks")
    lines.append(f"ffmpeg {'found (M4B export available)' if shutil.which('ffmpeg') else 'missing (no M4B export)'}")
    try:
        free = shutil.disk_usage(str(config.DATA_DIR)).free
        lines.append(f"disk free {free / 1024 ** 3:.1f} GB in {config.DATA_DIR}")
    except OSError as exc:
        lines.append(f"disk free unknown ({exc})")
    return lines


def main() -> None:  # pragma: no cover - process entry point
    """Print the boot self-check, start the render worker and serve with waitress."""
    from waitress import serve

    config.ensure_dirs()
    store.init_db()
    auth.ensure_token(config.PDF2AUDIO_HOST)
    for line in self_check():
        print(f"[selfcheck] {line}", flush=True)
    pipeline.start_worker()
    serve(
        app,
        host=config.PDF2AUDIO_HOST,
        port=int(config.PDF2AUDIO_PORT),
        threads=int(os.environ.get("PDF2AUDIO_THREADS", "8")),
        channel_timeout=300,
    )


if __name__ == "__main__":  # pragma: no cover
    main()
