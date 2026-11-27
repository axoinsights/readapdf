# SPDX-License-Identifier: AGPL-3.0-or-later
"""End-to-end test suite for readapdf.

Testing rule (spec): these tests NEVER import Kokoro.  Every render goes
through ``DummyTTS`` (deterministic sine-wave PCM), so the only deps needed are
flask, pymupdf, lameenc, numpy and pytest.  ``tts.KokoroTTS`` is imported
lazily inside ``__init__``, and this suite asserts that fact instead of trusting
it: if a future edit moves ``from kokoro import ...`` to module scope,
``test_kokoro_is_never_imported`` fails.

Layout::

    test_config_*            config/env plumbing
    test_store_*             books / chapters / positions / send log round-trips
    test_textproc_*          clean, sentences, chunks, word spans
    test_extract_*           a generated 6-chapter PDF -> 6 chapters
    test_tts_*               DummyTTS determinism, pcm_to_mp3, concat_with_gap
    test_pipeline_*          enqueue -> done, chapter mp3s, full.mp3, align.json
    test_app_*               Flask test client: upload, job, position, audio, download
    test_send_*              no send-back plugin: 501 and no Send button

Run: ``PDF2AUDIO_TTS=dummy python3 -m pytest tests/test_all.py -q``
"""

from __future__ import annotations

import shutil
import json
import os
import sys
import time
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:  # runnable from anywhere, and from a bare pytest run
    sys.path.insert(0, str(ROOT))


# --------------------------------------------------------------------------
# fixtures
# --------------------------------------------------------------------------


@pytest.fixture()
def env(tmp_path, monkeypatch):
    """A fresh data dir + reloaded modules + dummy TTS.

    ``config`` resolves paths at import time, so the only honest way to move the
    whole app into ``tmp_path`` is to set the env var and reload every module
    that read it.
    """
    monkeypatch.setenv("PDF2AUDIO_DATA", str(tmp_path / "data"))
    monkeypatch.setenv("PDF2AUDIO_TTS", "dummy")

    import config

    monkeypatch.setattr(config, "DATA_DIR", tmp_path / "data", raising=False)
    monkeypatch.setattr(config, "UPLOAD_DIR", tmp_path / "data" / "uploads", raising=False)
    monkeypatch.setattr(config, "AUDIO_DIR", tmp_path / "data" / "audio", raising=False)
    monkeypatch.setattr(config, "DB_PATH", tmp_path / "data" / "pdf2audio.db", raising=False)
    # M4B encoding is slow and only the m4b tests care: they switch it back on
    monkeypatch.setattr(config, "PDF2AUDIO_M4B", "0", raising=False)
    config.ensure_dirs()

    import store

    store.init_db()

    import tts

    tts.reset_backend_cache()
    monkeypatch.setattr(tts.config, "PDF2AUDIO_TTS", "dummy", raising=False)

    import app as app_module

    yield {
        "data": tmp_path / "data",
        "config": config,
        "store": store,
        "tts": tts,
        "app": app_module,
    }


@pytest.fixture()
def client(env):
    """Flask test client wired to the temp data dir."""
    env["app"]._READY_DB = None  # force schema creation against the new path
    return env["app"].app.test_client()


def make_pdf(path: Path, chapters: int = 6, paragraphs: int = 3) -> Path:
    """A generated book with ``chapters`` heading-detected chapters.

    Headings are set noticeably larger than the body so the font-size heuristic
    in ``extract.py`` is what actually splits them; each chapter gets a distinct
    marker word so tests can prove nothing was dropped or reordered.
    """
    import pymupdf

    doc = pymupdf.open()
    for n in range(1, chapters + 1):
        page = doc.new_page()  # A4-ish, 595x842
        page.insert_text((72, 90), f"Chapter {n}", fontsize=22)
        y = 140.0
        for p in range(paragraphs):
            body = (
                f"Alpha bravo chapter {n} paragraph {p}. "
                f"Charlie delta echo foxtrot golf hotel {n}."
            )
            page.insert_text((72, y), body, fontsize=11)
            y += 30.0
    path.parent.mkdir(parents=True, exist_ok=True)
    doc.save(str(path))
    doc.close()
    assert path.stat().st_size > 0
    return path


# --------------------------------------------------------------------------
# config
# --------------------------------------------------------------------------


def test_config_paths_are_created_and_consistent(env):
    config = env["config"]
    config.ensure_dirs()
    assert config.DATA_DIR.is_dir()
    assert config.UPLOAD_DIR.is_dir()
    assert config.AUDIO_DIR.is_dir()
    assert config.DB_PATH.parent == config.DATA_DIR


def test_config_voice_mapping_is_stable(env):
    import config

    assert config.voice_for("en") == "af_heart"
    assert config.voice_for("es") == "ef_dora"
    assert config.voice_for("ES") == "ef_dora"
    assert config.voice_for(None) in {"af_heart", "ef_dora"}  # falls back to default lang
    assert "en" in config.LANGUAGES and "es" in config.LANGUAGES


def test_config_book_audio_dir_is_per_book(env):
    import config

    a = config.book_audio_dir(11)
    b = config.book_audio_dir("12")
    assert a != b and a.is_dir() and b.is_dir()
    assert a.name == "11"


# --------------------------------------------------------------------------
# store
# --------------------------------------------------------------------------


def test_store_book_roundtrip(env):
    store = env["store"]
    book_id = store.create_book("Test Book", "test.pdf", "en", "af_heart")
    book = store.get_book(book_id)
    assert book["title"] == "Test Book"
    assert book["filename"] == "test.pdf"
    assert book["language"] == "en"
    assert book["voice"] == "af_heart"
    assert book["status"] == "queued"
    assert book["total_chunks"] == 0 and book["done_chunks"] == 0
    assert book["duration_s"] == 0
    assert book["created_at"] > 0 and book["error_msg"] is None

    store.set_book_status(book_id, "extracting")
    assert store.get_book(book_id)["status"] == "extracting"

    store.set_book_progress(book_id, 3, 12)
    book = store.get_book(book_id)
    assert (book["done_chunks"], book["total_chunks"]) == (3, 12)

    store.finish_book(book_id, 42.5)
    book = store.get_book(book_id)
    assert book["status"] == "done" and book["duration_s"] == pytest.approx(42.5)

    store.fail_book(book_id, "boom")
    book = store.get_book(book_id)
    assert book["status"] == "error" and book["error_msg"] == "boom"


def test_store_unknown_book_and_bad_status(env):
    store = env["store"]
    assert store.get_book(9999) is None
    book_id = store.create_book("x", "x.pdf", "en", "af_heart")
    with pytest.raises(ValueError):
        store.set_book_status(book_id, "not-a-status")


def test_store_list_books_newest_first(env):
    store = env["store"]
    first = store.create_book("first", "a.pdf", "en", "af_heart")
    second = store.create_book("second", "b.pdf", "es", "ef_dora")
    ids = [b["id"] for b in store.list_books()]
    assert ids[0] == second and first in ids


def test_store_chapters_upsert_and_order(env):
    store = env["store"]
    book_id = store.create_book("chapters", "c.pdf", "en", "af_heart")
    for idx in (2, 0, 1):
        store.add_chapter(book_id, idx, f"Chapter {idx}", idx + 1, f"chapter-{idx}.mp3", 10.0 + idx, 50 + idx)
    chapters = store.list_chapters(book_id)
    assert [c["idx"] for c in chapters] == [0, 1, 2]
    assert chapters[0]["mp3_path"] == "chapter-0.mp3"
    assert chapters[2]["word_count"] == 52

    # same (book_id, idx) replaces rather than duplicates
    store.add_chapter(book_id, 1, "Renamed", 9, "chapter-1.mp3", 99.0, 7)
    chapters = store.list_chapters(book_id)
    assert len(chapters) == 3
    assert store.get_chapter(book_id, 1)["title"] == "Renamed"
    assert store.get_chapter(book_id, 1)["duration_s"] == pytest.approx(99.0)
    assert store.get_chapter(book_id, 42) is None
    assert env["store"].get_chapters(book_id) == chapters


def test_store_position_upsert(env):
    store = env["store"]
    book_id = store.create_book("pos", "p.pdf", "en", "af_heart")
    assert store.get_position(book_id) is None
    store.save_position(book_id, 2, 12.5)
    assert store.get_position(book_id) == (2, pytest.approx(12.5))
    store.save_position(book_id, 4, 3.25)  # one row per book, overwritten
    assert store.get_position(book_id) == (4, pytest.approx(3.25))


def test_store_send_log_and_delete(env):
    store = env["store"]
    book_id = store.create_book("log", "l.pdf", "en", "af_heart")
    store.log_send(book_id, "sent", "HTTP 200 ok")
    store.log_send(book_id, "skipped", "not configured")
    entries = store.list_send_log(book_id)
    assert [e["delivery_status"] for e in entries] == ["skipped", "sent"]
    assert entries[1]["detail"] == "HTTP 200 ok" and entries[1]["sent_at"] > 0

    store.delete_book(book_id)
    assert store.get_book(book_id) is None
    assert store.list_chapters(book_id) == []
    assert store.get_position(book_id) is None
    assert store.list_send_log(book_id) == []


# --------------------------------------------------------------------------
# textproc
# --------------------------------------------------------------------------


def test_textproc_dehyphenation_and_blocks(env):
    import textproc

    assert textproc.dehyphenate("under-\nscore") == "underscore"
    assert textproc.dehyphenate("soft\u00adhyphen") == "softhyphen"
    assert textproc.collapse_ws("a   b") == "a b"
    blocks = textproc.clean_blocks(["First line\ncontinues here.", "", "x", "Second block."])
    assert blocks == ["First line continues here.", "Second block."]


def test_textproc_sentences_respect_abbreviations(env):
    import textproc

    parts = textproc.sentences("Mr. Smith went home. He slept!")
    assert parts == ["Mr. Smith went home.", "He slept!"]
    assert len(textproc.sentences("One two three")) == 1
    assert textproc.ends_sentence("Wow!") is True
    assert textproc.ends_sentence("not finished") is False


def test_textproc_chunks_bounds(env):
    import config
    import textproc

    sentences = [f"Sentence number {n} is here." for n in range(20)]
    chapters = [{"idx": 0, "title": "T", "start_page": 1, "blocks": [" ".join(sentences)]}]
    pieces = textproc.chunks(chapters)
    assert len(pieces) > 1
    assert {p["chapter_idx"] for p in pieces} == {0}
    for piece in pieces:
        assert 1 <= len(textproc.sentences(piece["text"])) <= config.CHUNK_MAX_SENTENCES
    # nothing lost, nothing reordered
    assert " ".join(p["text"] for p in pieces) == " ".join(sentences)
    assert sum(textproc.chunk_word_counts(pieces)) == len(" ".join(sentences).split())


def test_textproc_chunks_are_per_chapter(env):
    import textproc

    chapters = [
        {"idx": 0, "blocks": ["One. Two."]},
        {"idx": 1, "blocks": []},
        {"idx": 2, "blocks": ["Three. Four."]},
    ]
    pieces = textproc.chunks(chapters)
    # An empty chapter contributes nothing and the two-sentence chapters each
    # stay a single chunk (CHUNK_MIN_SENTENCES is 2); no chunk ever spans two
    # chapters, and the original chapter idx is preserved (1 is skipped).
    assert [p["chapter_idx"] for p in pieces] == [0, 2]
    assert [p["text"] for p in pieces] == ["One. Two.", "Three. Four."]


def test_textproc_word_spans_index_exactly(env):
    import textproc

    text = "Hello,  world—again."
    spans = textproc.word_spans(text)
    assert [w for w, _s, _e in spans] == ["Hello,", "world—again."]
    for word, start, end in spans:
        assert text[start:end] == word
    assert [d["i"] for d in textproc.join_spans(text)] == [0, 1]


# --------------------------------------------------------------------------
# extract
# --------------------------------------------------------------------------


def test_extract_six_chapter_pdf(env, tmp_path):
    import extract

    pdf = make_pdf(tmp_path / "six.pdf", chapters=6)
    chapters = extract.extract(str(pdf))
    assert len(chapters) == 6, [c["title"] for c in chapters]
    for n, chapter in enumerate(chapters, start=1):
        text = " ".join(chapter["blocks"])
        assert f"chapter {n}" in text, (n, text)
        assert chapter["start_page"] >= 1
    assert extract.total_word_count(chapters) == sum(extract.chapter_word_counts(chapters))
    assert extract.total_word_count(chapters) > 50


def test_extract_fallback_without_headings(env, tmp_path):
    """No heading is larger than the body -> split by page count instead."""
    import pymupdf

    import extract

    pdf = tmp_path / "flat.pdf"
    doc = pymupdf.open()
    for n in range(6):
        page = doc.new_page()
        page.insert_text((72, 120), f"Plain body text on page {n}. " * 3, fontsize=11)
    doc.save(str(pdf))
    doc.close()

    extractor = extract.Extractor()
    extractor.fallback_pages = 2
    chapters = extractor.extract(str(pdf))
    assert len(chapters) == 3
    assert [c["start_page"] for c in chapters] == [1, 3, 5]


# --------------------------------------------------------------------------
# tts
# --------------------------------------------------------------------------


def test_tts_dummy_is_deterministic(env):
    import numpy as np

    import tts

    backend = tts.get_backend("dummy", force_new=True)
    assert isinstance(backend, tts.DummyTTS)
    pcm, sr = backend.synthesize("Hello world", "af_heart", "en")
    again, _ = backend.synthesize("Hello world", "af_heart", "en")
    assert pcm.dtype == np.int16 and pcm.ndim == 1
    assert int(sr) == tts.DUMMY_SAMPLE_RATE
    assert pcm.shape == again.shape and bool((pcm == again).all())
    assert len(pcm) == backend.samples_for("Hello world")
    assert tts.duration_s(pcm, sr) == pytest.approx(len("Hello world") * tts.DUMMY_SECONDS_PER_CHAR)


def test_tts_factory_and_lazy_kokoro(env):
    """The factory picks the backend by name and importing it never loads kokoro."""
    import subprocess

    import tts

    assert isinstance(tts.get_backend("dummy"), tts.DummyTTS)
    assert isinstance(tts.get_backend("test"), tts.DummyTTS)
    with pytest.raises(ValueError):
        tts.get_backend("nope")

    # the testing rule, enforced: touching tts.KokoroTTS must not import kokoro
    code = "import sys, tts; b=tts.KokoroTTS.__init__; assert 'kokoro' not in sys.modules"
    result = subprocess.run(
        [sys.executable, "-c", code],
        cwd=str(ROOT),
        capture_output=True,
        text=True,
        timeout=120,
        env={**os.environ, "PDF2AUDIO_TTS": "dummy"},
    )
    assert result.returncode == 0, result.stderr
    assert "kokoro" not in sys.modules


def test_tts_pcm_to_mp3_and_back(env, tmp_path):
    import numpy as np

    import tts

    sr = 22050
    pcm = (np.sin(2 * np.pi * 440 * np.arange(sr // 2) / sr) * 12000).astype(np.int16)
    data = tts.pcm_to_mp3(pcm, sr)
    assert isinstance(data, bytes) and len(data) > 100
    assert data[:2] in (b"ID", b"\xff\xfb", b"\xff\xf3", b"\xff\xf2")

    path = tmp_path / "out.mp3"
    size = tts.write_mp3(path, pcm, sr)
    assert path.is_file() and size == len(data)
    assert tts.pcm_to_mp3(np.zeros(0, dtype=np.int16), sr) == b""


def test_tts_concat_with_gap(env):
    import numpy as np

    import tts

    sr = 1000
    a = np.ones(500, dtype=np.int16)
    b = np.full(300, 2, dtype=np.int16)
    out = tts.concat_with_gap([a, b], sr, 0.25)
    assert len(out) == 500 + 300 + int(0.25 * sr)
    assert (out[:500] == 1).all() and (out[-300:] == 2).all()
    assert (out[500:750] == 0).all()  # gap between, never before/after
    assert len(tts.concat_with_gap([a], sr, 0.25)) == 500
    assert len(tts.concat_with_gap([], sr, 0.25)) == 0
    assert tts.gap_samples(sr, 0.5) == 500


# --------------------------------------------------------------------------
# pipeline
# --------------------------------------------------------------------------


def _book_from_pdf(env, store, pdf: Path, language: str = "en") -> int:
    """Register + file a PDF the way ``/api/upload`` does, minus HTTP."""
    import config

    book_id = store.create_book(pdf.stem, pdf.name, language, config.voice_for(language))
    target = Path(config.DATA_DIR) / "uploads" / f"{book_id}-{pdf.name}"
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_bytes(pdf.read_bytes())
    with store._connect() as conn:
        conn.execute(
            "UPDATE books SET title = ?, filename = ? WHERE id = ?", (pdf.stem, target.name, book_id)
        )
    return book_id


def test_pipeline_end_to_end(env, tmp_path):
    """enqueue -> worker -> done, with chapter mp3s, full.mp3 and align.json."""
    import config

    import pipeline

    store = env["store"]
    pdf = make_pdf(tmp_path / "book.pdf", chapters=4)
    book_id = _book_from_pdf(env, store, pdf)

    state = pipeline.enqueue(book_id)
    assert state["status"] in ("queued", "extracting", "rendering", "done")

    deadline = time.time() + 120
    while time.time() < deadline:
        state = pipeline.job_state(book_id)
        if state["status"] in ("done", "error"):
            break
        time.sleep(0.05)
    assert state["status"] == "done", state.get("error_msg")
    assert state["progress"] == pytest.approx(1.0)
    assert state["chapters"] == 4
    assert state["total_chunks"] == state["done_chunks"] > 0
    assert state["duration_s"] > 0

    out_dir = config.AUDIO_DIR / str(book_id)
    chapters = store.list_chapters(book_id)
    assert [c["idx"] for c in chapters] == [0, 1, 2, 3]
    for chapter in chapters:
        path = out_dir / chapter["mp3_path"]
        assert path.is_file() and path.stat().st_size > 100
        assert chapter["duration_s"] > 0 and chapter["word_count"] > 0
    full = out_dir / pipeline.FULL_MP3_NAME
    assert full.is_file() and full.stat().st_size > 500

    align = json.loads((out_dir / "align.json").read_text(encoding="utf-8"))
    assert [c["idx"] for c in align["chapters"]] == [0, 1, 2, 3]
    total_words = 0
    for chapter in align["chapters"]:
        words = chapter["words"]
        assert words, "every chapter has words"
        total_words += len(words)
        starts = [w["t"] for w in words]
        assert starts == sorted(starts), "word times must be sorted"
        durations = {c["idx"]: c["duration_s"] for c in chapters}
        for word in words:
            assert set(word) >= {"t", "d", "w"}
            assert word["d"] >= 0, "d is a duration, so it cannot be negative"
            assert word["t"] + word["d"] <= durations[chapter["idx"]] + 1.0
        assert starts[-1] < durations[chapter["idx"]] + 1.0
    assert total_words == sum(c["word_count"] for c in chapters)

    text = json.loads((out_dir / "text.json").read_text(encoding="utf-8"))
    assert len(text["chapters"]) == 4
    assert any(chapter["blocks"] for chapter in text["chapters"])


def test_pipeline_load_helpers_and_missing_source(env, tmp_path):
    import pipeline

    store = env["store"]
    # empty-but-valid shape before anything is rendered
    book_id = store.create_book("ghost", "ghost.pdf", "en", "af_heart")
    assert pipeline.load_align(book_id) == {"sample_rate": 0, "chapters": []}
    assert pipeline.load_text(book_id) == {"chapters": []}

    state = pipeline.render_book(book_id)  # no PDF on disk
    assert state["status"] == "error"
    assert "no PDF" in (state["error_msg"] or "") or state["error_msg"]

    with pytest.raises(ValueError):
        pipeline.enqueue(4242)


def test_pipeline_align_words_are_proportional_and_bounded(env):
    import pipeline

    text = "one two three four"
    words = pipeline.align_words(text, 10.0, 4.0)
    assert [w["w"] for w in words] == text.split()
    assert words[0]["t"] == pytest.approx(10.0)
    # "d" is a DURATION: the last word ends exactly on the chunk boundary
    assert words[-1]["t"] + words[-1]["d"] == pytest.approx(14.0)
    assert [w["t"] for w in words] == sorted(w["t"] for w in words)
    assert pipeline.chapter_filename(3) == "chapter_003.mp3"
    assert pipeline.chapter_filename(12) == "chapter_012.mp3"


# --------------------------------------------------------------------------
# web app
# --------------------------------------------------------------------------


def test_app_home_and_library(client, env, tmp_path):
    pdf = make_pdf(tmp_path / "home.pdf", chapters=2)
    book_id = _book_from_pdf(env, env["store"], pdf)

    response = client.get("/")
    assert response.status_code == 200
    assert b"<!doctype html>" in response.data.lower() or b"<html" in response.data.lower()

    books = client.get("/api/books")
    assert books.status_code == 200
    payload = books.get_json()
    assert any(b["id"] == book_id for b in payload)


def test_app_upload_poll_position_audio_download(client, env, tmp_path):

    pdf = make_pdf(tmp_path / "upload-me.pdf", chapters=3)
    with open(pdf, "rb") as fh:
        response = client.post(
            "/api/upload",
            data={"file": (fh, "upload-me.pdf"), "language": "en"},
            content_type="multipart/form-data",
        )
    assert response.status_code == 201, response.data
    book_id = response.get_json()["id"]

    deadline = time.time() + 120
    job = {}
    while time.time() < deadline:
        job = client.get(f"/api/jobs/{book_id}").get_json()
        if job["status"] in ("done", "error"):
            break
        time.sleep(0.05)
    assert job.get("status") == "done", job.get("error_msg")
    assert job["chapters"] == 3

    # the book page renders with read-along spans
    page = client.get(f"/book/{book_id}")
    assert page.status_code == 200
    assert b'class="word"' in page.data

    # position autosave round-trip
    saved = client.post(
        "/api/position", json={"book_id": book_id, "chapter_idx": 1, "position_s": 4.5}
    )
    assert saved.status_code == 200 and saved.get_json()["ok"] is True
    assert env["store"].get_position(book_id) == (1, pytest.approx(4.5))
    detail = client.get(f"/api/books/{book_id}")
    assert detail.status_code == 200

    # audio is served, and Range requests get a 206 slice
    full = client.get(f"/audio/{book_id}/full.mp3")
    assert full.status_code == 200
    assert full.headers.get("Accept-Ranges") == "bytes"
    assert len(full.data) > 500

    partial = client.get(f"/audio/{book_id}/full.mp3", headers={"Range": "bytes=0-99"})
    assert partial.status_code == 206
    assert len(partial.data) == 100

    align = client.get(f"/audio/{book_id}/align.json")
    assert align.status_code == 200
    assert [c["idx"] for c in align.get_json()["chapters"]] == [0, 1, 2]

    download = client.get(f"/download/{book_id}")
    assert download.status_code == 200
    assert "attachment" in download.headers.get("Content-Disposition", "")
    assert len(download.data) > 500

    # unknown things are 404, not 500
    assert client.get("/audio/9999/full.mp3").status_code == 404
    assert client.get("/download/9999").status_code == 404
    assert client.post("/api/position", json={"chapter_idx": 0}).status_code == 400
    assert client.post("/api/position", json={"book_id": 9999}).status_code == 404


def test_app_upload_rejects_non_pdf(client):
    response = client.post("/api/upload", data={}, content_type="multipart/form-data")
    assert response.status_code == 400
    from io import BytesIO

    response = client.post(
        "/api/upload",
        data={"file": (BytesIO(b"not a pdf"), "notes.doc"), "language": "en"},
        content_type="multipart/form-data",
    )
    assert response.status_code == 400


# --------------------------------------------------------------------------
# optional send-back plugin (absent in a stock install)
# --------------------------------------------------------------------------


def test_send_without_plugin_returns_501(client, env):
    book_id = env["store"].create_book("No plugin", "n.pdf", "en", "af_heart")
    response = client.post(f"/api/send/{book_id}")
    assert response.status_code == 501
    assert response.get_json()["ok"] is False


def test_book_page_hides_send_button_without_plugin(client, env):
    book_id = env["store"].create_book("No plugin", "n.pdf", "en", "af_heart")
    response = client.get(f"/book/{book_id}")
    assert response.status_code == 200
    assert 'data-action="send"' not in response.get_data(as_text=True)


def test_deploy_unit_and_readme_exist(env):
    """The systemd unit and README ship with the app."""
    unit = ROOT / "deploy" / "examples" / "readapdf.service"
    readme = ROOT / "README.md"
    assert unit.is_file() and readme.is_file()
    text = unit.read_text(encoding="utf-8")
    for needle in ("Description=Readapdf", "ExecStart=", "WorkingDirectory=", "Restart=on-failure"):
        assert needle in text, needle
    body = readme.read_text(encoding="utf-8").lower()
    for needle in ("kokoro", "systemd", "docker compose", "dummy"):
        assert needle in body, needle


def test_kokoro_result_unwrapping_and_rate(env):
    """Regression: kokoro>=0.9 returns a Result object, not a tuple.

    Two bugs this pins, both found by running real Kokoro on the laptop:
      * ``_audio_of`` returned the bare object, so ``as_mono_int16`` saw a 0-d
        array and every chunk rendered as silence;
      * the sample rate fell back to the dummy 22050 while Kokoro decodes at
        24000, which writes a valid MP3 that plays ~9% slow and a semitone flat.
    """
    import numpy as np
    import tts

    class FakeResult:  # stands in for kokoro.pipeline.KPipeline.Result
        def __init__(self, audio):
            self.audio = audio
            self.graphemes = "x"

    wave = np.linspace(-0.5, 0.5, 2400, dtype=np.float32)
    assert tts.KokoroTTS._audio_of(FakeResult(wave)).shape == (2400,)
    assert tts.KokoroTTS._audio_of({"audio": wave}).shape == (2400,)
    assert tts.KokoroTTS._audio_of(None) is None

    class WithRate(FakeResult):
        sample_rate = 24000

    assert tts.KokoroTTS._rate_of(WithRate(wave), 22050) == 24000
    assert tts.KokoroTTS._rate_of({"sample_rate": 24000}, 22050) == 24000
    assert tts.KokoroTTS._rate_of(FakeResult(wave), 22050) == 22050

    # Kokoro's decoder is 24 kHz; the dummy backend keeps its own rate.
    assert env["config"].KOKORO_SAMPLE_RATE == 24000
    assert tts.DUMMY_SAMPLE_RATE == 22050


FFMPEG = shutil.which("ffmpeg")


@pytest.mark.skipif(not FFMPEG, reason="ffmpeg not installed: cannot decode to verify")
def test_mp3_roundtrip_is_not_byte_swapped(env, tmp_path):
    """A 440 Hz sine must decode back as a 440 Hz sine, not as noise.

    Regression for a byte-order bug in ``pcm_to_mp3``: encoding int16
    big-endian byte-swaps every sample, and the result is a perfectly valid,
    plausible-sized MP3 that decodes as full-scale noise (peak 1.0,
    zero-crossing rate ~0.48 instead of ~0.037). Size assertions missed it
    completely; Whisper on a real render is what surfaced it.
    """
    import subprocess
    import wave

    import numpy as np
    import tts

    sr = 24000
    time_axis = np.arange(sr, dtype=np.float32) / sr
    sine = (0.5 * np.sin(2 * np.pi * 440 * time_axis) * 32767).astype(np.int16)
    mp3 = tmp_path / "sine.mp3"
    mp3.write_bytes(tts.pcm_to_mp3(sine, sr))
    assert mp3.stat().st_size > 4000

    wav = tmp_path / "sine.wav"
    subprocess.run(
        [FFMPEG, "-v", "error", "-y", "-i", str(mp3), "-ac", "1", "-ar", str(sr), str(wav)],
        check=True,
    )
    with wave.open(str(wav)) as fh:
        decoded = np.frombuffer(fh.readframes(fh.getnframes()), dtype=np.int16) / 32768.0

    peak = float(np.abs(decoded).max())
    zcr = float(np.mean(np.abs(np.diff(np.sign(decoded)))) / 2)
    expected_zcr = 2 * 440 / sr  # two zero crossings per cycle
    assert 0.3 < peak < 0.7, f"peak {peak:.3f} outside the 0.5 sine's range"
    assert abs(zcr - expected_zcr) < 0.01, f"zcr {zcr:.4f} != {expected_zcr:.4f}: byte-swapped?"


def test_startup_reconcile_unwedges_interrupted_books(env, monkeypatch):
    """A restart must not leave a book stuck in a state the UI cannot leave.

    The worker thread dies with the process, so ``extracting``/``rendering`` rows
    are orphans: the card showed a frozen progress bar and, because the book was
    not in ``error``, nothing offered a retry. Boot now fails those rows with an
    actionable message and keeps genuinely ``queued`` work on the queue.

    The job queue is stubbed so this asserts the bookkeeping, not a live render
    racing the test's teardown.
    """
    import pipeline

    class FakeQueue:
        def __init__(self):
            self.puts = []

        def start(self):
            return None

        def put(self, book_id):
            self.puts.append(book_id)

    queue = FakeQueue()
    monkeypatch.setattr(pipeline, "_jobs", queue)
    monkeypatch.setattr(pipeline, "_reconciled", False)

    store = env["store"]
    stuck = store.create_book("stuck", "a.pdf", "en", "af_heart")
    store.set_book_status(stuck, "rendering")
    half = store.create_book("half", "b.pdf", "en", "af_heart")
    store.set_book_status(half, "extracting")
    with store._connect() as conn:  # already resumed twice: out of automatic retries
        conn.execute("UPDATE books SET resume_count = 2 WHERE id = ?", (half,))
    waiting = store.create_book("waiting", "c.pdf", "en", "af_heart")
    store.set_book_status(waiting, "queued")
    done = store.create_book("fine", "d.pdf", "en", "af_heart")
    store.finish_book(done, 12.0)

    result = pipeline.reconcile_on_start()
    assert result["failed"] == [half]
    assert result["requeued"] == [stuck, waiting]
    assert queue.puts == [stuck, waiting]

    row = store.get_book(half)
    assert row["status"] == "error"
    assert "interrupted" in (row["error_msg"] or "").lower()
    row = store.get_book(stuck)
    assert row["status"] == "queued" and row["resume_count"] == 1
    assert store.get_book(done)["status"] == "done"  # untouched

    # Second call is a no-op: it must never fail work this process now owns
    # (a live render is 'rendering' too, and killing it would be worse than the bug).
    store.set_book_status(half, "rendering")
    again = pipeline.reconcile_on_start()
    assert again == {"failed": [], "requeued": []}
    assert store.get_book(half)["status"] == "rendering"


def test_error_book_page_offers_retry(env):
    """The book page and the library card both surface the reason and a Retry."""

    store = env["store"]
    book_id = store.create_book("broken", "x.pdf", "en", "af_heart")
    store.fail_book(book_id, "no text found in this PDF")

    client = env["app"].app.test_client()
    page = client.get("/book/%d" % book_id)
    html = page.get_data(as_text=True)
    assert page.status_code == 200
    assert "did not render" in html
    assert "no text found in this PDF" in html
    assert "/book/%d/reprocess" % book_id in html
    assert "Retry render" in html

    home = client.get("/").get_data(as_text=True)
    assert "no text found in this PDF" in home
    assert "/book/%d/reprocess" % book_id in home


def test_reprocess_requeues_an_errored_book(env, monkeypatch):
    """Retry actually puts the book back on the queue (not a decorative button).

    The queue is stubbed: without it the worker really renders a book whose PDF
    does not exist, which prints a FileNotFoundError traceback into the suite
    output and makes a passing run look broken.
    """
    import pipeline

    class FakeQueue:
        def __init__(self):
            self.puts = []

        def start(self):
            return None

        def put(self, book_id):
            self.puts.append(book_id)

        @property
        def pending(self):  # job_state() reads this as a container, not a call
            return set(self.puts)

    queue = FakeQueue()
    monkeypatch.setattr(pipeline, "_jobs", queue)

    store = env["store"]
    book_id = store.create_book("retry-me", "y.pdf", "en", "af_heart")
    store.fail_book(book_id, "boom")

    client = env["app"].app.test_client()
    response = client.post("/book/%d/reprocess" % book_id, headers={"Accept": "application/json"})
    assert response.status_code == 200
    assert queue.puts == [book_id], "Retry must actually enqueue the book"
    assert response.get_json()["status"] in ("queued", "extracting", "rendering")


def test_heading_only_chapter_is_dropped(env, monkeypatch):
    """A heading with no body must not become a 0-byte chapter.

    Real case (arXiv:2611.05306v1): the paper title and the arXiv stamp were
    detected as headings, so the book opened with two chapters of 0 s / 0 words
    and 0-byte MP3s — and book.html preloaded chapter 0, i.e. silence.
    """
    import pipeline

    chapters = [
        {"title": "You don't need long context", "start_page": 1, "blocks": []},
        {"title": "arXiv:2611.05306v1 [cs.AI]", "start_page": 1, "blocks": []},
        {"title": "1. Introduction", "start_page": 1, "blocks": ["Real body text here. Second sentence."]},
    ]
    monkeypatch.setattr(
        pipeline.extract_mod.Extractor, "extract", lambda self, path: chapters
    )
    store = env["store"]
    pdf = make_pdf(env["data"] / "paper.pdf", chapters=1)
    book_id = store.create_book("paper", str(pdf), "en", "af_heart")
    # the extractor is stubbed, so point the pipeline at any readable PDF
    monkeypatch.setattr(pipeline, "_locate_pdf", lambda book: str(pdf))

    state = pipeline._render_book(book_id)
    assert state["status"] == "done", state.get("error_msg")

    rows = store.list_chapters(book_id)
    assert len(rows) == 1, f"empty chapters survived: {[r['title'] for r in rows]}"
    assert rows[0]["title"] == "1. Introduction"
    assert rows[0]["duration_s"] > 0
    assert rows[0]["idx"] == 0

    audio_dir = env["config"].book_audio_dir(book_id)
    assert (audio_dir / "chapter_000.mp3").stat().st_size > 1000
    assert not (audio_dir / "chapter_001.mp3").exists()

    align = pipeline.load_align(book_id)
    assert len(align["chapters"]) == 1
    assert align["chapters"][0]["words"], "align lost the words of the kept chapter"


def test_book_page_preloads_first_playable_chapter(env):
    """Legacy books (rendered before the fix) must still open on real audio."""
    store = env["store"]
    book_id = store.create_book("legacy", "l.pdf", "en", "af_heart")
    store.add_chapter(book_id, 0, "Title only", 1, "chapter_000.mp3", 0.0, 0)
    store.add_chapter(book_id, 1, "1. Introduction", 1, "chapter_001.mp3", 42.0, 120)
    store.finish_book(book_id, 42.0)

    client = env["app"].app.test_client()
    html = client.get("/book/%d" % book_id).get_data(as_text=True)
    start = html.index('id="book-audio"')
    audio_tag = html[start:start + 400]
    assert "chapter_001.mp3" in audio_tag, "preloaded a 0-second chapter"
    assert "chapter_000.mp3" not in audio_tag


def test_exact_timings_beat_the_length_estimate(env):
    """Real predicted timings are used, and unmatched words are interpolated.

    The bug: word positions were estimated from word length inside a ~42 s chunk,
    so a pause or a slow word pushed every later word off the voice. Kokoro
    predicts per-token durations, so the true times exist — this pins that the
    pipeline prefers them and that a single unmatched word does not shift the rest.
    """
    import pipeline

    text = "The committee met on Tuesday to consider the proposal."
    tokens = [
        ("The", 0.00, 0.12),
        ("committee", 0.12, 0.55),
        ("met", 0.55, 0.70),
        # "on" deliberately absent: a tokenizer spelling difference
        ("Tuesday", 0.70, 1.10),
        ("to", 1.10, 1.20),
        ("consider", 1.20, 1.60),
        ("the", 1.60, 1.70),
        ("proposal.", 1.70, 2.20),
    ]
    words = pipeline.align_words_exact(text, 100.0, tokens)
    assert [w["w"] for w in words] == text.split()
    by_word = {w["w"]: w for w in words}
    # matched words land on the model's own numbers, offset by the chunk start
    assert by_word["The"]["t"] == pytest.approx(100.00)
    assert by_word["committee"]["t"] == pytest.approx(100.12)
    assert by_word["Tuesday"]["t"] == pytest.approx(100.70)
    assert by_word["proposal."]["t"] == pytest.approx(101.70)
    assert by_word["proposal."]["d"] == pytest.approx(0.50)
    # the unmatched word is interpolated between its neighbours, not dropped
    missed = by_word["on"]
    assert 100.55 <= missed["t"] <= 100.70
    starts = [w["t"] for w in words]
    assert starts == sorted(starts)


def test_align_falls_back_when_the_backend_has_no_timings(env):
    """DummyTTS predicts nothing, so the estimate must still produce an align."""
    import pipeline
    import tts

    backend = tts.DummyTTS()
    assert backend.synthesize_with_timings("hello there", "af_heart", "en")[2] == []
    assert pipeline.align_words_exact("hello there", 0.0, []) == []


def test_align_json_d_is_a_duration_not_an_end_time(env):
    """``d`` is how long the word lasts; consumers treat it as such."""
    import pipeline

    words = pipeline.align_words("alpha beta gamma", 5.0, 3.0)
    for word in words:
        assert word["d"] >= 0
        assert word["t"] >= 5.0
        assert word["t"] + word["d"] <= 8.0 + 1e-6


def test_align_covers_the_whole_chapter_in_order(env, monkeypatch):
    """Word timings must span the chapter and never go backwards.

    The bug this pins: the per-chunk offset was never advanced by the chunk's own
    audio length, so every chunk's words were placed near the start of the
    chapter. A 498 s chapter ended up with timings from 0 to 88 s, out of order,
    which is why the read-along could not follow the voice at all.
    """
    import pipeline

    body = " ".join(
        "Sentence number %d talks about compressing context windows." % n
        for n in range(30)
    )
    chapters = [
        {"title": "1. Introduction", "start_page": 1, "blocks": [body]},
    ]
    monkeypatch.setattr(
        pipeline.extract_mod.Extractor, "extract", lambda self, path: chapters
    )
    pdf = make_pdf(env["data"] / "long.pdf", chapters=1)
    monkeypatch.setattr(pipeline, "_locate_pdf", lambda book: str(pdf))

    store = env["store"]
    book_id = store.create_book("long", str(pdf), "en", "af_heart")
    state = pipeline._render_book(book_id)
    assert state["status"] == "done", state.get("error_msg")

    chapter = store.list_chapters(book_id)[0]
    duration = float(chapter["duration_s"])
    words = pipeline.load_align(book_id)["chapters"][0]["words"]
    assert len(words) > 10, "the PDF text did not produce words"

    starts = [w["t"] for w in words]
    assert starts == sorted(starts), "timings must be monotonic inside a chapter"
    assert starts[-1] >= duration * 0.85, (
        f"last word at {starts[-1]:.1f}s of a {duration:.1f}s chapter: "
        "chunk offsets are not accumulating"
    )
    for word in words:
        assert word["t"] + word["d"] <= duration + 0.5


def test_rename_and_delete_book(env, client):
    st = env["store"]
    bid = st.create_book("Old", "x.pdf", "en", "af_heart")
    st.finish_book(bid, 1.0)
    audio = env["config"].book_audio_dir(bid)
    (audio / "full.mp3").write_bytes(b"x")
    pdf = env["config"].UPLOAD_DIR / f"{bid}-x.pdf"
    pdf.write_bytes(b"%PDF")

    r = client.patch(f"/api/books/{bid}", json={"title": "  New   title "})
    assert r.status_code == 200 and st.get_book(bid)["title"] == "New title"
    assert client.patch(f"/api/books/{bid}", json={"title": " "}).status_code == 400

    assert client.delete(f"/api/books/{bid}").status_code == 200
    assert st.get_book(bid) is None and not audio.exists() and not pdf.exists()
    assert client.delete(f"/api/books/{bid}").status_code == 404


def test_delete_refused_while_rendering(env, client):
    st = env["store"]
    bid = st.create_book("T", "x.pdf", "en", "af_heart")
    st.set_book_status(bid, "rendering")
    assert client.delete(f"/api/books/{bid}").status_code == 409
    assert st.get_book(bid) is not None


def test_chapters_are_published_while_rendering(env, client, tmp_path):
    """P1-00: chapter 1 is playable (row + mp3 + align) before the book is done."""
    import pipeline

    st = env["store"]
    pdf = make_pdf(tmp_path / "b.pdf", chapters=3)
    bid = st.create_book("B", "b.pdf", "en", "af_heart")
    import shutil as _sh

    _sh.copy(pdf, pipeline.source_path(bid, "b.pdf"))

    seen = []
    real_add = st.add_chapter

    def spy(book_id, idx, *a, **k):
        audio = env["config"].book_audio_dir(book_id)
        seen.append((idx, st.get_book(book_id)["status"], (audio / f"chapter_{idx:03d}.mp3").exists(),
                     (audio / "align.json").exists(), (audio / "text.json").exists()))
        return real_add(book_id, idx, *a, **k)

    st.add_chapter = spy
    try:
        pipeline.render_book(bid)
    finally:
        st.add_chapter = real_add

    assert len(seen) == 3
    assert all(status == "rendering" for _i, status, *_rest in seen)  # not done yet
    assert all(mp3 and align and text for _i, _s, mp3, align, text in seen)
    assert st.get_book(bid)["status"] == "done"
    assert (env["config"].book_audio_dir(bid) / "full.mp3").exists()

    # the page of a half-rendered book opens with what exists
    st.set_book_status(bid, "rendering")
    html = client.get(f"/book/{bid}").get_data(as_text=True)
    assert "live.js" in html and 'id="live-status"' in html


def test_remote_tts_round_trip(env, monkeypatch):
    """RemoteTTS talks to a real tts_worker over HTTP and gets the same PCM back."""
    import threading

    import numpy as np
    import tts_worker
    from werkzeug.serving import make_server

    monkeypatch.setattr(tts_worker, "_backend", env["tts"].DummyTTS())
    monkeypatch.setattr(tts_worker, "TOKEN", "s3cret")
    server = make_server("127.0.0.1", 0, tts_worker.app)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        url = f"http://127.0.0.1:{server.server_port}"
        remote = env["tts"].RemoteTTS(url=url, token="s3cret")
        pcm, sr, timings = remote.synthesize_with_timings("Hello there world.", "af_heart", "en")
        want, want_sr = env["tts"].DummyTTS().synthesize("Hello there world.", "af_heart", "en")
        assert sr == want_sr and np.array_equal(pcm, want) and timings == []
        with pytest.raises(RuntimeError):
            env["tts"].RemoteTTS(url=url, token="wrong").synthesize("x y", "af_heart")
    finally:
        server.shutdown()


# --------------------------------------------------------------------------
# V2-01 server correctness
# --------------------------------------------------------------------------


def test_range_start_after_end_is_416(env, client):
    st = env["store"]
    bid = st.create_book("R", "x.pdf", "en", "af_heart")
    (env["config"].book_audio_dir(bid) / "x.mp3").write_bytes(b"a" * 1000)
    r = client.get(f"/audio/{bid}/x.mp3", headers={"Range": "bytes=500-100"})
    assert r.status_code == 416
    assert r.headers["Content-Range"] == "bytes */1000"


def test_write_json_is_atomic(env, monkeypatch):
    import pipeline

    target = env["data"] / "atomic.json"
    pipeline._write_json(target, {"v": 1})
    before = target.read_text(encoding="utf-8")

    def broken_dump(payload, fh, **kwargs):
        fh.write('{"v": 2, "half"')
        raise RuntimeError("disk full")

    monkeypatch.setattr(pipeline.json, "dump", broken_dump)
    with pytest.raises(RuntimeError):
        pipeline._write_json(target, {"v": 2})
    assert target.read_text(encoding="utf-8") == before
    assert list(env["data"].glob("*.tmp")) == []


def test_player_autosaves_while_playing(env):
    src = (ROOT / "static" / "js" / "player.js").read_text(encoding="utf-8")
    start = src.index("function onProgress()")
    body = src[start:src.index("\n  }\n", start)]
    assert "savePosition(" in body and "PLAY_SAVE_MS" in body


# --------------------------------------------------------------------------
# V2-03 write guards
# --------------------------------------------------------------------------


def test_cross_site_writes_are_refused(env, client):
    st = env["store"]
    bid = st.create_book("Guarded", "x.pdf", "en", "af_heart")
    st.fail_book(bid, "boom")
    evil = {"Origin": "http://evil.example"}
    assert client.post("/api/upload", headers=evil).status_code == 403
    assert client.post(f"/book/{bid}/reprocess", headers=evil).status_code == 403
    assert client.post("/api/position", json={"book_id": bid}, headers=evil).status_code == 403
    assert client.patch(f"/api/books/{bid}", json={"title": "hax"}, headers=evil).status_code == 403
    assert client.delete(f"/api/books/{bid}", headers=evil).status_code == 403
    assert client.post("/api/position", json={"book_id": bid}, headers={"Sec-Fetch-Site": "cross-site"}).status_code == 403
    book = st.get_book(bid)
    assert book is not None and book["title"] == "Guarded" and book["status"] == "error"


def test_same_origin_writes_pass(env, client):
    st = env["store"]
    bid = st.create_book("Ok", "x.pdf", "en", "af_heart")
    r = client.post("/api/position", json={"book_id": bid, "chapter_idx": 0, "position_s": 1},
                    headers={"Origin": "http://localhost"})
    assert r.status_code == 200


def test_reprocess_refused_while_rendering(env, client):
    st = env["store"]
    bid = st.create_book("Busy", "x.pdf", "en", "af_heart")
    st.set_book_status(bid, "rendering")
    r = client.post(f"/book/{bid}/reprocess")
    assert r.status_code == 409
    assert st.get_book(bid)["status"] == "rendering"


# --------------------------------------------------------------------------
# V2-04 read-along sync
# --------------------------------------------------------------------------


def _toks(*rows):
    return [(w, float(s), float(e)) for w, s, e in rows]


def test_align_resyncs_after_token_drift(env):
    import pipeline

    tokens = _toks(("alpha", 0, .5), ("beta", .5, 1), ("x", 1, 1.1), ("y", 1.1, 1.2), ("z", 1.2, 1.3),
                   ("w", 1.3, 1.4), ("gamma", 1.4, 1.9), ("delta", 1.9, 2.4), ("epsilon", 2.4, 3.0))
    words = pipeline.align_words_exact("alpha beta gamma delta epsilon", 0.0, tokens, duration_s=3.0)
    by = {w["w"]: w for w in words}
    assert by["gamma"]["t"] == pytest.approx(1.4, abs=1e-3)
    assert by["delta"]["t"] == pytest.approx(1.9, abs=1e-3)
    assert by["epsilon"]["t"] == pytest.approx(2.4, abs=1e-3)
    ts = [w["t"] for w in words]
    assert ts == sorted(ts)


def test_align_trailing_words_are_spread(env):
    import pipeline

    tokens = _toks(("one", 0, .5), ("two", .5, 1.0))
    words = pipeline.align_words_exact("one two three four five", 0.0, tokens, duration_s=3.0)
    tail = [w["t"] for w in words[2:]]
    assert all(b > a for a, b in zip(tail, tail[1:]))
    assert tail[-1] >= 2.0
    assert words[-1]["t"] + words[-1]["d"] <= 3.0 + 1e-6
    ts = [w["t"] for w in words]
    assert ts == sorted(ts)
    # without a duration the tail still moves forward instead of collapsing
    loose = pipeline.align_words_exact("one two three four five", 0.0, tokens)
    assert len({w["t"] for w in loose}) == 5


def test_align_matches_split_tokens(env):
    import pipeline

    tokens = _toks(("state", 0, .2), ("of", .2, .3), ("the", .3, .4), ("art", .4, .9))
    words = pipeline.align_words_exact("state-of-the-art", 0.0, tokens, duration_s=1.0)
    assert len(words) == 1
    assert words[0]["t"] == pytest.approx(0.0, abs=1e-3)
    assert words[0]["t"] + words[0]["d"] == pytest.approx(0.9, abs=1e-3)


def test_align_times_are_monotonic(env):
    import pipeline

    cases = [
        ("lead one two three", _toks(("two", 1, 1.5), ("three", 1.5, 2))),
        ("a b c d e f", _toks(("a", 0, .1), ("b", .1, .2), ("e", 0.9, 1.0))),
    ]
    for text, tokens in cases:
        words = pipeline.align_words_exact(text, 5.0, tokens, duration_s=3.0)
        ts = [w["t"] for w in words]
        assert ts == sorted(ts)
        assert all(w["t"] + w["d"] <= 5.0 + 3.0 + 1e-6 for w in words)


def test_player_highlights_on_animation_frame(env):
    src = (ROOT / "static" / "js" / "player.js").read_text(encoding="utf-8")
    assert "requestAnimationFrame" in src and "cancelAnimationFrame" in src


# --------------------------------------------------------------------------
# V2-05 bounded sentences and chunks
# --------------------------------------------------------------------------


def test_split_long_sentence_preserves_words(env):
    import textproc

    spanish = ", ".join(f"la casa número {n} tiene una ventana grande" for n in range(1, 40)) + "."
    assert len(spanish) > 1500 or len(spanish) > 1000
    plain = " ".join(f"palabra{n}" for n in range(150))[:1000]
    for text in (spanish, plain):
        pieces = textproc.split_long_sentence(text)
        assert len(pieces) > 1
        assert all(len(p) <= 280 for p in pieces)
        assert " ".join(pieces).split() == text.split()
    assert textproc.split_long_sentence("Short one.") == ["Short one."]


def test_chunks_never_exceed_max_chars(env):
    import config
    import textproc

    source = " ".join(f"w{n}" for n in range(1200))[:5000]
    out = textproc.chunks([{"blocks": [source]}])
    assert out and all(len(c["text"]) <= config.CHUNK_MAX_CHARS for c in out)
    assert " ".join(c["text"] for c in out).split() == source.split()


# --------------------------------------------------------------------------
# V2-06 remote TTS retries
# --------------------------------------------------------------------------


class _FakeResp:
    def __init__(self, body: bytes):
        self._body = body

    def read(self):
        return self._body

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


def _remote_json_body():
    import base64

    import numpy as np

    pcm = (np.arange(100, dtype=np.int16)).tobytes()
    return json.dumps({"sample_rate": 22050, "pcm_b64": base64.b64encode(pcm).decode(), "timings": []}).encode()


def test_remote_retries_until_success(env, monkeypatch):
    import urllib.error
    import urllib.request

    tts = env["tts"]
    calls = {"n": 0}

    def fake_urlopen(req, timeout=None):
        calls["n"] += 1
        if calls["n"] <= 5:
            raise urllib.error.URLError("connection refused")
        return _FakeResp(_remote_json_body())

    sleeps = []
    monkeypatch.setattr(urllib.request, "urlopen", fake_urlopen)
    data = tts._post_json_with_retry("http://w/synthesize", {"text": "x"}, {}, 5, 300, sleep=sleeps.append)
    assert data["sample_rate"] == 22050
    assert sleeps == [2, 4, 6, 8, 10]


def test_remote_retry_respects_budget(env, monkeypatch):
    import urllib.error
    import urllib.request

    tts = env["tts"]
    attempts = []

    def fake_urlopen(req, timeout=None):
        attempts.append(1)
        raise urllib.error.URLError("down")

    clock = {"t": 0.0}
    sleeps = []

    def fake_sleep(s):
        sleeps.append(s)
        clock["t"] += s

    monkeypatch.setattr(urllib.request, "urlopen", fake_urlopen)
    with pytest.raises(RuntimeError, match="unreachable"):
        tts._post_json_with_retry("http://w/x", {}, {}, 5, 20, sleep=fake_sleep, now=lambda: clock["t"])
    assert sum(sleeps) <= 20
    assert len(attempts) == len(sleeps) + 1  # no sleep after the final failure


def test_remote_4xx_fails_fast(env, monkeypatch):
    import io
    import urllib.error
    import urllib.request

    tts = env["tts"]

    def fake_urlopen(req, timeout=None):
        raise urllib.error.HTTPError("http://w/x", 400, "bad", {}, io.BytesIO(b'{"error": "nope"}'))

    sleeps = []
    monkeypatch.setattr(urllib.request, "urlopen", fake_urlopen)
    with pytest.raises(RuntimeError, match="rejected the request: HTTP 400"):
        tts._post_json_with_retry("http://w/x", {}, {}, 5, 300, sleep=sleeps.append)
    assert sleeps == []


# --------------------------------------------------------------------------
# V2-07 flat-memory full-book mp3
# --------------------------------------------------------------------------


def _render_stub_book(env, monkeypatch, n_chapters, chars=400, title="stub"):
    """Render a book whose extractor is stubbed with ``n_chapters`` text chapters."""
    import pipeline

    sentence = "The quick brown fox jumps over the lazy dog today. "
    body = (sentence * (chars // len(sentence) + 1))[:chars]
    chapters = [
        {"title": f"Chapter {n}", "start_page": n, "blocks": [body.replace("fox", f"fox{n}")]}
        for n in range(1, n_chapters + 1)
    ]
    monkeypatch.setattr(pipeline.extract_mod.Extractor, "extract", lambda self, path: chapters)
    pdf = make_pdf(env["data"] / f"{title}.pdf", chapters=1)
    book_id = env["store"].create_book(title, str(pdf), "en", "af_heart")
    monkeypatch.setattr(pipeline, "_locate_pdf", lambda book: str(pdf))
    return book_id


def test_full_mp3_is_chapter_concatenation(env, monkeypatch):
    import pipeline

    book_id = _render_stub_book(env, monkeypatch, 3)
    state = pipeline._render_book(book_id)
    assert state["status"] == "done", state.get("error_msg")
    out = env["config"].book_audio_dir(book_id)
    sil = env["tts"].mp3_silence(22050, env["config"].CHAPTER_GAP_S)
    want = b"".join(
        [(out / "chapter_000.mp3").read_bytes(), sil, (out / "chapter_001.mp3").read_bytes(), sil,
         (out / "chapter_002.mp3").read_bytes()]
    )
    assert (out / "full.mp3").read_bytes() == want
    assert not (out / "full.mp3.part").exists()


@pytest.mark.skipif(shutil.which("ffprobe") is None, reason="needs ffprobe")
def test_full_mp3_duration_matches(env, monkeypatch):
    import subprocess

    import pipeline

    book_id = _render_stub_book(env, monkeypatch, 3)
    assert pipeline._render_book(book_id)["status"] == "done"
    full = env["config"].book_audio_dir(book_id) / "full.mp3"
    probed = float(subprocess.run(
        ["ffprobe", "-v", "error", "-show_entries", "format=duration", "-of", "csv=p=0", str(full)],
        check=True, capture_output=True, text=True).stdout.strip())
    assert abs(probed - env["store"].get_book(book_id)["duration_s"]) <= 0.15 * 3


def test_render_peak_memory_is_bounded(env, monkeypatch):
    import tracemalloc

    import pipeline

    book_id = _render_stub_book(env, monkeypatch, 12, chars=3000, title="long")
    tracemalloc.start()
    try:
        state = pipeline._render_book(book_id)
        _current, peak = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()
    assert state["status"] == "done", state.get("error_msg")
    largest_pcm = max(c["duration_s"] for c in env["store"].list_chapters(book_id)) * 22050 * 2
    assert peak < 4 * largest_pcm + 8 * 1024 * 1024, (peak, largest_pcm)


# --------------------------------------------------------------------------
# V2-08 checkpoint and resume
# --------------------------------------------------------------------------


def _counting_backend(env, monkeypatch, fail_on=None):
    """A DummyTTS that counts synth calls and can raise on the n-th call (1-based)."""
    tts = env["tts"]

    class Counting(tts.DummyTTS):
        calls = 0
        boom_at = fail_on

        def synthesize_with_timings(self, text, voice, lang="en"):
            type(self).calls += 1
            if type(self).boom_at is not None and type(self).calls == type(self).boom_at:
                raise RuntimeError("worker exploded")
            return super().synthesize_with_timings(text, voice, lang)

    backend = Counting()
    monkeypatch.setattr(tts, "get_backend", lambda name=None, **kw: backend)
    return Counting


def test_rerender_reuses_finished_chapters(env, monkeypatch, capsys):
    import pipeline

    counting = _counting_backend(env, monkeypatch)
    book_id = _render_stub_book(env, monkeypatch, 3)
    assert pipeline._render_book(book_id)["status"] == "done"
    first_calls = counting.calls
    assert first_calls > 0
    out = env["config"].book_audio_dir(book_id)
    align_before = (out / "align.json").read_text(encoding="utf-8")
    mtimes = {p.name: p.stat().st_mtime_ns for p in out.glob("chapter_*.mp3")}
    capsys.readouterr()

    assert pipeline._render_book(book_id)["status"] == "done"
    assert counting.calls == first_calls, "second render must not synthesize anything"
    assert (out / "align.json").read_text(encoding="utf-8") == align_before
    assert {p.name: p.stat().st_mtime_ns for p in out.glob("chapter_*.mp3")} == mtimes
    assert "reused checkpoint" in capsys.readouterr().out
    assert len(env["store"].list_chapters(book_id)) == 3


def test_resume_after_failure_renders_only_the_rest(env, monkeypatch):
    import pipeline
    import textproc

    # chapter 2 (idx 1 of 0..2) of 3: fail on its first chunk
    book_id = _render_stub_book(env, monkeypatch, 3)
    chunk_counts = {}
    for c in textproc.chunks(pipeline.extract_mod.Extractor().extract("x")):
        chunk_counts[c["chapter_idx"]] = chunk_counts.get(c["chapter_idx"], 0) + 1
    first_of_ch2 = chunk_counts[0] + chunk_counts[1] + 1
    counting = _counting_backend(env, monkeypatch, fail_on=first_of_ch2)
    state = pipeline.render_book(book_id)
    assert state["status"] == "error"
    out = env["config"].book_audio_dir(book_id)
    assert (out / "chapter_000.json").exists() and (out / "chapter_001.json").exists()
    assert not (out / "chapter_002.json").exists()

    counting.boom_at = None
    counting.calls = 0
    state = pipeline.render_book(book_id)
    assert state["status"] == "done", state.get("error_msg")
    assert counting.calls == chunk_counts[2]
    assert len(env["store"].list_chapters(book_id)) == 3


def test_fresh_reprocess_rerenders_everything(env, client, monkeypatch):
    import pipeline

    counting = _counting_backend(env, monkeypatch)
    book_id = _render_stub_book(env, monkeypatch, 3)
    assert pipeline._render_book(book_id)["status"] == "done"
    total = counting.calls

    class FakeQueue:
        def start(self):
            return None

        def put(self, bid):
            return True

        pending = set()

    monkeypatch.setattr(pipeline, "_jobs", FakeQueue())
    r = client.post(f"/book/{book_id}/reprocess", json={"fresh": True})
    assert r.status_code == 200
    assert not list(env["config"].book_audio_dir(book_id).glob("chapter_*.json"))
    counting.calls = 0
    assert pipeline._render_book(book_id)["status"] == "done"
    assert counting.calls == total


def test_voice_change_invalidates_checkpoint(env, monkeypatch):
    import pipeline

    counting = _counting_backend(env, monkeypatch)
    book_id = _render_stub_book(env, monkeypatch, 2)
    assert pipeline._render_book(book_id)["status"] == "done"
    total = counting.calls
    with env["store"]._connect() as conn:
        conn.execute("UPDATE books SET voice = 'af_bella' WHERE id = ?", (book_id,))
    counting.calls = 0
    assert pipeline._render_book(book_id)["status"] == "done"
    assert counting.calls == total


def test_eta_ignores_reused_chunks(env, monkeypatch):
    import pipeline

    now = 10_000.0
    monkeypatch.setattr(pipeline.time, "time", lambda: now)
    pipeline._render_started[77] = now - 20.0
    pipeline._render_base_done[77] = 40  # 40 chunks were reused instantly
    assert pipeline._eta_s(77, 41, 100) is None  # only one synthesized chunk: no pace yet
    # 10 synthesized chunks in 20 s -> 2 s each, 50 left -> 100 s
    assert pipeline._eta_s(77, 50, 100) == pytest.approx(100.0)
    assert pipeline._eta_s(77, 100, 100) is None
    pipeline._render_started.pop(77), pipeline._render_base_done.pop(77)


# --------------------------------------------------------------------------
# V2-09 media session and background-safe live updates
# --------------------------------------------------------------------------


def test_player_registers_media_session(env):
    src = (ROOT / "static" / "js" / "player.js").read_text(encoding="utf-8")
    for needle in ("mediaSession", "MediaMetadata", "setPositionState", "pdf2audioPlayer"):
        assert needle in src
    for action in ("play", "pause", "seekbackward", "seekforward", "previoustrack", "nexttrack", "seekto"):
        assert f'setActionHandler("{action}"' in src, action


def test_live_never_reloads_when_hidden(env):
    src = (ROOT / "static" / "js" / "live.js").read_text(encoding="utf-8")
    assert "visibilityState" in src and "pendingReload" in src
    body = src[src.index("function reload()"):]
    body = body[:body.index("\n  }\n")]
    assert "document.visibilityState" in body
    # the only direct location.reload() lives inside the guarded function
    assert src.count("location.reload()") == 1


def test_bookdata_has_title(env, client):
    import re

    bid = env["store"].create_book("Educación cívica", "x.pdf", "es", "ef_dora")
    env["store"].finish_book(bid, 1.0)
    html = client.get(f"/book/{bid}").get_data(as_text=True)
    raw = re.search(r'<script id="bookdata" type="application/json">(.*?)</script>', html, re.S).group(1)
    assert json.loads(raw)["title"] == "Educación cívica"


# --------------------------------------------------------------------------
# V2-10 voice picker
# --------------------------------------------------------------------------


def _upload_pdf(client, env, tmp_path, **fields):
    pdf = make_pdf(tmp_path / "up.pdf", chapters=1)
    data = {"file": (pdf.open("rb"), "up.pdf"), **fields}
    return client.post("/api/upload", data=data, content_type="multipart/form-data")


def test_voices_api_lists_catalog(env, client):
    data = client.get("/api/voices").get_json()
    en = [v["id"] for v in data["voices"]["en"]]
    assert "af_heart" in en and "bf_emma" in en and "am_adam" in en and "bm_george" in en
    assert [v["id"] for v in data["voices"]["es"]] == ["ef_dora", "em_alex", "em_santa"]
    assert data["defaults"] == {"en": "af_heart", "es": "ef_dora"}


def test_upload_rejects_unknown_voice(env, client, tmp_path, monkeypatch):
    import pipeline

    monkeypatch.setattr(pipeline, "enqueue", lambda bid: {"status": "queued"})
    r = _upload_pdf(client, env, tmp_path, language="en", voice="nope_voice")
    assert r.status_code == 400 and "unknown voice" in r.get_json()["error"]
    r = _upload_pdf(client, env, tmp_path, language="en", voice="ef_dora")  # a Spanish voice for English
    assert r.status_code == 400
    assert env["store"].list_books() == []


def test_upload_stores_chosen_voice(env, client, tmp_path, monkeypatch):
    import pipeline

    monkeypatch.setattr(pipeline, "enqueue", lambda bid: {"status": "queued"})
    r = _upload_pdf(client, env, tmp_path, language="en", voice="bf_emma")
    assert r.status_code == 201
    assert env["store"].get_book(r.get_json()["id"])["voice"] == "bf_emma"
    r = _upload_pdf(client, env, tmp_path, language="es")
    assert env["store"].get_book(r.get_json()["id"])["voice"] == "ef_dora"


def test_patch_voice_validates(env, client):
    st = env["store"]
    bid = st.create_book("T", "x.pdf", "en", "af_heart")
    assert client.patch(f"/api/books/{bid}", json={"voice": "am_adam"}).status_code == 200
    assert st.get_book(bid)["voice"] == "am_adam"
    assert client.patch(f"/api/books/{bid}", json={"voice": "ef_dora"}).status_code == 400
    assert client.patch(f"/api/books/{bid}", json={}).status_code == 400
    assert st.get_book(bid)["voice"] == "am_adam" and st.get_book(bid)["title"] == "T"


def test_sstype_british_voice(env):
    sstype = env["tts"].KokoroTTS._sstype
    assert sstype("en", "bf_emma") == "b"
    assert sstype("en", "af_heart") == "a"
    assert sstype("es", "ef_dora") == "e"


def test_voice_preview_is_cached(env, client, monkeypatch):
    tts = env["tts"]
    calls = []

    class Spy(tts.DummyTTS):
        def synthesize(self, text, voice, lang="en"):
            calls.append((text, voice, lang))
            return super().synthesize(text, voice, lang)

    spy = Spy()
    monkeypatch.setattr(tts, "get_backend", lambda name=None, **kw: spy)
    first = client.get("/api/voices/bf_emma/preview.mp3")
    assert first.status_code == 200 and first.mimetype == "audio/mpeg"
    assert (env["data"] / "previews" / "bf_emma.mp3").is_file()
    assert client.get("/api/voices/bf_emma/preview.mp3").status_code == 200
    assert len(calls) == 1 and calls[0][2] == "en"
    assert client.get("/api/voices/not_real/preview.mp3").status_code == 404


def test_worker_rejects_bad_voice(env):
    import tts_worker

    c = tts_worker.app.test_client()
    r = c.post("/synthesize", json={"text": "hello there", "voice": "../x"})
    assert r.status_code == 400
    assert "kokoro" not in sys.modules


# --------------------------------------------------------------------------
# V2-11 M4B export and download names
# --------------------------------------------------------------------------


@pytest.mark.skipif(shutil.which("ffmpeg") is None or shutil.which("ffprobe") is None, reason="needs ffmpeg")
def test_m4b_has_one_chapter_per_book_chapter(env, monkeypatch):
    import subprocess

    import pipeline

    monkeypatch.setattr(env["config"], "PDF2AUDIO_M4B", "auto")
    book_id = _render_stub_book(env, monkeypatch, 3)
    state = pipeline._render_book(book_id)
    assert state["status"] == "done", state.get("error_msg")
    m4b = env["config"].book_audio_dir(book_id) / "book.m4b"
    assert m4b.is_file() and m4b.stat().st_size > 0

    def probe(*args):
        return json.loads(subprocess.run(["ffprobe", "-v", "error", "-of", "json", *args, str(m4b)],
                                         check=True, capture_output=True, text=True).stdout)

    chapters = probe("-show_chapters")["chapters"]
    assert [c["tags"]["title"] for c in chapters] == ["Chapter 1", "Chapter 2", "Chapter 3"]
    total = float(probe("-show_entries", "format=duration")["format"]["duration"])
    assert abs(float(chapters[-1]["end_time"]) - total) <= 1.0


def test_m4b_absent_without_ffmpeg(env, client, monkeypatch):
    import pipeline

    monkeypatch.setattr(env["config"], "PDF2AUDIO_M4B", "auto")
    monkeypatch.setattr(pipeline.shutil, "which", lambda name, *a, **k: None)
    book_id = _render_stub_book(env, monkeypatch, 2)
    state = pipeline._render_book(book_id)
    assert state["status"] == "done", state.get("error_msg")
    assert not (env["config"].book_audio_dir(book_id) / "book.m4b").exists()
    assert client.get(f"/download/{book_id}/m4b").status_code == 404
    assert "Download M4B" not in client.get(f"/book/{book_id}").get_data(as_text=True)


def test_download_keeps_non_ascii_title(env, client):
    st = env["store"]
    bid = st.create_book("Educación cívica", "x.pdf", "es", "ef_dora")
    st.finish_book(bid, 1.0)
    (env["config"].book_audio_dir(bid) / "full.mp3").write_bytes(b"ID3" + b"\0" * 50)
    r = client.get(f"/download/{bid}")
    header = r.headers["Content-Disposition"]
    assert "filename*=UTF-8''Educaci%C3%B3n%20c%C3%ADvica.mp3" in header
    assert 'filename="Educacion civica.mp3"' in header


# --------------------------------------------------------------------------
# V2-12 EPUB / TXT / Markdown input
# --------------------------------------------------------------------------


def make_epub(path):
    import zipfile

    with zipfile.ZipFile(path, "w") as z:
        z.writestr("mimetype", "application/epub+zip", compress_type=zipfile.ZIP_STORED)
        z.writestr("META-INF/container.xml", '<?xml version="1.0"?><container version="1.0" xmlns="urn:oasis:names:tc:opendocument:xmlns:container"><rootfiles><rootfile full-path="OEBPS/content.opf" media-type="application/oebps-package+xml"/></rootfiles></container>')
        z.writestr("OEBPS/content.opf", '<?xml version="1.0"?><package xmlns="http://www.idpf.org/2007/opf" version="3.0" unique-identifier="id"><metadata xmlns:dc="http://purl.org/dc/elements/1.1/"><dc:identifier id="id">x</dc:identifier><dc:title>Test Book</dc:title><dc:language>en</dc:language></metadata><manifest><item id="nav" href="nav.xhtml" media-type="application/xhtml+xml" properties="nav"/><item id="c1" href="c1.xhtml" media-type="application/xhtml+xml"/><item id="c2" href="c2.xhtml" media-type="application/xhtml+xml"/></manifest><spine><itemref idref="c1"/><itemref idref="c2"/></spine></package>')
        z.writestr("OEBPS/nav.xhtml", '<?xml version="1.0"?><html xmlns="http://www.w3.org/1999/xhtml" xmlns:epub="http://www.idpf.org/2007/ops"><body><nav epub:type="toc"><ol><li><a href="c1.xhtml">One</a></li><li><a href="c2.xhtml">Two</a></li></ol></nav></body></html>')
        for n in (1, 2):
            z.writestr(f"OEBPS/c{n}.xhtml", f'<?xml version="1.0"?><html xmlns="http://www.w3.org/1999/xhtml"><body><h1>Chapter {n}</h1>' + "<p>This is a sentence of body text. Another one follows here.</p>" * 40 + "</body></html>")
    return path


def test_extract_epub_uses_toc(env, tmp_path):
    import extract

    chapters = extract.extract(make_epub(tmp_path / "t.epub"))
    assert [c["title"] for c in chapters] == ["One", "Two"]
    assert all(c["blocks"] for c in chapters)


def test_extract_markdown_headings(env, tmp_path):
    import extract

    md = tmp_path / "t.md"
    md.write_text(
        "# First\n\nSome **bold** text with a [link](http://x.example/a) in it.\n\n- a list item\n\n"
        "## Second\n\nBody two with `code`.\n\n# Third\n\nBody __three__.\n",
        encoding="utf-8",
    )
    chapters = extract.extract(md)
    assert [c["title"] for c in chapters] == ["First", "Second", "Third"]
    joined = " ".join(b for c in chapters for b in c["blocks"])
    assert "link" in joined and "http" not in joined and "**" not in joined and "`" not in joined
    assert "a list item" in joined and "- a list" not in joined


def test_extract_plain_text_without_headings(env, tmp_path):
    import extract

    txt = tmp_path / "t.txt"
    para = "word " * 100
    txt.write_text("\n\n".join([para] * 120), encoding="utf-8")  # 12000 words
    chapters = extract.extract(txt)
    assert [c["title"] for c in chapters] == ["Part 1", "Part 2", "Part 3"]
    assert all(c["start_page"] == 1 for c in chapters)


def _upload(client, name, data, **fields):
    from io import BytesIO

    return client.post("/api/upload", data={"file": (BytesIO(data), name), **fields},
                       content_type="multipart/form-data")


def test_upload_epub_end_to_end(env, client, tmp_path):
    epub = make_epub(tmp_path / "t.epub")
    r = _upload(client, "t.epub", epub.read_bytes(), language="en")
    assert r.status_code == 201, r.data
    book_id = r.get_json()["id"]
    deadline = time.time() + 120
    job = {}
    while time.time() < deadline:
        job = client.get(f"/api/jobs/{book_id}").get_json()
        if job["status"] in ("done", "error"):
            break
        time.sleep(0.05)
    assert job["status"] == "done", job.get("error_msg")
    assert job["chapters"] == 2
    assert env["store"].get_book(book_id)["title"] == "Test Book"
    assert any(p.suffix == ".epub" for p in env["config"].UPLOAD_DIR.glob(f"{book_id}-*"))


def test_upload_rejects_docx(env, client):
    r = _upload(client, "report.docx", b"PK\x03\x04", language="en")
    assert r.status_code == 400
    assert "PDF, EPUB, TXT, MD" in r.get_json()["error"]


def test_delete_removes_epub_source(env, client, tmp_path):
    st = env["store"]
    bid = st.create_book("E", "x.epub", "en", "af_heart")
    st.finish_book(bid, 1.0)
    src = env["config"].UPLOAD_DIR / f"{bid}-x.epub"
    src.write_bytes(b"PK")
    assert client.delete(f"/api/books/{bid}").status_code == 200
    assert not src.exists()


# --------------------------------------------------------------------------
# V2-13 installable PWA shell
# --------------------------------------------------------------------------


def test_manifest_is_valid(env, client):
    r = client.get("/manifest.webmanifest")
    assert r.status_code == 200 and r.mimetype == "application/manifest+json"
    data = json.loads(r.get_data(as_text=True))
    for key in ("name", "short_name", "start_url", "scope", "display", "theme_color", "background_color", "icons"):
        assert key in data, key
    assert data["display"] == "standalone" and data["theme_color"] == "#2b5f57"
    assert any(i.get("purpose") == "maskable" for i in data["icons"]) and len(data["icons"]) == 3
    for icon in data["icons"]:
        got = client.get(icon["src"])
        assert got.status_code == 200 and got.data[:8] == b"\x89PNG\r\n\x1a\n"


def test_service_worker_served_from_root(env, client):
    r = client.get("/sw.js")
    assert r.status_code == 200 and "javascript" in r.mimetype
    assert "no-cache" in r.headers["Cache-Control"]
    assert 'CACHE = "readapdf-shell-v3"' in r.get_data(as_text=True)


def test_service_worker_never_intercepts_audio_or_api(env):
    src = (ROOT / "static" / "js" / "sw.js").read_text(encoding="utf-8")
    assert '"/static/"' in src and "/audio/" not in src and "/api/" not in src
    assert src.count("respondWith") == 1
    branch = src[src.index('url.pathname.indexOf("/static/")'):]
    assert branch.index("respondWith") < branch.index("\n  }\n")


# --------------------------------------------------------------------------
# V2-14 sleep timer and speed memory
# --------------------------------------------------------------------------


def test_player_has_sleep_timer(env):
    import re

    html = (ROOT / "templates" / "book.html").read_text(encoding="utf-8")
    block = re.search(r'<select[^>]*data-role="sleep"[^>]*>(.*?)</select>', html, re.S).group(1)
    values = re.findall(r'<option value="([^"]+)"', block)
    assert values == ["off", "15", "30", "45", "60", "chapter"]
    js = (ROOT / "static" / "js" / "player.js").read_text(encoding="utf-8")
    assert "sleep-left" in js and "audio.volume" in js


def test_speed_is_remembered_per_book(env):
    js = (ROOT / "static" / "js" / "player.js").read_text(encoding="utf-8")
    assert "pdf2audio-speed-" in js and "localStorage" in js
    html = (ROOT / "templates" / "book.html").read_text(encoding="utf-8")
    assert 'value="1.75"' in html and 'value="2"' in html


# --------------------------------------------------------------------------
# V2-15 bookmarks
# --------------------------------------------------------------------------


def _book_with_chapters(env, n=2, title="B"):
    st = env["store"]
    bid = st.create_book(title, "x.pdf", "en", "af_heart")
    for i in range(n):
        st.add_chapter(bid, i, f"C{i}", 1, f"chapter_{i:03d}.mp3", 10.0, 5)
    st.finish_book(bid, 20.0)
    return bid


def test_bookmarks_crud(env, client):
    bid = _book_with_chapters(env)
    assert client.get(f"/api/books/{bid}/bookmarks").get_json() == {"bookmarks": []}
    r = client.post(f"/api/books/{bid}/bookmarks", json={"chapter_idx": 1, "position_s": 3.5, "note": "  " + "x" * 400})
    assert r.status_code == 201
    row = r.get_json()
    assert row["chapter_idx"] == 1 and row["position_s"] == 3.5 and len(row["note"]) == 300 and row["id"]
    client.post(f"/api/books/{bid}/bookmarks", json={"chapter_idx": 0, "position_s": 9, "note": "first"})
    marks = client.get(f"/api/books/{bid}/bookmarks").get_json()["bookmarks"]
    assert [(m["chapter_idx"], m["note"]) for m in marks][0] == (0, "first")  # reading order
    assert client.delete(f"/api/books/{bid}/bookmarks/{row['id']}").status_code == 200
    assert len(client.get(f"/api/books/{bid}/bookmarks").get_json()["bookmarks"]) == 1
    assert client.post(f"/api/books/{bid}/bookmarks", json={"chapter_idx": 0, "position_s": -1}).status_code == 400


def test_bookmark_rejects_unknown_chapter(env, client):
    bid = _book_with_chapters(env)
    assert client.post(f"/api/books/{bid}/bookmarks", json={"chapter_idx": 7, "position_s": 1}).status_code == 400
    assert client.post(f"/api/books/{bid}/bookmarks", json={"position_s": 1}).status_code == 400
    assert env["store"].list_bookmarks(bid) == []


def test_bookmark_delete_scoped_to_book(env, client):
    a = _book_with_chapters(env, title="A")
    b = _book_with_chapters(env, title="B")
    mark = client.post(f"/api/books/{a}/bookmarks", json={"chapter_idx": 0, "position_s": 1}).get_json()
    assert client.delete(f"/api/books/{b}/bookmarks/{mark['id']}").status_code == 404
    assert len(env["store"].list_bookmarks(a)) == 1
    assert client.delete(f"/api/books/{a}/bookmarks/{mark['id']}").status_code == 200


def test_delete_book_removes_bookmarks(env, client):
    bid = _book_with_chapters(env)
    client.post(f"/api/books/{bid}/bookmarks", json={"chapter_idx": 0, "position_s": 1})
    assert client.delete(f"/api/books/{bid}").status_code == 200
    with env["store"]._connect() as conn:
        assert conn.execute("SELECT COUNT(*) FROM bookmarks WHERE book_id = ?", (bid,)).fetchone()[0] == 0


# --------------------------------------------------------------------------
# V2-16 queue visibility
# --------------------------------------------------------------------------


def test_queue_positions_are_ordered(env, client, monkeypatch):
    import threading

    import pipeline

    gate = threading.Event()
    started = []

    def blocking_render(book_id):
        started.append(book_id)
        gate.wait(10)
        return {}

    jobs = pipeline._JobQueue()
    monkeypatch.setattr(pipeline, "_jobs", jobs)
    monkeypatch.setattr(pipeline, "render_book", blocking_render)
    st = env["store"]
    ids = [st.create_book(f"Q{n}", "x.pdf", "en", "af_heart") for n in range(3)]
    try:
        for bid in ids:
            pipeline.enqueue(bid)
        deadline = time.time() + 5
        while time.time() < deadline and jobs.snapshot()["running"] is None:
            time.sleep(0.01)
        assert jobs.snapshot() == {"running": ids[0], "waiting": ids[1:]}
        assert [pipeline.job_state(b)["queue_position"] for b in ids] == [0, 1, 2]
        assert pipeline.job_state(ids[2])["queue_length"] == 2
        api = client.get("/api/queue").get_json()
        assert api["running"] == ids[0] and api["waiting"] == ids[1:] and "running_eta_s" in api
    finally:
        gate.set()
    deadline = time.time() + 5
    while time.time() < deadline and (jobs.snapshot()["running"] is not None or jobs.snapshot()["waiting"]):
        time.sleep(0.01)
    assert jobs.snapshot() == {"running": None, "waiting": []}
    assert started == ids


def test_job_state_has_queue_fields(env):
    import pipeline

    bid = env["store"].create_book("Idle", "x.pdf", "en", "af_heart")
    state = pipeline.job_state(bid)
    assert state["queue_position"] is None and state["queue_length"] == 0 and state["queued"] is False


def test_home_js_waiting_copy_not_inverted(env):
    js = (ROOT / "static" / "js" / "home.js").read_text(encoding="utf-8")
    assert "queued === false && total === 0" not in js
    assert "in line" in js and "/api/queue" in js


# --------------------------------------------------------------------------
# V2-17 OpenAI-compatible TTS backend
# --------------------------------------------------------------------------


def _speech_server(handler_body):
    """A real HTTP server on port 0; ``handler_body(headers, body_json)`` -> (status, bytes)."""
    import threading
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

    seen = []

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            length = int(self.headers.get("Content-Length") or 0)
            body = json.loads(self.rfile.read(length) or b"{}")
            seen.append({"path": self.path, "auth": self.headers.get("Authorization"), "json": body})
            status, data = handler_body(self.headers, body)
            self.send_response(status)
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def log_message(self, *args):
            return None

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server, seen


def test_openai_tts_pcm_round_trip(env):
    server, seen = _speech_server(lambda h, b: (200, b"\x01\x00" * 2400))
    try:
        backend = env["tts"].OpenAITTS(url=f"http://127.0.0.1:{server.server_port}/v1", key="k3y", sample_rate=24000)
        pcm, rate, timings = backend.synthesize_with_timings("Hello there.", "af_heart", "en")
        assert rate == 24000 and len(pcm) == 2400 and timings == []
        assert seen[0]["path"] == "/v1/audio/speech" and seen[0]["auth"] == "Bearer k3y"
        assert seen[0]["json"]["response_format"] == "pcm" and seen[0]["json"]["voice"] == "af_heart"
        assert seen[0]["json"]["input"] == "Hello there." and seen[0]["json"]["model"] == "kokoro"
        overridden = env["tts"].OpenAITTS(url=f"http://127.0.0.1:{server.server_port}/v1", voice="am_adam")
        overridden.synthesize("x y", "af_heart")
        assert seen[-1]["json"]["voice"] == "am_adam" and seen[-1]["auth"] is None
    finally:
        server.shutdown()


def test_openai_tts_wav_response(env):
    import io
    import wave

    buf = io.BytesIO()
    with wave.open(buf, "wb") as w:
        w.setnchannels(2)
        w.setsampwidth(2)
        w.setframerate(16000)
        w.writeframes(b"\x10\x00\x30\x00" * 800)
    server, _seen = _speech_server(lambda h, b: (200, buf.getvalue()))
    try:
        backend = env["tts"].OpenAITTS(url=f"http://127.0.0.1:{server.server_port}/v1")
        pcm, rate = backend.synthesize("Hello there.", "af_heart")
        assert rate == 16000 and len(pcm) == 800 and int(pcm[0]) == 0x20  # stereo averaged to mono
    finally:
        server.shutdown()


def test_openai_tts_4xx_fails_fast(env, monkeypatch):
    slept = []
    monkeypatch.setattr("time.sleep", lambda s: slept.append(s))
    server, seen = _speech_server(lambda h, b: (401, b'{"error": "bad key"}'))
    try:
        backend = env["tts"].OpenAITTS(url=f"http://127.0.0.1:{server.server_port}/v1")
        with pytest.raises(RuntimeError, match="HTTP 401"):
            backend.synthesize("Hello there.", "af_heart")
        assert len(seen) == 1 and slept == []
    finally:
        server.shutdown()


def test_backend_factory_knows_openai(env, monkeypatch):
    tts = env["tts"]
    assert tts._ALIASES["openai"] is tts.OpenAITTS
    monkeypatch.setattr(tts.config, "PDF2AUDIO_OPENAI_TTS_URL", "http://127.0.0.1:1/v1", raising=False)
    backend = tts.get_backend("openai", force_new=True)
    assert isinstance(backend, tts.OpenAITTS) and backend.name == "openai"
    monkeypatch.setattr(tts.config, "PDF2AUDIO_OPENAI_TTS_URL", "", raising=False)
    with pytest.raises(ValueError):
        tts.get_backend("openai", force_new=True)


# --------------------------------------------------------------------------
# V2-18 pinned requirements, waitress, boot self-check
# --------------------------------------------------------------------------


def test_requirements_are_pinned(env):
    for name in ("requirements.txt", "requirements-gpu.txt", "requirements-dev.txt"):
        for raw in (ROOT / name).read_text(encoding="utf-8").splitlines():
            line = raw.split("#", 1)[0].strip()
            if not line or line.startswith("-r") or "://" in line:
                continue
            assert "==" in line, f"{name}: {raw!r} is not pinned with =="


def test_self_check_lines(env, monkeypatch):
    lines = env["app"].self_check()
    text = "\n".join(lines)
    assert len(lines) >= 4
    assert "python" in text and "backend dummy" in text and "disk free" in text
    monkeypatch.setattr(env["config"], "PDF2AUDIO_TTS", "remote", raising=False)
    monkeypatch.setattr(env["config"], "PDF2AUDIO_TTS_URL", "http://127.0.0.1:9", raising=False)
    remote = "\n".join(env["app"].self_check())
    assert "backend remote at http://127.0.0.1:9" in remote and "unreachable" in remote


def test_main_uses_waitress(env):
    for name in ("app.py", "tts_worker.py"):
        src = (ROOT / name).read_text(encoding="utf-8")
        assert "from waitress import serve" in src, name
        assert "app.run(" not in src, name


def test_word_spans_keep_hyphenated_words_whole(env):
    """The aligner and the page must agree on words: a hyphen does not split one."""
    import textproc

    assert [w for w, _s, _e in textproc.word_spans("a well-known state-of-the-art thing")] == [
        "a", "well-known", "state-of-the-art", "thing"]
    assert [w for w, _s, _e in textproc.word_spans("one two​three")] == ["one", "two", "three"]
