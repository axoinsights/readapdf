// SPDX-License-Identifier: AGPL-3.0-or-later
/* readapdf — library page: drop zone, upload queue, book cards.
 *
 * Zero build step, no framework.  The server renders every card on
 * ``GET /``; this file only (a) uploads dropped files to ``POST /api/upload``,
 * (b) adds a card for each accepted book and (c) keeps unfinished cards live by
 * polling ``/api/jobs/<id>`` until each book is done or failed.
 *
 * Two progress bars per card, on purpose: the *render* bar (chunks done) and
 * the *listening* bar (saved position over total duration).  The second needs
 * align/chapter data this page does not load, so it only moves for books the
 * user just uploaded (where the job payload carries a duration).
 */

(function () {
  "use strict";

  var RUNNING = { queued: 1, extracting: 1, rendering: 1 };
  var POLL_MS = 2000;
  var MAX_UPLOAD_MS = 5 * 60 * 1000;

  function byId(id) {
    return document.getElementById(id);
  }

  function readConfig() {
    var node = byId("home-config");
    var fallback = {
      uploadUrl: "/api/upload",
      booksUrl: "/api/books",
      jobUrlTemplate: "/api/jobs/__ID__",
      bookUrlTemplate: "/book/__ID__",
      downloadUrlTemplate: "/download/__ID__",
      defaultLanguage: "en",
    };
    if (!node) return fallback;
    try {
      var parsed = JSON.parse(node.textContent || "{}");
      if (parsed && typeof parsed === "object") {
        Object.keys(fallback).forEach(function (key) {
          if (parsed[key] !== undefined && parsed[key] !== null) fallback[key] = parsed[key];
        });
      }
    } catch (err) {
      /* keep the fallbacks: a broken config node must not kill the drop zone */
    }
    return fallback;
  }

  var cfg = readConfig();
  var grid = byId("book-grid");
  var queue = byId("queue");
  var counter = byId("book-count");
  var emptyState = byId("empty-state");
  var dropzone = byId("dropzone");
  var fileInput = byId("file-input");
  var form = byId("upload-form");
  var errorBar = byId("upload-error");
  var busyNote = byId("dropzone-busy");
  var template = byId("card-template");

  /* books this page uploaded, so their job payload can fill the listen bar */
  var positions = Object.create(null);
  var tracked = Object.create(null);
  var pollTimer = null;

  /* --- small formatting helpers ------------------------------------------- */

  function durationText(seconds) {
    var total = Math.max(0, Math.round(Number(seconds) || 0));
    if (!total) return "—";
    var h = Math.floor(total / 3600);
    var m = Math.floor((total % 3600) / 60);
    var s = total % 60;
    if (h > 0) return h + "h " + (m < 10 ? "0" : "") + m + "m";
    if (m > 0) return m + ":" + (s < 10 ? "0" : "") + s;
    return "0:" + (s < 10 ? "0" : "") + s;
  }

  function plural(n, word) {
    var count = Number(n) || 0;
    return count + " " + word + (count === 1 ? "" : "s");
  }

  function clamp01(value) {
    var n = Number(value);
    if (!isFinite(n) || n < 0) return 0;
    return n > 1 ? 1 : n;
  }

  function bookUrl(id) {
    return cfg.bookUrlTemplate.replace("__ID__", encodeURIComponent(id));
  }

  function downloadUrl(id) {
    return cfg.downloadUrlTemplate.replace("__ID__", encodeURIComponent(id));
  }

  function jobUrl(id) {
    return cfg.jobUrlTemplate.replace("__ID__", encodeURIComponent(id));
  }

  /* --- card building (mirrors the markup rendered by home.html) ------------ */

  function part(card, role) {
    return card.querySelector('[data-role="' + role + '"]');
  }

  function newCard() {
    if (template && template.content && template.content.firstElementChild) {
      return template.content.firstElementChild.cloneNode(true);
    }
    /* no <template> support: build the same shape by hand */
    var card = document.createElement("article");
    card.className = "card";
    card.innerHTML =
      '<header class="card__head"><h3 class="card__title"></h3>' +
      '<span class="badge badge--lang"></span></header>' +
      '<p class="card__meta"><span class="card__duration" data-role="duration"></span>' +
      '<span class="card__dot" aria-hidden="true">·</span>' +
      '<span class="card__chapters" data-role="chapters"></span></p>' +
      '<div class="card__progress" data-role="progress-wrap" hidden>' +
      '<span class="card__bar"><span class="card__bar-fill" data-role="bar"></span></span>' +
      '<p class="card__listens" data-role="listens"></p></div>' +
      '<p class="card__status" data-role="status-wrap">' +
      '<span class="pill-status" data-role="status"></span>' +
      '<span class="card__chunks" data-role="chunks"></span></p>' +
      '<span class="card__bar card__bar--render" data-role="render-wrap">' +
      '<span class="card__bar-fill" data-role="render-bar"></span></span>' +
      '<footer class="card__actions"><a class="btn btn--go" data-role="open"></a></footer>';
    return card;
  }

  function findCard(id) {
    return grid ? grid.querySelector('.card[data-id="' + String(id).replace(/"/g, "") + '"]') : null;
  }

  /* One writer for both server-rendered and JS-built cards. */
  function paint(card, data) {
    var id = data.id !== undefined && data.id !== null ? data.id : card.getAttribute("data-id");
    var status = String(data.status || card.getAttribute("data-status") || "queued");
    var duration = Number(data.duration_s) || 0;

    card.setAttribute("data-id", String(id));
    card.setAttribute("data-status", status);

    var durationNode = part(card, "duration");
    if (durationNode) durationNode.textContent = duration > 0 ? durationText(duration) : "—";

    var chapters = part(card, "chapters");
    if (chapters && data.chapters !== undefined) chapters.textContent = plural(data.chapters, "chapter");

    /* listening bar: only meaningful once both ends are known.  A card the
       server rendered with a saved position keeps its bar; JS never invents
       one, because /api/jobs carries no saved position. */
    var wrap = part(card, "progress-wrap");
    var bar = part(card, "bar");
    var listens = part(card, "listens");
    var saved = positions[String(id)];
    if (wrap && bar && listens) {
      if (saved && duration > 0) {
        var ratio = clamp01((Number(saved.position_s) || 0) / duration);
        wrap.hidden = false;
        bar.style.width = Math.round(ratio * 100) + "%";
        listens.textContent = "Chapter " + ((Number(saved.chapter_idx) || 0) + 1) +
          " · " + durationText(saved.position_s) + " in";
      } else if (!listens.textContent) {
        wrap.hidden = true;
      }
    }

    /* render bar + status pill */
    var renderWrap = part(card, "render-wrap");
    var renderBar = part(card, "render-bar");
    var pill = part(card, "status");
    var chunks = part(card, "chunks");
    var statusWrap = part(card, "status-wrap");

    if (pill) {
      pill.textContent = status;
      pill.className = "pill-status pill-status--" + status;
    }
    if (chunks) chunks.textContent = progressText(data);
    if (statusWrap) statusWrap.hidden = status === "done";
    if (renderWrap && renderBar) {
      var running = Boolean(RUNNING[status]);
      renderWrap.hidden = !running;
      renderBar.style.width = Math.round(clamp01(data.progress) * 100) + "%";
    }

    var open = part(card, "open");
    if (open) {
      open.href = bookUrl(id);
      open.textContent = saved ? "Resume" : "Open";
    }
    var download = part(card, "download");
    if (download && !download.getAttribute("href")) download.setAttribute("href", downloadUrl(id));

    var badge = card.querySelector(".badge--lang");
    if (badge && data.language) badge.textContent = String(data.language).toUpperCase();
  }

  /* titles arrive from the upload response when the API has them */
  function setTitle(card, title) {
    var node = card && card.querySelector(".card__title");
    if (node && title) node.textContent = String(title);
  }

  function addCard(data) {
    var existing = findCard(data.id);
    if (existing) {
      paint(existing, data);
      return existing;
    }
    var card = newCard();
    paint(card, data);
    if (grid) grid.insertBefore(card, grid.firstChild || null);
    refreshCount();
    return card;
  }

  function refreshCount() {
    if (!counter || !grid) return;
    counter.textContent = String(grid.querySelectorAll(".card").length);
    if (emptyState) emptyState.hidden = grid.querySelectorAll(".card").length > 0;
  }

  /* --- upload queue rows --------------------------------------------------- */

  function addJobRow(name, id) {
    if (!queue) return null;
    var row = document.createElement("li");
    row.className = "job";
    row.setAttribute("data-id", String(id));
    var title = document.createElement("span");
    title.className = "job__title";
    title.textContent = name;
    var bar = document.createElement("span");
    bar.className = "job__bar";
    var fill = document.createElement("span");
    fill.className = "job__bar-fill";
    bar.appendChild(fill);
    var note = document.createElement("p");
    note.className = "job__note";
    note.textContent = "Uploaded. Waiting for a worker…";
    row.appendChild(title);
    row.appendChild(bar);
    row.appendChild(note);
    queue.appendChild(row);
    return row;
  }

  function ordinal(n) {
    var tail = n % 100;
    if (tail >= 11 && tail <= 13) return n + "th";
    return n + (["th", "st", "nd", "rd"][n % 10] || "th");
  }

  /* what a card or upload row says while a book is not finished */
  function progressText(data) {
    var done = Number(data.done_chunks) || 0;
    var total = Number(data.total_chunks) || 0;
    var status = data.status;
    if (status === "queued") {
      var place = Number(data.queue_position);
      return place >= 1 ? "Waiting · " + ordinal(place) + " in line" : "Waiting";
    }
    if (status === "extracting") return "Extracting text…";
    if (status === "rendering") {
      var eta = Number(data.eta_s) || 0;
      if (eta > 0) {
        return "Rendering · " + (eta >= 90 ? "~" + Math.round(eta / 60) + " min left" : "under 2 min left");
      }
      return "Rendering" + (total > 0 ? " · " + done + "/" + total + " chunks" : "");
    }
    return total > 0 ? done + "/" + total + " chunks" : "";
  }

  /* "1 rendering, 2 waiting" in the library header; hidden when the queue is empty */
  function refreshQueue() {
    var line = document.getElementById("queue-summary");
    if (!line || typeof fetch !== "function") return;
    fetch("/api/queue", { headers: { Accept: "application/json" } })
      .then(function (response) { return response.ok ? response.json() : null; })
      .then(function (data) {
        if (!data) return;
        var running = data.running === null || data.running === undefined ? 0 : 1;
        var waiting = Array.isArray(data.waiting) ? data.waiting.length : 0;
        var parts = [];
        if (running) parts.push("1 rendering");
        if (waiting) parts.push(waiting + " waiting");
        line.textContent = parts.join(", ");
        line.hidden = parts.length === 0;
      })
      .catch(function () { /* the header line is optional */ });
  }

  function paintJobRow(row, data) {
    if (!row) return;
    var fill = row.querySelector(".job__bar-fill");
    var note = row.querySelector(".job__note");
    if (fill) fill.style.width = Math.round(clamp01(data.progress) * 100) + "%";
    if (!note) return;
    if (data.status === "done") {
      note.textContent = "Rendered: " + plural(data.chapters, "chapter") + ", " + durationText(data.duration_s) + ".";
      row.classList.add("is-done");
    } else if (data.status === "error") {
      note.textContent = "Failed: " + (data.error_msg || "see the server log") + ".";
      row.classList.add("is-error");
    } else {
      note.textContent = progressText(data) || data.status;
    }
  }

  /* --- polling ------------------------------------------------------------- */

  function isTracked(id) {
    return Boolean(tracked[String(id)]);
  }

  function track(id, row, name) {
    var key = String(id);
    if (tracked[key]) return;
    tracked[key] = { id: id, row: row, name: name, failures: 0 };
    startPolling();
  }

  /* the API is the only source of a saved position (/api/books carries none),
     so a reload can still show "Chapter 3 · 12:04 in" on a finished card. */
  function loadPositions() {
    if (!cfg.booksUrl || typeof fetch !== "function") return;
    fetch(cfg.booksUrl, { headers: { Accept: "application/json" } })
      .then(function (response) {
        return response.ok ? response.json() : [];
      })
      .then(function (books) {
        if (!Array.isArray(books)) return;
        books.forEach(function (book) {
          if (!book || book.id === undefined) return;
          var card = findCard(book.id);
          if (!card) return;
          paint(card, book);
          if (book.title) setTitle(card, book.title);
          var saved = book.position || book.saved_position;
          if (saved) {
            positions[String(book.id)] = {
              chapter_idx: Number(saved.chapter_idx) || 0,
              position_s: Number(saved.position_s) || 0,
            };
            paint(card, book);
          }
        });
        refreshCount();
      })
      .catch(function () {
        /* the server-rendered cards are already usable */
      });
  }

  function startPolling() {
    if (pollTimer) return;
    pollTimer = window.setInterval(pollAll, POLL_MS);
    pollAll();
  }

  function stopPolling() {
    if (pollTimer) {
      window.clearInterval(pollTimer);
      pollTimer = null;
    }
  }

  function settle(key, data) {
    var entry = tracked[key];
    paintJobRow(entry && entry.row, data);
    delete tracked[key];
    if (!Object.keys(tracked).length) stopPolling();
  }

  function pollAll() {
    refreshQueue();
    var keys = Object.keys(tracked);
    if (!keys.length) {
      stopPolling();
      return;
    }
    keys.forEach(function (key) {
      var entry = tracked[key];
      if (!entry) return;
      fetch(jobUrl(entry.id), { headers: { Accept: "application/json" } })
        .then(function (response) {
          if (!response.ok) throw new Error("HTTP " + response.status);
          return response.json();
        })
        .then(function (data) {
          var card = findCard(entry.id);
          if (card) paint(card, data);
          paintJobRow(entry.row, data);
          if (data.status === "done" || data.status === "error") settle(key, data);
        })
        .catch(function () {
          entry.failures += 1;
          if (entry.failures >= 3) settle(key, { status: "error", error_msg: "lost contact with the server" });
        });
    });
  }

  /* --- uploading ----------------------------------------------------------- */

  function showError(message) {
    if (!errorBar) return;
    errorBar.textContent = message;
    errorBar.hidden = !message;
  }

  function chosenLanguage() {
    if (form) {
      var checked = form.querySelector('input[name="language"]:checked');
      if (checked && checked.value) return checked.value.toLowerCase();
    }
    return String(cfg.defaultLanguage || "en").toLowerCase();
  }

  function looksSupported(file) {
    if (!file) return false;
    if (/\.(pdf|epub|txt|md)$/i.test(file.name || "")) return true;
    return /pdf|epub|text\/(plain|markdown)/.test(file.type || "");
  }

  function upload(file) {
    var payload = new FormData();
    payload.append("file", file);
    payload.append("language", chosenLanguage());
    if (voiceSelect && voiceSelect.value) payload.append("voice", voiceSelect.value);

    var controller = typeof window.AbortController === "function" ? new AbortController() : null;
    var timer = setTimeout(function () {
      if (controller) controller.abort();
    }, MAX_UPLOAD_MS);
    var row = addJobRow(file.name || "document.pdf", "?");

    if (dropzone) dropzone.classList.add("is-busy");
    if (busyNote) busyNote.hidden = false;
    showError("");

    fetch(cfg.uploadUrl, {
      method: "POST",
      body: payload,
      signal: controller ? controller.signal : undefined,
      headers: { Accept: "application/json" },
    })
      .then(function (response) {
        return response.json()
          .catch(function () { return {}; })
          .then(function (data) { return { ok: response.ok, status: response.status, data: data }; });
      })
      .then(function (result) {
        if (!result.ok || !result.data || result.data.id === undefined) {
          throw new Error((result.data && result.data.error) || "upload failed (HTTP " + result.status + ")");
        }
        var data = result.data;
        if (row) row.setAttribute("data-id", String(data.id));
        addCard({
          id: data.id,
          status: data.status || "queued",
          language: chosenLanguage(),
          chapters: 0,
          duration_s: 0,
          progress: 0,
        });
        var card = findCard(data.id);
        setTitle(card, data.title || (file.name || "document.pdf").replace(/\.(pdf|epub|txt|md)$/i, ""));
        track(data.id, row, file.name || "document.pdf");
      })
      .catch(function (err) {
        var message = err && /abort/i.test(String(err.name || err.message))
          ? "That upload took too long and was cancelled."
          : (err && err.message) || "Could not reach Readapdf.";
        showError(message);
        if (row && row.parentNode) row.parentNode.removeChild(row);
      })
      .then(function () {
        clearTimeout(timer);
        if (dropzone) dropzone.classList.remove("is-busy");
        var anyTracked = Object.keys(tracked).length > 0;
        if (busyNote && !anyTracked) busyNote.hidden = true;
      });
  }

  function uploadMany(files) {
    var list = Array.prototype.slice.call(files || []);
    if (!list.length) return;
    var rejected = list.filter(function (file) { return !looksSupported(file); });
    if (rejected.length) {
      showError("Supported: PDF, EPUB, TXT, MD — ignored: " + rejected.map(function (f) { return f.name; }).join(", "));
    }
    list.filter(looksSupported).forEach(upload);
  }

  /* --- wiring -------------------------------------------------------------- */

  function hasFiles(event) {
    var types = event && event.dataTransfer && event.dataTransfer.types;
    if (!types) return false;
    return Array.prototype.indexOf.call(types, "Files") !== -1;
  }

  if (dropzone && fileInput) {
    dropzone.addEventListener("click", function () { fileInput.click(); });
    dropzone.addEventListener("keydown", function (event) {
      if (event.key === "Enter" || event.key === " " || event.key === "Spacebar") {
        event.preventDefault();
        fileInput.click();
      }
    });

    /* Drag events are bound to the window, not just the zone: a file dropped
       anywhere else would otherwise be opened by the browser and lose the page
       (and the upload).  The zone only *reacts* to the drag, via .is-over. */
    function highlight(on) {
      dropzone.classList.toggle("is-over", Boolean(on));
    }

    ["dragenter", "dragover"].forEach(function (name) {
      window.addEventListener(name, function (event) {
        if (!hasFiles(event)) return;
        event.preventDefault();
        highlight(true);
      });
    });

    window.addEventListener("dragleave", function (event) {
      /* relatedTarget is null only when the pointer leaves the document */
      if (event.relatedTarget === null) highlight(false);
    });

    window.addEventListener("drop", function (event) {
      if (!hasFiles(event)) return;
      event.preventDefault();
      highlight(false);
      uploadMany(event.dataTransfer && event.dataTransfer.files);
    });

    fileInput.addEventListener("change", function () {
      uploadMany(fileInput.files);
      fileInput.value = "";
    });
  }

  /* without JS the form posts plainly; with JS it is fetched, same endpoint */
  if (form) {
    form.addEventListener("submit", function (event) {
      event.preventDefault();
      uploadMany(fileInput ? fileInput.files : null);
      form.reset();
      syncPills();
    });
  }

  Array.prototype.forEach.call(document.querySelectorAll(".pill"), function (pill) {
    pill.addEventListener("click", function () {
      Array.prototype.forEach.call(document.querySelectorAll(".pill"), function (other) {
        other.classList.toggle("is-on", other === pill);
      });
    });
  });

  function syncPills() {
    Array.prototype.forEach.call(document.querySelectorAll(".pill"), function (pill) {
      var input = pill.querySelector('input[name="language"]');
      pill.classList.toggle("is-on", Boolean(input && input.checked));
    });
  }

  /* a book left mid-render when the page was closed keeps polling from load */
  Array.prototype.forEach.call(document.querySelectorAll("#book-grid .card"), function (card) {
    var status = card.getAttribute("data-status") || "";
    refreshCount();
    if (!RUNNING[status]) return;
    var id = card.getAttribute("data-id");
    if (!id) return;
    var titleNode = card.querySelector(".card__title");
    track(id, null, titleNode ? titleNode.textContent : "book " + id);
  });

  /* --- voice picker ---------------------------------------------------- */

  var voiceSelect = document.getElementById("voice-select");
  var voicePreview = document.getElementById("voice-preview");
  var voiceCatalog = null;

  function fillVoices() {
    if (!voiceSelect || !voiceCatalog) return;
    var lang = chosenLanguage();
    var entries = (voiceCatalog.voices && voiceCatalog.voices[lang]) || [];
    var fallback = (voiceCatalog.defaults && voiceCatalog.defaults[lang]) || "";
    voiceSelect.innerHTML = "";
    entries.forEach(function (entry) {
      var option = document.createElement("option");
      option.value = entry.id;
      option.textContent = entry.label;
      if (entry.id === fallback) option.selected = true;
      voiceSelect.appendChild(option);
    });
  }

  if (voiceSelect && typeof fetch === "function") {
    fetch("/api/voices", { headers: { Accept: "application/json" } })
      .then(function (response) { return response.ok ? response.json() : null; })
      .then(function (data) {
        if (!data) return;
        voiceCatalog = data;
        fillVoices();
      })
      .catch(function () { /* the server-rendered options stay */ });
    if (form) form.addEventListener("change", function (event) {
      if (event.target && event.target.name === "language") fillVoices();
    });
  }

  if (voicePreview && voiceSelect) {
    voicePreview.addEventListener("click", function () {
      if (!voiceSelect.value) return;
      try {
        var sample = new Audio("/api/voices/" + encodeURIComponent(voiceSelect.value) + "/preview.mp3");
        sample.play().catch(function () { showError("Could not play that preview."); });
      } catch (err) {
        showError("Could not play that preview.");
      }
    });
  }

  syncPills();
  refreshCount();
  loadPositions();
  refreshQueue();
})();
