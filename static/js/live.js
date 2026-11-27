// SPDX-License-Identifier: AGPL-3.0-or-later
/* pdf2audio — live book page: chapters appear while the book is still rendering.
 *
 * The server publishes each chapter the moment its audio is on disk, so a book
 * is listenable minutes in instead of after the whole render. This file watches
 * /api/jobs/<id> and brings the page up to date without ever cutting off audio:
 *
 *   - paused / idle  -> reload as soon as a new chapter (or "done") shows up;
 *   - playing        -> leave it alone, show a status line, and reload only when
 *                       the listener pauses or the last ready chapter ends (then
 *                       resume on the first new chapter).
 *
 * Reloading is safe: player.js autosaves the position and restores it on load.
 */
(function () {
  "use strict";

  var POLL_MS = 8000;
  var RESUME_KEY = "pdf2audio-resume-";
  var node = document.getElementById("bookdata");
  var audio = document.getElementById("book-audio");
  if (!node || !audio || !window.fetch) return;

  var cfg;
  try {
    cfg = JSON.parse(node.textContent || "{}");
  } catch (err) {
    return;
  }
  var bookId = cfg.bookId;
  var loaded = (cfg.chapters || []).length;
  var pageStatus = cfg.status || "";
  var RENDERING = { queued: 1, extracting: 1, rendering: 1 };

  /* resume playback after an end-of-chapter reload (best effort: a browser may
   * refuse autoplay without a fresh gesture, in which case Play still works) */
  try {
    if (sessionStorage.getItem(RESUME_KEY + bookId)) {
      sessionStorage.removeItem(RESUME_KEY + bookId);
      var play = document.querySelector('[data-action="play"]');
      if (play) setTimeout(function () { play.click(); }, 600);
    }
  } catch (err) {
    /* storage can be blocked */
  }

  if (!RENDERING[pageStatus]) return; /* finished (or failed) books never poll */

  var banner = document.getElementById("live-status");
  var latest = null;

  function say(text) {
    if (!banner) return;
    banner.textContent = text;
    banner.hidden = !text;
  }

  function isPlaying() {
    return !audio.paused && !audio.ended;
  }

  function stale() {
    return latest && (latest.chapters > loaded || !RENDERING[latest.status]);
  }

  /* A locked or backgrounded page must never be reloaded: that would tear down
   * the Media Session and stop the audio. Remember the wish and honour it when
   * the page is visible and quiet again. */
  var pendingReload = false;

  function reload() {
    if (document.visibilityState === "hidden") {
      pendingReload = true;
      return;
    }
    pendingReload = false;
    try {
      location.reload();
    } catch (err) {
      /* nothing else to try */
    }
  }

  document.addEventListener("visibilitychange", function () {
    if (document.visibilityState === "visible" && pendingReload && !isPlaying()) reload();
  });

  function describe(job) {
    var left = "";
    if (job.eta_s && job.eta_s > 0) {
      left = job.eta_s >= 90 ? " · ~" + Math.round(job.eta_s / 60) + " min left" : " · under 2 min left";
    }
    return (
      "Still rendering: " + job.chapters + " chapter" + (job.chapters === 1 ? "" : "s") +
      " ready, " + job.done_chunks + "/" + job.total_chunks + " sections" + left +
      ". New chapters appear here on their own."
    );
  }

  function apply(job) {
    latest = job;
    if (job.status === "error") return reload(); /* shows the failure panel */
    if (!stale()) return say(describe(job));
    if (!isPlaying()) return reload();
    say("New chapters are ready — they will load when you pause or this chapter ends.");
  }

  function poll() {
    fetch("/api/jobs/" + encodeURIComponent(bookId), { credentials: "same-origin" })
      .then(function (r) { return r.json(); })
      .then(apply)
      .catch(function () { /* transient: try again next tick */ })
      .then(function () {
        if (!latest || RENDERING[latest.status]) setTimeout(poll, POLL_MS);
      });
  }

  audio.addEventListener("pause", function () {
    if (!audio.ended && stale()) setTimeout(reload, 400);
  });

  audio.addEventListener("ended", function () {
    if (!stale() || latest.chapters <= loaded) return;
    var player = window.pdf2audioPlayer;
    if (document.visibilityState === "hidden" && player) {
      /* locked phone: keep the same page and Media Session, add the new chapters in place */
      fetch("/api/books/" + encodeURIComponent(bookId), { credentials: "same-origin" })
        .then(function (r) { return r.json(); })
        .then(function (data) {
          player.appendChapters(data.chapters || []);
          loaded = Math.max(loaded, (data.chapters || []).length);
          pendingReload = true; /* the text for them appears on the next visible reload */
          player.playNext();
        })
        .catch(function () { /* the next poll tries again */ });
      return;
    }
    /* the last ready chapter finished: continue on the first new one */
    var body = JSON.stringify({ book_id: bookId, chapter_idx: loaded, position_s: 0 });
    try { sessionStorage.setItem(RESUME_KEY + bookId, "1"); } catch (err) { /* ignore */ }
    fetch((cfg.positionApiUrl || "/api/position"), {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: body,
      credentials: "same-origin",
    }).then(reload, reload);
  });

  setTimeout(poll, 1500);
})();
