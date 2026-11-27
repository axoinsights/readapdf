# SPDX-License-Identifier: AGPL-3.0-or-later
"""Kokoro synthesis worker: the GPU half of a split pdf2audio deployment.

The app (small Docker host) sends one chunk of text at a time and gets back
int16 PCM + Kokoro's own word timings, so a book renders at GPU speed while the
app stays on a box that is always on.

Run (on the machine with the GPU)::

    KOKORO_DEVICE=cuda PDF2AUDIO_TTS=kokoro python tts_worker.py

Env: ``TTS_WORKER_PORT`` (5064), ``TTS_WORKER_HOST`` (127.0.0.1),
``TTS_WORKER_TOKEN`` (shared secret, header ``X-TTS-Token``; required unless the host is loopback or
``TTS_WORKER_ALLOW_NO_TOKEN=1``),
``TTS_WORKER_IDLE_S`` (300: unload the model after this much idle time so the
GPU goes back to whatever else lives on it; 0 keeps it loaded).
"""

from __future__ import annotations

import base64
import gc
import hmac
import logging
import os
import re
import sys
import threading
import time

import numpy as np
from flask import Flask, jsonify, request

import tts

app = Flask(__name__)
log = logging.getLogger("pdf2audio.tts_worker")

TOKEN = os.environ.get("TTS_WORKER_TOKEN", "")
IDLE_S = int(os.environ.get("TTS_WORKER_IDLE_S", "300"))
MAX_CHARS = 4000
_VOICE_RE = re.compile(r"^[abefhijpz][fm]_[a-z]+$")

_lock = threading.Lock()  # one synthesis at a time: a GPU gains nothing from two
_backend = None
_last_used = 0.0


def _get():
    global _backend
    if _backend is None:
        _backend = tts.KokoroTTS()
    return _backend


def _unload_when_idle() -> None:
    global _backend
    while True:
        time.sleep(30)
        if IDLE_S <= 0:
            continue
        with _lock:
            if _backend is not None and time.time() - _last_used > IDLE_S:
                _backend = None
                gc.collect()
                try:
                    import torch

                    if torch.cuda.is_available():
                        torch.cuda.empty_cache()
                except Exception:  # noqa: BLE001
                    pass


@app.before_request
def _auth():
    if TOKEN and request.endpoint != "health":
        if not hmac.compare_digest(request.headers.get("X-TTS-Token", ""), TOKEN):
            return jsonify({"error": "bad token"}), 401
    return None


@app.get("/health")
def health():
    return jsonify({"ok": True, "loaded": _backend is not None})


@app.post("/synthesize")
def synthesize():
    global _last_used
    data = request.get_json(silent=True) or {}
    text = str(data.get("text") or "").strip()
    if not text or len(text) > MAX_CHARS:
        return jsonify({"error": f"text must be 1..{MAX_CHARS} characters"}), 400
    voice = str(data.get("voice") or "af_heart")
    if not _VOICE_RE.match(voice):
        return jsonify({"error": "invalid voice id"}), 400
    lang = str(data.get("lang") or "en")
    try:
        with _lock:
            backend = _get()
            pcm, rate, timings = backend.synthesize_with_timings(text, voice, lang)
            _last_used = time.time()
        pcm = tts.as_mono_int16(pcm)
    except Exception as exc:  # a readable JSON error beats an HTML traceback page
        log.exception("synthesis failed")
        return jsonify({"error": "synthesis failed", "type": type(exc).__name__}), 500
    return jsonify(
        {
            "sample_rate": int(rate),
            "pcm_b64": base64.b64encode(np.asarray(pcm, dtype="<i2").tobytes()).decode("ascii"),
            "timings": [[w, float(a), float(b)] for w, a, b in timings],
        }
    )


def check_bind(host: str, token: str, allow: str) -> str | None:
    """Return an error message when this bind would expose an open worker, else ``None``."""
    loopback = str(host or "").strip().lower().strip("[]") in ("127.0.0.1", "::1", "localhost") or str(
        host
    ).startswith("127.")
    if loopback or token or str(allow).strip() == "1":
        return None
    return (
        f"refusing to listen on {host} without a token: anyone who can reach this port could run synthesis. "
        "Set TTS_WORKER_TOKEN (and PDF2AUDIO_TTS_TOKEN on the app), or TTS_WORKER_ALLOW_NO_TOKEN=1 on a trusted network."
    )


def main() -> None:  # pragma: no cover - process entry point
    host = os.environ.get("TTS_WORKER_HOST", "127.0.0.1")
    problem = check_bind(host, TOKEN, os.environ.get("TTS_WORKER_ALLOW_NO_TOKEN", ""))
    if problem:
        print(f"[tts_worker] {problem}", flush=True)
        sys.exit(2)
    threading.Thread(target=_unload_when_idle, daemon=True).start()
    port = int(os.environ.get("TTS_WORKER_PORT", "5064"))
    try:
        from waitress import serve
    except ImportError:
        # a worker venv built before waitress was pinned keeps working (threaded dev server)
        from werkzeug.serving import run_simple

        print("[tts_worker] waitress not installed: pip install waitress==3.0.2", flush=True)
        run_simple(host, port, app, threaded=True)
        return
    serve(app, host=host, port=port, threads=4, channel_timeout=300)


if __name__ == "__main__":  # pragma: no cover
    main()
