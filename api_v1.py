# SPDX-License-Identifier: AGPL-3.0-or-later
"""``/api/v1``: the stable HTTP contract for native clients (Android/Media3 and friends).

Rules (see ``docs/API.md``): the unversioned routes used by the web UI are
untouched; v1 is additive (new fields are fine, fields are never renamed or
removed); every error is ``{"error": {"code": "<snake_case>", "message": "<text>"}}``
and every response carries ``X-API-Version: 1``.
"""

from __future__ import annotations

import re
from typing import Any

import config
import pipeline
import store
import textproc
from flask import Blueprint, Flask, jsonify, make_response, request

API_VERSION = 1
bp = Blueprint("api_v1", __name__)

_BLANK_LINES_RE = re.compile(r"\n\s*\n")


class ApiError(Exception):
    """Raised inside a v1 view; rendered as the error envelope."""

    def __init__(self, code: str, message: str, status: int = 400, extra: dict[str, Any] | None = None):
        super().__init__(message)
        self.code, self.message, self.status, self.extra = code, message, status, extra or {}


def error_response(code: str, message: str, status: int, extra: dict[str, Any] | None = None):
    body: dict[str, Any] = {"error": {"code": code, "message": message}}
    body.update(extra or {})
    return jsonify(body), status


@bp.errorhandler(ApiError)
def _api_error(exc: ApiError):
    return error_response(exc.code, exc.message, exc.status, exc.extra)


def register(app: Flask) -> None:
    """Mount the blueprint and the version header on ``app``."""
    app.register_blueprint(bp, url_prefix="/api/v1")

    @app.after_request
    def _version_header(response):
        if request.path.startswith("/api/v1/"):
            response.headers["X-API-Version"] = str(API_VERSION)
        return response


# --- shaping ------------------------------------------------------------------


def _book_or_error(book_id: int) -> dict[str, Any]:
    book = store.get_book(book_id)
    if book is None:
        raise ApiError("book_not_found", f"no book with id {book_id}", 404)
    return book


def _ready_rows(book_id: int) -> dict[int, dict[str, Any]]:
    return {int(r["idx"]): r for r in store.list_chapters(book_id)}


def _planned_count(book_id: int, ready: dict[int, dict[str, Any]]) -> int:
    return max(len(pipeline.planned_chapters(book_id)), len(ready))


def book_summary(book: dict[str, Any]) -> dict[str, Any]:
    ready = _ready_rows(book["id"])
    state = pipeline.job_state(book["id"])
    return {
        "id": book["id"],
        "title": book.get("title") or "",
        "language": book.get("language") or "en",
        "voice": book.get("voice") or "",
        "status": book.get("status") or "queued",
        "created_at": float(book.get("created_at") or 0.0),
        "duration_s": float(book.get("duration_s") or 0.0),
        "chapters_planned": _planned_count(book["id"], ready),
        "chapters_ready": len(ready),
        "progress": state["progress"],
        "error": book.get("error_msg") or None,
    }


def job_view(book: dict[str, Any]) -> dict[str, Any]:
    state = pipeline.job_state(book["id"])
    return {
        "status": state["status"],
        "done_chunks": state["done_chunks"],
        "total_chunks": state["total_chunks"],
        "eta_s": state.get("eta_s"),
        "queue_position": state.get("queue_position"),
    }


def _words_of(blocks: list[str]) -> list[list[str]]:
    """Paragraphs of words, using the same tokeniser as the aligner (so orders match)."""
    paragraphs: list[list[str]] = []
    for block in blocks:
        for part in _BLANK_LINES_RE.split(str(block)):
            words = [w for w, _s, _e in textproc.word_spans(part)]
            if words:
                paragraphs.append(words)
    return paragraphs


def chapter_list(book_id: int) -> list[dict[str, Any]]:
    ready = _ready_rows(book_id)
    planned = pipeline.planned_chapters(book_id)
    base = f"/api/v1/books/{book_id}/chapters"
    entries: list[dict[str, Any]] = []
    seen = set()
    for item in planned:
        entries.append(
            {
                "idx": item["idx"],
                "title": item["title"],
                "start_page": item["start_page"],
                "words": sum(len(p) for p in _words_of(item["blocks"])),
            }
        )
        seen.add(item["idx"])
    for idx, row in ready.items():  # books rendered before text.json existed
        if idx not in seen:
            entries.append({"idx": idx, "title": row.get("title") or "", "start_page": row.get("start_page") or 1,
                            "words": row.get("word_count") or 0})
    out = []
    for item in sorted(entries, key=lambda e: e["idx"]):
        idx = item["idx"]
        row = ready.get(idx)
        chapter: dict[str, Any] = {
            "idx": idx,
            "title": item["title"],
            "start_page": item["start_page"],
            "ready": row is not None,
            "duration_s": None,
            "word_count": int(row["word_count"]) if row is not None else item["words"],
            "audio_url": None,
            "align_url": None,
            "audio_etag": None,
        }
        if row is not None:
            chapter["duration_s"] = float(row.get("duration_s") or 0.0)
            chapter["audio_url"] = f"{base}/{idx}/audio"
            chapter["align_url"] = f"{base}/{idx}/align"
            mp3 = config.book_audio_dir(book_id) / str(row.get("mp3_path") or pipeline.chapter_filename(idx))
            try:
                chapter["audio_etag"] = pipeline.media_etag(mp3)
            except OSError:
                chapter["audio_etag"] = None
        out.append(chapter)
    return out


def position_view(book_id: int) -> dict[str, Any] | None:
    row = store.get_position_row(book_id)
    if row is None:
        return None
    return {"chapter_idx": int(row["chapter_idx"]), "position_s": float(row["position_s"])}


def book_view(book: dict[str, Any]) -> dict[str, Any]:
    data = book_summary(book)
    data["position"] = position_view(book["id"])
    data["job"] = job_view(book)
    data["chapters"] = chapter_list(book["id"])
    return data


def _etag_matches(header: str | None, etag: str) -> bool:
    if not header:
        return False
    candidates = [part.strip() for part in header.split(",")]
    return "*" in candidates or etag in candidates or ("W/" + etag) in candidates


# --- routes -------------------------------------------------------------------


def backend_name() -> str:
    return str(config.PDF2AUDIO_TTS or "dummy").strip().lower()


@bp.get("/health")
def health():
    return jsonify({"ok": True, "version": API_VERSION, "app_version": config.VERSION, "backend": backend_name()})


@bp.get("/books")
def books_list():
    return jsonify({"books": [book_summary(b) for b in store.list_books()]})


@bp.get("/books/<int:book_id>")
def book_detail(book_id: int):
    return jsonify(book_view(_book_or_error(book_id)))


@bp.get("/books/<int:book_id>/chapters/<int:idx>/align")
def chapter_align(book_id: int, idx: int):
    _book_or_error(book_id)
    row = _ready_rows(book_id).get(idx)
    if row is None:
        planned = {c["idx"] for c in pipeline.planned_chapters(book_id)}
        if idx in planned:
            raise ApiError("chapter_not_ready", f"chapter {idx} is not rendered yet", 404)
        raise ApiError("chapter_not_found", f"no chapter {idx} in book {book_id}", 404)
    side = pipeline.chapter_sidecar(book_id, idx)
    if side is not None and isinstance(side.get("words"), list):
        words, rate = side["words"], int(side.get("sample_rate") or 0)
        source = pipeline.chapter_sidecar_path(book_id, idx)
    else:  # a book rendered before checkpoints: slice the combined align.json
        align = pipeline.load_align(book_id)
        entry = next((c for c in align.get("chapters") or [] if isinstance(c, dict) and c.get("idx") == idx), None)
        if entry is None:
            raise ApiError("chapter_not_ready", f"chapter {idx} has no timings yet", 404)
        words, rate = entry.get("words") or [], int(align.get("sample_rate") or 0)
        source = pipeline.align_path(book_id)
    try:
        etag = pipeline.media_etag(source)
    except OSError:
        raise ApiError("chapter_not_ready", f"chapter {idx} has no timings yet", 404)
    if _etag_matches(request.headers.get("If-None-Match"), etag):
        response = make_response("", 304)
    else:
        response = make_response(jsonify({"idx": idx, "sample_rate": rate, "words": words}))
    response.headers["ETag"] = etag
    response.headers["Cache-Control"] = "private, no-cache"
    return response


@bp.get("/books/<int:book_id>/chapters/<int:idx>/text")
def chapter_text(book_id: int, idx: int):
    _book_or_error(book_id)
    item = next((c for c in pipeline.planned_chapters(book_id) if c["idx"] == idx), None)
    if item is None:
        raise ApiError("chapter_not_found", f"no chapter {idx} in book {book_id}", 404)
    return jsonify({"idx": idx, "title": item["title"], "paragraphs": _words_of(item["blocks"])})


@bp.get("/jobs/<int:book_id>")
def job_detail(book_id: int):
    book = _book_or_error(book_id)
    data = job_view(book)
    data["id"] = book["id"]
    data["chapters_ready"] = len(_ready_rows(book_id))
    return jsonify(data)


@bp.get("/queue")
def queue_detail():
    return jsonify(pipeline.queue_summary())


@bp.get("/books/<int:book_id>/position")
def position_detail(book_id: int):
    _book_or_error(book_id)
    row = store.get_position_row(book_id)
    if row is None:
        return jsonify({"chapter_idx": 0, "position_s": 0.0, "updated_at": None})
    return jsonify(
        {
            "chapter_idx": int(row["chapter_idx"]),
            "position_s": float(row["position_s"]),
            "updated_at": row["updated_at"],
        }
    )


# --- write routes ---------------------------------------------------------------
#
# These call the same helpers as the unversioned routes in app.py (ingest_upload,
# update_book, remove_book, start_render) so there is one implementation of each rule.


def _service():
    import app as app_module

    return app_module


def _call(func, *args):
    svc = _service()
    try:
        return func(*args)
    except svc.ServiceError as exc:
        raise ApiError(exc.code, exc.message, exc.status, exc.extra) from exc


def _json_body() -> dict[str, Any]:
    data = request.get_json(silent=True)
    return data if isinstance(data, dict) else {}


@bp.post("/books")
def book_create():
    svc = _service()
    book_id, _state = _call(
        svc.ingest_upload, request.files.get("file"), request.form.get("language"), request.form.get("voice")
    )
    response = make_response(jsonify(book_view(store.get_book(book_id))), 201)
    response.headers["Location"] = f"/api/v1/books/{book_id}"
    return response


@bp.patch("/books/<int:book_id>")
def book_update(book_id: int):
    book = _book_or_error(book_id)
    _call(_service().update_book, book, _json_body())
    return jsonify(book_view(store.get_book(book_id)))


@bp.delete("/books/<int:book_id>")
def book_delete(book_id: int):
    book = _book_or_error(book_id)
    _call(_service().remove_book, book)
    return "", 204


@bp.post("/books/<int:book_id>/render")
def book_render(book_id: int):
    book = _book_or_error(book_id)
    fresh = bool(_json_body().get("fresh"))
    _call(_service().start_render, book, fresh)
    data = job_view(store.get_book(book_id))
    data["id"] = book_id
    return jsonify(data), 202


@bp.put("/books/<int:book_id>/position")
def position_put(book_id: int):
    _book_or_error(book_id)
    data = _json_body()
    try:
        chapter_idx = int(data["chapter_idx"])
        position_s = float(data["position_s"])
    except (KeyError, TypeError, ValueError):
        raise ApiError("bad_position", "chapter_idx and position_s are required numbers", 400)
    known = {c["idx"] for c in pipeline.planned_chapters(book_id)} | set(_ready_rows(book_id))
    if position_s < 0 or position_s != position_s or chapter_idx not in known:
        raise ApiError("bad_position", "chapter_idx must be a chapter of the book and position_s >= 0", 400)
    stored = store.get_position_row(book_id)
    claimed = data.get("updated_at")
    if claimed is not None:
        try:
            claimed = float(claimed)
        except (TypeError, ValueError):
            raise ApiError("bad_position", "updated_at must be a number", 400)
        if stored is not None and stored.get("updated_at") is not None and claimed < float(stored["updated_at"]):
            raise ApiError(
                "stale_position",
                "a newer position is already stored; the stored value was kept",
                409,
                {"position": {"chapter_idx": int(stored["chapter_idx"]), "position_s": float(stored["position_s"]),
                              "updated_at": float(stored["updated_at"])}},
            )
        claimed = min(claimed, store._now() + 300.0)  # a wild clock must not freeze later writes
    store.save_position(book_id, chapter_idx, position_s, claimed)
    row = store.get_position_row(book_id)
    return jsonify({"chapter_idx": int(row["chapter_idx"]), "position_s": float(row["position_s"]),
                    "updated_at": float(row["updated_at"])})


# --- media routes (GET and HEAD; Range, ETag and Last-Modified come from app._range_response) ---


@bp.route("/books/<int:book_id>/chapters/<int:idx>/audio", methods=["GET", "HEAD"])
def chapter_audio(book_id: int, idx: int):
    _book_or_error(book_id)
    row = _ready_rows(book_id).get(idx)
    if row is None:
        planned = {c["idx"] for c in pipeline.planned_chapters(book_id)}
        if idx in planned:
            raise ApiError("chapter_not_ready", f"chapter {idx} is not rendered yet", 404)
        raise ApiError("chapter_not_found", f"no chapter {idx} in book {book_id}", 404)
    path = config.book_audio_dir(book_id) / str(row.get("mp3_path") or pipeline.chapter_filename(idx))
    if not path.is_file():
        raise ApiError("chapter_not_ready", f"chapter {idx} has no audio file yet", 404)
    return _service()._range_response(path)


@bp.route("/books/<int:book_id>/audio.mp3", methods=["GET", "HEAD"])
def book_audio_mp3(book_id: int):
    book = _book_or_error(book_id)
    path = config.book_audio_dir(book_id) / pipeline.FULL_MP3_NAME
    if book.get("status") != "done" or not path.is_file():
        raise ApiError("not_ready", "the full-book MP3 exists once the book is done", 404)
    return _service()._download_response(book, path, "mp3")


@bp.route("/books/<int:book_id>/audio.m4b", methods=["GET", "HEAD"])
def book_audio_m4b(book_id: int):
    book = _book_or_error(book_id)
    path = config.book_audio_dir(book_id) / pipeline.M4B_NAME
    if not path.is_file():
        raise ApiError("not_available", "this book has no M4B export (needs ffmpeg at render time)", 404)
    return _service()._download_response(book, path, "m4b")
