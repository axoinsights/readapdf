# SPDX-License-Identifier: AGPL-3.0-or-later
"""Environment-driven configuration for readapdf.

All paths are absolute ``pathlib.Path`` objects and every data directory is
created on import, so importing this module is the only setup a caller needs.

An optional send-back plugin (see docs/PLUGINS.md) reads its own settings; this
file only holds the public base URL it may use for absolute links.
"""

from __future__ import annotations

import os
from pathlib import Path

# --- project root -----------------------------------------------------------

BASE_DIR = Path(__file__).resolve().parent


def _env_int(name: str, default: int) -> int:
    raw = os.environ.get(name, "")
    try:
        return int(str(raw).strip())
    except (TypeError, ValueError):
        return default


def _env_str(name: str, default: str) -> str:
    raw = os.environ.get(name)
    if raw is None:
        return default
    raw = raw.strip()
    return raw if raw else default


def _env_path(name: str, default: str) -> Path:
    """Resolve an env var to an absolute Path (relative values hang off BASE_DIR)."""
    raw = _env_str(name, default)
    p = Path(raw).expanduser()
    if not p.is_absolute():
        p = BASE_DIR / p
    return p.resolve()


# --- core settings ----------------------------------------------------------

VERSION = "0.1.0"  # release version, shown in the page footer and /api/v1/health

PDF2AUDIO_PORT = _env_int("PDF2AUDIO_PORT", 5062)
PDF2AUDIO_HOST = _env_str("PDF2AUDIO_HOST", "127.0.0.1")
PDF2AUDIO_DATA = _env_str("PDF2AUDIO_DATA", "data")
PDF2AUDIO_TTS = _env_str("PDF2AUDIO_TTS", "dummy").lower()  # dummy | kokoro | remote
PDF2AUDIO_LANG_DEFAULT = _env_str("PDF2AUDIO_LANG_DEFAULT", "en").lower()
# Rendering is CPU-bound and happily takes every core. On a shared host that
# is rude, so the worker can be capped.
PDF2AUDIO_TORCH_THREADS = _env_int("PDF2AUDIO_TORCH_THREADS", 0)

# --- Kokoro / TTS -----------------------------------------------------------

KOKORO_DEVICE = _env_str("KOKORO_DEVICE", "cpu")  # cpu | cuda (the worker box)
# PDF2AUDIO_TTS=remote: synthesis happens on another machine (tts_worker.py)
PDF2AUDIO_TTS_URL = _env_str("PDF2AUDIO_TTS_URL", "")
PDF2AUDIO_TTS_TOKEN = _env_str("PDF2AUDIO_TTS_TOKEN", "")
PDF2AUDIO_TTS_TIMEOUT = _env_int("PDF2AUDIO_TTS_TIMEOUT", 180)
#: total seconds a remote TTS call keeps retrying (worker reboot, GPU busy) before the book fails
PDF2AUDIO_TTS_RETRY_S = _env_int("PDF2AUDIO_TTS_RETRY_S", 300)
# PDF2AUDIO_TTS=openai: any OpenAI-compatible /v1/audio/speech server (Kokoro-FastAPI, OpenAI, ...)
PDF2AUDIO_OPENAI_TTS_URL = _env_str("PDF2AUDIO_OPENAI_TTS_URL", "")  # base, e.g. http://host:8880/v1
PDF2AUDIO_OPENAI_TTS_KEY = _env_str("PDF2AUDIO_OPENAI_TTS_KEY", "")
PDF2AUDIO_OPENAI_TTS_MODEL = _env_str("PDF2AUDIO_OPENAI_TTS_MODEL", "kokoro")
PDF2AUDIO_OPENAI_TTS_VOICE = _env_str("PDF2AUDIO_OPENAI_TTS_VOICE", "")  # overrides the book voice when set
PDF2AUDIO_OPENAI_TTS_SR = _env_int("PDF2AUDIO_OPENAI_TTS_SR", 24000)
# Auth: a set token guards every route except /api/v1/health, /login and static files. With the token unset,
# auth.ensure_token() decides at startup: PDF2AUDIO_AUTH=auto (default) generates a token file on a non-loopback
# bind, on forces one, off disables auth explicitly.
PDF2AUDIO_API_TOKEN = _env_str("PDF2AUDIO_API_TOKEN", "")
PDF2AUDIO_AUTH = _env_str("PDF2AUDIO_AUTH", "auto").lower()  # auto | on | off
PDF2AUDIO_SECRET_KEY = _env_str("PDF2AUDIO_SECRET_KEY", "")  # session cookie key (default: derived from the token)
# CORS: comma-separated exact origins allowed to call /api/v1 from a browser. Empty (default) sends no CORS headers.
PDF2AUDIO_MAX_UPLOAD_MB = max(1, _env_int("PDF2AUDIO_MAX_UPLOAD_MB", 200))  # upload size cap
PDF2AUDIO_CORS_ORIGINS = _env_str("PDF2AUDIO_CORS_ORIGINS", "")
KOKORO_MODEL = _env_str("KOKORO_MODEL", "kokoro-v1.0")
# Kokoro's decoder emits 24 kHz (kokoro/istftnet.py: sampling_rate=24000).
# Writing its PCM as anything else plays back at the wrong speed AND pitch.
KOKORO_SAMPLE_RATE = _env_int("KOKORO_SAMPLE_RATE", 24000)
#: chaptered M4B audiobook export: auto (when ffmpeg exists) | 1 | 0
PDF2AUDIO_M4B = _env_str("PDF2AUDIO_M4B", "auto").strip().lower()
TTS_GAP_S = 0.4  # silence between chunks inside a chapter
CHAPTER_GAP_S = 0.8  # silence between chapters inside the full-book MP3
MP3_BITRATE = 96

# Voices per language (spec: EN af_heart, ES ef_dora).
VOICES = {
    "en": "af_heart",
    "es": "ef_dora",
}
LANGUAGES = tuple(VOICES.keys())


def _voice_entries(ids: str, regions: dict[str, str]) -> list[dict[str, str]]:
    """``{"id", "label"}`` rows from ids such as ``af_heart`` (checked against Kokoro-82M's voices/)."""
    out = []
    for vid in ids.split():
        prefix, _, name = vid.partition("_")
        gender = "female" if prefix[1] == "f" else "male"
        out.append({"id": vid, "label": f"{name.capitalize()} ({regions[prefix[0]]}, {gender})"})
    return out


#: voices the picker offers (ids confirmed against hexgrad/Kokoro-82M ``voices/``)
VOICE_CATALOG = {
    "en": _voice_entries(
        "af_heart af_alloy af_aoede af_bella af_jessica af_kore af_nicole af_nova af_river af_sarah af_sky "
        "am_adam am_echo am_eric am_fenrir am_liam am_michael am_onyx am_puck am_santa "
        "bf_alice bf_emma bf_isabella bf_lily bm_daniel bm_fable bm_george bm_lewis",
        {"a": "US", "b": "UK"},
    ),
    "es": _voice_entries("ef_dora em_alex em_santa", {"e": "Spanish"}),
}


def is_valid_voice(language: str | None, voice: str | None) -> bool:
    """True when ``voice`` is in the catalog for ``language``."""
    lang = (language or PDF2AUDIO_LANG_DEFAULT).strip().lower()[:2]
    return any(entry["id"] == voice for entry in VOICE_CATALOG.get(lang, []))


def voice_for(language: str | None) -> str:
    """Map a language code to its default voice; falls back to the default lang."""
    lang = (language or PDF2AUDIO_LANG_DEFAULT).strip().lower()[:2]
    return VOICES.get(lang, VOICES[PDF2AUDIO_LANG_DEFAULT])


# --- chunking / extraction heuristics ---------------------------------------

CHUNK_MIN_SENTENCES = 2
CHUNK_MAX_SENTENCES = 4
CHUNK_MAX_CHARS = 600
#: no single sentence may exceed this (Kokoro truncates long non-English phoneme strings)
SENTENCE_MAX_CHARS = 280
FALLBACK_PAGES_PER_CHAPTER = 20
HEADING_SIZE_DELTA = 1.5  # pt above modal body size to count as a heading
HEADING_MAX_CHARS = 80

# --- optional send-back plugin settings -------------------------------------

#: Base URL used for absolute links (for example by a send-back plugin).
PDF2AUDIO_SOURCE_URL = _env_str("PDF2AUDIO_SOURCE_URL", "https://github.com/axoinsights/readapdf")  # AGPL source offer link
PDF2AUDIO_PUBLIC_URL = _env_str("PDF2AUDIO_PUBLIC_URL", f"http://127.0.0.1:{PDF2AUDIO_PORT}")

# --- derived paths ----------------------------------------------------------

DATA_DIR = _env_path("PDF2AUDIO_DATA", PDF2AUDIO_DATA)
TOKEN_FILE = DATA_DIR / "api_token"  # generated sign-in token (mode 0600), see auth.ensure_token
UPLOAD_DIR = DATA_DIR / "uploads"
AUDIO_DIR = DATA_DIR / "audio"
DB_PATH = DATA_DIR / "pdf2audio.db"


def ensure_dirs() -> None:
    """Create the data tree. Idempotent; safe to call at any time."""
    for d in (DATA_DIR, UPLOAD_DIR, AUDIO_DIR):
        d.mkdir(parents=True, exist_ok=True)


def book_audio_dir(book_id) -> Path:
    """``data/audio/<book_id>/`` (created on demand)."""
    d = AUDIO_DIR / str(book_id)
    d.mkdir(parents=True, exist_ok=True)
    return d


ensure_dirs()
