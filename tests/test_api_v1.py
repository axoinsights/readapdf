# SPDX-License-Identifier: AGPL-3.0-or-later
"""Tests for the versioned ``/api/v1`` contract (see ``docs/API.md``)."""

from __future__ import annotations

import json
import re
import threading


from test_all import ROOT, _render_stub_book, make_pdf


def _done_book(env, monkeypatch, n=2, **kw):
    import pipeline

    book_id = _render_stub_book(env, monkeypatch, n, **kw)
    assert pipeline._render_book(book_id)["status"] == "done"
    return book_id


def test_v1_books_list_shape(env, client, monkeypatch):
    book_id = _done_book(env, monkeypatch)
    r = client.get("/api/v1/books")
    assert r.status_code == 200
    books = r.get_json()["books"]
    assert [b["id"] for b in books][0] == book_id
    keys = {"id", "title", "language", "voice", "status", "created_at", "duration_s", "chapters_planned",
            "chapters_ready", "progress", "error"}
    assert set(books[0]) >= keys
    assert books[0]["chapters_planned"] == books[0]["chapters_ready"] == 2 and books[0]["error"] is None
    detail = client.get(f"/api/v1/books/{book_id}").get_json()
    assert set(detail) >= keys | {"position", "job", "chapters"}
    assert set(detail["job"]) == {"status", "done_chunks", "total_chunks", "eta_s", "queue_position"}
    assert set(detail["chapters"][0]) == {"idx", "title", "start_page", "ready", "duration_s", "word_count",
                                          "audio_url", "align_url", "audio_etag"}


def test_v1_book_lists_planned_and_ready_chapters(env, client, monkeypatch):
    import pipeline

    book_id = _render_stub_book(env, monkeypatch, 3)
    st = env["store"]
    gate = threading.Event()
    seen_after_first = threading.Event()
    real_add = st.add_chapter

    def gated(book, idx, *a, **k):
        out = real_add(book, idx, *a, **k)
        if idx == 0:
            seen_after_first.set()
            gate.wait(10)
        return out

    st.add_chapter = gated
    worker = threading.Thread(target=pipeline.render_book, args=(book_id,), daemon=True)
    worker.start()
    try:
        assert seen_after_first.wait(10)
        data = client.get(f"/api/v1/books/{book_id}").get_json()
        assert data["chapters_planned"] == 3 and data["chapters_ready"] == 1
        ready, not_ready = data["chapters"][0], data["chapters"][1]
        assert ready["ready"] is True and ready["audio_url"] and ready["align_url"] and ready["audio_etag"]
        assert not_ready["ready"] is False
        assert all(not_ready[k] is None for k in ("duration_s", "audio_url", "align_url", "audio_etag"))
        assert client.get(f"/api/v1/books/{book_id}/chapters/1/align").get_json()["error"]["code"] == "chapter_not_ready"
        assert client.get(f"/api/v1/jobs/{book_id}").get_json()["chapters_ready"] == 1
    finally:
        gate.set()
        worker.join(30)
        st.add_chapter = real_add
    assert client.get(f"/api/v1/books/{book_id}").get_json()["chapters_ready"] == 3


def test_v1_chapter_align_is_per_chapter(env, client, monkeypatch):
    book_id = _done_book(env, monkeypatch, 3)
    for idx in range(3):
        align = client.get(f"/api/v1/books/{book_id}/chapters/{idx}/align").get_json()
        text = client.get(f"/api/v1/books/{book_id}/chapters/{idx}/text").get_json()
        assert align["idx"] == idx and align["sample_rate"] > 0
        flat = [w for para in text["paragraphs"] for w in para]
        assert [w["w"] for w in align["words"]] == flat  # same words, same order
        assert text["title"] == f"Chapter {idx + 1}"
    # and it is only that chapter's words
    full = json.loads((env["config"].book_audio_dir(book_id) / "align.json").read_text(encoding="utf-8"))
    assert sum(len(c["words"]) for c in full["chapters"]) == sum(
        len(client.get(f"/api/v1/books/{book_id}/chapters/{i}/align").get_json()["words"]) for i in range(3))


def test_v1_align_304_on_etag(env, client, monkeypatch):
    book_id = _done_book(env, monkeypatch)
    url = f"/api/v1/books/{book_id}/chapters/0/align"
    first = client.get(url)
    etag = first.headers["ETag"]
    assert etag.startswith('"')
    again = client.get(url, headers={"If-None-Match": etag})
    assert again.status_code == 304 and again.data == b""
    assert client.get(url, headers={"If-None-Match": '"nope"'}).status_code == 200


def test_v1_align_falls_back_to_align_json(env, client, monkeypatch):
    book_id = _done_book(env, monkeypatch)
    for sidecar in env["config"].book_audio_dir(book_id).glob("chapter_*.json"):
        sidecar.unlink()
    r = client.get(f"/api/v1/books/{book_id}/chapters/1/align")
    assert r.status_code == 200 and r.get_json()["words"]


def test_v1_errors_use_envelope(env, client, monkeypatch):
    book_id = _done_book(env, monkeypatch, 1)
    r = client.get("/api/v1/books/9999")
    assert r.status_code == 404 and r.get_json()["error"]["code"] == "book_not_found"
    assert client.get(f"/api/v1/books/{book_id}/chapters/9/align").get_json()["error"]["code"] == "chapter_not_found"
    assert client.get(f"/api/v1/books/{book_id}/chapters/9/text").get_json()["error"]["code"] == "chapter_not_found"
    missing = client.get("/api/v1/nope")
    assert missing.status_code == 404 and set(missing.get_json()["error"]) == {"code", "message"}
    assert client.post("/api/v1/books/1/position").status_code in (404, 405)


def test_v1_version_header(env, client, monkeypatch):
    book_id = _done_book(env, monkeypatch, 1)
    for path in ("/api/v1/health", "/api/v1/books", f"/api/v1/books/{book_id}", "/api/v1/books/9999",
                 "/api/v1/queue", "/api/v1/nope"):
        assert client.get(path).headers["X-API-Version"] == "1", path
    assert "X-API-Version" not in client.get("/api/books").headers
    assert client.get("/api/v1/health").get_json() == {
        "ok": True,
        "version": 1,
        "app_version": env["config"].VERSION,
        "backend": "dummy",
    }


def test_v1_job_queue_and_position(env, client, monkeypatch):
    book_id = _done_book(env, monkeypatch, 2)
    job = client.get(f"/api/v1/jobs/{book_id}").get_json()
    assert job["status"] == "done" and job["chapters_ready"] == 2 and job["id"] == book_id
    assert client.get("/api/v1/queue").get_json() == {"running": None, "waiting": [], "running_eta_s": None}
    assert client.get(f"/api/v1/books/{book_id}/position").get_json()["updated_at"] is None
    client.post("/api/position", json={"book_id": book_id, "chapter_idx": 1, "position_s": 4.5})
    pos = client.get(f"/api/v1/books/{book_id}/position").get_json()
    assert pos["chapter_idx"] == 1 and pos["position_s"] == 4.5 and pos["updated_at"] > 0
    assert client.get(f"/api/v1/books/{book_id}").get_json()["position"] == {"chapter_idx": 1, "position_s": 4.5}


def test_api_doc_covers_every_v1_route(env):
    doc = (ROOT / "docs" / "API.md").read_text(encoding="utf-8")
    rules = [r.rule for r in env["app"].app.url_map.iter_rules() if r.rule.startswith("/api/v1")]
    assert rules
    for rule in rules:
        documented = re.sub(r"<(?:[^:>]+:)?([^>]+)>", r"{\1}", rule)
        assert documented in doc, f"{documented} is not documented in docs/API.md"


# --- V2-20 write routes -----------------------------------------------------


class _FakeQueue:
    """Records puts instead of rendering (keeps write-route tests off the worker thread)."""

    def __init__(self):
        self.puts = []

    def start(self):
        return None

    def put(self, book_id):
        self.puts.append(book_id)
        return True

    @property
    def pending(self):
        return set(self.puts)


def _upload_v1(client, tmp_path, name="up.pdf", **fields):
    pdf = make_pdf(tmp_path / name, chapters=1)
    data = {"file": (pdf.open("rb"), name), **fields}
    return client.post("/api/v1/books", data=data, content_type="multipart/form-data")


def test_v1_upload_returns_201_and_location(env, client, tmp_path, monkeypatch):
    import pipeline

    queue = _FakeQueue()
    monkeypatch.setattr(pipeline, "_jobs", queue)
    r = _upload_v1(client, tmp_path, language="es", voice="em_alex")
    assert r.status_code == 201, r.data
    book = r.get_json()
    assert r.headers["Location"] == f"/api/v1/books/{book['id']}"
    assert book["language"] == "es" and book["voice"] == "em_alex" and book["status"] == "queued"
    assert queue.puts == [book["id"]]
    assert r.headers["X-API-Version"] == "1"


def test_v1_upload_rejects_bad_format(env, client, tmp_path, monkeypatch):
    import pipeline
    from io import BytesIO

    monkeypatch.setattr(pipeline, "_jobs", _FakeQueue())
    bad = client.post("/api/v1/books", data={"file": (BytesIO(b"PK"), "x.docx")}, content_type="multipart/form-data")
    assert bad.status_code == 400 and bad.get_json()["error"]["code"] == "unsupported_format"
    assert _upload_v1(client, tmp_path, language="fr").get_json()["error"]["code"] == "unsupported_language"
    assert _upload_v1(client, tmp_path, language="en", voice="ef_dora").get_json()["error"]["code"] == "unknown_voice"
    assert client.post("/api/v1/books", data={}, content_type="multipart/form-data").status_code == 400
    assert env["store"].list_books() == []


def test_v1_upload_too_large_is_413(env, client, monkeypatch):
    from io import BytesIO

    monkeypatch.setitem(env["app"].app.config, "MAX_CONTENT_LENGTH", 100)
    r = client.post("/api/v1/books", data={"file": (BytesIO(b"x" * 5000), "x.pdf")}, content_type="multipart/form-data")
    assert r.status_code == 413 and r.get_json()["error"]["code"] == "too_large"


def test_v1_patch_and_delete(env, client):
    st = env["store"]
    bid = st.create_book("Old", "x.pdf", "en", "af_heart")
    st.finish_book(bid, 1.0)
    r = client.patch(f"/api/v1/books/{bid}", json={"title": "  New  title ", "voice": "bm_george"})
    assert r.status_code == 200
    assert r.get_json()["title"] == "New title" and r.get_json()["voice"] == "bm_george"
    assert client.patch(f"/api/v1/books/{bid}", json={}).get_json()["error"]["code"] == "nothing_to_update"
    assert client.patch(f"/api/v1/books/{bid}", json={"voice": "ef_dora"}).get_json()["error"]["code"] == "unknown_voice"
    assert client.patch("/api/v1/books/999", json={"title": "x"}).status_code == 404
    gone = client.delete(f"/api/v1/books/{bid}")
    assert gone.status_code == 204 and gone.data == b"" and st.get_book(bid) is None
    assert client.delete(f"/api/v1/books/{bid}").get_json()["error"]["code"] == "book_not_found"


def test_v1_delete_busy_is_409(env, client):
    st = env["store"]
    bid = st.create_book("Busy", "x.pdf", "en", "af_heart")
    st.set_book_status(bid, "rendering")
    r = client.delete(f"/api/v1/books/{bid}")
    assert r.status_code == 409 and r.get_json()["error"]["code"] == "book_busy"
    assert st.get_book(bid) is not None
    assert client.post(f"/api/v1/books/{bid}/render", json={}).get_json()["error"]["code"] == "book_busy"


def test_v1_render_fresh_returns_202(env, client, monkeypatch):
    import pipeline

    book_id = _done_book(env, monkeypatch, 2)
    assert list(env["config"].book_audio_dir(book_id).glob("chapter_*.json"))
    queue = _FakeQueue()
    monkeypatch.setattr(pipeline, "_jobs", queue)
    r = client.post(f"/api/v1/books/{book_id}/render", json={"fresh": True})
    assert r.status_code == 202
    body = r.get_json()
    assert body["id"] == book_id and body["status"] == "queued" and queue.puts == [book_id]
    assert not list(env["config"].book_audio_dir(book_id).glob("chapter_*.json"))  # fresh dropped the checkpoints


def test_v1_position_last_writer_wins(env, client, monkeypatch):
    book_id = _done_book(env, monkeypatch, 2)
    url = f"/api/v1/books/{book_id}/position"
    first = client.put(url, json={"chapter_idx": 1, "position_s": 5.0, "updated_at": 2000.0})
    assert first.status_code == 200 and first.get_json()["updated_at"] == 2000.0
    stale = client.put(url, json={"chapter_idx": 0, "position_s": 1.0, "updated_at": 1000.0})
    assert stale.status_code == 409
    body = stale.get_json()
    assert body["error"]["code"] == "stale_position" and body["position"]["chapter_idx"] == 1
    assert client.get(url).get_json() == {"chapter_idx": 1, "position_s": 5.0, "updated_at": 2000.0}
    newer = client.put(url, json={"chapter_idx": 0, "position_s": 2.0, "updated_at": 3000.0})
    assert newer.status_code == 200 and client.get(url).get_json()["position_s"] == 2.0
    # no updated_at: accepted and stamped by the server
    assert client.put(url, json={"chapter_idx": 1, "position_s": 3.0}).status_code == 200
    for bad in ({"chapter_idx": 9, "position_s": 1}, {"chapter_idx": 0, "position_s": -1}, {"position_s": 1}):
        assert client.put(url, json=bad).get_json()["error"]["code"] == "bad_position"


# --- V2-22 media endpoints ------------------------------------------------------


def _chapter_audio_url(book_id, idx=0):
    return f"/api/v1/books/{book_id}/chapters/{idx}/audio"


def test_media_etag_304(env, client, monkeypatch):
    book_id = _done_book(env, monkeypatch)
    url = _chapter_audio_url(book_id)
    first = client.get(url)
    assert first.status_code == 200 and first.headers["Accept-Ranges"] == "bytes"
    assert first.headers["Cache-Control"] == "private, no-cache" and first.headers["Last-Modified"]
    etag = first.headers["ETag"]
    cached = client.get(url, headers={"If-None-Match": etag})
    assert cached.status_code == 304 and cached.data == b"" and cached.headers["ETag"] == etag
    assert client.get(url, headers={"If-None-Match": "*"}).status_code == 304
    assert client.get(url, headers={"If-None-Match": '"other"'}).status_code == 200
    # the legacy route validates the same way
    legacy = client.get(f"/audio/{book_id}/chapter_000.mp3", headers={"If-None-Match": etag})
    assert legacy.status_code == 304


def test_media_if_modified_since_304(env, client, monkeypatch):
    book_id = _done_book(env, monkeypatch)
    url = _chapter_audio_url(book_id)
    stamp = client.get(url).headers["Last-Modified"]
    assert client.get(url, headers={"If-Modified-Since": stamp}).status_code == 304
    assert client.get(url, headers={"If-Modified-Since": "Mon, 01 Jan 2001 00:00:00 GMT"}).status_code == 200
    assert client.get(url, headers={"If-Modified-Since": "garbage"}).status_code == 200


def test_media_if_range_mismatch_serves_full(env, client, monkeypatch):
    book_id = _done_book(env, monkeypatch)
    url = _chapter_audio_url(book_id)
    size = int(client.get(url).headers["Content-Length"])
    r = client.get(url, headers={"Range": "bytes=0-99", "If-Range": '"stale"'})
    assert r.status_code == 200 and int(r.headers["Content-Length"]) == size and "Content-Range" not in r.headers


def test_media_if_range_match_serves_partial(env, client, monkeypatch):
    book_id = _done_book(env, monkeypatch)
    url = _chapter_audio_url(book_id)
    head = client.get(url)
    size = int(head.headers["Content-Length"])
    for validator in (head.headers["ETag"], head.headers["Last-Modified"]):
        r = client.get(url, headers={"Range": "bytes=0-99", "If-Range": validator})
        assert r.status_code == 206 and r.headers["Content-Range"] == f"bytes 0-99/{size}" and len(r.data) == 100
    assert client.get(url, headers={"Range": "bytes=-50"}).status_code == 206
    assert client.get(url, headers={"Range": "bytes=500-100"}).status_code == 416
    assert client.get(url, headers={"Range": "bytes=0-9,20-29"}).status_code == 200  # multi-range: whole file


def test_media_head_has_length_no_body(env, client, monkeypatch):
    book_id = _done_book(env, monkeypatch)
    for url in (_chapter_audio_url(book_id), f"/api/v1/books/{book_id}/audio.mp3", f"/audio/{book_id}/chapter_000.mp3",
                f"/download/{book_id}"):
        got = client.get(url)
        head = client.head(url)
        assert head.status_code == 200 and head.data == b"", url
        assert head.headers["Content-Length"] == got.headers["Content-Length"], url
        assert head.headers["ETag"] == got.headers["ETag"], url


def test_v1_chapter_audio_not_ready_404(env, client):
    st = env["store"]
    bid = st.create_book("Rendering", "x.pdf", "en", "af_heart")
    st.set_book_status(bid, "rendering")
    from pipeline import _write_json

    _write_json(env["config"].book_audio_dir(bid) / "text.json",
                {"chapters": [{"idx": 0, "title": "A", "start_page": 1, "blocks": ["x y z."]}]})
    r = client.get(_chapter_audio_url(bid, 0))
    assert r.status_code == 404 and r.get_json()["error"]["code"] == "chapter_not_ready"
    assert client.head(_chapter_audio_url(bid, 0)).status_code == 404
    assert client.get(_chapter_audio_url(bid, 5)).get_json()["error"]["code"] == "chapter_not_found"
    assert client.get(f"/api/v1/books/{bid}/audio.mp3").get_json()["error"]["code"] == "not_ready"


def test_v1_m4b_404_when_absent(env, client, monkeypatch):
    book_id = _done_book(env, monkeypatch, 1)  # the test env renders with the M4B export off
    r = client.get(f"/api/v1/books/{book_id}/audio.m4b")
    assert r.status_code == 404 and r.get_json()["error"]["code"] == "not_available"
    assert client.head(f"/api/v1/books/{book_id}/audio.m4b").status_code == 404
    mp3 = client.get(f"/api/v1/books/{book_id}/audio.mp3")
    assert mp3.status_code == 200 and "attachment" in mp3.headers["Content-Disposition"]


def test_chapter_etag_matches_listing(env, client, monkeypatch):
    book_id = _done_book(env, monkeypatch, 3)
    for chapter in client.get(f"/api/v1/books/{book_id}").get_json()["chapters"]:
        served = client.get(chapter["audio_url"])
        assert served.status_code == 200 and served.headers["ETag"] == chapter["audio_etag"]


# --- V2-23 CORS ---------------------------------------------------------------


EVIL = {"Origin": "http://evil.example"}


def test_cors_off_by_default(env, client):
    assert env["config"].PDF2AUDIO_CORS_ORIGINS == ""
    for response in (client.get("/api/v1/books", headers=EVIL),
                     client.options("/api/v1/books", headers={**EVIL, "Access-Control-Request-Method": "GET"}),
                     client.get("/api/v1/health", headers=EVIL)):
        assert not [h for h in response.headers.keys() if h.lower().startswith("access-control-")]


def test_cors_allowlist_exact_match(env, client, monkeypatch):
    monkeypatch.setattr(env["config"], "PDF2AUDIO_CORS_ORIGINS", "http://allowed.example, https://app.example:8443",
                        raising=False)
    ok = client.get("/api/v1/books", headers={"Origin": "http://allowed.example"})
    assert ok.headers["Access-Control-Allow-Origin"] == "http://allowed.example"
    assert "Origin" in ok.headers["Vary"]
    assert ok.headers["Access-Control-Allow-Headers"] == "Authorization, Content-Type, If-None-Match, If-Range, Range"
    assert ok.headers["Access-Control-Allow-Methods"] == "GET, HEAD, POST, PUT, PATCH, DELETE"
    assert ok.headers["Access-Control-Expose-Headers"] == "ETag, Content-Range, Content-Length, Location, X-API-Version"
    assert "Access-Control-Allow-Credentials" not in ok.headers
    pre = client.options("/api/v1/books", headers={"Origin": "https://app.example:8443",
                                                   "Access-Control-Request-Method": "POST"})
    assert pre.status_code == 204 and pre.headers["Access-Control-Allow-Origin"] == "https://app.example:8443"
    for near_miss in ("http://allowed.example.evil", "http://allowed.example:81", "https://allowed.example",
                      "http://evil.example", "null"):
        miss = client.get("/api/v1/books", headers={"Origin": near_miss})
        assert "Access-Control-Allow-Origin" not in miss.headers, near_miss
    # only the versioned API gets CORS, and an allowlisted origin passes the write guard there
    assert "Access-Control-Allow-Origin" not in client.get("/api/books", headers={"Origin": "http://allowed.example"}).headers
    st = env["store"]
    bid = st.create_book("C", "x.pdf", "en", "af_heart")
    st.finish_book(bid, 1.0)
    assert client.patch(f"/api/v1/books/{bid}", json={"title": "ok"}, headers={"Origin": "http://allowed.example"}).status_code == 200
    assert client.patch(f"/api/v1/books/{bid}", json={"title": "no"}, headers=EVIL).status_code == 403


def test_cors_wildcard_entry_is_ignored(env, client, monkeypatch):
    monkeypatch.setattr(env["config"], "PDF2AUDIO_CORS_ORIGINS", "*", raising=False)
    assert "Access-Control-Allow-Origin" not in client.get("/api/v1/books", headers=EVIL).headers


def test_cors_never_wildcard(env):
    src = (ROOT / "app.py").read_text(encoding="utf-8")
    assert 'Access-Control-Allow-Origin", "*"' not in src
    assert "Allow-Credentials" not in src
