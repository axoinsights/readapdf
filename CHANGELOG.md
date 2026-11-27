# Changelog

All notable changes are listed here. The format follows [Keep a Changelog](https://keepachangelog.com/en/1.1.0/).

## [0.1.0] - RELEASE-DATE

First public release.

### Added

- Text-layer PDF, EPUB, TXT and Markdown input, with chapters from headings, the EPUB table of contents or "Chapter N" lines.
- Kokoro-82M voices (28 English, 3 Spanish) with preview, exact per-word timings for English and an estimate for Spanish.
- Chapters playable while the rest of the book renders, and resume after an interrupted render.
- Per-chapter MP3, full-book MP3 and chaptered M4B export.
- A phone-first read-along player with Media Session controls, sleep timer, per-book speed, bookmarks and position autosave; an installable PWA.
- A versioned REST API (`/api/v1`), a shared-token sign-in, and an optional CORS allowlist.
- Backends: local Kokoro, a remote GPU worker (`tts_worker.py`), and any OpenAI-compatible speech server.
- Docker Compose setup for CPU, an override file for a remote worker, example systemd units, `.env.example`.
- AGPL-3.0-or-later licence, third-party notices, a source link in the page footer, CI, and pre-commit hooks.

### Security

- A sign-in token is required on any non-loopback bind: one is generated into `<data dir>/api_token` (mode 0600) unless `PDF2AUDIO_API_TOKEN` is set.
- The TTS worker refuses to listen on a non-loopback address without a token, and no longer returns exception text in error replies.
- Security headers on every response, including a Content-Security-Policy without `unsafe-inline`.
- A configurable upload size cap (`PDF2AUDIO_MAX_UPLOAD_MB`).

### Changed (breaking)

- The app binds to `127.0.0.1` by default (the Docker image still listens on all interfaces; compose publishes the port on `127.0.0.1`).
- A token is required on a non-loopback bind; set `PDF2AUDIO_AUTH=off` or `PDF2AUDIO_API_TOKEN` explicitly when upgrading.
- `deploy/*.service` moved to `deploy/examples/`.
- The Send button only appears when an optional `notify` plugin is installed (see `docs/PLUGINS.md`).

### Removed

- The built-in private send-back integration.
