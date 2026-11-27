// SPDX-License-Identifier: AGPL-3.0-or-later
/* Rename / re-voice / re-render / delete controls on the book page (moved out of an inline script for the CSP). */
(function () {
  var admin = document.getElementById("book-menu");
  if (!admin) return;
  var bookId = admin.getAttribute("data-book-id");
  var bookTitle = admin.getAttribute("data-book-title") || "";
  var url = "/api/books/" + bookId;
  document.addEventListener("click", function (e) { if (admin.open && !admin.contains(e.target)) admin.open = false; });
  function fail(r) { return r.json().then(function (j) { alert(j.error || "Request failed"); }); }
  document.getElementById("rename-book").onclick = function () {
    var t = prompt("New title:", bookTitle);
    if (!t || !t.trim()) return;
    fetch(url, {method: "PATCH", headers: {"Content-Type": "application/json"},
                body: JSON.stringify({title: t})})
      .then(function (r) { return r.ok ? location.reload() : fail(r); });
  };
  document.getElementById("revoice-book").onclick = function () {
    var voice = document.getElementById("book-voice").value;
    fetch(url, {method: "PATCH", headers: {"Content-Type": "application/json"},
                body: JSON.stringify({voice: voice})})
      .then(function (r) {
        if (!r.ok) return fail(r);
        return fetch("/book/" + bookId + "/reprocess", {method: "POST", headers: {"Content-Type": "application/json"},
                                                       body: JSON.stringify({fresh: true})})
          .then(function (r2) { return r2.ok ? location.reload() : fail(r2); });
      });
  };
  document.getElementById("rerender-book").onclick = function () {
    if (!confirm("Re-render every chapter from scratch? Finished chapters are discarded.")) return;
    fetch("/book/" + bookId + "/reprocess", {method: "POST", headers: {"Content-Type": "application/json"},
                                            body: JSON.stringify({fresh: true})})
      .then(function (r) { return r.ok ? location.reload() : fail(r); });
  };
  document.getElementById("delete-book").onclick = function () {
    if (!confirm("Delete this book and its audio? This cannot be undone.")) return;
    fetch(url, {method: "DELETE"})
      .then(function (r) { return r.ok ? (location.href = "/") : fail(r); });
  };
})();
