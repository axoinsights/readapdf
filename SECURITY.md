# Security policy

## Supported versions

Only the latest minor release receives security fixes.

## Reporting a vulnerability

Please do **not** open a public issue. Use GitHub private vulnerability reporting: open the repository's
Security tab and choose "Report a vulnerability". Include the version, how you run it (Docker, bare metal,
worker), and the steps to reproduce. Never paste a real API token into a report.

## Threat model

readapdf is built for **one person or a trusted household**.

- There is one shared token. There are no user accounts and no isolation between users: anyone who can sign in
  can see, change and delete every book.
- It is not designed to face the open internet. If you expose it beyond your own network, put it behind a
  reverse proxy that terminates TLS.
- Uploaded documents are parsed on the server, so you should only let people you trust upload files.

## Defaults

- The app binds to loopback (`127.0.0.1`) unless you change `PDF2AUDIO_HOST`. The Docker image binds all
  interfaces inside the container, and `docker-compose.yml` publishes the port on `127.0.0.1` only unless you
  set `PDF2AUDIO_BIND`.
- On any non-loopback bind a random token is generated into `<data dir>/api_token` (mode 0600) when you have not
  set `PDF2AUDIO_API_TOKEN`. `PDF2AUDIO_AUTH=off` turns auth off and logs a warning.
- The token is never accepted in a query string, is compared in constant time, and is never logged.
- Failed logins are rate-limited (10 per minute per address). The `next=` redirect after login only accepts
  local paths.
- The session cookie is `HttpOnly`, `SameSite=Lax`, and `Secure` over HTTPS.
- Cross-site writes are refused (`Sec-Fetch-Site` and `Origin` checks). CORS is off unless you list exact origins
  in `PDF2AUDIO_CORS_ORIGINS`.
- Every response carries `X-Content-Type-Options`, `X-Frame-Options`, `Referrer-Policy` and a
  `Content-Security-Policy` without `unsafe-inline` (the app has no inline script or style).
- Uploads are capped (`PDF2AUDIO_MAX_UPLOAD_MB`, default 200). Only the base name of an uploaded file name is
  used. The audio route serves only files inside a book's own folder and refuses dotfiles.

## What is not protected

- **Resource exhaustion by a signed-in user.** Renders are serialized, but there is no per-user quota and no disk
  quota. A user with the token can fill the disk or keep the CPU busy.
- **Hostile files.** PDF and EPUB parsing happens in-process with MuPDF (PyMuPDF). A crafted document may trigger
  a bug in that library. Keep PyMuPDF updated and do not accept files from people you do not trust.
- **The TTS worker.** `tts_worker.py` can be asked to synthesize arbitrary text by anyone who can reach it. Run it
  on a trusted network and set `TTS_WORKER_TOKEN` (the worker refuses to start on a non-loopback address without
  one unless you set `TTS_WORKER_ALLOW_NO_TOKEN=1`).
- **The token file and `.env`.** Keep them readable only by the account that runs the service. Do not commit them.

## No SSRF surface

The only outbound URLs the app calls are set by the operator through environment variables
(`PDF2AUDIO_TTS_URL`, `PDF2AUDIO_OPENAI_TTS_URL`). No request field lets a user choose a URL.

## Dependency policy

Runtime and development dependencies are pinned with `==` in `requirements*.txt`, and a test enforces it. CI runs
`pip-audit` on `requirements.txt`. Dependency updates are reviewed by hand rather than applied automatically.
