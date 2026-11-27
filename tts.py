# SPDX-License-Identifier: AGPL-3.0-or-later
"""TTS backend seam for pdf2audio.

Public API::

    TTSBackend                      # ABC: synthesize(text, voice, lang) -> (pcm, sr)
    DummyTTS()                      # deterministic sine PCM, numpy only (tests/CI)
    KokoroTTS()                     # Kokoro-82M on CPU; ``import kokoro`` happens in __init__
    get_backend(name=None)          # factory, reads ``config.PDF2AUDIO_TTS``

    pcm_to_mp3(pcm, sr, bitrate=96) -> bytes      # mono int16 -> MP3 (lameenc)
    concat_with_gap([pcm, ...], sr, gap_s=0.4)    # stitch chunks with silence
    silence(sr, seconds) -> pcm                   # int16 zeros

Testing rule: nothing at module import time may pull in ``kokoro`` or
``soundfile`` — only flask, pymupdf, lameenc, numpy and pytest are guaranteed
in CI.  That is why :class:`KokoroTTS` imports its heavy deps inside
:meth:`KokoroTTS.__init__` and why MP3 encoding uses ``lameenc`` (pure pip)
rather than the optional ``soundfile``.

PCM convention everywhere in this project: **1-D mono ``numpy.int16``** arrays
paired with their integer sample rate.  Word timings downstream are derived
from PCM lengths (``len(pcm) / sample_rate``), so backends must return real
samples and never pad with trailing silence beyond what they intend to be
heard.
"""

from __future__ import annotations

import functools
import math
import os
import threading
from abc import ABC, abstractmethod
from typing import Any, Iterable, Sequence

import numpy as np

import config

# --- defaults ---------------------------------------------------------------

DUMMY_SAMPLE_RATE = 22050  # DummyTTS's own rate (NOT Kokoro's: that is 24 kHz)
DUMMY_SECONDS_PER_CHAR = 0.02
DUMMY_AMPLITUDE = 0.30  # fraction of full scale (keeps headroom for gaps)
DEFAULT_BITRATE = int(getattr(config, "MP3_BITRATE", 96))
DEFAULT_GAP_S = float(getattr(config, "TTS_GAP_S", 0.4))

#: voice-prefix -> Kokoro sstype (lang code used by the phonemiser)
_LANG_ALIASES = {
    "en": "a",
    "en-us": "a",
    "american": "a",
    "british": "b",
    "en-gb": "b",
    "es": "e",
    "es-mx": "e",
    "spanish": "e",
    "fr": "f",
    "hi": "h",
    "it": "i",
    "ja": "j",
    "pt": "p",
    "zh": "z",
}

_backend_cache: dict[str, "TTSBackend"] = {}
_lock = threading.Lock()


# --- helpers ----------------------------------------------------------------


def as_mono_int16(pcm: Any) -> np.ndarray:
    """Coerce anything PCM-ish into a contiguous 1-D ``int16`` array.

    Accepts float samples in ``[-1, 1]`` (scaled), Python buffers and stereo
    arrays (downmixed by averaging channels).
    """
    arr = np.asarray(pcm)
    if arr.ndim == 0:
        return np.zeros(0, dtype=np.int16)
    if arr.ndim > 1:  # (frames, channels) or (channels, frames) -> mono first
        arr = arr.mean(axis=1) if arr.shape[1] <= arr.shape[0] else arr.mean(axis=0)
    if np.issubdtype(arr.dtype, np.integer):
        return np.ascontiguousarray(arr, dtype=np.int16).reshape(-1)
    arr = np.asarray(arr, dtype=np.float32).reshape(-1)
    if arr.size == 0:
        return np.zeros(0, dtype=np.int16)
    arr = np.clip(arr, -1.0, 1.0)
    return (arr * 32767.0).astype(np.int16)


def pcm_to_float(pcm: Any) -> np.ndarray:
    """``int16`` PCM as ``float32`` in ``[-1, 1]``."""
    return as_mono_int16(pcm).astype(np.float32) / 32767.0


def duration_s(pcm: Any, sample_rate: int) -> float:
    """Seconds of audio in ``pcm`` (the quantity the aligner works in)."""
    sr = int(sample_rate) or 1
    return len(as_mono_int16(pcm)) / float(sr)


def gap_samples(sample_rate: int, gap_s: float) -> int:
    """Sample count for a gap — the *same* truncation ``int(gap_s * sr)`` that
    callers (and tests) use when they compute expected lengths by hand."""
    return max(0, int(float(gap_s) * int(sample_rate)))


def silence(sample_rate: int, seconds: float) -> np.ndarray:
    """``seconds`` of int16 silence at ``sample_rate``."""
    return np.zeros(gap_samples(sample_rate, seconds), dtype=np.int16)


@functools.lru_cache(maxsize=8)
def mp3_silence(sample_rate: int, seconds: float) -> bytes:
    """MP3 bytes for ``seconds`` of silence (cached per ``(sample_rate, seconds)``)."""
    return pcm_to_mp3(silence(sample_rate, seconds), sample_rate)


def concat_with_gap(
    pcm_list: Sequence[Any],
    sample_rate: int,
    gap_s: float = DEFAULT_GAP_S,
) -> np.ndarray:
    """Concatenate PCM chunks separated by ``gap_s`` of silence.

    ``n`` pieces contribute exactly ``(n - 1) * int(gap_s * sample_rate)``
    extra samples — gaps go *between* pieces only, never before the first or
    after the last.  Every non-``None`` entry counts as a piece (even an empty
    one), so the length is always ``sum(len(piece)) + (n - 1) * gap`` and stays
    consistent with the per-chunk offsets the aligner records.
    """
    sr = int(sample_rate) or 1
    pieces: list[np.ndarray] = []
    for pcm in pcm_list or []:
        if pcm is None:  # a failed chunk: skipped entirely, contributes no gap
            continue
        pieces.append(as_mono_int16(pcm))
    if not pieces:
        return np.zeros(0, dtype=np.int16)
    gap = gap_samples(sr, gap_s)
    out: list[np.ndarray] = []
    for i, piece in enumerate(pieces):
        if i and gap:
            out.append(np.zeros(gap, dtype=np.int16))
        out.append(piece)
    return np.concatenate(out)


#: floor for the mono CBR bitrate handed to lameenc (kbit/s).  Short clips are
#: padded by one frame per channel element, so a low bitrate makes a 10-second
#: chapter indistinguishable from a 2-minute one on disk; 128 keeps files and
#: quality sane for speech.
MIN_BITRATE = 128


def pcm_to_mp3(
    pcm: Any,
    sample_rate: int = DUMMY_SAMPLE_RATE,
    bitrate: int | None = None,
) -> bytes:
    """Encode mono ``int16`` PCM to MP3 bytes with lameenc.

    ``bitrate`` is kbit/s CBR and defaults to :data:`DEFAULT_BITRATE`
    (``config.MP3_BITRATE``), clamped to at least :data:`MIN_BITRATE`.  Samples
    are handed to lameenc little-endian (see the note at the ``encode`` call —
    the wrong byte order produces noise that still looks like a valid MP3).
    """
    import lameenc  # local import: cheap, but keeps module import surface small

    arr = as_mono_int16(pcm)
    if not arr.size:
        return b""  # nothing to encode; lameenc refuses to flush an idle encoder
    try:
        rate = int(bitrate if bitrate is not None else DEFAULT_BITRATE)
    except (TypeError, ValueError):
        rate = DEFAULT_BITRATE
    sr = int(sample_rate) or DUMMY_SAMPLE_RATE
    encoder = lameenc.Encoder()
    encoder.set_bit_rate(max(MIN_BITRATE, rate))
    encoder.set_in_sample_rate(sr)
    encoder.set_channels(1)
    encoder.set_quality(2)  # 0 (best)..9 (fastest); 2 is CBR "near best"
    # lameenc wants LITTLE-endian (`<i2`) — the host order on x86/ARM. Handing
    # it big-endian byte-swaps every sample: the file is still a valid MP3 with
    # a plausible size, but it decodes as full-scale noise (peak 1.0, ZCR ~0.48
    # instead of ~0.04). Found by transcribing a real render with Whisper.
    data = encoder.encode(arr.astype("<i2").tobytes())
    data += encoder.flush()
    return bytes(data)


def write_mp3(
    path: Any,
    pcm: Any,
    sample_rate: int = DUMMY_SAMPLE_RATE,
    bitrate: int | None = None,
) -> int:
    """Encode ``pcm`` and write it to ``path``; returns the file size in bytes."""
    data = pcm_to_mp3(pcm, sample_rate, bitrate)
    p = os.fspath(path)
    parent = os.path.dirname(p)
    if parent:
        os.makedirs(parent, exist_ok=True)
    with open(p, "wb") as fh:
        fh.write(data)
    return len(data)


# --- backends ---------------------------------------------------------------


class TTSBackend(ABC):
    """Interface every backend implements.

    ``synthesize`` returns ``(pcm_int16_mono, sample_rate)``.  Implementations
    must be callable from the background worker thread; a single instance is
    reused for a whole render so it may cache model state.
    """

    name: str = "base"
    #: native sample rate advertised for progress reporting (may vary per call)
    sample_rate: int = DUMMY_SAMPLE_RATE

    @abstractmethod
    def synthesize(self, text: str, voice: str, lang: str = "en") -> tuple[np.ndarray, int]:
        """Speak ``text`` with ``voice``; return ``(int16 mono PCM, sample_rate)``."""
        raise NotImplementedError

    def synthesize_with_timings(
        self, text: str, voice: str, lang: str = "en"
    ) -> tuple[np.ndarray, int, list[tuple[str, float, float]]]:
        """Speak ``text`` and also return per-word timings, when the model has them.

        ``timings`` is ``[(word, start_s, end_s)]`` relative to the start of the
        returned audio, or ``[]`` when the backend cannot predict them. The
        pipeline interpolates word positions in that case; with real timings the
        read-along tracks the voice instead of guessing from word length.
        """
        pcm, sample_rate = self.synthesize(text, voice, lang)
        return pcm, sample_rate, []

    # convenience ----------------------------------------------------------

    def synthesize_many(
        self, texts: Iterable[str], voice: str, lang: str = "en"
    ) -> list[tuple[np.ndarray, int]]:
        """Sequentially synthesize several texts (the pipeline renders chunk by chunk)."""
        return [self.synthesize(str(t), voice, lang) for t in texts or []]

    def __repr__(self) -> str:  # pragma: no cover - cosmetic
        return f"<{type(self).__name__} name={self.name!r} sr={self.sample_rate}>"


class DummyTTS(TTSBackend):
    """Deterministic sine-wave backend — the one tests and CI use.

    Duration is ``len(text) * 0.02`` s (so a chunk's audio length is a pure
    function of its text, making pipeline assertions exact) and the pitch is
    ``220 + 40 * (len(text) % 5)`` Hz at :data:`DUMMY_SAMPLE_RATE` (22050).  No
    model, no network, no file IO: numpy only.
    """

    name = "dummy"
    sample_rate = DUMMY_SAMPLE_RATE

    def __init__(self, sample_rate: int = DUMMY_SAMPLE_RATE) -> None:
        self.sample_rate = int(sample_rate)

    def frequency_for(self, text: str) -> float:
        """Pitch for ``text`` — deterministic in its length."""
        n = len(text or "")
        return float(220 + 40 * (n % 5))

    def samples_for(self, text: str) -> int:
        """Sample count for ``text`` (at least one frame so audio is never empty)."""
        n = len(text or "")
        return max(1, int(round(n * DUMMY_SECONDS_PER_CHAR * self.sample_rate)))

    def synthesize(self, text: str, voice: str, lang: str = "en") -> tuple[np.ndarray, int]:
        sr = self.sample_rate
        n = self.samples_for(text)
        freq = self.frequency_for(text)
        t = np.arange(n, dtype=np.float64) / float(sr)
        # fade the first/last 2 ms so concatenated chunks do not click at the gaps
        edge = min(44, n // 2)
        envelope = np.ones(n, dtype=np.float64)
        if edge > 0:
            ramp = np.linspace(0.0, 1.0, edge, endpoint=False)
            envelope[:edge] = ramp
            envelope[n - edge : n] = ramp[::-1]
        wave = DUMMY_AMPLITUDE * envelope * np.sin(2.0 * math.pi * freq * t)
        pcm = (wave * 32767.0).astype(np.int16)
        return pcm, sr


class KokoroTTS(TTSBackend):
    """Kokoro-82M on CPU.

    ``import kokoro`` happens **inside** :meth:`__init__` so merely importing
    this module (which the tests do) never touches the model stack; likewise
    ``soundfile`` is only loaded if a backend call hands back an audio *file*
    instead of samples.  The pipeline is built once per process and cached by
    :func:`get_backend`.
    """

    name = "kokoro"

    def __init__(
        self,
        model_name: str | None = None,
        voice: str | None = None,
        device: str | None = None,
        repo_id: str = "hexgrad/Kokoro-82M-v1.1",
    ) -> None:
        # lazy: the heavy import lives here and nowhere else
        from kokoro import KPipeline  # noqa: PLC0415  (import-in-function on purpose)

        # Cap the thread pool when asked: a render on a shared host should not
        # starve everything else on the box (see PDF2AUDIO_TORCH_THREADS).
        threads = int(getattr(config, "PDF2AUDIO_TORCH_THREADS", 0) or 0)
        if threads > 0:
            import torch  # noqa: PLC0415  (only needed for this one setting)

            torch.set_num_threads(threads)
            try:
                torch.set_num_interop_threads(1)
            except RuntimeError:  # pragma: no cover - already initialised
                pass

        self.model_name = str(model_name or getattr(config, "KOKORO_MODEL", "kokoro-v1.0"))
        self.default_voice = str(voice or config.voice_for(None))
        self.device = str(device or getattr(config, "KOKORO_DEVICE", "cpu") or "cpu")
        self.repo_id = repo_id
        # Kokoro decodes at 24 kHz; assume that until the pipeline says otherwise.
        # Getting this wrong writes a correctly rendered MP3 that plays slow.
        self.sample_rate = int(getattr(config, "KOKORO_SAMPLE_RATE", 24000))
        self._pipeline = KPipeline(
            lang_code=self._sstype(None, self.default_voice), device=self.device
        )
        self._pipelines: dict[str, Any] = {}
        self._voices: dict[tuple[str, str], Any] = {}
        self._lock = threading.Lock()
        self._warm_sample_rate()

    # --- internals --------------------------------------------------------

    @staticmethod
    def _sstype(lang: str | None, voice: str) -> str:
        """Kokoro lang code: the language picks the family, the voice picks the accent.

        An explicit language wins, except that a British voice (``b*``) under an
        American-English language (or the reverse) keeps its own letter, so a
        ``bf_*`` voice is phonemised with British G2P.
        """
        token = str(voice or "").strip().lower()
        letter = token[0] if len(token) >= 2 and token[0] in "abdefhijpz" and token[1].isalpha() else ""
        if lang:
            key = str(lang).strip().lower()
            if key in _LANG_ALIASES:
                code = _LANG_ALIASES[key]
                if code in "ab" and letter in ("a", "b"):
                    return letter
                return code
        if letter:
            return letter
        return "a"

    def _warm_sample_rate(self) -> None:
        """Read the native rate off the pipeline when it exposes one."""
        for attr in ("sample_rate", "samplerate", "sr"):
            value = getattr(self._pipeline, attr, None)
            if isinstance(value, (int, float)) and int(value) > 0:
                self.sample_rate = int(value)
                return

    def _pipe(self, lang: str | None, voice: str):
        sstype = self._sstype(lang, voice)
        with self._lock:
            pipe = self._pipelines.get(sstype)
            if pipe is None:
                from kokoro import KPipeline  # noqa: PLC0415

                pipe = KPipeline(lang_code=sstype, device=self.device)
                self._pipelines[sstype] = pipe
            return pipe

    def _voice(self, voice: str, sstype: str):
        key = (str(voice), sstype)
        with self._lock:
            cached = self._voices.get(key)
        if cached is not None:
            return cached
        loaded = None
        for getter in ("get_voice", "load_voice"):
            fn = getattr(type(self._pipeline), getter, None) or getattr(
                self._pipeline, getter, None
            )
            if callable(fn):
                try:
                    loaded = fn(voice)
                except Exception:  # pragma: no cover - depends on kokoro version
                    loaded = None
                if loaded is not None:
                    break
        with self._lock:
            self._voices[key] = loaded
        return loaded

    @staticmethod
    def _audio_of(result: Any) -> Any:
        """Pull the audio array out of a KPipeline result item."""
        if result is None:
            return None
        if isinstance(result, (tuple, list)):
            for element in result:
                audio = KokoroTTS._audio_of(element)
                if audio is not None:
                    return audio
            return None
        if isinstance(result, dict):
            for key in ("audio", "wav", "samples", "pcm"):
                if key in result:
                    return KokoroTTS._audio_of(result[key])
            return None
        if isinstance(result, str):  # KPipeline can hand back a temp .wav path
            import soundfile as sf  # noqa: PLC0415  (optional dep, lazy)

            data, _sr = sf.read(result, dtype="float32")
            return data
        # kokoro>=0.9 hands back a Result object carrying .audio (a tensor)
        for attr in ("audio", "wav", "samples", "pcm"):
            value = getattr(result, attr, None)
            if value is not None and not callable(value):
                return KokoroTTS._audio_of(value)
        detach = getattr(result, "detach", None)  # torch tensor
        if callable(detach):
            try:
                return np.asarray(detach().cpu().numpy())
            except Exception:  # pragma: no cover - exotic tensor layouts
                return None
        return result

    @staticmethod
    def _rate_of(result: Any, fallback: int) -> int:
        if isinstance(result, (tuple, list)):
            for element in result:
                rate = KokoroTTS._rate_of(element, 0)
                if rate:
                    return rate
        if isinstance(result, dict):
            for key in ("samplerate", "sample_rate", "sr"):
                value = result.get(key)
                if isinstance(value, (int, float)) and int(value) > 0:
                    return int(value)
        for attr in ("samplerate", "sample_rate", "sr"):  # Result objects
            value = getattr(result, attr, None)
            if isinstance(value, (int, float)) and int(value) > 0:
                return int(value)
        return fallback

    def synthesize(self, text: str, voice: str, lang: str = "en") -> tuple[np.ndarray, int]:
        """Render ``text`` and return ``(int16 mono PCM, native sample_rate)``.

        Sentences come back one at a time from KPipeline; they are concatenated
        without extra padding so downstream word timings stay proportional to
        real speech length.
        """
        text = str(text or "").strip()
        if not text:
            return np.zeros(0, dtype=np.int16), self.sample_rate
        voice = str(voice or self.default_voice)
        pipe = self._pipe(lang, voice)
        sstype = self._sstype(lang, voice)
        kwargs: dict[str, Any] = {}
        loaded_voice = self._voice(voice, sstype)
        # Always hand KPipeline a voice: a Tensor/array it can use directly, or
        # the voice NAME, which makes it download+load that voice itself.
        # Omitting it entirely raises "Specify a voice" in kokoro>=0.9.
        kwargs["voice"] = loaded_voice if loaded_voice is not None else voice

        chunks: list[np.ndarray] = []
        rate = self.sample_rate
        stream = pipe(text, **kwargs)
        for item in stream:
            audio = self._audio_of(item)
            if audio is None:
                continue
            rate = self._rate_of(item, rate)
            arr = as_mono_int16(audio)
            if arr.size:
                chunks.append(arr)
        pcm = concat_with_gap(chunks, rate, 0.0)
        self.sample_rate = rate
        return pcm, rate

    def synthesize_with_timings(
        self, text: str, voice: str, lang: str = "en"
    ) -> tuple[np.ndarray, int, list[tuple[str, float, float]]]:
        """Render and return Kokoro's own per-word timestamps.

        KPipeline predicts a duration per phoneme and turns those into
        ``start_ts``/``end_ts`` on each token (``join_timestamps``), in seconds
        relative to the audio of *that* yielded sentence. Several Results come
        back per call, so each token's times are shifted by the audio already
        emitted — otherwise every sentence after the first would be lit at the
        wrong moment, which is what the proportional estimate was papering over.
        """
        text = str(text or "").strip()
        if not text:
            return np.zeros(0, dtype=np.int16), self.sample_rate, []
        voice = str(voice or self.default_voice)
        pipe = self._pipe(lang, voice)
        sstype = self._sstype(lang, voice)
        kwargs: dict[str, Any] = {}
        loaded_voice = self._voice(voice, sstype)
        kwargs["voice"] = loaded_voice if loaded_voice is not None else voice

        chunks: list[np.ndarray] = []
        timings: list[tuple[str, float, float]] = []
        rate = self.sample_rate
        emitted = 0
        stream = pipe(text, **kwargs)
        for item in stream:
            audio = self._audio_of(item)
            if audio is None:
                continue
            rate = self._rate_of(item, rate)
            arr = as_mono_int16(audio)
            if not arr.size:
                continue
            offset = emitted / float(rate or 1)
            for token in getattr(item, "tokens", None) or ():
                start = getattr(token, "start_ts", None)
                end = getattr(token, "end_ts", None)
                word = getattr(token, "text", None)
                if start is None or end is None or not word:
                    continue
                timings.append(
                    (str(word), offset + float(start), offset + float(end))
                )
            chunks.append(arr)
            emitted += len(arr)

        pcm = concat_with_gap(chunks, rate, 0.0)
        self.sample_rate = rate
        return pcm, rate, timings


# --- retrying HTTP ------------------------------------------------------------


def _retry_request(url, body, headers, timeout, budget_s, parse, sleep, now):
    """POST ``body`` and ``parse`` the response bytes, retrying transient failures.

    Backs off ``min(2 * attempt, 30)`` s; retries URLError/OSError/ValueError and
    HTTP 408/429/5xx; any other 4xx raises at once.  Gives up when the elapsed
    time plus the next pause would pass ``budget_s`` and never sleeps after the
    final failure.
    """
    import urllib.error
    import urllib.request

    started = now()
    slept = 0.0
    last: Exception | None = None
    attempt = 0
    while True:
        attempt += 1
        try:
            req = urllib.request.Request(url, data=body, headers=headers)
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                return parse(resp.read())
        except urllib.error.HTTPError as exc:
            if exc.code < 500 and exc.code not in (408, 429):
                try:
                    detail = exc.read().decode("utf-8", "replace")[:200]
                except Exception:
                    detail = ""
                raise RuntimeError(f"tts worker rejected the request: HTTP {exc.code}: {detail}") from exc
            last = exc
        except (urllib.error.URLError, OSError, ValueError) as exc:
            last = exc
        pause = min(2 * attempt, 30)
        if max(now() - started, slept) + pause > budget_s:
            break
        print(f"[tts] worker retry {attempt} in {pause}s: {last}", flush=True)
        sleep(pause)
        slept += pause
    raise RuntimeError(f"tts worker unreachable at {url}: {last}")


def _post_json_with_retry(url, payload, headers, timeout, budget_s, sleep=None, now=None):
    """JSON in, JSON out, with :func:`_retry_request` semantics."""
    import json
    import time

    return _retry_request(
        url,
        json.dumps(payload).encode("utf-8"),
        headers,
        timeout,
        budget_s,
        lambda raw: json.loads(raw.decode("utf-8")),
        sleep or time.sleep,
        now or time.monotonic,
    )


def _post_bytes_with_retry(url, payload, headers, timeout, budget_s, sleep=None, now=None) -> bytes:
    """JSON in, raw bytes out (for audio endpoints), same retry rules."""
    import json
    import time

    return _retry_request(
        url,
        json.dumps(payload).encode("utf-8"),
        headers,
        timeout,
        budget_s,
        lambda raw: raw,
        sleep or time.sleep,
        now or time.monotonic,
    )


class RemoteTTS(TTSBackend):
    """Kokoro running on another machine (see ``tts_worker.py``).

    The app host (a small Docker box) only does extraction, MP3 encoding and
    serving; synthesis -- the slow part -- goes to a worker with a GPU. The wire
    format is JSON with the int16 PCM as base64, so the pipeline sees exactly
    what :class:`KokoroTTS` would have returned, including word timings.
    """

    name = "remote"

    def __init__(self, url: str | None = None, token: str | None = None, timeout: float | None = None):
        self.url = str(url or getattr(config, "PDF2AUDIO_TTS_URL", "") or "").rstrip("/")
        if not self.url:
            raise ValueError("PDF2AUDIO_TTS=remote needs PDF2AUDIO_TTS_URL (the tts_worker address)")
        self.token = str(token if token is not None else getattr(config, "PDF2AUDIO_TTS_TOKEN", "") or "")
        self.timeout = float(timeout or getattr(config, "PDF2AUDIO_TTS_TIMEOUT", 180) or 180)
        self.sample_rate = int(getattr(config, "KOKORO_SAMPLE_RATE", 24000))

    def _post(self, payload: dict[str, Any]) -> dict[str, Any]:
        headers = {"Content-Type": "application/json"}
        if self.token:
            headers["X-TTS-Token"] = self.token
        budget = float(getattr(config, "PDF2AUDIO_TTS_RETRY_S", 300))
        return _post_json_with_retry(self.url + "/synthesize", payload, headers, self.timeout, budget)

    def synthesize(self, text: str, voice: str, lang: str = "en") -> tuple[np.ndarray, int]:
        pcm, rate, _timings = self.synthesize_with_timings(text, voice, lang)
        return pcm, rate

    def synthesize_with_timings(
        self, text: str, voice: str, lang: str = "en"
    ) -> tuple[np.ndarray, int, list[tuple[str, float, float]]]:
        import base64  # noqa: PLC0415

        text = str(text or "").strip()
        if not text:
            return np.zeros(0, dtype=np.int16), self.sample_rate, []
        data = self._post({"text": text, "voice": voice, "lang": lang})
        raw = base64.b64decode(data.get("pcm_b64") or "")
        pcm = np.frombuffer(raw, dtype="<i2").astype(np.int16)
        rate = int(data.get("sample_rate") or self.sample_rate)
        timings = [(str(w), float(a), float(b)) for w, a, b in (data.get("timings") or [])]
        self.sample_rate = rate
        return pcm, rate, timings


class OpenAITTS(TTSBackend):
    """Any server that speaks ``POST {base}/audio/speech`` (OpenAI, Kokoro-FastAPI, ...).

    Asks for raw ``pcm`` (signed 16-bit little-endian mono) and also accepts a
    WAV reply. These servers return no per-word timings, so the read-along
    falls back to the proportional estimate; use the bundled worker
    (``PDF2AUDIO_TTS=remote``) when exact word timing matters.
    """

    name = "openai"

    def __init__(
        self,
        url: str | None = None,
        key: str | None = None,
        model: str | None = None,
        voice: str | None = None,
        sample_rate: int | None = None,
        timeout: float | None = None,
    ):
        self.url = str(url or getattr(config, "PDF2AUDIO_OPENAI_TTS_URL", "") or "").rstrip("/")
        if not self.url:
            raise ValueError("PDF2AUDIO_TTS=openai needs PDF2AUDIO_OPENAI_TTS_URL (e.g. http://host:8880/v1)")
        self.key = str(key if key is not None else getattr(config, "PDF2AUDIO_OPENAI_TTS_KEY", "") or "")
        self.model = str(model or getattr(config, "PDF2AUDIO_OPENAI_TTS_MODEL", "kokoro") or "kokoro")
        self.voice = str(voice if voice is not None else getattr(config, "PDF2AUDIO_OPENAI_TTS_VOICE", "") or "")
        self.sample_rate = int(sample_rate or getattr(config, "PDF2AUDIO_OPENAI_TTS_SR", 24000) or 24000)
        self.timeout = float(timeout or getattr(config, "PDF2AUDIO_TTS_TIMEOUT", 180) or 180)

    def synthesize(self, text: str, voice: str, lang: str = "en") -> tuple[np.ndarray, int]:
        text = str(text or "").strip()
        if not text:
            return np.zeros(0, dtype=np.int16), self.sample_rate
        headers = {"Content-Type": "application/json"}
        if self.key:
            headers["Authorization"] = "Bearer " + self.key
        payload = {
            "model": self.model,
            "input": text,
            "voice": self.voice or voice,
            "response_format": "pcm",
            "speed": 1.0,
        }
        budget = float(getattr(config, "PDF2AUDIO_TTS_RETRY_S", 300))
        raw = _post_bytes_with_retry(self.url + "/audio/speech", payload, headers, self.timeout, budget)
        if raw[:4] == b"RIFF":
            return self._from_wav(raw)
        pcm = np.frombuffer(raw[: len(raw) - (len(raw) % 2)], dtype="<i2").astype(np.int16)
        return pcm, self.sample_rate

    @staticmethod
    def _from_wav(raw: bytes) -> tuple[np.ndarray, int]:
        import io
        import wave

        with wave.open(io.BytesIO(raw), "rb") as wav:
            if wav.getsampwidth() != 2:
                raise RuntimeError(f"tts server returned {8 * wav.getsampwidth()}-bit WAV; need 16-bit")
            channels = wav.getnchannels()
            rate = int(wav.getframerate())
            frames = np.frombuffer(wav.readframes(wav.getnframes()), dtype="<i2")
        if channels > 1:
            frames = frames[: len(frames) - (len(frames) % channels)].reshape(-1, channels).mean(axis=1)
        return frames.astype(np.int16), rate


# --- factory ----------------------------------------------------------------

_ALIASES = {
    "dummy": DummyTTS,
    "test": DummyTTS,
    "null": DummyTTS,
    "kokoro": KokoroTTS,
    "koko": KokoroTTS,
    "remote": RemoteTTS,
    "openai": OpenAITTS,
}


def get_backend(name: str | None = None, **kwargs: Any) -> TTSBackend:
    """Instantiate the backend named by ``PDF2AUDIO_TTS`` (``dummy`` default).

    Instances are cached per backend name so a Kokoro model is loaded once per
    process; pass ``force_new=True`` to bypass the cache.
    """
    key = str(name if name is not None else config.PDF2AUDIO_TTS).strip().lower()
    force_new = bool(kwargs.pop("force_new", False))
    cls = _ALIASES.get(key)
    if cls is None:
        raise ValueError(
            f"unknown PDF2AUDIO_TTS backend {key!r} (expected one of: "
            + ", ".join(sorted(_ALIASES))
            + ")"
        )
    if force_new:
        return cls(**kwargs)
    with _lock:
        backend = _backend_cache.get(cls.name)
        if backend is None or kwargs:
            backend = cls(**kwargs)
            if not kwargs:
                _backend_cache[cls.name] = backend
        return backend


def reset_backend_cache() -> None:
    """Drop cached backends (used by tests that swap ``PDF2AUDIO_TTS``)."""
    with _lock:
        _backend_cache.clear()
