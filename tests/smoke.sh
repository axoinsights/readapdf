#!/usr/bin/env bash
# SPDX-License-Identifier: AGPL-3.0-or-later
# Final smoke test: run the real app on a real port with the dummy TTS backend.
#
# Unlike the pytest suite (Flask test client, no socket), this drives the
# process the way systemd does: env vars -> `python3 app.py` -> HTTP on
# ${PDF2AUDIO_PORT:-5062}.  It exercises the loop a browser walks: library page,
# static CSS/JS, upload of a generated 2-chapter PDF, job polling, /api/books,
# align.json, a Range request on full.mp3 (must be 206), /download (must be 200)
# and the book page.  Exits non-zero on the first failure and always kills the
# app it started.
#
# Run: bash tests/smoke.sh

set -u +e
set -o pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
PORT="${PDF2AUDIO_PORT:-5062}"
BASE="http://127.0.0.1:${PORT}"
WORK="${TMPDIR:-/tmp}/p2a_smoke"
LOG="${WORK}/server.log"
UPLOAD_TIMEOUT=15
RENDER_TIMEOUT=60

# --- plumbing ---------------------------------------------------------------

step() { printf '\n==> %s\n' "$*"; }
ok() { printf '    ok: %s\n' "$*"; }
fail() {
  printf 'FAIL: %s\n' "$*" >&2
  if [[ -f $LOG ]]; then
    echo "--- server log (tail) ---" >&2
    tail -n 30 "$LOG" >&2
    echo "-------------------------" >&2
  fi
  cleanup
  exit 1
}

SERVER_PID=""

cleanup() {
  if [[ -n $SERVER_PID ]] && kill -0 "$SERVER_PID" 2>/dev/null; then
    kill "$SERVER_PID" 2>/dev/null
    for _ in 1 2 3 4 5 6 7 8 9 10; do
      kill -0 "$SERVER_PID" 2>/dev/null || break
      sleep 0.3
    done
    kill -9 "$SERVER_PID" 2>/dev/null
  fi
  SERVER_PID=""
}
trap cleanup EXIT INT TERM

# json <field> — read one top-level field out of stdin's JSON object ('' if absent).
json() {
  "$PYTHON" -c 'import json,sys
try:
    data = json.load(sys.stdin)
except Exception:
    raise SystemExit(1)
value = data.get(sys.argv[1]) if isinstance(data, dict) else None
print("" if value is None else value)' "$1" 2>/dev/null
}

# Nothing may own the port already: a stale server would serve an older data dir
# and make every assertion below meaningless.
if curl -s -o /dev/null --max-time 2 "${BASE}/"; then
  echo "FAIL: port ${PORT} already answers; stop whatever is running there first" >&2
  exit 1
fi

PYTHON="${PDF2AUDIO_PYTHON:-python3}"
command -v curl >/dev/null 2>&1 || { echo "FAIL: curl is required" >&2; exit 1; }
command -v "$PYTHON" >/dev/null 2>&1 || { echo "FAIL: ${PYTHON} is required" >&2; exit 1; }

# --- fresh data dir + server ------------------------------------------------

step "fresh data dir ${WORK} with PDF2AUDIO_TTS=dummy"
rm -rf "$WORK"
mkdir -p "$WORK" || fail "could not create ${WORK}"

step "start the app on port ${PORT}"
cd "$ROOT" || fail "cannot cd to ${ROOT}"
env \
  PDF2AUDIO_DATA="$WORK" \
  PDF2AUDIO_TTS=dummy \
  PDF2AUDIO_PORT="$PORT" \
  PDF2AUDIO_HOST=127.0.0.1 \
  PYTHONDONTWRITEBYTECODE=1 \
  "$PYTHON" app.py >"$LOG" 2>&1 &
SERVER_PID=$!

code=""
for ((i = 0; i < UPLOAD_TIMEOUT * 5; i++)); do
  code=$(curl -s -o /dev/null -w '%{http_code}' --max-time 2 "${BASE}/") || code=""
  [[ $code == "200" ]] && break
  kill -0 "$SERVER_PID" 2>/dev/null || fail "server died while starting (see ${LOG})"
  sleep 0.2
done
[[ $code == "200" ]] || fail "GET / never answered 200 on ${BASE} (last code: '${code}')"
ok "GET / -> 200"

# --- static assets ----------------------------------------------------------

step "static assets"
css_code=$(curl -s -o "${WORK}/app.css" -w '%{http_code}' --max-time 10 "${BASE}/static/css/app.css")
[[ $css_code == "200" ]] || fail "GET /static/css/app.css -> ${css_code}"
[[ -s ${WORK}/app.css ]] || fail "/static/css/app.css came back empty"
grep -q 'is-lit' "${WORK}/app.css" || fail "/static/css/app.css has no .is-lit rule"
ok "GET /static/css/app.css -> 200 ($(wc -c <"${WORK}/app.css") bytes)"

js_code=$(curl -s -o "${WORK}/player.js" -w '%{http_code}' --max-time 10 "${BASE}/static/js/player.js")
[[ $js_code == "200" ]] || fail "GET /static/js/player.js -> ${js_code}"
ok "GET /static/js/player.js -> 200"

# --- a real PDF through the pipeline ---------------------------------------

step "generate a 2-chapter PDF with pymupdf"
PDF="${WORK}/smoke-book.pdf"
"$PYTHON" - "$PDF" <<'PY' || fail "could not generate the smoke PDF (is pymupdf installed?)"
import sys

import pymupdf

path = sys.argv[1]
doc = pymupdf.open()
for n in (1, 2):
    page = doc.new_page()
    page.insert_text((72, 90), f"Chapter {n}", fontsize=22)
    y = 140.0
    for p in range(3):
        body = (
            f"Alpha bravo chapter {n} paragraph {p}. "
            f"Charlie delta echo foxtrot golf hotel india juliet {n}. "
            f"Kilo lima mike november oscar papa quebec romeo sierra."
        )
        page.insert_text((72, y), body, fontsize=11)
        y += 34.0
doc.set_metadata({"title": "Smoke Book"})
doc.save(path)
doc.close()
print(f"wrote {path}")
PY
[[ -s $PDF ]] || fail "smoke PDF was not written"
ok "smoke-book.pdf ($(wc -c <"$PDF") bytes)"

step "POST /api/upload"
upload_json=$(curl -s --max-time 30 -F "file=@${PDF};type=application/pdf" -F "language=en" "${BASE}/api/upload")
book_id=$(printf '%s' "$upload_json" | json id)
[[ -n $book_id ]] || fail "no book id in upload response: ${upload_json}"
ok "book id ${book_id} (status $(printf '%s' "$upload_json" | json status))"

step "poll /api/jobs/${book_id} until done (timeout ${RENDER_TIMEOUT}s)"
deadline=$((SECONDS + RENDER_TIMEOUT))
status=""
job=""
while ((SECONDS < deadline)); do
  job=$(curl -s --max-time 10 "${BASE}/api/jobs/${book_id}") || job=""
  status=$(printf '%s' "$job" | json status)
  [[ $status == "done" || $status == "error" ]] && break
  sleep 0.5
done
if [[ $status != "done" ]]; then
  fail "job ${book_id} did not reach 'done' in ${RENDER_TIMEOUT}s (last status='${status}', error='$(printf '%s' "$job" | json error_msg)')"
fi
ok "status=done ($(printf '%s' "$job" | json chapters) chapters, $(printf '%s' "$job" | json duration_s)s)"

# --- the rendered outputs over HTTP ----------------------------------------

step "GET /api/books"
books_json=$(curl -s --max-time 10 "${BASE}/api/books")
printf '%s' "$books_json" > "${WORK}/books.json"
"$PYTHON" -c 'import json,sys
books = json.load(open(sys.argv[1]))
want = int(sys.argv[2])
rows = [b for b in books if int(b.get("id", -1)) == want] if isinstance(books, list) else []
raise SystemExit(0 if rows and rows[0].get("status") == "done" else 1)' \
  "${WORK}/books.json" "$book_id" || fail "/api/books does not list book ${book_id} as done: ${books_json}"
ok "/api/books lists book ${book_id} as done"

step "GET /audio/${book_id}/align.json"
curl -s --max-time 10 -o "${WORK}/align.json" "${BASE}/audio/${book_id}/align.json" || true
"$PYTHON" -c 'import json,sys
data = json.load(open(sys.argv[1]))
chapters = data["chapters"]
assert len(chapters) >= 2, f"expected >= 2 chapters, got {len(chapters)}"
for chapter in chapters:
    words = chapter["words"]
    assert words, "a chapter has no words"
    starts = [w["t"] for w in words]
    assert starts == sorted(starts), "word times are not sorted"
    assert all(w.get("w") and w.get("d") is not None for w in words), "a word lacks t/d/w"
print(len(chapters))' "${WORK}/align.json" >"${WORK}/align.chapters" 2>"${WORK}/align.err" \
  || fail "align.json is not the expected shape: $(cat "${WORK}/align.err") / $(head -c 200 "${WORK}/align.json")"
ok "align.json: $(cat "${WORK}/align.chapters") chapters with sorted word times"

step "GET /audio/${book_id}/full.mp3 with Range: bytes=0-99 (expect 206)"
range_headers="${WORK}/range.headers"
range_code=$(curl -s --max-time 20 -D "$range_headers" -o "${WORK}/range.bin" \
  -H 'Range: bytes=0-99' -w '%{http_code}' "${BASE}/audio/${book_id}/full.mp3")
[[ $range_code == "206" ]] || fail "ranged GET /audio/${book_id}/full.mp3 -> ${range_code} (expected 206)"
[[ $(wc -c <"${WORK}/range.bin") -eq 100 ]] || fail "range body is $(wc -c <"${WORK}/range.bin") bytes, expected 100"
grep -qi '^content-range: *bytes 0-99/' "$range_headers" || fail "206 response has no Content-Range: bytes 0-99/..."
grep -qi '^accept-ranges: *bytes' "$range_headers" || fail "206 response has no Accept-Ranges: bytes"
ok "206 with 100 bytes, $(grep -i '^content-range:' "$range_headers" | tr -d '\r' | cut -d' ' -f2-)"

step "GET /download/${book_id} (expect 200)"
dl_code=$(curl -s --max-time 30 -D "${WORK}/dl.headers" -o "${WORK}/full.mp3" -w '%{http_code}' "${BASE}/download/${book_id}")
[[ $dl_code == "200" ]] || fail "GET /download/${book_id} -> ${dl_code} (expected 200)"
[[ $(wc -c <"${WORK}/full.mp3") -gt 1000 ]] || fail "downloaded MP3 is only $(wc -c <"${WORK}/full.mp3") bytes"
head -c 2 "${WORK}/full.mp3" | od -An -tx1 | grep -qi 'ff [f3]' || fail "downloaded file does not look like an MP3"
grep -qi '^content-disposition: *attachment' "${WORK}/dl.headers" || fail "/download did not set Content-Disposition"
ok "200, $(wc -c <"${WORK}/full.mp3") bytes of MP3, attachment disposition"

step "POST /api/position and GET /book/${book_id}"
pos_code=$(curl -s -o "${WORK}/pos.json" --max-time 10 -H 'Content-Type: application/json' \
  -d "{\"book_id\": ${book_id}, \"chapter_idx\": 0, \"position_s\": 1.5}" \
  -w '%{http_code}' "${BASE}/api/position")
[[ $pos_code == "200" ]] || fail "POST /api/position -> ${pos_code}: $(cat "${WORK}/pos.json")"
grep -q '"ok": *true' "${WORK}/pos.json" || fail "POST /api/position did not report ok: $(cat "${WORK}/pos.json")"
ok "playback position autosaved"

book_code=$(curl -s -o "${WORK}/book.html" -w '%{http_code}' --max-time 15 "${BASE}/book/${book_id}")
[[ $book_code == "200" ]] || fail "GET /book/${book_id} -> ${book_code}"
grep -q 'class="word"' "${WORK}/book.html" || fail "/book/${book_id} rendered no word spans"
ok "GET /book/${book_id} -> 200 ($(grep -o 'class="word"' "${WORK}/book.html" | wc -l) word spans)"

# --- teardown ---------------------------------------------------------------

step "stop the server"
cleanup
if curl -s -o /dev/null --max-time 2 "${BASE}/"; then
  echo "FAIL: the app is still answering on ${PORT} after being killed" >&2
  exit 1
fi
ok "port ${PORT} free again"

printf '\nSMOKE OK — app served %s with dummy TTS; book %s rendered; Range 206 and download 200.\n' "$BASE" "$book_id"
exit 0
