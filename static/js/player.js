// SPDX-License-Identifier: AGPL-3.0-or-later
/* readapdf — book page: player + karaoke read-along.
 *
 * Zero build step, no framework.  The template already carries everything
 * static (chapters, audio URLs, per-chapter start offsets, the saved position)
 * in <script id="bookdata" type="application/json">; this file adds behaviour:
 *
 *   1. one <audio> element, one chapter at a time — chapter boundaries are
 *      simulated by swapping src and restarting at 0, which keeps every
 *      progress bar local to its chapter and the ±15s buttons trivial;
 *   2. word following: align.json ({"chapters":[{"idx","words":[{"t","d","w"}]}]})
 *      is fetched once, and on timeupdate a binary search finds the spoken word
 *      and moves .is-lit.  Word order in the DOM equals word order in align.json
 *      because both are built from the same extraction, so words[i] <-> the
 *      i-th .word span of that chapter;
 *   3. position autosave: debounced POST /api/position (chapter_idx + local
 *      seconds), plus a final flush on pagehide.
 *
 * The optional send-back button (rendered only when a plugin is loaded) posts to
 * whatever URL the template advertises.
 */

(function () {
  "use strict";

  var SEEK_DEBOUNCE_MS = 2500;
  var PLAY_SAVE_MS = 10000;
  var SCROLL_THROTTLE_MS = 300;
  var NUDGE_MS = 400;
  var END_GRACE_S = 0.4;
  var CONFIG_ID = "bookdata";
  var LIT_CLASS = "is-lit";
  var COLLAPSED_CLASS = "is-collapsed";
  var SPEEDS = [0.75, 1, 1.25, 1.5, 1.75, 2];
  var SPEED_KEY = "pdf2audio-speed-";
  var SLEEP_FADE_MS = 5000;
  var SLEEP_FADE_TICK_MS = 250;

  /* --- config ------------------------------------------------------------ */

  function readConfig() {
    var node = document.getElementById(CONFIG_ID);
    if (!node) return null;
    try {
      var data = JSON.parse(node.textContent || "{}");
      if (data && typeof data === "object") return data;
    } catch (err) {
      /* a broken config node must leave the page readable, not throw */
    }
    return null;
  }

  var cfg = readConfig();
  var audio = document.getElementById("book-audio");
  var root = document.querySelector("[data-book-id]");
  var pane = document.getElementById("readalong");

  if (!cfg || !audio || !root) {
    return; /* nothing to wire: server-rendered text still reads fine */
  }

  var bookId = cfg.bookId !== undefined && cfg.bookId !== null ? cfg.bookId : root.getAttribute("data-book-id");
  var chapters = Array.isArray(cfg.chapters) ? cfg.chapters : [];
  var alignUrl = cfg.alignUrl || "/audio/" + encodeURIComponent(bookId) + "/align.json";
  var positionUrl = cfg.positionApiUrl || "/api/position";

  /* --- element lookups --------------------------------------------------- */

  function byRole(role, scope) {
    return (scope || document).querySelector('[data-role="' + role + '"]');
  }

  var nowTitle = byRole("now-title");
  var nowIndex = byRole("now-index");
  var seek = byRole("seek");
  var seekFill = byRole("seek-fill");
  var timeCurrent = byRole("time-current");
  var timeTotal = byRole("time-total");
  var bookDuration = byRole("book-duration");
  var speedSelect = byRole("speed");
  var sleepSelect = byRole("sleep");
  var sleepLeft = byRole("sleep-left");
  var playLabel = byRole("play-label");
  var notice = byRole("notice");
  var sendButton = document.querySelector('[data-action="send"]');

  var chapterSections = {};
  var chapterRows = {};
  chapters.forEach(function (chapter) {
    var idx = String(chapter.idx);
    chapterSections[idx] = document.querySelector('.readalong .chapter[data-idx="' + idx + '"]');
    chapterRows[idx] = document.querySelector('.chapters .chapter-row[data-idx="' + idx + '"]');
  });

  /* --- state ------------------------------------------------------------- */

  var current = 0;
  var playing = false;
  var durations = {}; /* idx -> real mp3 duration, once metadata arrives */
  var wordsByIndex = {}; /* idx -> array of {t,d,w} */
  var wordSpans = {}; /* idx -> array of DOM spans, in document order */
  var litSpan = null;
  var lastSeekPost = 0;
  var seekTimer = null;
  var lastScrollAt = 0;
  var noticeTimer = null;

  function chapterByIdx(idx) {
    for (var i = 0; i < chapters.length; i += 1) {
      if (Number(chapters[i].idx) === Number(idx)) return chapters[i];
    }
    return null;
  }

  function currentChapter() {
    return chapterByIdx(current);
  }

  function durationOf(chapter) {
    if (!chapter) return 0;
    var real = durations[String(chapter.idx)];
    if (real && isFinite(real) && real > 0) return real;
    return Number(chapter.duration_s) || 0;
  }

  /* A chapter with no audio is unplayable: a heading-only section (a document
   * title, a running header) renders as a 0-byte MP3. Books made before empty
   * chapters were dropped at render time still carry them, so the player must
   * never start on one. */
  function isPlayable(chapter) {
    return durationOf(chapter) > 0;
  }

  function firstPlayableIndex() {
    for (var i = 0; i < chapters.length; i += 1) {
      if (isPlayable(chapters[i])) return i;
    }
    return -1;
  }

  /* --- formatting -------------------------------------------------------- */

  function clock(seconds) {
    var total = Math.max(0, Math.round(Number(seconds) || 0));
    var h = Math.floor(total / 3600);
    var m = Math.floor((total % 3600) / 60);
    var s = total % 60;
    if (h > 0) return h + ":" + (m < 10 ? "0" : "") + m + ":" + (s < 10 ? "0" : "") + s;
    return m + ":" + (s < 10 ? "0" : "") + s;
  }

  function showNotice(message, sticky) {
    if (!notice) return;
    notice.textContent = message;
    notice.hidden = false;
    if (noticeTimer) clearTimeout(noticeTimer);
    if (!sticky) noticeTimer = setTimeout(hideNotice, 6000);
  }

  function hideNotice() {
    if (noticeTimer) clearTimeout(noticeTimer);
    noticeTimer = null;
    if (notice) notice.hidden = true;
  }

  /* --- word timings ------------------------------------------------------ */

  function spansFor(idx) {
    var key = String(idx);
    if (!wordSpans[key]) {
      var section = chapterSections[key];
      wordSpans[key] = section ? Array.prototype.slice.call(section.querySelectorAll(".word")) : [];
    }
    return wordSpans[key];
  }

  function loadAlign() {
    if (!window.fetch) return;
    fetch(alignUrl, { credentials: "same-origin" })
      .then(function (response) {
        return response.ok ? response.json() : null;
      })
      .then(function (data) {
        if (!data || !Array.isArray(data.chapters)) return;
        data.chapters.forEach(function (entry) {
          if (!entry || typeof entry !== "object") return;
          var words = Array.isArray(entry.words) ? entry.words : [];
          var clean = [];
          for (var i = 0; i < words.length; i += 1) {
            var word = words[i] || {};
            clean.push({ t: Number(word.t) || 0, d: Number(word.d) || 0, w: String(word.w === undefined ? "" : word.w) });
          }
          wordsByIndex[String(entry.idx)] = clean;
        });
        highlight(); /* align may have arrived after the first timeupdate */
      })
      .catch(function () {
        /* no timings is not an error: the text stays readable, just unlit */
      });
  }

  function wordsFor(idx) {
    return wordsByIndex[String(idx)] || [];
  }

  /** Index of the word being spoken at `time`, or -1 (binary search). */
  function findWordIndex(words, time) {
    var lo = 0;
    var hi = words.length - 1;
    var result = -1;
    while (lo <= hi) {
      var mid = (lo + hi) >> 1;
      if (words[mid].t <= time) {
        result = mid;
        lo = mid + 1;
      } else {
        hi = mid - 1;
      }
    }
    return result;
  }

  function clearLit() {
    if (litSpan) {
      litSpan.classList.remove(LIT_CLASS);
      litSpan = null;
    }
  }

  function highlight() {
    var chapter = currentChapter();
    if (!chapter || !pane) return;
    var words = wordsFor(chapter.idx);
    if (!words.length) return;

    var time = Number(audio.currentTime) || 0;
    var index = findWordIndex(words, time);
    if (index < 0) {
      clearLit();
      return;
    }
    /* the word that owns this instant is the last one that started at or
       before it, unless we are past its end and the next one already owns it */
    var span = spansFor(chapter.idx)[index];
    if (!span) {
      clearLit();
      return;
    }
    if (span !== litSpan) {
      clearLit();
      span.classList.add(LIT_CLASS);
      litSpan = span;
    }
    maybeScroll(span);
  }

  function isBeyond(element, container) {
    var node = element;
    while (node && node !== container) {
      if (node.nodeType === 1 && /(^|\s)is-collapsed(\s|$)/.test(node.className || "")) return true;
      node = node.parentNode;
    }
    return false;
  }

  /* The reading band is what is actually visible: from the top of the page to
   * the top of the docked player on a phone (the player is fixed there and
   * hides the lower part of the screen), else the whole window. The spoken
   * word is kept in the upper-middle of that band so the next lines are
   * already on screen, and nothing is scrolled while it is comfortably inside.
   */
  var playerEl = document.getElementById("player");
  var followPausedUntil = 0;
  var FOLLOW_RESUME_MS = 7000;

  function readingBand() {
    var bottom = window.innerHeight;
    if (playerEl && window.getComputedStyle(playerEl).position === "fixed") {
      bottom = Math.min(bottom, playerEl.getBoundingClientRect().top);
    }
    return { top: 0, bottom: Math.max(120, bottom) };
  }

  function expandChapterFor(idx) {
    var section = chapterSections[String(idx)];
    if (!section) return;
    section.classList.remove(COLLAPSED_CLASS);
    var label = byRole("expand-label", section);
    if (label) label.textContent = "Hide text";
  }

  function scrollSpanIntoBand(span, force) {
    var band = readingBand();
    var height = band.bottom - band.top;
    var rect = span.getBoundingClientRect();
    var comfortable = rect.top >= band.top + height * 0.12 && rect.bottom <= band.top + height * 0.7;
    if (comfortable && !force) return;
    lastScrollAt = Date.now();
    var top = rect.top + window.pageYOffset - (band.top + Math.round(height * 0.3));
    var reduce = window.matchMedia && window.matchMedia("(prefers-reduced-motion: reduce)").matches;
    try {
      window.scrollTo({ top: top, behavior: reduce || force ? "auto" : "smooth" });
    } catch (err) {
      window.scrollTo(0, top); /* older browsers */
    }
  }

  function maybeScroll(span) {
    var now = Date.now();
    if (now < followPausedUntil) return; /* the reader is scrolling by hand */
    if (now - lastScrollAt < SCROLL_THROTTLE_MS) return;
    if (isBeyond(span, pane)) return; /* never expand the text while reading */
    scrollSpanIntoBand(span, false);
  }

  /* touching or wheeling the page means "I am reading elsewhere": stop pulling
   * the text away for a few seconds, then resume following the voice */
  function pauseFollow() {
    followPausedUntil = Date.now() + FOLLOW_RESUME_MS;
  }
  ["touchstart", "wheel", "keydown"].forEach(function (name) {
    window.addEventListener(name, function (event) {
      if (name === "touchstart" && playerEl && playerEl.contains(event.target)) return;
      pauseFollow();
    }, { passive: true });
  });

  /* --- phone sheet + live player height ---------------------------------- */

  function publishPlayerHeight() {
    if (!playerEl) return;
    var fixed = window.getComputedStyle(playerEl).position === "fixed";
    var open = playerEl.classList.contains("is-open");
    /* the closed bar height is what the text must leave free; the open sheet
       overlays on purpose */
    if (fixed && !open) {
      document.documentElement.style.setProperty("--player-h", playerEl.offsetHeight + "px");
    }
  }

  function setSheet(open) {
    if (!playerEl) return;
    playerEl.classList.toggle("is-open", open);
    var button = playerEl.querySelector('[data-action="sheet"]');
    if (button) {
      button.setAttribute("aria-expanded", open ? "true" : "false");
      button.setAttribute("aria-label", open ? "Hide chapters and settings" : "Show chapters and settings");
    }
    if (!open) publishPlayerHeight();
  }

  publishPlayerHeight();
  window.addEventListener("resize", publishPlayerHeight);
  if (window.ResizeObserver && playerEl) {
    new ResizeObserver(publishPlayerHeight).observe(playerEl);
  }

  /* --- transport --------------------------------------------------------- */

  function setChapterSource(idx, startAt, autoplay) {
    var chapter = chapterByIdx(idx);
    if (!chapter) return;
    current = Number(chapter.idx);
    clearLit();
    litSpan = null;
    expandChapterFor(current);
    followPausedUntil = 0;
    lastScrollAt = 0;
    var heading = chapterSections[String(current)];
    if (heading && heading.scrollIntoView) heading.scrollIntoView({ block: "start" });
    audio.src = chapter.url;
    audio.playbackRate = playbackRate();
    if (startAt > 0.25) {
      seekAudio(startAt, function () {
        if (autoplay) play();
      });
    } else if (autoplay) {
      play();
    }
    paintChapterState();
    paintTime();
    updateMediaMetadata();
    updatePositionState();
  }

  function seekAudio(seconds, then) {
    var apply = function () {
      try {
        audio.currentTime = Math.max(0, seconds);
      } catch (err) {
        /* metadata not ready: retry once the browser knows the length */
      }
      if (typeof then === "function") then();
    };
    if (audio.readyState >= 1) apply();
    else {
      var once = function () {
        audio.removeEventListener("loadedmetadata", once);
        apply();
      };
      audio.addEventListener("loadedmetadata", once);
      try {
        audio.load();
      } catch (err) {
        /* nothing else to do */
      }
    }
  }

  function play() {
    playing = true;
    var promise = audio.play();
    if (promise && promise.catch) {
      promise.catch(function () {
        playing = false;
        reflectPlay();
      });
    }
    reflectPlay();
  }

  function pause() {
    playing = false;
    audio.pause();
    reflectPlay();
    savePosition(true);
  }

  function toggle() {
    if (audio.paused) play();
    else pause();
  }

  function reflectPlay() {
    var button = document.querySelector('[data-action="play"]');
    if (button) {
      button.classList.toggle("is-playing", playing);
      button.setAttribute("aria-label", playing ? "Pause" : "Play");
    }
    if (playLabel) playLabel.textContent = playing ? "Pause" : "Play";
  }

  function playbackRate() {
    var value = speedSelect ? Number(speedSelect.value) : 1;
    return SPEEDS.indexOf(value) >= 0 ? value : 1;
  }

  /** Local seconds inside the chapter currently loaded. */
  function localTime() {
    return Math.max(0, Number(audio.currentTime) || 0);
  }

  function totalForCurrent() {
    var chapter = currentChapter();
    var real = Number(audio.duration);
    if (isFinite(real) && real > 0) return real;
    return durationOf(chapter);
  }

  function skip(deltaSeconds) {
    followPausedUntil = 0; /* a deliberate jump: follow it right away */
    lastScrollAt = 0;
    var total = totalForCurrent();
    var target = localTime() + deltaSeconds;
    if (target >= 0) {
      seekAudio(Math.min(target, Math.max(total - END_GRACE_S, 0)));
      onProgress();
      return;
    }
    /* negative: hand the overflow to the previous chapter */
    var index = indexOfCurrent();
    if (index <= 0) {
      seekAudio(0);
      onProgress();
      return;
    }
    var previous = chapters[index - 1];
    var at = Math.max(durationOf(previous) + target, 0);
    setChapterSource(previous.idx, at, playing);
  }

  function indexOfCurrent() {
    for (var i = 0; i < chapters.length; i += 1) {
      if (Number(chapters[i].idx) === Number(current)) return i;
    }
    return 0;
  }

  function goToChapter(idx, startAt, autoplay) {
    var chapter = chapterByIdx(idx);
    if (!chapter) return;
    setChapterSource(chapter.idx, startAt || 0, autoplay === undefined ? playing : autoplay);
    savePosition(true);
  }

  function nextChapter() {
    var index = indexOfCurrent();
    /* skip empty chapters: they have no audio, so "next" means next playable */
    for (var i = index + 1; i < chapters.length; i += 1) {
      if (isPlayable(chapters[i])) {
        goToChapter(chapters[i].idx, 0, playing);
        return true;
      }
    }
    return false;
  }

  function previousChapter() {
    var index = indexOfCurrent();
    for (var i = index - 1; i >= 0; i -= 1) {
      if (isPlayable(chapters[i])) {
        goToChapter(chapters[i].idx, 0, playing);
        return true;
      }
    }
    return false;
  }

  /* --- Media Session: lock screen, headset and notification controls ------- */

  var hasMediaSession = "mediaSession" in navigator;

  function updateMediaMetadata() {
    if (!hasMediaSession || typeof window.MediaMetadata !== "function") return;
    var chapter = currentChapter();
    try {
      navigator.mediaSession.metadata = new MediaMetadata({
        title: (chapter && chapter.title) || "Chapter",
        artist: cfg.title || "",
        album: "Readapdf",
        artwork: [{ src: "/static/icons/icon-512.png", sizes: "512x512", type: "image/png" }],
      });
    } catch (err) {
      /* metadata is cosmetic */
    }
  }

  function updatePositionState() {
    if (!hasMediaSession || !navigator.mediaSession.setPositionState) return;
    var duration = Number(audio.duration);
    var position = localTime();
    if (!isFinite(duration) || duration <= 0 || position > duration) return;
    try {
      navigator.mediaSession.setPositionState({
        duration: duration,
        playbackRate: Number(audio.playbackRate) || 1,
        position: position,
      });
    } catch (err) {
      /* an out-of-range state is not worth surfacing */
    }
  }

  /* unsupported actions throw, so every registration is isolated */
  function guard(register) {
    try {
      register();
    } catch (err) {
      /* this browser does not support the action */
    }
  }

  function setupMediaSession() {
    if (!hasMediaSession) return;
    var session = navigator.mediaSession;
    guard(function () { session.setActionHandler("play", function () { play(); }); });
    guard(function () { session.setActionHandler("pause", function () { pause(); }); });
    guard(function () {
      session.setActionHandler("seekbackward", function (details) {
        skip(-((details && details.seekOffset) || 15));
      });
    });
    guard(function () {
      session.setActionHandler("seekforward", function (details) {
        skip((details && details.seekOffset) || 15);
      });
    });
    guard(function () { session.setActionHandler("previoustrack", function () { previousChapter(); }); });
    guard(function () { session.setActionHandler("nexttrack", function () { nextChapter(); }); });
    guard(function () {
      session.setActionHandler("seekto", function (details) {
        if (!details || typeof details.seekTime !== "number") return;
        if (details.fastSeek && typeof audio.fastSeek === "function") audio.fastSeek(details.seekTime);
        else seekAudio(details.seekTime);
        onProgress();
        updatePositionState();
      });
    });
    updateMediaMetadata();
  }

  /* live.js adds chapters that finished rendering while the page is hidden */
  window.pdf2audioPlayer = {
    appendChapters: function (list) {
      if (!Array.isArray(list)) return;
      list.forEach(function (entry) {
        if (!entry || chapterByIdx(entry.idx)) return;
        chapters.push({
          idx: entry.idx,
          title: entry.title,
          url: entry.url,
          start_s: entry.start_s,
          duration_s: entry.duration_s,
          word_count: entry.word_count,
        });
      });
      loadAlign();
    },
    playNext: function () {
      return nextChapter();
    },
  };

  /* --- painting ---------------------------------------------------------- */

  function paintTime() {
    var chapter = currentChapter();
    var total = totalForCurrent();
    if (timeCurrent) timeCurrent.textContent = clock(localTime());
    if (timeTotal) timeTotal.textContent = clock(total);
    if (nowTitle && chapter) nowTitle.textContent = chapter.title || "Chapter";
    if (nowIndex) {
      var position = chapters.length ? indexOfCurrent() + 1 : 0;
      nowIndex.textContent = position + " / " + chapters.length;
    }
    var ratio = total > 0 ? Math.min(1, localTime() / total) : 0;
    if (seekFill) seekFill.style.width = Math.round(ratio * 1000) / 10 + "%";
    if (seek) {
      seek.setAttribute("aria-valuemax", String(Math.round(total)));
      seek.setAttribute("aria-valuenow", String(Math.round(localTime())));
      seek.setAttribute("aria-valuetext", clock(localTime()) + " of " + clock(total));
    }
  }

  function paintChapterState() {
    chapters.forEach(function (chapter) {
      var row = chapterRows[String(chapter.idx)];
      if (row) row.classList.toggle("is-current", Number(chapter.idx) === Number(current));
    });
  }

  function onProgress() {
    highlight();
    paintTime();
    if (!audio.paused && Date.now() - lastSeekPost >= PLAY_SAVE_MS) savePosition(true);
  }

  /* --- position autosave ------------------------------------------------- */

  function savePosition(force) {
    var chapter = currentChapter();
    if (!chapter || !window.fetch) return;
    var body = JSON.stringify({
      book_id: bookId,
      chapter_idx: Number(chapter.idx) || 0,
      position_s: Math.round(localTime() * 1000) / 1000,
    });

    if (force) {
      lastSeekPost = Date.now();
      postPosition(body);
      return;
    }
    var now = Date.now();
    if (now - lastSeekPost >= SEEK_DEBOUNCE_MS) {
      lastSeekPost = now;
      postPosition(body);
      return;
    }
    if (seekTimer) clearTimeout(seekTimer);
    seekTimer = setTimeout(function () {
      lastSeekPost = Date.now();
      postPosition(body);
    }, SEEK_DEBOUNCE_MS);
  }

  function postPosition(body) {
    try {
      if (navigator.sendBeacon && document.visibilityState === "hidden") {
        navigator.sendBeacon(positionUrl, new Blob([body], { type: "application/json" }));
        return;
      }
    } catch (err) {
      /* fall through to fetch */
    }
    fetch(positionUrl, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: body,
      credentials: "same-origin",
    }).catch(function () {
      /* a lost autosave is not worth interrupting a listen */
    });
  }

  /* --- events ------------------------------------------------------------ */

  audio.addEventListener("timeupdate", onProgress);
  audio.addEventListener("durationchange", function () {
    var chapter = currentChapter();
    if (chapter && isFinite(Number(audio.duration)) && audio.duration > 0) {
      durations[String(chapter.idx)] = Number(audio.duration);
    }
    paintTime();
    updatePositionState();
  });
  audio.addEventListener("ratechange", updatePositionState);
  audio.addEventListener("seeked", updatePositionState);
  /* frame-accurate highlight: timeupdate only fires ~4x a second */
  var rafId = 0;
  function rafTick() {
    rafId = 0;
    if (audio.paused || audio.ended) return;
    highlight();
    rafId = window.requestAnimationFrame(rafTick);
  }
  function startFrames() {
    if (rafId || !window.requestAnimationFrame) return;
    rafId = window.requestAnimationFrame(rafTick);
  }
  function stopFrames() {
    if (rafId && window.cancelAnimationFrame) window.cancelAnimationFrame(rafId);
    rafId = 0;
  }

  audio.addEventListener("play", function () {
    playing = true;
    reflectPlay();
    startFrames();
    if (hasMediaSession) navigator.mediaSession.playbackState = "playing";
  });
  audio.addEventListener("pause", function () {
    playing = !audio.ended && audio.paused ? false : playing;
    reflectPlay();
    stopFrames();
    if (hasMediaSession) navigator.mediaSession.playbackState = "paused";
  });
  audio.addEventListener("ended", function () {
    stopFrames();
    if (sleepAtChapterEnd) {
      sleepAtEnd();
      return;
    }
    if (!nextChapter()) {
      playing = false;
      reflectPlay();
      savePosition(true);
      showNotice(
        cfg.status === "queued" || cfg.status === "extracting" || cfg.status === "rendering"
          ? "The next chapter is still rendering — it will load as soon as it is ready."
          : "That is the end of this book.",
        false
      );
    }
  });
  audio.addEventListener("error", function () {
    stopFrames();
    var chapter = currentChapter();
    if (chapter && !audio.src) return;
    showNotice("This chapter could not be played — it may still be rendering.", true);
  });

  document.addEventListener("click", function (event) {
    var target = event.target;
    while (target && target.nodeType === 1) {
      var action = target.getAttribute ? target.getAttribute("data-action") : null;
      if (!action) {
        target = target.parentNode;
        continue;
      }
      if (action === "play") {
        event.preventDefault();
        toggle();
      } else if (action === "back") {
        event.preventDefault();
        skip(-15);
      } else if (action === "forward") {
        event.preventDefault();
        skip(15);
      } else if (action === "sheet") {
        event.preventDefault();
        setSheet(!(playerEl && playerEl.classList.contains("is-open")));
      } else if (action === "go-chapter") {
        event.preventDefault();
        goToChapter(target.getAttribute("data-idx"), 0, true);
        setSheet(false);
      } else if (action === "bookmark") {
        event.preventDefault();
        addBookmark();
      } else if (action === "go-bookmark") {
        event.preventDefault();
        goToChapter(target.getAttribute("data-idx"), Number(target.getAttribute("data-pos")) || 0, true);
        setSheet(false);
      } else if (action === "delete-bookmark") {
        event.preventDefault();
        deleteBookmark(target.getAttribute("data-id"));
      } else if (action === "send") {
        event.preventDefault();
        sendBook(target);
      }
      return;
    }
  });

  function storedSpeed() {
    try {
      var saved = Number(localStorage.getItem(SPEED_KEY + bookId));
      if (SPEEDS.indexOf(saved) >= 0) return saved;
    } catch (err) {
      /* storage can be blocked: fall back to 1x */
    }
    return 1;
  }

  function rememberSpeed(value) {
    try {
      localStorage.setItem(SPEED_KEY + bookId, String(value));
    } catch (err) {
      /* not worth surfacing */
    }
  }

  if (speedSelect) {
    speedSelect.value = String(storedSpeed());
    speedSelect.addEventListener("change", function () {
      audio.playbackRate = playbackRate();
      rememberSpeed(playbackRate());
    });
  }

  /* --- bookmarks ----------------------------------------------------------- */

  var bookmarkList = byRole("bookmark-list");
  var bookmarksUrl = "/api/books/" + encodeURIComponent(bookId) + "/bookmarks";
  var bookmarks = [];

  /** The spoken word plus up to 11 that follow, as a default note. */
  function bookmarkNote() {
    var chapter = currentChapter();
    if (!chapter) return "";
    var spans = spansFor(chapter.idx);
    var index = litSpan ? spans.indexOf(litSpan) : findWordIndex(wordsFor(chapter.idx), localTime());
    if (index < 0) index = 0;
    return spans.slice(index, index + 12).map(function (span) { return span.textContent; }).join(" ").trim();
  }

  function chapterNumber(idx) {
    for (var i = 0; i < chapters.length; i += 1) {
      if (Number(chapters[i].idx) === Number(idx)) return i + 1;
    }
    return Number(idx) + 1;
  }

  function paintBookmarks() {
    if (!bookmarkList) return;
    while (bookmarkList.firstChild) bookmarkList.removeChild(bookmarkList.firstChild);
    bookmarks.forEach(function (mark) {
      var row = document.createElement("li");
      row.className = "bookmark-row";
      var go = document.createElement("button");
      go.type = "button";
      go.className = "bookmark-row__go";
      go.setAttribute("data-action", "go-bookmark");
      go.setAttribute("data-idx", String(mark.chapter_idx));
      go.setAttribute("data-pos", String(mark.position_s));
      var where = document.createElement("span");
      where.className = "bookmark-row__where";
      where.textContent = "Ch. " + chapterNumber(mark.chapter_idx) + " · " + clock(mark.position_s);
      var note = document.createElement("span");
      note.className = "bookmark-row__note";
      note.textContent = mark.note || "";
      go.appendChild(where);
      go.appendChild(note);
      var del = document.createElement("button");
      del.type = "button";
      del.className = "bookmark-row__del";
      del.setAttribute("data-action", "delete-bookmark");
      del.setAttribute("data-id", String(mark.id));
      del.setAttribute("aria-label", "Delete bookmark");
      del.textContent = "\u00d7";
      row.appendChild(go);
      row.appendChild(del);
      bookmarkList.appendChild(row);
    });
  }

  function loadBookmarks() {
    if (!window.fetch || !bookmarkList) return;
    fetch(bookmarksUrl, { credentials: "same-origin" })
      .then(function (r) { return r.ok ? r.json() : null; })
      .then(function (data) {
        if (!data || !Array.isArray(data.bookmarks)) return;
        bookmarks = data.bookmarks;
        paintBookmarks();
      })
      .catch(function () { /* bookmarks are optional */ });
  }

  function addBookmark() {
    var chapter = currentChapter();
    if (!chapter || !window.fetch) return;
    fetch(bookmarksUrl, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      credentials: "same-origin",
      body: JSON.stringify({
        chapter_idx: Number(chapter.idx) || 0,
        position_s: Math.round(localTime() * 1000) / 1000,
        note: bookmarkNote(),
      }),
    })
      .then(function (r) { return r.ok ? r.json() : Promise.reject(new Error("bookmark failed")); })
      .then(function () { showNotice("Bookmark saved.", false); loadBookmarks(); })
      .catch(function () { showNotice("Could not save the bookmark.", true); });
  }

  function deleteBookmark(id) {
    if (!window.fetch) return;
    fetch(bookmarksUrl + "/" + encodeURIComponent(id), { method: "DELETE", credentials: "same-origin" })
      .then(function () { loadBookmarks(); })
      .catch(function () { /* the list refreshes on the next load */ });
  }

  /* --- sleep timer --------------------------------------------------------- */

  var sleepEndsAt = 0; /* epoch ms; 0 = no timed sleep */
  var sleepAtChapterEnd = false;
  var sleepTick = 0;
  var sleepFade = 0;
  var sleepVolume = 1;

  function paintSleepLeft() {
    if (!sleepLeft) return;
    if (sleepAtChapterEnd) {
      sleepLeft.textContent = "at chapter end";
    } else if (sleepEndsAt) {
      sleepLeft.textContent = clock(Math.max(0, Math.round((sleepEndsAt - Date.now()) / 1000)));
    } else {
      sleepLeft.textContent = "";
    }
  }

  function cancelSleep() {
    if (sleepTick) clearInterval(sleepTick);
    sleepTick = 0;
    sleepEndsAt = 0;
    sleepAtChapterEnd = false;
    if (sleepSelect) sleepSelect.value = "off";
    paintSleepLeft();
  }

  function fadeOutAndPause() {
    if (sleepFade) return;
    if (audio.paused) {
      cancelSleep();
      return;
    }
    sleepVolume = audio.volume;
    var steps = Math.max(1, Math.round(SLEEP_FADE_MS / SLEEP_FADE_TICK_MS));
    var step = 0;
    cancelSleep();
    sleepFade = setInterval(function () {
      step += 1;
      audio.volume = Math.max(0, sleepVolume * (1 - step / steps));
      if (step >= steps) {
        clearInterval(sleepFade);
        sleepFade = 0;
        pause(); /* saves the position */
        audio.volume = sleepVolume;
      }
    }, SLEEP_FADE_TICK_MS);
  }

  function startSleep(value) {
    cancelSleep();
    if (sleepFade) {
      clearInterval(sleepFade);
      sleepFade = 0;
      audio.volume = sleepVolume;
    }
    if (value === "chapter") {
      sleepAtChapterEnd = true;
      if (sleepSelect) sleepSelect.value = "chapter";
      paintSleepLeft();
      return;
    }
    var minutes = Number(value);
    if (!(minutes > 0)) return;
    if (sleepSelect) sleepSelect.value = String(value);
    sleepEndsAt = Date.now() + minutes * 60000;
    sleepTick = setInterval(function () {
      if (Date.now() >= sleepEndsAt) fadeOutAndPause();
      else paintSleepLeft();
    }, 1000);
    paintSleepLeft();
  }

  if (sleepSelect) {
    sleepSelect.addEventListener("change", function () {
      startSleep(sleepSelect.value);
    });
  }

  /* "End of chapter": stop here and park on the start of the next chapter */
  function sleepAtEnd() {
    cancelSleep();
    playing = false;
    var index = indexOfCurrent();
    for (var i = index + 1; i < chapters.length; i += 1) {
      if (isPlayable(chapters[i])) {
        goToChapter(chapters[i].idx, 0, false);
        reflectPlay();
        return;
      }
    }
    reflectPlay();
    savePosition(true);
  }

  function seekFromClientX(clientX) {
    if (!seek) return;
    var rect = seek.getBoundingClientRect();
    if (!rect.width) return;
    var ratio = (clientX - rect.left) / rect.width;
    ratio = ratio < 0 ? 0 : ratio > 1 ? 1 : ratio;
    followPausedUntil = 0;
    lastScrollAt = 0;
    seekAudio(ratio * totalForCurrent());
    onProgress();
    savePosition(false);
  }

  if (seek) {
    var dragging = false;
    seek.addEventListener("pointerdown", function (event) {
      dragging = true;
      seekFromClientX(event.clientX);
      if (seek.setPointerCapture) {
        try {
          seek.setPointerCapture(event.pointerId);
        } catch (err) {
          /* capture is a nicety */
        }
      }
    });
    seek.addEventListener("pointermove", function (event) {
      if (dragging) seekFromClientX(event.clientX);
    });
    seek.addEventListener("pointerup", function () {
      dragging = false;
      savePosition(true);
    });
    seek.addEventListener("keydown", function (event) {
      var total = totalForCurrent();
      if (event.key === "ArrowLeft") skip(-15);
      else if (event.key === "ArrowRight") skip(15);
      else if (event.key === "Home") seekAudio(0);
      else if (event.key === "End") seekAudio(Math.max(total - END_GRACE_S, 0));
      else return;
      event.preventDefault();
      onProgress();
    });
  }

  /* chapter text expand/collapse (a chapter being read is always open) */
  document.addEventListener("click", function (event) {
    var button = event.target;
    while (button && button.nodeType === 1) {
      if (button.getAttribute && button.getAttribute("data-role") === "expand-chapter") break;
      button = button.parentNode;
    }
    if (!button || button.nodeType !== 1) return;
    var section = button.closest ? button.closest(".chapter") : null;
    if (!section) return;
    var collapsed = section.classList.toggle(COLLAPSED_CLASS);
    var label = byRole("expand-label", section);
    if (label) label.textContent = collapsed ? "Show text" : "Hide text";
  });

  document.addEventListener("keydown", function (event) {
    var tag = (event.target && event.target.tagName ? String(event.target.tagName) : "").toLowerCase();
    if (tag === "input" || tag === "select" || tag === "textarea" || event.metaKey || event.ctrlKey || event.altKey) return;
    if (event.key === " " || event.key === "k") {
      event.preventDefault();
      toggle();
    } else if (event.key === "ArrowLeft" || event.key === "j") {
      skip(-15);
    } else if (event.key === "ArrowRight" || event.key === "l") {
      skip(15);
    }
  });

  document.addEventListener("visibilitychange", function () {
    if (document.visibilityState === "hidden") savePosition(true);
  });
  window.addEventListener("pagehide", function () {
    savePosition(true);
  });

  /* --- send-back --------------------------------------------------------- */

  function sendBook(button) {
    var url = button.getAttribute("data-send-url");
    if (!url || !window.fetch) {
      showNotice("Sending is not available for this book.", true);
      return;
    }
    button.disabled = true;
    showNotice("Sending…", true);
    fetch(url, { method: "POST", headers: { Accept: "application/json" }, credentials: "same-origin" })
      .then(function (response) {
        return response.json().catch(function () {
          return {};
        });
      })
      .then(function (result) {
        button.disabled = false;
        var reason = result && (result.reason || result.detail);
        if (result && result.ok) showNotice(reason ? "Sent — " + reason : "Sent.", false);
        else showNotice(reason ? "Not sent — " + reason : "Not sent.", true);
      })
      .catch(function (err) {
        button.disabled = false;
        showNotice("Not sent — " + err, true);
      });
  }

  /* --- boot -------------------------------------------------------------- */

  function boot() {
    if (!chapters.length) {
      showNotice("This book has no chapters yet — re-queue it and check again.", true);
      return;
    }
    var saved = cfg.position || {};
    var startIdx = chapterByIdx(saved.chapter_idx) ? Number(saved.chapter_idx) : Number(chapters[0].idx);
    var startIndex = 0;
    for (var i = 0; i < chapters.length; i += 1) {
      if (Number(chapters[i].idx) === startIdx) startIndex = i;
    }
    /* never start on a chapter with nothing in it (legacy empty headings) */
    if (!isPlayable(chapters[startIndex])) {
      var playable = firstPlayableIndex();
      if (playable < 0) {
        showNotice("Every chapter in this book is empty — re-queue it to render again.", true);
        return;
      }
      startIndex = playable;
    }
    /* a position saved at the very end of a chapter belongs to the next one */
    var startChapter = chapters[startIndex];
    var savedSeconds = Number(saved.position_s) || 0;
    if (savedSeconds >= durationOf(startChapter) - END_GRACE_S) {
      /* a position at the very end belongs to the next chapter — skipping any
         empty ones on the way rather than parking on a silent sibling */
      for (var n = startIndex + 1; n < chapters.length; n += 1) {
        if (isPlayable(chapters[n])) {
          startIndex = n;
          startChapter = chapters[n];
          savedSeconds = 0;
          break;
        }
      }
    }

    current = Number(startChapter.idx);
    audio.src = startChapter.url;
    audio.playbackRate = playbackRate();
    if (savedSeconds > 0.25) seekAudio(savedSeconds);

    var section = chapterSections[String(current)];
    if (section) {
      section.classList.remove(COLLAPSED_CLASS);
      var label = byRole("expand-label", section);
      if (label) label.textContent = "Hide text";
    }
    paintChapterState();
    reflectPlay();
    paintTime();
    loadAlign();

    if (bookDuration && !bookDuration.textContent.trim()) {
      bookDuration.textContent = clock(bookTotal());
    }
    if (savedSeconds > 0.25) showNotice("Resumed at " + clock(savedSeconds) + ".", false);
  }

  function bookTotal() {
    var total = Number(cfg.duration_s) || 0;
    if (total > 0) return total;
    var sum = 0;
    chapters.forEach(function (chapter) {
      sum += durationOf(chapter);
    });
    return sum;
  }

  boot();
  loadBookmarks();
  setupMediaSession();
  updatePositionState();
})();
