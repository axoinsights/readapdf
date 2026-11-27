# readapdf HTTP API, version 1

This is the stable contract for native clients (for example an Android app built on Kotlin and Media3).
Everything lives under `/api/v1`. The older unversioned routes (`/api/upload`, `/api/books`, ...) belong to the
web UI and may change.

## Compatibility rules

- `/api/v1` is **additive**: new fields may appear in any response, and a field is **never renamed or removed**.
  Clients must ignore fields they do not know.
- Every response carries the header `X-API-Version: 1`.
- Every error uses one envelope: `{"error": {"code": "<snake_case>", "message": "<human text>"}}`.
- Times are seconds. `created_at` and `updated_at` are Unix epoch seconds (floats).
- Auth: see "Authentication". Unless a route says otherwise, a request needs the token when the server has one configured.

## Authentication

The server uses a single shared token. Auth is decided once at startup (`PDF2AUDIO_AUTH=auto|on|off`, default `auto`):

- `PDF2AUDIO_API_TOKEN` set: that value is the token.
- `auto` and a loopback bind (`127.0.0.1`, `::1`, `localhost`, the default for `python app.py`): no token.
- `auto` on any other bind address (the Docker image binds all interfaces), or `on`: a random token is created
  on first start in `<data dir>/api_token` (mode 0600) and reused afterwards. Read it with `cat`.
- `off`: no token; the server logs a warning. Only appropriate on a trusted network.

When a token is active, every route needs it except `GET /api/v1/health`, `/login`, `/static/*`,
`/manifest.webmanifest` and `/sw.js`.

- Native apps and scripts send `Authorization: Bearer <token>` on every request, including media downloads.
- Browsers sign in at `/login` (cookie `p2a`, HttpOnly, SameSite=Lax, 180 days). Rotating the token signs everyone out.
- The token is **never** accepted as a query parameter.
- A missing or wrong token gives `401` with `WWW-Authenticate: Bearer` and the envelope
  `{"error": {"code": "unauthorized", "message": "a valid bearer token is required"}}`.
- Failed logins are limited to 10 per minute per address (`429`).

## CORS

A native app needs no CORS, so it is **off by default**: with `PDF2AUDIO_CORS_ORIGINS` empty the server never sends an
`Access-Control-*` header. To let a browser app on another origin call the API, set the variable to a
comma-separated list of exact origins (scheme, host and port). Only `/api/v1/*` responses to an allowlisted origin
then carry `Access-Control-Allow-Origin` (that origin, never `*`), `Vary: Origin`, the allowed headers and methods,
and the exposed headers (`ETag`, `Content-Range`, `Content-Length`, `Location`, `X-API-Version`). A preflight
`OPTIONS` answers `204`. `Access-Control-Allow-Credentials` is never sent: the bearer token is the credential.

## Types

`BookSummary`

| field | type | notes |
|---|---|---|
| `id` | int | |
| `title` | string | |
| `language` | string | `en` or `es` |
| `voice` | string | Kokoro voice id |
| `status` | string | `queued`, `extracting`, `rendering`, `done`, `error` |
| `created_at` | float | |
| `duration_s` | float | total audio, `0` until the book is done |
| `chapters_planned` | int | chapters the book will have (known once text extraction finished) |
| `chapters_ready` | int | chapters whose audio is published |
| `progress` | float | `0..1` |
| `error` | string or null | reason when `status` is `error` |

`Book` is a `BookSummary` plus `position` (`{"chapter_idx", "position_s"}` or `null`), `job` (see Job) and `chapters` (list of `Chapter`).

`Chapter`

| field | type | notes |
|---|---|---|
| `idx` | int | 0-based |
| `title` | string | |
| `start_page` | int | |
| `ready` | bool | true once the chapter audio is published (a book can be listened to while it renders) |
| `duration_s` | float or null | null while not ready |
| `word_count` | int | |
| `audio_url` | string or null | absolute path, null while not ready |
| `align_url` | string or null | absolute path, null while not ready |
| `audio_etag` | string or null | the exact `ETag` the audio route serves, null while not ready |

`Job` is `{"status", "done_chunks", "total_chunks", "eta_s", "queue_position"}`. `queue_position` is `0` while the
book is rendering, `1..n` while waiting (1 means next), and `null` otherwise. `eta_s` is `null` until a pace is known.

## Read routes

### `GET /api/v1/health`

Public (no token needed). Response:

```json
{"ok": true, "version": 1, "app_version": "0.1.0", "backend": "dummy"}
```

`version` is the API version; `app_version` is the release of the app.

### `GET /api/v1/books`

Newest first. Response:

```json
{
  "books": [
    {
      "id": 1, "title": "Sample Book", "language": "en", "voice": "af_heart", "status": "done",
      "created_at": 1794532695.2478976, "duration_s": 3.0, "chapters_planned": 2, "chapters_ready": 2,
      "progress": 1.0, "error": null
    }
  ]
}
```

### `GET /api/v1/books/{book_id}`

A `Book`. The chapters come from the planned list, so chapters that are not rendered yet are listed with
`"ready": false` and null URLs. Example:

```json
{
  "id": 1, "title": "Sample Book", "language": "en", "voice": "af_heart", "status": "done",
  "created_at": 1794532695.2478976, "duration_s": 3.0, "chapters_planned": 2, "chapters_ready": 2,
  "progress": 1.0, "error": null,
  "position": null,
  "job": {"status": "done", "done_chunks": 2, "total_chunks": 2, "eta_s": null, "queue_position": null},
  "chapters": [
    {
      "idx": 0, "title": "Introduction", "start_page": 1, "ready": true, "duration_s": 1.38, "word_count": 12,
      "audio_url": "/api/v1/books/1/chapters/0/audio", "align_url": "/api/v1/books/1/chapters/0/align",
      "audio_etag": "\"59cb-18e775fa7ecf4053\""
    },
    {
      "idx": 1, "title": "Second chapter", "start_page": 3, "ready": false, "duration_s": null, "word_count": 7,
      "audio_url": null, "align_url": null, "audio_etag": null
    }
  ]
}
```

Errors: `404 book_not_found`.

### `GET /api/v1/books/{book_id}/chapters/{idx}/align`

Word timings of **one** chapter, so a client downloads only what it plays. `t` is the start and `d` the
duration of each word, in seconds from the start of that chapter's audio.

```json
{"idx": 0, "sample_rate": 22050, "words": [{"t": 0.0, "d": 0.079, "w": "The"}, {"t": 0.079, "d": 0.118, "w": "quick"}]}
```

The response has an `ETag`; send it back as `If-None-Match` to get `304` with no body.
Errors: `404 book_not_found`, `404 chapter_not_found` (no such chapter), `404 chapter_not_ready`.

### `GET /api/v1/books/{book_id}/chapters/{idx}/text`

The chapter text as paragraphs of words. The word order is **part of the contract**: it equals the order of the
`words` in the align response, so word `i` of the text is timing `i`. A client can build the read-along from
these two calls.

```json
{"idx": 0, "title": "Introduction", "paragraphs": [["The", "quick", "brown", "fox", "jumps", "over", "the", "lazy", "dog."]]}
```

Errors: `404 book_not_found`, `404 chapter_not_found`.

### `GET /api/v1/jobs/{book_id}`

The render job: a `Job` plus `id` and `chapters_ready`.

```json
{"status": "rendering", "done_chunks": 14, "total_chunks": 60, "eta_s": 310.5, "queue_position": 0, "id": 3, "chapters_ready": 2}
```

Errors: `404 book_not_found`.

### `GET /api/v1/queue`

```json
{"running": 3, "waiting": [4, 5], "running_eta_s": 310.5}
```

`running` is a book id or `null`; `waiting` is in render order.

### `GET /api/v1/books/{book_id}/position`

The last saved listening position. `updated_at` lets a client resolve conflicts between devices
(last writer wins). A book with no saved position returns zeros and `"updated_at": null`.

```json
{"chapter_idx": 1, "position_s": 42.5, "updated_at": 1794533000.12}
```

Errors: `404 book_not_found`.

## Following a render (progressive chapters)

A book is listenable while it renders. Recipe:

1. Poll `GET /api/v1/jobs/{book_id}` every 5 to 10 seconds while `status` is `queued`, `extracting` or `rendering`.
2. When `chapters_ready` grows, `GET /api/v1/books/{book_id}` again and fetch only the new chapters'
   `audio_url` and `align_url`.
3. Stop when `status` is `done` or `error`.

## Error codes

| code | status | meaning |
|---|---|---|
| `book_not_found` | 404 | unknown book id |
| `chapter_not_found` | 404 | the book has no such chapter |
| `chapter_not_ready` | 404 | the chapter is planned but not rendered yet |
| `not_ready` | 404 | the full-book MP3 does not exist until the book is done |
| `not_available` | 404 | no M4B export for this book |
| `not_found` | 404 | no such route |
| `unauthorized` | 401 | missing or wrong bearer token (only when the server has a token) |
| `method_not_allowed` | 405 | wrong HTTP method for the route |
| `too_large` | 413 | upload over the size limit |
| `unsupported_format` | 400 | file type is not PDF, EPUB, TXT or MD |
| `unsupported_language` | 400 | language is not `en` or `es` |
| `unknown_voice` | 400 | voice is not in the catalog for the language |
| `nothing_to_update` | 400 | PATCH without `title` or `voice` |
| `bad_title` | 400 | empty title |
| `bad_position` | 400 | invalid position body |
| `stale_position` | 409 | a newer position is already stored |
| `book_busy` | 409 | the book is queued, extracting or rendering |

## Write routes

All write requests are JSON except the upload. Errors use the envelope above.

### `POST /api/v1/books`

Upload a book: `multipart/form-data` with `file` (PDF, EPUB, TXT or MD) and optional `language` (`en` or `es`,
default `en`) and `voice` (an id from `GET /api/voices`; it must match the language). Returns `201` with the
`Book` and a `Location: /api/v1/books/<id>` header; rendering starts in the background (follow it with the
recipe above).

```bash
curl -X POST http://HOST:5062/api/v1/books \
  -H "Authorization: Bearer $TOKEN" \
  -F file=@my-book.epub -F language=en -F voice=bf_emma
```

Errors: `400 unsupported_format`, `400 unsupported_language`, `400 unknown_voice`, `413 too_large`.

### `PATCH /api/v1/books/{book_id}`

Body `{"title": "New title", "voice": "am_adam"}` (either or both). Returns `200` with the `Book`. Changing the
voice does not re-render by itself: call the render route with `fresh: true` afterwards.
Errors: `400 nothing_to_update`, `400 bad_title`, `400 unknown_voice`, `404 book_not_found`.

### `DELETE /api/v1/books/{book_id}`

Deletes the book, its audio and its source file. Returns `204`. While the book is queued, extracting or
rendering it returns `409 book_busy`.

### `POST /api/v1/books/{book_id}/render`

Body `{"fresh": false}`. Queues a render and returns `202` with the job and the book `id`
(`{"status", "done_chunks", "total_chunks", "eta_s", "queue_position", "id"}`). A normal render resumes from the
chapters that are already finished; `"fresh": true` re-renders everything. While the book is running it returns
`409 book_busy`.

### `PUT /api/v1/books/{book_id}/position`

Body `{"chapter_idx": 1, "position_s": 42.5, "updated_at": 1794533000.12}`. `updated_at` is optional: when sent
and **older** than the stored one, the server keeps the stored position and answers `409 stale_position` with the
stored value in the body (last writer wins). Otherwise it stores the position and returns `200`
with `{"chapter_idx", "position_s", "updated_at"}`.

```json
{
  "error": {"code": "stale_position", "message": "a newer position is already stored; the stored value was kept"},
  "position": {"chapter_idx": 2, "position_s": 10.0, "updated_at": 1794533100.5}
}
```

Errors: `400 bad_position` (unknown chapter, negative position or missing fields), `404 book_not_found`.

## Media routes

All media routes accept `GET` and `HEAD` and are built for resumable offline downloads (Media3, Android's
DownloadManager):

- `Accept-Ranges: bytes`; a single range (`bytes=a-b`, `bytes=a-`, `bytes=-n`) gives `206` with `Content-Range`.
  A start past the end, or past the file, gives `416` with `Content-Range: bytes */<size>`. Several ranges in one
  request are answered with the whole file (`200`).
- A strong `ETag` (`"<size hex>-<mtime_ns hex>"`) and a `Last-Modified` header; `Cache-Control: private, no-cache`,
  so a client revalidates instead of trusting its copy.
- `If-None-Match` (the ETag, or `*`) or, when that is absent, `If-Modified-Since` gives `304` with no body.
- `If-Range` with the current ETag or `Last-Modified` honours `Range`; any other value serves the whole file
  with `200`, so a resumed download never splices two versions.
- `HEAD` returns the same headers, including `Content-Length`, with no body.
- The `audio_etag` of a `Chapter` is the ETag that its audio route serves.

### `GET /api/v1/books/{book_id}/chapters/{idx}/audio`

The chapter MP3 (inline). Errors: `404 chapter_not_ready` until the chapter is published, `404 chapter_not_found`.

### `GET /api/v1/books/{book_id}/audio.mp3`

The full-book MP3 as an attachment. `Content-Disposition` carries an ASCII `filename` and the real title in
`filename*=UTF-8''...` (RFC 5987), so accents survive. Errors: `404 not_ready` until the book is `done`.

### `GET /api/v1/books/{book_id}/audio.m4b`

The chaptered M4B audiobook, same `Content-Disposition` rules. Errors: `404 not_available` when the server had no
ffmpeg at render time.

Example:

```bash
curl -sI -H 'Range: bytes=0-99' -H "Authorization: Bearer $TOKEN" http://HOST:5062/api/v1/books/1/chapters/0/audio
# HTTP/1.1 206 Partial Content
# Accept-Ranges: bytes
# Content-Range: bytes 0-99/22979
# ETag: "59cb-18e775fa7ecf4053"
```
