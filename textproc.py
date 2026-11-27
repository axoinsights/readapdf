# SPDX-License-Identifier: AGPL-3.0-or-later
"""Text cleaning, sentence splitting, chunking and word spans for pdf2audio.

Public API::

    clean_blocks(blocks: Iterable[str]) -> [str, ...]      # de-hyphenated paragraphs
    sentences(text: str) -> [str, ...]                     # split on . ! ? … keeping terminators
    chunks(chapters) -> [{"chapter_idx": int, "text": str}, ...]   # 2-4 sentences per chunk
    word_spans(text) -> [(word, char_start, char_end), ...]        # read-along offsets

``chapters`` are the dicts :mod:`extract` produces
(``{"title", "start_page", "blocks": [str, ...]}``).

The output of :func:`chunks` is what the TTS backend is asked to speak, one
chunk at a time; :func:`word_spans` maps each spoken word back onto character
offsets inside that chunk so the aligner can produce per-word timings and the
read-along view can wrap exactly the same substrings in ``<span class="word">``.

No external dependencies (regex only), and nothing here imports pymupdf, kokoro
or Flask — this module is pure text and trivially unit-testable.
"""

from __future__ import annotations

import re
import unicodedata
from typing import Any, Iterable, Sequence

import config

# --- tuning knobs ----------------------------------------------------------

MIN_BLOCK_CHARS = 2  # blocks shorter than this are noise
CHUNK_MIN_SENTENCES = int(config.CHUNK_MIN_SENTENCES)
CHUNK_MAX_SENTENCES = int(config.CHUNK_MAX_SENTENCES)
CHUNK_MAX_CHARS = int(config.CHUNK_MAX_CHARS)

#: terminators that end a sentence (``…`` included, ``.!?`` and Spanish opens)
TERMINATORS = ".!?\u2026"
OPEN_TERMINATORS = "\u00a1\u00bf"  # ¡ ¿ — Spanish clauses open with these
#: characters that may trail a terminator (closing quotes, brackets, more terminators)
TAILERS = "\"'”’»“”)]}"

_WS_RE = re.compile(r"[ \t\f\r\v\u00a0\u2000-\u200b\ufeff]+")
_LINEBREAK_RE = re.compile(r"\s*\n\s*")
_HYPHEN_BREAK_RE = re.compile(r"(\w)-(\s*\n\s*)(\w)")
_SOFT_HYPHEN_RE = re.compile("\u00ad")

#: terminator (+ optional trailing quotes/brackets) followed by whitespace.
#: Splitting on this yields candidate sentence starts; :func:`sentences` then
#: glues the false positives (abbreviations, decimals, initials) back together.
_BOUNDARY_RE = re.compile(
    r"([{}][{}]*)\s+".format(re.escape(TERMINATORS), re.escape(TAILERS))
)

#: abbreviations that never end a sentence (lower-cased, without the dot).
#: EN + ES titles and the latinisms that litter academic PDFs.
_ABBREVIATIONS = {
    # titles / honorifics
    "sr", "sra", "srta", "dña", "dr", "dra", "ing", "lic", "prof", "profa",
    "mc", "mr", "mrs", "ms", "miss", "st", "jr", "rev", "gen", "col", "capt",
    "lt", "maj", "sgt", "hon", "fr", "gral", "ud", "uds", "uu",
    # latinisms / connectors
    "vs", "vrs", "etc", "cf", "eg", "ie", "al", "ca", "et", "ibid", "op",
    "loc", "circa", "sensu", "ssp", "passim",
    # bibliographic / numeric
    "approx", "dept", "est", "fig", "fn", "pp", "p", "pl", "vol", "vols",
    "nos", "no", "num", "ed", "eds", "trans", "repr", "ref", "refs", "cap",
    "ch", "sec", "par", "art", "págs", "ss", "sig", "l", "c",
    # corporate suffixes
    "inc", "ltd", "co", "corp", "cía", "sa",
}


# --- small helpers ---------------------------------------------------------


def normalize(text: str) -> str:
    """NFC-normalise text so accented words keep single code points."""
    return unicodedata.normalize("NFC", text if text is not None else "")


def collapse_ws(text: str) -> str:
    """Collapse runs of whitespace (and neutralise non-breaking spaces)."""
    return _WS_RE.sub(" ", normalize(text)).strip()


def dehyphenate(text: str) -> str:
    """Join soft line breaks, gluing ``word-\\n`` back into ``word``.

    A hyphen at the end of a line is a justification artefact in ~all body text
    (``inves-\\ntigation`` -> ``investigation``).  Intra-line hyphens
    (``co-operate``, ``well-known``) are left alone.
    """
    text = _SOFT_HYPHEN_RE.sub("", normalize(text))
    text = _HYPHEN_BREAK_RE.sub(r"\1\3", text)
    return collapse_ws(_LINEBREAK_RE.sub(" ", text))


def _is_abbreviation(tokens: list[str], abbrevs: frozenset[str]) -> bool:
    """True for a single token that is an abbreviation (``Dr.``, ``etc.``)."""
    for token in tokens:
        stem = token.strip("'’\"”’()[]«».,;:").lower()
        if stem and token.rstrip().endswith(".") and stem in abbrevs:
            return True
    return False


def _looks_numeric_terminator(prev_token: str) -> bool:
    """``3.14`` / ``p. 12`` style: digits hugging the period do not split."""
    t = prev_token.strip()
    if len(t) < 2 or not t.endswith("."):
        return False
    body = t[:-1]
    return bool(body) and (body[-1].isdigit() or body[0].isdigit())


# --- blocks ----------------------------------------------------------------


def clean_blocks(blocks: Iterable[str]) -> list[str]:
    """De-hyphenate + collapse every block, dropping the empty/short ones.

    Lines inside a block are joined (PDF line breaks are layout, not prose),
    soft hyphens disappear and ``word-\\n`` is glued back to ``word``.
    """
    out: list[str] = []
    for raw in blocks or []:
        text = dehyphenate(str(raw))
        if len(text) < MIN_BLOCK_CHARS:
            continue
        out.append(text)
    return out


# --- sentences -------------------------------------------------------------


def _abbrev_set(extra: Iterable[str] | None) -> frozenset[str]:
    base = set(_ABBREVIATIONS)
    if extra:
        base.update(str(a).strip(".").lower() for a in extra)
    return frozenset(base)


def sentences(text: str, abbreviations: Iterable[str] | None = None) -> list[str]:
    """Split ``text`` into sentences, keeping terminators.

    Regex-only (no external deps).  Known titles and common abbreviations
    (``Sr. Sra. Dr. Mr. Ms. vs. etc.`` …) never open a new sentence, decimals
    and lone initials survive, and a fragment that does not end in a terminator
    is merged back into the previous sentence so nothing is ever split mid-run.
    """
    text = dehyphenate(text)
    if not text:
        return []
    abbrevs = _abbrev_set(abbreviations)

    parts = _split_text(text)
    merged: list[str] = []
    for part in parts:
        part = collapse_ws(part)
        if not merged:
            merged.append(part)
            continue
        prev = merged[-1]
        prev_token = prev.rsplit(" ", 1)[-1] if " " in prev else prev
        glue = (
            _is_abbreviation([prev_token], abbrevs)
            or _looks_numeric_terminator(prev_token)
            or _is_initial(prev_token)
            or not ends_sentence(prev)
        )
        if glue:
            merged[-1] = collapse_ws(f"{prev} {part}")
        else:
            merged.append(part)
    return [m for m in (collapse_ws(s) for s in merged) if m]


def _split_text(text: str) -> list[str]:
    """Cut ``text`` after every terminator that is followed by whitespace."""
    parts: list[str] = []
    rest = text
    while True:
        match = _BOUNDARY_RE.search(rest)
        if not match:
            tail = collapse_ws(rest)
            if tail:
                parts.append(tail)
            return parts
        head = collapse_ws(rest[: match.end()])
        if head:
            parts.append(head)
        rest = rest[match.end() :]


def _is_initial(token: str) -> bool:
    """``J.`` / ``Z.`` — a single letter plus a period."""
    t = token.strip()
    return len(t) == 2 and t.endswith(".") and t[0].isalpha()


def ends_sentence(text: str) -> bool:
    """True when ``text`` already ends with a sentence terminator (+ tailers)."""
    t = collapse_ws(text)
    if not t:
        return False
    idx = len(t) - 1
    while idx >= 0 and t[idx] in TAILERS:
        idx -= 1
    return idx >= 0 and t[idx] in TERMINATORS


# --- chunks ----------------------------------------------------------------

_SOFT_BREAKS = ";:,\u2014\u2013"


def split_long_sentence(s: str, limit: int = config.SENTENCE_MAX_CHARS) -> list[str]:
    """Cut ``s`` into pieces of at most ``limit`` chars, preferring clause breaks.

    Order of preference: after one of ``; : , — –`` followed by a space, else at
    the last space, else a hard cut.  No word is lost: the pieces joined with a
    space give back the same words.
    """
    rest = str(s or "").strip()
    pieces: list[str] = []
    while len(rest) > limit:
        cut = -1
        for i in range(min(limit, len(rest) - 1), 0, -1):
            if rest[i - 1] in _SOFT_BREAKS and rest[i] == " ":
                cut = i
                break
        if cut < 0:
            cut = rest.rfind(" ", 1, limit + 1)
        if cut <= 0:
            cut = limit
        piece = rest[:cut].strip()
        if piece:
            pieces.append(piece)
        rest = rest[cut:].strip()
    if rest:
        pieces.append(rest)
    return pieces



def chunks(chapters: Iterable[dict[str, Any]]) -> list[dict[str, Any]]:
    """Flatten chapters into ordered TTS-sized chunks.

    ``{"chapter_idx": int, "text": str}`` with :data:`CHUNK_MIN_SENTENCES`…
    :data:`CHUNK_MAX_SENTENCES` sentences each.  A chunk is closed early when
    the next sentence would push it past :data:`CHUNK_MAX_CHARS`, and a sentence
    is only split when it exceeds :data:`config.SENTENCE_MAX_CHARS` (see
    :func:`split_long_sentence`), so every chunk stays under the worker's cap.
    """
    out: list[dict[str, Any]] = []
    for chapter_idx, chapter in enumerate(chapters or []):
        blocks = clean_blocks(chapter.get("blocks") or []) if isinstance(chapter, dict) else clean_blocks(chapter or [])
        text = " ".join(blocks).strip()
        if not text:
            continue
        current: list[str] = []
        current_len = 0
        pieces = [piece for sentence in sentences(text) for piece in split_long_sentence(sentence)]
        for sentence in pieces:
            extra = len(sentence) + (1 if current else 0)
            full = len(current) >= CHUNK_MAX_SENTENCES
            too_long = current and current_len + extra > CHUNK_MAX_CHARS
            if full or too_long:
                out.append({"chapter_idx": chapter_idx, "text": " ".join(current)})
                current, current_len = [], 0
                extra = len(sentence)
            current.append(sentence)
            current_len += extra
        if current:
            out.append({"chapter_idx": chapter_idx, "text": " ".join(current)})
    return out


def chunk_word_counts(chunks_iter: Iterable[dict[str, Any]]) -> list[int]:
    """Words per chunk (same tokenisation the aligner uses)."""
    return [len(word_spans(str(c.get("text", "")))) for c in chunks_iter or []]


# --- word spans ------------------------------------------------------------

#: extra whitespace-like characters (a *set*: the old string literal held a literal "-" and so
#: split hyphenated words in the aligner while the page kept them whole)
_WS_CHARS = frozenset(" \t\f\r\v\u00a0\u3000\ufeff") | {chr(c) for c in range(0x2000, 0x200C)}


def _is_word_char(ch: str) -> bool:
    """Word characters are anything but whitespace (punctuation rides along)."""
    return not (ch.isspace() or ch in _WS_CHARS)


def word_spans(text: str) -> list[tuple[str, int, int]]:
    """``(word, char_start, char_end)`` for every whitespace-delimited word.

    ``char_end`` is exclusive and indices are Python string offsets, so
    ``text[start:end] == word`` holds for every span — exactly what the
    read-along template needs to wrap each word in its own ``<span>`` and what
    the aligner uses to spread a chunk's duration over its words.
    """
    text = normalize(text)
    spans: list[tuple[str, int, int]] = []
    start = None
    for i, ch in enumerate(text):
        if _is_word_char(ch):
            if start is None:
                start = i
        elif start is not None:
            spans.append((text[start:i], start, i))
            start = None
    if start is not None:
        spans.append((text[start:], start, len(text)))
    return spans


def join_spans(text: str, spans: Iterable[tuple[str, int, int]] | None = None) -> list[dict[str, Any]]:
    """Word dicts (``{"w", "i", "start", "end"}``) for the read-along view."""
    spans = word_spans(text) if spans is None else spans
    return [{"w": w, "i": n, "start": s, "end": e} for n, (w, s, e) in enumerate(spans)]


def _align_key(word: str) -> str:
    """Comparison key for matching a rendered token to a source word."""
    return "".join(ch for ch in word.lower() if ch.isalnum())


def align_word_timings(
    words: Sequence[str],
    tokens: Sequence[tuple[str, float, float]],
) -> list[tuple[float, float] | None]:
    """Map predicted speech tokens onto ``words``; ``None`` where hopeless.

    Kokoro predicts a duration per phoneme and the pipeline turns those into
    ``start_ts``/``end_ts`` per word token (see ``join_timestamps``), so the real
    timing is available instead of guessed. The two lists are not identical
    though — the tokenizer may emit punctuation-only or split tokens — so this
    walks both in order, allowing a token to be skipped, and matches on a
    lowercase alphanumeric key (``"mundo,"`` == ``"mundo"``).

    Returns one ``(start_s, end_s)`` per input word, relative to the chunk.
    Callers interpolate the ``None`` gaps.
    """
    keys = [_align_key(str(word)) for word in words]
    tok_keys = [_align_key(str(token[0])) for token in tokens]

    out: list[tuple[float, float] | None] = [None] * len(words)
    ti = 0
    for wi, key in enumerate(keys):
        if not key:  # a bare punctuation span: leave it for interpolation
            continue
        hit = _match_token(key, tok_keys, tokens, ti, min(len(tokens), ti + 3))
        if hit is None:
            hit = _resync(keys, wi, tok_keys, tokens, ti)
        if hit is None:
            continue
        out[wi] = (hit[0], hit[1])
        ti = hit[2]
    return out


def _match_token(
    key: str,
    tok_keys: Sequence[str],
    tokens: Sequence[tuple[str, float, float]],
    lo: int,
    hi: int,
) -> tuple[float, float, int] | None:
    """Match ``key`` against tokens starting in ``[lo, hi)``: one token, else 2-5 joined.

    Returns ``(start, end, next_token_index)``.
    """
    for tj in range(lo, hi):
        if tok_keys[tj] == key:
            return (float(tokens[tj][1]), float(tokens[tj][2]), tj + 1)
    for tj in range(lo, hi):
        if not tok_keys[tj] or not key.startswith(tok_keys[tj]):
            continue
        joined = tok_keys[tj]
        for k in range(1, 5):
            if tj + k >= len(tokens):
                break
            joined += tok_keys[tj + k]
            if joined == key:
                return (float(tokens[tj][1]), float(tokens[tj + k][2]), tj + k + 1)
            if not key.startswith(joined):
                break
    return None


def _resync(
    keys: Sequence[str],
    wi: int,
    tok_keys: Sequence[str],
    tokens: Sequence[tuple[str, float, float]],
    ti: int,
) -> tuple[float, float, int] | None:
    """Look up to 12 tokens ahead for ``keys[wi]`` and demand a two-word anchor.

    The hit only counts when the next non-empty word key also matches one of the
    two tokens after it, so a common word ("the") cannot cause a false resync.
    """
    following = next((k for k in keys[wi + 1:] if k), "")
    if not following:
        return None
    for tj in range(ti, min(len(tokens), ti + 12)):
        if tok_keys[tj] != keys[wi]:
            continue
        if any(following == tok_keys[tn] for tn in range(tj + 1, min(len(tokens), tj + 3))):
            return (float(tokens[tj][1]), float(tokens[tj][2]), tj + 1)
    return None
