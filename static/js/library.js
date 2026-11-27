// SPDX-License-Identifier: AGPL-3.0-or-later
/* Library controls for big collections: search, sort, filter chips, a compact
 * list view and a "Continue listening" row. It works purely on the cards in the
 * DOM (data-* attributes from the server, with safe fallbacks for cards that
 * home.js adds live), so it keeps working while books render. */
(function () {
  "use strict";
  var MIN_BOOKS = 6; /* below this the plain grid is easier than controls */
  var grid = document.getElementById("book-grid");
  var tools = document.getElementById("libtools");
  if (!grid || !tools) return;

  var search = document.getElementById("lib-search");
  var sortSel = document.getElementById("lib-sort");
  var viewBtn = document.getElementById("lib-view");
  var chips = document.getElementById("lib-chips");
  var none = document.getElementById("lib-none");
  var cont = document.getElementById("continue");
  var contRow = document.getElementById("continue-row");
  var state = { q: "", sort: "added", filter: "all", list: false };

  function store(key, value) {
    try { if (value === undefined) return localStorage.getItem("lib-" + key); localStorage.setItem("lib-" + key, value); } catch (e) { /* storage blocked */ }
    return null;
  }

  function cards() { return Array.prototype.slice.call(grid.querySelectorAll(".card")); }
  function num(card, key, fallback) {
    var v = parseFloat(card.getAttribute("data-" + key));
    return isNaN(v) ? fallback : v;
  }
  function titleOf(card) {
    var el = card.querySelector(".card__title");
    return (el ? el.textContent : "").trim();
  }
  function started(card) {
    var w = card.querySelector('[data-role="progress-wrap"]');
    return card.getAttribute("data-started") === "1" || (w && !w.hidden);
  }
  function working(card) {
    return card.getAttribute("data-status") !== "done";
  }

  function matches(card) {
    if (state.q && titleOf(card).toLowerCase().indexOf(state.q) < 0) return false;
    if (state.filter === "listening") return started(card) && !working(card);
    if (state.filter === "new") return !started(card) && !working(card);
    if (state.filter === "working") return working(card);
    return true;
  }

  function compare(a, b) {
    if (state.sort === "title") return titleOf(a).localeCompare(titleOf(b), undefined, { sensitivity: "base", numeric: true });
    if (state.sort === "duration") return num(b, "duration", 0) - num(a, "duration", 0);
    if (state.sort === "listened") return num(b, "listened", 0) - num(a, "listened", 0) || num(b, "id", 0) - num(a, "id", 0);
    return num(b, "id", 0) - num(a, "id", 0); /* newest first */
  }

  var observer = null;
  var applying = false;
  function apply() {
    if (applying) return;
    applying = true;
    if (observer) observer.disconnect(); /* our own re-ordering must not retrigger us */
    var all = cards();
    var big = all.length >= MIN_BOOKS;
    tools.hidden = !big;
    if (!big) {
      all.forEach(function (c) { c.hidden = false; });
      cont.hidden = true;
      finish();
      return;
    }
    all.sort(compare).forEach(function (c) { grid.appendChild(c); c.hidden = !matches(c); });
    var shown = all.filter(function (c) { return !c.hidden; }).length;
    none.hidden = shown > 0;
    grid.classList.toggle("is-list", state.list);
    viewBtn.textContent = state.list ? "Grid" : "List";
    viewBtn.setAttribute("aria-pressed", state.list ? "true" : "false");
    paintContinue(all);
    finish();
  }

  function finish() {
    applying = false;
    if (observer) observer.observe(grid, { childList: true, attributes: true, attributeFilter: ["data-status"], subtree: false });
  }

  function paintContinue(all) {
    var recent = all.filter(function (c) { return started(c) && !working(c) && num(c, "listened", 0) > 0; })
      .sort(function (a, b) { return num(b, "listened", 0) - num(a, "listened", 0); }).slice(0, 3);
    var plain = !state.q && state.filter === "all";
    cont.hidden = !(recent.length && plain);
    contRow.textContent = "";
    recent.forEach(function (c) {
      var link = document.createElement("a");
      link.className = "continue__item";
      link.href = "/book/" + c.getAttribute("data-id");
      var t = document.createElement("span");
      t.className = "continue__name";
      t.textContent = titleOf(c);
      var go = document.createElement("span");
      go.className = "continue__go";
      go.textContent = "Resume";
      link.appendChild(t);
      link.appendChild(go);
      contRow.appendChild(link);
    });
  }

  search.addEventListener("input", function () { state.q = search.value.trim().toLowerCase(); apply(); });
  sortSel.addEventListener("change", function () { state.sort = sortSel.value; store("sort", state.sort); apply(); });
  viewBtn.addEventListener("click", function () { state.list = !state.list; store("list", state.list ? "1" : "0"); apply(); });
  chips.addEventListener("click", function (e) {
    var b = e.target.closest("[data-filter]");
    if (!b) return;
    state.filter = b.getAttribute("data-filter");
    Array.prototype.forEach.call(chips.querySelectorAll(".chip"), function (c) { c.classList.toggle("is-on", c === b); });
    apply();
  });

  var savedSort = store("sort");
  if (savedSort && sortSel.querySelector('option[value="' + savedSort + '"]')) { state.sort = savedSort; sortSel.value = savedSort; }
  state.list = store("list") === "1";

  /* cards appear / change status while books render */
  if (window.MutationObserver) {
    observer = new MutationObserver(function () { apply(); });
  }
  apply();
})();
