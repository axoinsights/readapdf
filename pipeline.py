# SPDX-License-Identifier: AGPL-3.0-or-later
"""Render pipeline for pdf2audio: PDF -> chapter MP3s + full book + align.json.

Public API::

    render_book(book_id)            # synchronous, whole pipeline, raises nothing
    enqueue(book_id)                # hand the job to the background worker
    worker() / start_worker()       # the single-job daemon thread
    job_state(book_id) -> dict      # what /api/jobs/<id> polls

Stage order (mirrors the spec): ``queued`` -> **extracting** (extract + clean +
chunk) -> **rendering** (one chunk at a time through the TTS backend, progress
written per chunk) -> assemble per-chapter MP3s and ``full.mp3`` -> write
``align.json`` -> ``done``.  Any exception lands in ``books.error_msg`` with
``status='error'`` so the browser can show it instead of hanging on a spinner.

Files produced under ``data/audio/<book_id>/``::

    chapter_000.mp3 ...   one per chapter (chunks joined with config.TTS_GAP_S)
    full.mp3              every chapter joined with config.CHAPTER_GAP_S
    align.json            {"sample_rate": sr, "chapters": [{"idx", "words": [{"t","d","w"}]}]}

``align.json`` word times are **chapter-local seconds** (the player loads one
MP3 per chapter), which is what the read-along view compares against
``audio.currentTime``.  A chunk's start offset is exact — it is the cumulative
PCM length of the chunks and gaps before it — and inside a chunk each word's
start is spread proportionally to ``len(word) + 1`` characters, the same
approximation a read-along view tolerates.

Isolation rule: nothing here knows any send-back destination exists; that lives
in ``notify.py``.
"""

from __future__ import annotations

import hashlib
import json
import os
import queue
import re
import shutil
import subprocess
import tempfile
import threading
import time
import traceback
from typing import Any, Iterable

from pathlib import Path, PurePath

import config
import extract as extract_mod
import store
import textproc
import tts

# --- file names -------------------------------------------------------------

FULL_MP3_NAME = "full.mp3"
ALIGN_NAME = "align.json"
CHAPTER_MP3_PATTERN = "chapter_{idx:03d}.mp3"

#: align.json keeps 3 decimals (ms) — plenty for karaoke highlighting and it
#: keeps the file small enough to ship to a phone in one response.
TIME_PRECISION = 3

#: characters a saved upload name may keep (everything else becomes ``_``)
_SAFE_NAME_RE = re.compile(r"[^A-Za-z0-9._-]+")


def chapter_filename(idx: int) -> str:
    """``chapter_000.mp3`` for chapter ``idx``."""
    return CHAPTER_MP3_PATTERN.format(idx=int(idx))


# --- word timing ------------------------------------------------------------


def _round(value: float, digits: int = TIME_PRECISION) -> float:
    return round(float(value), digits)


def align_words_exact(
    text: str,
    start_s: float,
    tokens: list[tuple[str, float, float]],
    duration_s: float | None = None,
) -> list[dict[str, Any]]:
    """Word entries from the model's predicted timings; ``[]`` when unusable.

    ``tokens`` are ``(word, start_s, end_s)`` relative to this chunk's audio.
    Gaps (a word the tokenizer spelled differently) are interpolated between the
    nearest timed neighbours, so a single mismatch never shifts the rest.
    Words before the first match are spread over ``[0, first.start]`` and words
    after the last match over ``[last.end, duration_s]`` (or ``0.25 s`` each when
    the duration is unknown), so the highlight never freezes on one timestamp.
    """
    spans = textproc.word_spans(str(text or ""))
    if not spans or not tokens:
        return []
    matched = textproc.align_word_timings([word for word, _s, _e in spans], tokens)
    if not any(entry is not None for entry in matched):
        return []
    base = float(start_s)
    limit = float(duration_s) if duration_s is not None else None

    known = [i for i, entry in enumerate(matched) if entry is not None]
    first, last = known[0], known[-1]

    # leading words: spread evenly over [0, first.start]
    if first > 0:
        head_end = float(matched[first][0])
        step = head_end / float(first)
        for i in range(first):
            matched[i] = (step * i, step * (i + 1))

    # trailing words: spread over [last.end, duration] (or 0.25 s each)
    trailing = len(matched) - 1 - last
    if trailing > 0:
        tail_start = float(matched[last][1])
        if limit is not None and limit > tail_start:
            tail_end = limit
        else:
            tail_end = tail_start + 0.25 * trailing
            if limit is not None:
                tail_end = max(tail_start, min(tail_end, limit))
        step = (tail_end - tail_start) / float(trailing)
        for n, i in enumerate(range(last + 1, len(matched))):
            matched[i] = (tail_start + step * n, tail_start + step * (n + 1))

    # interior gaps: interpolate between the nearest timed neighbours
    i = first
    while i <= last:
        if matched[i] is not None:
            i += 1
            continue
        run_start = i
        while i <= last and matched[i] is None:
            i += 1
        before = matched[run_start - 1]
        after = matched[i]
        step = (after[0] - before[1]) / float(i - run_start + 1)
        for n, idx in enumerate(range(run_start, i)):
            matched[idx] = (before[1] + step * n, before[1] + step * (n + 1))

    words: list[dict[str, Any]] = []
    prev_t = 0.0
    for (word, _s, _e), entry in zip(spans, matched):
        assert entry is not None
        start, end = entry
        start = max(start, prev_t)  # never run backwards
        if limit is not None:
            start = min(start, limit)
            end = min(end, limit)
        prev_t = start
        words.append(
            {
                "t": _round(base + start),
                "d": _round(max(0.0, end - start)),  # a duration, not an end time
                "w": word,
            }
        )
    return words


def align_words(
    text: str, start_s: float, duration_s: float
) -> list[dict[str, Any]]:
    """Word entries for one chunk, estimated from word length (fallback).

    Used when the backend cannot report real timings. Each word starts
    ``start_s + (chars_before / total_chars) * duration_s``.

    ``start_s`` is the chunk's exact offset inside its chapter; each word starts
    ``start_s + (chars_before / total_chars) * duration_s`` where a word costs
    ``len(word) + 1`` characters (the trailing space it will be spoken with).
    The last word of a non-empty chunk therefore ends exactly at
    ``start_s + duration_s``.
    """
    spans = textproc.word_spans(str(text or ""))
    if not spans:
        return []
    start = float(start_s)
    weight_of = [len(word) + 1 for word, _s, _e in spans]
    total_weight = float(sum(weight_of)) or 1.0
    duration = max(0.0, float(duration_s))
    words: list[dict[str, Any]] = []
    elapsed = 0.0
    for (word, _s, _e), weight in zip(spans, weight_of):
        if len(words) == len(spans) - 1:  # last word ends on the chunk boundary
            end = start + duration
        else:
            end = start + (elapsed + weight) / total_weight * duration
        words.append(
            {
                "t": _round(start + elapsed / total_weight * duration),
                "d": _round(max(0.0, end - (start + elapsed / total_weight * duration))),
                "w": word,
            }
        )
        elapsed += weight
    return words


# --- checkpoints ------------------------------------------------------------

#: bump when anything that shapes a chapter's audio changes outside the key inputs
CHECKPOINT_VERSION = 1


def chapter_sidecar_path(book_id, idx: int) -> Path:
    """``chapter_NNN.json``: the commit marker written after ``chapter_NNN.mp3``."""
    return config.book_audio_dir(book_id) / (CHAPTER_MP3_PATTERN.format(idx=int(idx)).rsplit(".", 1)[0] + ".json")


def _checkpoint_key(voice: str, lang: str, backend_name: str, chunk_texts: list[str]) -> str:
    bitrate = max(tts.MIN_BITRATE, int(tts.DEFAULT_BITRATE))
    payload = json.dumps(
        [CHECKPOINT_VERSION, voice, lang, backend_name, config.TTS_GAP_S, bitrate, chunk_texts],
        ensure_ascii=False,
    )
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def _load_checkpoint(book_id, idx: int, key: str) -> dict[str, Any] | None:
    """The sidecar for chapter ``idx`` when it is intact and still matches ``key``."""
    try:
        with open(str(chapter_sidecar_path(book_id, idx)), "r", encoding="utf-8") as fh:
            side = json.load(fh)
        mp3 = config.book_audio_dir(book_id) / chapter_filename(idx)
        if (
            isinstance(side, dict)
            and side.get("key") == key
            and isinstance(side.get("words"), list)
            and int(side.get("samples")) >= 0
            and int(side.get("sample_rate")) > 0
            and mp3.is_file()
            and mp3.stat().st_size > 0
        ):
            return side
    except (OSError, ValueError, TypeError):
        return None
    return None


def clear_checkpoints(book_id) -> None:
    """Forget every chapter sidecar so the next render synthesizes everything."""
    for path in config.book_audio_dir(book_id).glob("chapter_*.json"):
        path.unlink(missing_ok=True)


def chapter_sidecar(book_id, idx: int) -> dict[str, Any] | None:
    """The parsed ``chapter_NNN.json`` sidecar, or ``None`` when absent or unreadable."""
    try:
        with open(str(chapter_sidecar_path(book_id, idx)), "r", encoding="utf-8") as fh:
            data = json.load(fh)
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def planned_chapters(book_id) -> list[dict[str, Any]]:
    """Every chapter the render will publish (from ``text.json``), ready or not.

    ``text.json`` is written before any audio, so a client can list the whole
    book while it is still rendering. Each entry is ``{idx, title, start_page, blocks}``.
    """
    out = []
    for entry in load_text(book_id).get("chapters") or []:
        if isinstance(entry, dict) and isinstance(entry.get("idx"), int):
            out.append(
                {
                    "idx": entry["idx"],
                    "title": str(entry.get("title") or ""),
                    "start_page": int(entry.get("start_page") or 1),
                    "blocks": [str(b) for b in entry.get("blocks") or []],
                }
            )
    return sorted(out, key=lambda c: c["idx"])


def media_etag(path) -> str:
    """Strong ``ETag`` for a file: ``"<size hex>-<mtime_ns hex>"`` (quoted)."""
    st = os.stat(str(path))
    return '"%x-%x"' % (st.st_size, st.st_mtime_ns)


#: ``done`` chunk count when this render first synthesized a chunk (reused chapters do not count)
_render_base_done: dict[int, int] = {}


# --- rendering --------------------------------------------------------------


def render_book(book_id) -> dict[str, Any]:
    """Run the whole pipeline for ``book_id``; returns :func:`job_state`.

    Never raises: a failure is recorded on the book row (``status='error'``,
    ``error_msg``) so the polling client sees it.  Safe to call directly (tests,
    CLI); production goes through :func:`enqueue`.
    """
    try:
        return _render_book(book_id)
    except Exception as exc:  # noqa: BLE001 - the worker must never die loudly
        message = f"{type(exc).__name__}: {exc}"
        try:
            store.fail_book(book_id, message[:2000])
        except Exception:  # pragma: no cover - DB itself is broken
            pass
        traceback.print_exc()
        return job_state(book_id)


def _render_book(book_id) -> dict[str, Any]:
    book = store.get_book(book_id)
    if book is None:
        raise ValueError(f"unknown book id: {book_id!r}")

    # --- stage 1: extract + clean + chunk ---------------------------------
    store.set_book_status(book_id, "extracting")
    store.set_book_progress(book_id, 0, 0)

    source = _locate_pdf(book)
    if source is None:
        raise FileNotFoundError(
            f"no PDF on file for book {book_id}: expected it in {config.UPLOAD_DIR} "
            f"(as {os.path.basename(source_path(book_id, book.get('filename')))}) "
            f"or registered under books.filename"
        )
    chapters = extract_mod.extract(source)
    chunks = textproc.chunks(chapters)
    total_chunks = len(chunks)
    store.set_book_progress(book_id, 0, total_chunks)

    # --- stage 2: synthesize every chunk ----------------------------------
    store.set_book_status(book_id, "rendering")
    _render_started[int(book_id)] = time.time()
    backend = tts.get_backend()
    voice = str(book.get("voice") or config.voice_for(book.get("language")))
    lang = str(book.get("language") or config.PDF2AUDIO_LANG_DEFAULT)

    # A heading with no body under it (a document title, a running header, an
    # arXiv stamp) yields zero chunks. It must not become a chapter (it used to
    # render as a 0-byte MP3 and the player opened on it), so only chapters that
    # own at least one chunk are kept, and renumbered. Chunks are known up front,
    # so the final numbering is too -- which is what lets each chapter be
    # published the moment it is rendered (progressive availability).
    by_chapter: dict[int, list[dict[str, Any]]] = {}
    for chunk in chunks:
        position = int(chunk.get("chapter_idx") or 0)
        if 0 <= position < len(chapters):
            by_chapter.setdefault(position, []).append(chunk)
    kept = [(pos, chapters[pos]) for pos in sorted(by_chapter)]
    if not kept:
        raise RuntimeError(
            "nothing to read: "
            + (
                "the extractor found no body text (a scanned PDF needs OCR)"
                if str(source).lower().endswith(".pdf")
                else "this EPUB has no readable text (DRM-protected?)"
                if str(source).lower().endswith(".epub")
                else "the file has no text"
            )
        )

    out_dir = config.book_audio_dir(book_id)
    # a re-render hides stale chapter rows, but keeps chapter files and sidecars:
    # a chapter whose checkpoint still matches is reused instead of re-synthesized
    store.clear_chapters(book_id)
    for stale_name in (FULL_MP3_NAME, ALIGN_NAME, M4B_NAME):
        (out_dir / stale_name).unlink(missing_ok=True)
    _render_base_done.pop(int(book_id), None)

    # the read-along text is known before any audio exists, so the book page can
    # show it for chapters that are ready while the rest are still rendering
    _write_json(
        out_dir / "text.json",
        {
            "chapters": [
                {
                    "idx": idx,
                    "title": str(chapter.get("title") or ""),
                    "start_page": int(chapter.get("start_page") or 1),
                    "blocks": textproc.clean_blocks(chapter.get("blocks") or []),
                }
                for idx, (_pos, chapter) in enumerate(kept)
            ]
        },
    )

    sr = 0  # one sample rate for the whole book: gaps are measured in samples
    chapter_samples: list[int] = []
    align_chapters: list[dict[str, Any]] = []
    done = 0

    for idx, (position, chapter) in enumerate(kept):
        chunk_texts = [str(chunk.get("text") or "") for chunk in by_chapter[position]]
        key = _checkpoint_key(voice, lang, str(getattr(backend, "name", "")), chunk_texts)
        side = _load_checkpoint(book_id, idx, key)
        if side is not None and sr and int(side["sample_rate"]) != sr:
            side = None
        if side is not None:
            sr = sr or int(side["sample_rate"])
            words = list(side["words"])
            align_chapters.append({"idx": idx, "words": words})
            chapter_samples.append(int(side["samples"]))
            done += len(chunk_texts)
            store.set_book_progress(book_id, done, total_chunks)
            _publish_chapter(
                book_id, out_dir, idx, chapter, chapter_filename(idx), float(side["duration_s"]), words,
                align_chapters, sr, lang, voice,
            )
            print(f"[pipeline] book {book_id} chapter {idx}: reused checkpoint", flush=True)
            continue

        # about to synthesize: drop any stale sidecar first, so a crash mid-write
        # can never leave a marker pointing at a half-written mp3
        chapter_sidecar_path(book_id, idx).unlink(missing_ok=True)
        if int(book_id) not in _render_base_done:
            _render_base_done[int(book_id)] = done
            _render_started[int(book_id)] = time.time()
        items: list[dict[str, Any]] = []
        for text in chunk_texts:
            pcm, chunk_sr, tokens = _synthesize(backend, text, voice, lang)
            if not sr:
                sr = int(chunk_sr)
            elif int(chunk_sr) != sr:
                raise RuntimeError(
                    f"TTS backend changed sample rate mid-book ({sr} -> {chunk_sr})"
                )
            items.append({"text": text, "pcm": pcm, "tokens": tokens})
            done += 1
            store.set_book_progress(book_id, done, total_chunks)

        chapter_pcm = tts.concat_with_gap([item["pcm"] for item in items], sr, config.TTS_GAP_S)
        n_samples = int(len(chapter_pcm))
        duration = float(n_samples / float(sr or 1))

        # exact per-chunk offsets: chunk audio + the gaps that precede it
        gap = tts.gap_samples(sr, config.TTS_GAP_S)
        offset = 0
        words: list[dict[str, Any]] = []
        for n, item in enumerate(items):
            if n and gap:
                offset += gap
            chunk_len = len(item["pcm"])
            chunk_start = offset / float(sr or 1)
            exact = align_words_exact(
                item["text"], chunk_start, item.get("tokens") or [], duration_s=chunk_len / float(sr or 1)
            )
            if exact:
                words.extend(exact)
            else:
                words.extend(align_words(item["text"], chunk_start, chunk_len / float(sr or 1)))
            # advance past this chunk's audio, or every chunk's words land near
            # the start of the chapter and the read-along cannot track the voice
            offset += chunk_len
        align_chapters.append({"idx": idx, "words": words})

        filename = chapter_filename(idx)
        tts.write_mp3(out_dir / filename, chapter_pcm, sr)
        chapter_samples.append(n_samples)
        # nothing may keep this chapter's audio alive: book length must not grow memory
        del chapter_pcm
        for item in items:
            item["pcm"] = None
        del items

        # commit marker last: a sidecar only exists once its mp3 is fully written
        _write_json(
            chapter_sidecar_path(book_id, idx),
            {
                "key": key,
                "duration_s": duration,
                "samples": n_samples,
                "sample_rate": int(sr),
                "words": words,
                "title": str(chapter.get("title") or ""),
                "start_page": int(chapter.get("start_page") or 1),
            },
        )
        _publish_chapter(book_id, out_dir, idx, chapter, filename, duration, words, align_chapters, sr, lang, voice)

    # the book may have shrunk since an earlier render: drop chapters past the end
    for pattern in ("chapter_*.mp3", "chapter_*.json"):
        for stale in out_dir.glob(pattern):
            digits = stale.stem.rsplit("_", 1)[-1]
            if digits.isdigit() and int(digits) >= len(kept):
                stale.unlink(missing_ok=True)

    # full-book MP3: the chapter files back to back with a longer breath between
    # them. Every file shares one CBR setting and sample rate, so concatenating
    # the frames is valid and nothing is decoded or held in memory.
    _concat_full_mp3(out_dir, len(chapter_samples), sr)
    gap = tts.gap_samples(sr, config.CHAPTER_GAP_S)
    book_samples = sum(chapter_samples) + max(0, len(chapter_samples) - 1) * gap
    book_duration = float(book_samples / float(sr or 1))

    export_m4b(book_id)
    store.finish_book(book_id, book_duration)
    return job_state(book_id)


def _publish_chapter(book_id, out_dir, idx, chapter, filename, duration, words, align_chapters, sr, lang, voice):
    """Publish one chapter: align first, then the DB row (the row is what makes it visible)."""
    _write_json(
        out_dir / ALIGN_NAME,
        {
            "sample_rate": int(sr),
            "book_id": int(book_id),
            "language": lang,
            "voice": voice,
            "chapters": align_chapters,
        },
    )
    store.add_chapter(
        book_id,
        idx,
        str(chapter.get("title") or ""),
        int(chapter.get("start_page") or 1),
        filename,
        duration,
        len(words),
    )


M4B_NAME = "book.m4b"


def _m4b_enabled() -> bool:
    mode = str(getattr(config, "PDF2AUDIO_M4B", "auto")).strip().lower()
    if mode in ("0", "off", "false", "no"):
        return False
    if mode in ("1", "on", "true", "yes"):
        return True
    return shutil.which("ffmpeg") is not None


def _ffmeta_escape(text: str) -> str:
    """Escape ``= ; # \\`` and newlines for an FFMETADATA1 value."""
    out = []
    for ch in str(text or ""):
        if ch in "=;#\\":
            out.append("\\" + ch)
        elif ch == "\n":
            out.append("\\\n")
        elif ch == "\r":
            continue
        else:
            out.append(ch)
    return "".join(out)


def _probe_duration(path) -> float:
    """Duration in seconds of an audio file, read by ffprobe (not from PCM lengths)."""
    done = subprocess.run(
        ["ffprobe", "-v", "error", "-show_entries", "format=duration", "-of", "csv=p=0", str(path)],
        check=True, capture_output=True, text=True, timeout=300,
    )
    return float(done.stdout.strip())


def export_m4b(book_id) -> Path | None:
    """Build ``book.m4b`` (AAC, one chapter mark per chapter) next to ``full.mp3``.

    Chapter marks use the ffprobe duration of each ``chapter_NNN.mp3``: MP3
    encoder padding makes PCM lengths drift from what players actually decode.
    A failure is logged and returns ``None``; it never fails the book.
    """
    out_dir = config.book_audio_dir(book_id)
    target = out_dir / M4B_NAME
    target.unlink(missing_ok=True)
    if not _m4b_enabled():
        return None
    part = out_dir / (M4B_NAME + ".part")
    list_file = out_dir / "m4b_list.txt"
    meta_file = out_dir / "m4b_meta.txt"
    try:
        book = store.get_book(book_id) or {}
        rows = [r for r in store.list_chapters(book_id) if (out_dir / r["mp3_path"]).stat().st_size > 0]
        if not rows:
            return None
        lines = [";FFMETADATA1", "title=" + _ffmeta_escape(book.get("title") or ""), "artist=Readapdf",
                 "album=" + _ffmeta_escape(book.get("title") or "")]
        start_ms = 0
        for row in rows:
            length_ms = int(round(_probe_duration(out_dir / row["mp3_path"]) * 1000))
            lines += ["[CHAPTER]", "TIMEBASE=1/1000", f"START={start_ms}", f"END={start_ms + length_ms}",
                      "title=" + _ffmeta_escape(row.get("title") or f"Chapter {int(row['idx']) + 1}")]
            start_ms += length_ms
        meta_file.write_text("\n".join(lines) + "\n", encoding="utf-8")
        list_file.write_text(
            "".join("file '{}'\n".format(str(out_dir / r["mp3_path"]).replace("'", "'\\''")) for r in rows),
            encoding="utf-8",
        )
        subprocess.run(
            ["ffmpeg", "-y", "-f", "concat", "-safe", "0", "-i", str(list_file), "-i", str(meta_file),
             "-map_metadata", "1", "-map", "0:a", "-c:a", "aac", "-b:a", "64k", "-ac", "1",
             "-movflags", "+faststart", "-f", "mp4", str(part)],
            check=True, capture_output=True, timeout=3600,
        )
        os.replace(str(part), str(target))
        return target
    except Exception as exc:  # the book is already fully listenable without the m4b
        detail = getattr(exc, "stderr", b"") or b""
        if isinstance(detail, bytes):
            detail = detail.decode("utf-8", "replace")
        print(f"[pipeline] m4b export failed: {type(exc).__name__}: {exc} {str(detail)[-300:]}", flush=True)
        return None
    finally:
        for leftover in (part, list_file, meta_file):
            leftover.unlink(missing_ok=True)


def _concat_full_mp3(out_dir: Path, n_chapters: int, sr: int) -> None:
    """Stream ``chapter_NNN.mp3`` files (plus the silence between) into ``full.mp3``."""
    silence_bytes = tts.mp3_silence(sr, config.CHAPTER_GAP_S)
    target = out_dir / FULL_MP3_NAME
    part = out_dir / (FULL_MP3_NAME + ".part")
    try:
        with open(str(part), "wb") as out:
            for idx in range(n_chapters):
                if idx:
                    out.write(silence_bytes)
                with open(str(out_dir / chapter_filename(idx)), "rb") as src:
                    shutil.copyfileobj(src, out, 1024 * 1024)
        os.replace(str(part), str(target))
    finally:
        part.unlink(missing_ok=True)


def _synthesize(backend: Any, text: str, voice: str, lang: str):
    """One chunk of audio; empty text still yields a (tiny) piece.

    A backend returning ``None``/empty for real text is a hard error — silently
    dropping the chunk would shift every later word timestamp.
    """
    tokens: list[tuple[str, float, float]] = []
    synth = getattr(backend, "synthesize_with_timings", None)
    if callable(synth):
        pcm, sr, tokens = synth(text, voice, lang)
    else:  # pragma: no cover - every backend in this repo implements it
        pcm, sr = backend.synthesize(text, voice, lang)
    pcm = tts.as_mono_int16(pcm)
    return pcm, int(sr or getattr(backend, "sample_rate", tts.DUMMY_SAMPLE_RATE)), list(tokens or ())


def _pick_sample_rate(sample_rates: set[int], pieces: Iterable[Any]) -> int:
    """The rate to use for gaps and timestamps (most common, else first seen)."""
    rates = sorted({int(r) for r in sample_rates if int(r) > 0})
    if not rates:
        return tts.DUMMY_SAMPLE_RATE
    if len(rates) == 1:
        return rates[0]
    counts: dict[int, int] = {}
    for chapter_pieces in pieces or []:
        for item in chapter_pieces or []:
            rate = int(item.get("sample_rate") or 0)
            if rate > 0:
                counts[rate] = counts.get(rate, 0) + len(item["pcm"])
    return max(counts, key=lambda r: (counts[r], -rates.index(r))) if counts else rates[0]


def source_path(book_id, filename: str | None = None) -> str:
    """Where an upload should be filed so the pipeline finds it again.

    ``data/uploads/<book_id>-<sanitised name>.pdf`` — the id prefix makes the
    per-book file obvious and keeps two uploads with the same name apart.  Step
    7 (``/api/upload``) saves there; :func:`adopt_source` moves a file to that
    name once the row exists, so re-renders resolve through :func:`locate_pdf`
    without any extra bookkeeping.
    """
    stem, ext = os.path.splitext(os.path.basename(str(filename or "upload.pdf")))
    safe = _SAFE_NAME_RE.sub("_", stem).strip("._-") or "upload"
    ext = ext.lower() if ext.lower() in extract_mod.SUPPORTED_EXTS else ".pdf"
    return str(config.UPLOAD_DIR / f"{int(book_id)}-{safe}{ext}")


#: where to look for a PDF that was never filed as an upload (CLI runs, tests,
#: a row created before ``/api/upload`` had a chance to save the bytes)
_SCRATCH_DIR = Path(tempfile.gettempdir())
#: never adopt anything absurdly large
_MAX_SCAN_BYTES = 512 * 1024 * 1024
#: never scan a directory with more entries than this (a shared temp dir)
_MAX_SCAN_ENTRIES = 4000
#: only a freshly written scratch PDF counts — older ones belong to other work
_SCRATCH_MAX_AGE_S = 600.0


def _looks_like_pdf(path) -> bool:
    """A readable ``%.pdf`` file whose first bytes are ``%PDF-``."""
    try:
        p = Path(str(path))
        if p.suffix.lower() != ".pdf" or not p.is_file():
            return False
        if p.stat().st_size > _MAX_SCAN_BYTES:
            return False
        with open(str(p), "rb") as fh:
            return fh.read(5) == b"%PDF-"
    except (OSError, ValueError):
        return False


def _scratch_pdfs(base: str | None = None) -> list[Path]:
    """Recently written PDFs in the temp dir, a name match first, newest first.

    Only consulted when nothing was filed under the book's id and the row's
    filename is a bare name: a CLI or test that just wrote that exact name in
    the temp dir is the file it means. Unrelated recent PDFs are never
    adopted — a mismatched file would render the wrong book as a success.
    """
    try:
        entries = list(_SCRATCH_DIR.iterdir())
    except OSError:  # pragma: no cover - unreadable temp dir
        return []
    if len(entries) > _MAX_SCAN_ENTRIES:
        return []
    now = time.time()
    found: list[tuple[float, Path]] = []
    for entry in entries:
        if not _looks_like_pdf(entry):
            continue
        try:
            mtime = entry.stat().st_mtime
        except OSError:  # pragma: no cover - vanished between list and stat
            continue
        if now - mtime <= _SCRATCH_MAX_AGE_S:
            found.append((mtime, Path(os.path.abspath(str(entry)))))
    found.sort(key=lambda item: item[0], reverse=True)
    paths = [path for _mtime, path in found]
    if base:
        # Only a name match may be adopted. Grabbing an unrelated recent PDF
        # would render the WRONG book and report it as done (seen in the wild:
        # a test PDF left in /tmp satisfied a book whose source was missing).
        paths = [path for path in paths if path.name == base]
    return paths


def _candidate_paths(book_id, filename: str | None) -> list[str]:
    """Existing files that could be this book's PDF, best guess first."""
    ident = int(book_id)
    upload_dir = config.UPLOAD_DIR
    raw = str(filename or "").strip()
    candidates: list[Path] = []
    if raw:
        base = os.path.basename(raw)
        if os.path.isabs(raw):
            candidates.append(Path(raw))
        else:
            # a bare name from the browser lives in uploads/, an explicit
            # relative path (CLI, test) is taken as given
            candidates.append(upload_dir / base)
            candidates.append(Path.cwd() / raw)
    # the canonical filing for this book, whatever it was originally named
    try:
        if upload_dir.is_dir():
            for path in sorted(upload_dir.iterdir()):
                if path.name.startswith(f"{ident}-") and path.name.lower().endswith(extract_mod.SUPPORTED_EXTS):
                    candidates.append(path)
    except OSError:  # pragma: no cover - unreadable uploads dir
        pass
    if raw and not os.path.isabs(raw):
        # a row that carries only a bare filename (no upload filed under this
        # id yet — CLI runs, tests, or a row created before the bytes landed)
        candidates.extend(_scratch_pdfs(os.path.basename(raw)))
    return [str(p) for p in candidates]


def locate_pdf(book_id, filename: str | None = None) -> str | None:
    """Absolute path of a book's PDF, or ``None`` when nothing matches.

    Looks at the recorded ``filename`` (absolute path, path relative to the CWD,
    or a bare name inside ``data/uploads/``) and then at any ``<book_id>-*.pdf``
    already filed in ``uploads/``.  Never moves or copies anything — see
    :func:`adopt_source` for that.
    """
    for candidate in _candidate_paths(book_id, filename):
        try:
            if os.path.isfile(candidate):
                return os.path.abspath(candidate)
        except (TypeError, ValueError, OSError):  # pragma: no cover - odd filenames
            continue
    return None


def adopt_source(book_id, src_path=None) -> str | None:
    """File ``src_path`` as the book's PDF and return where it landed.

    ``src_path`` defaults to whatever :func:`locate_pdf` can already resolve.
    A file found outside ``uploads/`` (a test or CLI that handed over a path,
    or a row created with the browser's bare name while the upload sits in a
    temp dir) is **copied** into ``data/uploads/<book_id>-<name>.pdf``; a file
    already inside ``uploads/`` under another name is moved.  Copying rather
    than moving outside the data dir keeps the caller's file intact — deleting
    someone else's path as a side effect of rendering is not on.
    """
    ident = int(book_id)
    source = str(src_path) if src_path else locate_pdf(ident, _row_filename(ident))
    if not source or not os.path.isfile(source):
        return None
    source = os.path.abspath(source)
    name = os.path.basename(source)
    target = Path(source_path(ident, name[len(f"{ident}-") :] if name.startswith(f"{ident}-") else name))
    if source == str(target.resolve()):
        return source
    try:
        target.parent.mkdir(parents=True, exist_ok=True)
        try:
            os.link(source, str(target))  # cheap when both live on the data volume
        except OSError:
            if _is_upload(source):
                shutil.move(source, str(target))
            else:
                shutil.copyfile(source, str(target))
    except OSError:
        return source  # still renderable where it is
    return str(target)


def _row_filename(book_id) -> str:
    """``books.filename`` for a row, ``''`` when the row is unknown."""
    try:
        book = store.get_book(book_id)
    except Exception:  # pragma: no cover - DB unavailable
        return ""
    return str((book or {}).get("filename") or "")


def _is_upload(path) -> bool:
    """True when ``path`` sits inside ``data/uploads/``."""
    try:
        PurePath(os.path.abspath(str(path))).relative_to(config.UPLOAD_DIR)
        return True
    except (ValueError, OSError, TypeError):
        return False


def _locate_pdf(book: dict[str, Any]) -> str | None:
    """Absolute path of the uploaded PDF for a book row, ``None`` when absent.

    Resolution alone is not enough: a PDF handed to the pipeline by path (a CLI
    run, a test that registered the browser's bare filename) is adopted into
    ``uploads/`` first so later re-renders and the web UI find it the same way.
    """
    ident = int(book["id"])
    raw = str(book.get("filename") or "").strip()
    found = locate_pdf(ident, raw)
    if found is None:
        return None
    if _is_upload(found):
        # already filed; just tidy the row when it was stored under a bare name
        canonical = Path(source_path(ident, os.path.basename(found))).resolve()
        if not os.path.isfile(str(canonical)):
            adopted = adopt_source(ident, found)
            return adopted or found
        return found
    return adopt_source(ident, found) or found


def _write_json(path, payload: Any) -> None:
    """Write JSON atomically: a reader never sees a half-written file."""
    target = Path(str(path))
    tmp = target.with_suffix(target.suffix + ".tmp")
    try:
        with open(str(tmp), "w", encoding="utf-8") as fh:
            json.dump(payload, fh, ensure_ascii=False)
        os.replace(str(tmp), str(target))
    finally:
        tmp.unlink(missing_ok=True)


# --- reading the artifacts back ---------------------------------------------


def align_path(book_id):
    return config.book_audio_dir(book_id) / ALIGN_NAME


def load_align(book_id) -> dict[str, Any]:
    """``align.json`` for a book (empty-but-valid shape when missing)."""
    path = align_path(book_id)
    try:
        with open(str(path), encoding="utf-8") as fh:
            data = json.load(fh)
    except (OSError, ValueError):
        return {"sample_rate": 0, "chapters": []}
    if not isinstance(data, dict):
        return {"sample_rate": 0, "chapters": []}
    data.setdefault("chapters", [])
    return data


def load_text(book_id) -> dict[str, Any]:
    """``text.json`` — the cleaned read-along blocks per chapter."""
    path = config.book_audio_dir(book_id) / "text.json"
    try:
        with open(str(path), encoding="utf-8") as fh:
            data = json.load(fh)
    except (OSError, ValueError):
        return {"chapters": []}
    if not isinstance(data, dict):
        return {"chapters": []}
    data.setdefault("chapters", [])
    return data


# --- background worker ------------------------------------------------------


class _JobQueue:
    """Single-job-at-a-time FIFO of book ids, drained by one daemon thread."""

    def __init__(self) -> None:
        self._queue: "queue.Queue[int]" = queue.Queue()
        self._pending: set[int] = set()
        self._order: list[int] = []  # FIFO of waiting ids (not the running one)
        self._running: int | None = None
        self._lock = threading.Lock()
        self._thread: threading.Thread | None = None

    # -- producing ---------------------------------------------------------

    def put(self, book_id) -> bool:
        """Queue a job; ``False`` when that book is already waiting."""
        key = int(book_id)
        with self._lock:
            if key in self._pending:
                return False
            self._pending.add(key)
            self._order.append(key)
        self._queue.put(key)
        return True

    # -- consuming ---------------------------------------------------------

    def run_forever(self) -> None:
        while True:
            book_id = self._queue.get()
            with self._lock:
                if book_id in self._order:
                    self._order.remove(book_id)
                self._running = book_id
            try:
                render_book(book_id)
            except Exception:  # noqa: BLE001 - render_book swallows, belt & braces
                traceback.print_exc()
            finally:
                with self._lock:
                    self._running = None
                    self._pending.discard(int(book_id))
                self._queue.task_done()

    def start(self) -> threading.Thread:
        """Spawn the worker thread once (idempotent)."""
        with self._lock:
            thread = self._thread
            if thread is not None and thread.is_alive():
                return thread
            thread = threading.Thread(target=self.run_forever, name="pdf2audio-render", daemon=True)
            self._thread = thread
        thread.start()
        return thread

    @property
    def pending(self) -> set[int]:
        with self._lock:
            return set(self._pending)

    def snapshot(self) -> dict[str, Any]:
        """``{"running": id | None, "waiting": [ids in FIFO order]}``."""
        with self._lock:
            return {"running": self._running, "waiting": list(self._order)}


_jobs = _JobQueue()


def enqueue(book_id) -> dict[str, Any]:
    """Queue ``book_id`` for rendering (starts the worker on first use)."""
    book = store.get_book(book_id)
    if book is None:
        raise ValueError(f"unknown book id: {book_id!r}")
    # Always mark it queued, including a retry of a failed book: the row must
    # reflect the queue the moment the request lands. Leaving 'error' in place
    # meant pressing Retry changed nothing visible until the worker happened to
    # reach it, which with a single-job queue can be a long time.
    store.set_book_status(book_id, "queued")
    store.set_book_progress(book_id, 0, int(book.get("total_chunks") or 0))
    _jobs.start()
    _jobs.put(book_id)
    return job_state(book_id)


def queue_snapshot() -> dict[str, Any]:
    """Who is rendering and who waits, tolerating a stubbed queue (tests)."""
    snap = getattr(_jobs, "snapshot", None)
    if callable(snap):
        return snap()
    return {"running": None, "waiting": sorted(_jobs.pending)}


def queue_summary() -> dict[str, Any]:
    """``snapshot`` plus the running book's ETA (for ``GET /api/queue``)."""
    snap = queue_snapshot()
    eta = None
    if snap["running"] is not None:
        eta = job_state(snap["running"]).get("eta_s")
    return {"running": snap["running"], "waiting": snap["waiting"], "running_eta_s": eta}


def worker() -> None:
    """Drain the queue in the calling thread (used by tests/embedded runs)."""
    _jobs.run_forever()


def start_worker() -> threading.Thread:
    """Start the background render thread if it is not already running."""
    reconcile_on_start()
    return _jobs.start()


#: ``reconcile_on_start`` is only correct before this process renders anything:
#: once the worker is running, ``extracting``/``rendering`` rows are its own live
#: work and failing them would kill a healthy render. Hence once-per-process.
_reconciled = False

#: how many times a render interrupted by a restart is resumed automatically
MAX_AUTO_RESUMES = 2


def reconcile_on_start(force: bool = False) -> dict[str, list[int]]:
    """Repair rows a previous process left mid-flight. Returns what it touched.

    The worker thread does not survive a restart, so anything parked in
    ``extracting``/``rendering`` is orphaned: without this it would show a
    progress bar that never moves and a UI with no way out (the book is not in
    ``error``, so nothing offers a retry). Books still ``queued`` were never
    started, so they go back on the queue.

    Runs at most once per process (``force=True`` for tests): a second call after
    the worker started would see its own live rows and mark them interrupted.
    """
    global _reconciled
    if _reconciled and not force:
        return {"failed": [], "requeued": []}
    _reconciled = True

    failed: list[int] = []
    for book in store.stuck_books():
        book_id = int(book["id"])
        if int(book.get("resume_count") or 0) < MAX_AUTO_RESUMES:
            # finished chapters are checkpointed, so a requeue only renders the rest
            count = store.requeue_interrupted(book_id)
            print(f"[pipeline] book {book_id}: interrupted render requeued (resume {count})", flush=True)
            continue
        message = (
            "interrupted by a restart while rendering — press Retry to render it again"
        )
        store.fail_book(book_id, message)
        failed.append(book_id)

    requeued: list[int] = []
    for book in store.queued_books():
        book_id = int(book["id"])
        _jobs.start()
        _jobs.put(book_id)
        requeued.append(book_id)

    if failed or requeued:
        print(f"[pipeline] startup reconcile: failed={failed} requeued={requeued}", flush=True)
    return {"failed": failed, "requeued": requeued}


#: wall-clock start of each book's synthesis stage (feeds the ETA in job_state)
_render_started: dict[int, float] = {}


def _eta_s(book_id: int, done: int, total: int) -> float | None:
    """Seconds left, from the measured pace of this very render (None if unknown).

    Chunks reused from a checkpoint finish instantly, so the pace only counts the
    chunks synthesized since ``_render_base_done``.
    """
    started = _render_started.get(int(book_id))
    base = _render_base_done.get(int(book_id))
    if not started or base is None or done - base < 2 or total <= done:
        return None
    return round((time.time() - started) / (done - base) * (total - done), 1)


def job_state(book_id) -> dict[str, Any]:
    """Polling payload for ``/api/jobs/<id>``.

    ``stage`` is a coarse 0..1 progress fraction (chunk-based while rendering);
    ``queued`` tells the client whether the worker has reached the job yet.
    """
    book = store.get_book(book_id)
    if book is None:
        return {
            "id": int(book_id) if str(book_id).isdigit() else book_id,
            "status": "error",
            "stage": "",
            "total_chunks": 0,
            "done_chunks": 0,
            "progress": 0.0,
            "duration_s": 0.0,
            "chapters": 0,
            "error_msg": f"unknown book id: {book_id!r}",
            "queued": False,
        }
    total = int(book.get("total_chunks") or 0)
    done = int(book.get("done_chunks") or 0)
    status = str(book.get("status") or "queued")
    snap = queue_snapshot()
    ident = int(book["id"])
    if snap["running"] == ident:
        queue_position: int | None = 0
    elif ident in snap["waiting"]:
        queue_position = snap["waiting"].index(ident) + 1
    else:
        queue_position = None
    if status == "done":
        progress = 1.0
    elif status in ("queued", "extracting"):
        progress = 0.0
    elif status == "error":
        progress = 0.0
    else:  # rendering
        progress = min(0.99, done / total) if total else 0.05
    return {
        "id": book["id"],
        "title": book.get("title") or "",
        "status": status,
        "stage": status,
        "total_chunks": total,
        "done_chunks": done,
        "progress": round(progress, 4),
        "duration_s": float(book.get("duration_s") or 0.0),
        "chapters": len(store.list_chapters(book_id)),
        "error_msg": book.get("error_msg"),
        "queued": int(book["id"]) in _jobs.pending,
        "queue_position": queue_position,
        "queue_length": len(snap["waiting"]),
        "eta_s": _eta_s(book["id"], done, total) if status == "rendering" else None,
    }
