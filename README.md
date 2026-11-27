# readapdf

Self-hosted PDF/EPUB to audiobook with a read-along player that highlights each spoken word.

[![CI](https://github.com/axoinsights/readapdf/actions/workflows/ci.yml/badge.svg)](https://github.com/axoinsights/readapdf/actions/workflows/ci.yml)
[![Licence: AGPL-3.0-or-later](https://img.shields.io/badge/licence-AGPL--3.0--or--later-blue.svg)](LICENSE)

## Screenshots

<p>
  <img src="docs/img/player-phone.png" alt="Player on a phone with the spoken word highlighted" width="260">
  <img src="docs/img/player-desktop.png" alt="Player on a desktop with the chapter list" width="520">
</p>
<p>
  <img src="docs/img/library-desktop.png" alt="Library and upload page" width="520">
  <img src="docs/img/login.png" alt="Sign-in page" width="260">
</p>

The screenshots are produced by `scripts/screenshots.py` from a public-domain sample text.

## What it does

- Inputs are text-layer PDF, EPUB, TXT and Markdown. There is no OCR.
- Chapters come from a font-size heading heuristic, the EPUB table of contents, or Markdown and "Chapter N" headings.
- Kokoro-82M voices: 28 English (US and UK) and 3 Spanish, with a preview button.
- Exact per-word timings from Kokoro for English, and a proportional estimate for Spanish and for OpenAI-compatible backends.
- Chapters become playable while the rest of the book renders.
- An interrupted render resumes from a checkpoint.
- Output is a per-chapter MP3, a full-book MP3 and a chaptered M4B (the M4B needs ffmpeg).
- A phone-first player with lock-screen controls (Media Session), sleep timer, per-book speed, bookmarks and
  position autosave.
- An installable PWA (needs HTTPS).
- A versioned REST API ([docs/API.md](docs/API.md)).
- Backends: local Kokoro on CPU, a remote GPU worker, or any OpenAI-compatible `/v1/audio/speech` server.

## Quickstart (CPU, Docker)

```bash
git clone https://github.com/axoinsights/readapdf && cd readapdf
docker compose up -d --build        # first build: about 3 min on a 12-thread desktop CPU, image about 2.1 GB
docker compose exec readapdf cat /data/api_token   # sign in at http://127.0.0.1:5062
```

The Kokoro model (about 320 MB) downloads on the first render. As a rule of thumb, CPU rendering takes about 0.4 times
the audio length. The port is published on `127.0.0.1`; set `PDF2AUDIO_BIND=0.0.0.0` in `.env` to reach it from your
phone on the LAN (see [docs/DEPLOY.md](docs/DEPLOY.md) for HTTPS, which phone install needs).

## GPU worker

Synthesis can run on another machine with a GPU: `tts_worker.py` serves Kokoro over HTTP and the app uses it with
`PDF2AUDIO_TTS=remote`. The worker refuses to listen on a non-loopback address without a token. Setup, the compose
override file and the systemd example are in [docs/DEPLOY.md](docs/DEPLOY.md).

## Configuration

Every setting is an environment variable; defaults are in `config.py` and every variable is listed in
[`.env.example`](.env.example).

| Variable | Default | Meaning |
|---|---|---|
| `PDF2AUDIO_HOST` | `127.0.0.1` | bind address (the Docker image sets `0.0.0.0`) |
| `PDF2AUDIO_PORT` | `5062` | HTTP port |
| `PDF2AUDIO_BIND` | `127.0.0.1` | docker compose only: interface the published port binds to |
| `PDF2AUDIO_AUTH` | `auto` | `auto` (token required unless the bind is loopback), `on`, or `off` |
| `PDF2AUDIO_API_TOKEN` | *(empty)* | shared sign-in token; empty means a random one is written to `<data dir>/api_token` when auth is on |
| `PDF2AUDIO_SECRET_KEY` | *(derived from the token)* | signing key of the session cookie |
| `PDF2AUDIO_CORS_ORIGINS` | *(empty)* | comma-separated exact origins allowed to call `/api/v1` from a browser; empty sends no CORS headers |
| `PDF2AUDIO_MAX_UPLOAD_MB` | `200` | upload size cap |
| `PDF2AUDIO_PUBLIC_URL` | `http://127.0.0.1:<port>` | base URL used for absolute links |
| `PDF2AUDIO_SOURCE_URL` | the project repository | link in the page footer (AGPL source offer); point it at your fork if you modify the code |
| `PDF2AUDIO_DATA` | `data/` | uploads, audio and the SQLite database |
| `PDF2AUDIO_THREADS` | `8` | web server threads |
| `PDF2AUDIO_TTS` | `dummy` (compose: `kokoro`) | `dummy` (test tones), `kokoro`, `remote` (GPU worker) or `openai` (OpenAI-compatible server) |
| `PDF2AUDIO_LANG_DEFAULT` | `en` | language when a request omits one |
| `KOKORO_MODEL` | `kokoro-v1.0` | Kokoro model id |
| `PDF2AUDIO_TORCH_THREADS` | `0` (all cores) | cap the render's thread pool on a shared host |
| `PDF2AUDIO_TTS_URL` | *(empty)* | with `remote`: worker URL, for example `http://<worker-host>:5064` |
| `PDF2AUDIO_TTS_TOKEN` | *(empty)* | with `remote`: must match `TTS_WORKER_TOKEN` on the worker |
| `PDF2AUDIO_TTS_RETRY_S` | `300` | seconds a remote call keeps retrying before the book fails |
| `PDF2AUDIO_OPENAI_TTS_URL` | *(empty)* | with `openai`: base URL such as `http://<host>:8880/v1` |
| `PDF2AUDIO_OPENAI_TTS_KEY` | *(empty)* | bearer key sent when set |
| `PDF2AUDIO_OPENAI_TTS_MODEL` | `kokoro` | `model` field of the request |
| `PDF2AUDIO_OPENAI_TTS_VOICE` | *(empty)* | when set, overrides the book's voice |
| `PDF2AUDIO_OPENAI_TTS_SR` | `24000` | sample rate of a raw PCM reply |
| `PDF2AUDIO_M4B` | `auto` | chaptered M4B export: `auto` (when ffmpeg exists), `1`, `0` |

## API

Everything the web UI does is available under `/api/v1`; see [docs/API.md](docs/API.md). Example:

```bash
curl -H "Authorization: Bearer $TOKEN" http://127.0.0.1:5062/api/v1/books
```

## Performance

Measured, not promised (details and method in [docs/PERFORMANCE.md](docs/PERFORMANCE.md)):

- Tesla P40 GPU: RTF 0.035 (710 s of audio in 41 s end to end, including model load).
- CPU, 12-core laptop: RTF 0.42 (143.9 min of audio in about 62 min).
- CPU, 6 threads on a small home server: RTF 0.26.

## Limitations

- No OCR: scanned PDFs do not work.
- The heading heuristic can split chapters in the wrong places.
- Spanish word highlighting is approximate.
- One render runs at a time.
- One shared token: this is not a multi-user app.
- CPU rendering is slow (about 0.4 times real time on a 12-core laptop).
- English and Spanish only.
- No prebuilt container image: you build it yourself.

## Comparison

| | readapdf | OpenReader | Abogen | Audiblez |
|---|---|---|---|---|
| Input formats | PDF, EPUB, TXT, Markdown | PDF, EPUB, TXT, Markdown, DOCX | EPUB, PDF, TXT | EPUB |
| M4B export | yes (needs ffmpeg) | M4B and MP3 | M4B and MP3 | M4B |
| Word sync method | Kokoro timings at render time (English); estimate for Spanish | Whisper alignment after synthesis | subtitles | — |
| Listen while rendering | yes | no | no | no |
| Self-hosted web UI | yes | — | — | — |
| Licence | AGPL-3.0-or-later | see project | see project | see project |

As of 2026-11; check each project for its current features. "—" means not verified here.

## Development

```bash
python3.12 -m venv venv && venv/bin/pip install -r requirements-dev.txt
venv/bin/python -m pytest -q tests      # dummy backend; Kokoro is never imported
venv/bin/ruff check .
bash tests/smoke.sh                      # real app on a real port with the dummy backend
pre-commit install
```

See [CONTRIBUTING.md](CONTRIBUTING.md). To run bare metal under systemd, see the example units in `deploy/examples/`
and [docs/DEPLOY.md](docs/DEPLOY.md).

## Architecture

| File | Role |
|---|---|
| `app.py` | Flask routes, Range-enabled audio, background render worker thread |
| `api_v1.py` | the versioned REST API |
| `auth.py` | shared-token auth, login, rate limit |
| `extract.py` | PyMuPDF text and font-size heading heuristic, EPUB, TXT, Markdown, to chapters |
| `textproc.py` | de-hyphenate, drop running headers, sentence split, chunks |
| `tts.py` | speech backends: DummyTTS (tests), KokoroTTS, remote worker client, OpenAI-compatible client |
| `tts_worker.py` | the GPU worker: Kokoro over HTTP |
| `pipeline.py` | chunks to chapter MP3s, full MP3, M4B and `align.json` word timings |
| `store.py` | SQLite: books, chapters, positions, bookmarks, send log |

## Licence

readapdf is licensed under the GNU Affero General Public License v3.0 or later (see [LICENSE](LICENSE)). The
licence is AGPL because PyMuPDF, which it imports, is AGPL. Third-party licences are in
[THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md).

## Acknowledgements and trademarks

Thanks to the Kokoro-82M model by hexgrad and its `kokoro` and `misaki` packages, to PyMuPDF by Artifex, and to
Atkinson Hyperlegible by the Braille Institute of America. readapdf is an independent project and is not affiliated
with hexgrad, OpenAI or Artifex.
