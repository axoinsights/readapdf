# SPDX-License-Identifier: AGPL-3.0-or-later
"""End-to-end check with the REAL Kokoro backend (run on a machine with Kokoro installed)."""
import json
import os
import shutil
import sys
import time

os.environ["PDF2AUDIO_TTS"] = "kokoro"
os.environ["PDF2AUDIO_DATA"] = "/tmp/p2a_e2e"
shutil.rmtree("/tmp/p2a_e2e", ignore_errors=True)
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import pymupdf  # noqa: E402

doc = pymupdf.open()
chapters = [
    ("Chapter One: The Committee",
     "The committee met on Tuesday to consider the proposal. Three members spoke in "
     "favor and one against. The vote was delayed until Thursday."),
    ("Chapter Two: The Vote",
     "On Thursday the committee returned to the question. The proposal advanced by a "
     "margin of two votes. It now moves to the full chamber."),
]
for title, body in chapters:
    page = doc.new_page()
    page.insert_text((72, 72), title, fontsize=20, fontname="helv")
    y = 120
    for start in range(0, len(body), 80):
        page.insert_text((72, y), body[start:start + 80], fontsize=11, fontname="helv")
        y += 18
doc.save("/tmp/e2e_book.pdf")

import app as appmod  # noqa: E402

started = time.time()
client = appmod.app.test_client()
with open("/tmp/e2e_book.pdf", "rb") as fh:
    resp = client.post(
        "/api/upload",
        data={"file": (__import__("io").BytesIO(fh.read()), "e2e_book.pdf"), "language": "en"},
        content_type="multipart/form-data",
    )
book_id = resp.get_json()["id"]
print("uploaded book", book_id, flush=True)

state = {}
while True:
    state = client.get("/api/jobs/%d" % book_id).get_json()
    if state["status"] in ("done", "error"):
        break
    time.sleep(2)

print("status=%s in %.1fs err=%s" % (state["status"], time.time() - started, state.get("error_msg")),
      flush=True)
assert state["status"] == "done", state.get("error_msg")

base = "/tmp/p2a_e2e/audio/%d" % book_id
print("files:", sorted(os.listdir(base)), flush=True)
for name in sorted(os.listdir(base)):
    print("  %s: %d bytes" % (name, os.path.getsize(os.path.join(base, name))), flush=True)

align = json.load(open(os.path.join(base, "align.json")))
words = align["chapters"][0]["words"]
print("align: %d chapters, %d words in ch0, sr=%s, first=%r@%.2fs last=%r@%.2fs"
      % (len(align["chapters"]), len(words), align["sample_rate"],
         words[0]["w"], words[0]["t"], words[-1]["w"], words[-1]["t"]), flush=True)

book = client.get("/api/books").get_json()[0]
print("book row: duration=%ss chapters=%s status=%s"
      % (book.get("duration_s"), book.get("chapter_count"), book.get("status")), flush=True)

dl = client.get("/download/%d" % book_id)
print("download: %s %d bytes %s"
      % (dl.status_code, len(dl.data), dl.headers.get("Content-Disposition")), flush=True)
assert dl.status_code == 200 and len(dl.data) > 10000
page = client.get("/book/%d" % book_id)
print("book page: %s, %d word spans" % (page.status_code, page.data.count(b'class="word"')), flush=True)
print("E2E OK")
