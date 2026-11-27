// SPDX-License-Identifier: AGPL-3.0-or-later
/* readapdf service worker: caches only the static app shell.
 *
 * Deliberately NOT intercepted by this worker: audio, the JSON API, downloads
 * and pages. Range requests and live job state must never be served stale.
 */
"use strict";

var CACHE = "readapdf-shell-v3";
var SHELL = [
  "/static/css/app.css",
  "/static/js/player.js",
  "/static/js/live.js",
  "/static/js/home.js",
  "/static/js/library.js",
  "/static/fonts/inter-var.woff2",
  "/static/fonts/atkinson-400.woff2",
  "/static/fonts/atkinson-700.woff2",
  "/static/icons/icon-192.png",
  "/static/icons/icon-512.png",
  "/static/icons/icon-maskable-512.png",
  "/static/icons/icon.svg",
];

self.addEventListener("install", function (event) {
  event.waitUntil(
    caches.open(CACHE).then(function (cache) { return cache.addAll(SHELL); })
      .then(function () { return self.skipWaiting(); })
  );
});

self.addEventListener("activate", function (event) {
  event.waitUntil(
    caches.keys()
      .then(function (keys) {
        return Promise.all(keys.filter(function (key) { return key !== CACHE; })
          .map(function (key) { return caches.delete(key); }));
      })
      .then(function () { return self.clients.claim(); })
  );
});

self.addEventListener("fetch", function (event) {
  var request = event.request;
  var url = new URL(request.url);
  if (request.method === "GET" && url.origin === self.location.origin && url.pathname.indexOf("/static/") === 0) {
    /* stale-while-revalidate */
    event.respondWith(
      caches.open(CACHE).then(function (cache) {
        return cache.match(request).then(function (hit) {
          var fresh = fetch(request).then(function (response) {
            if (response && response.ok) cache.put(request, response.clone());
            return response;
          }).catch(function () { return hit; });
          return hit || fresh;
        });
      })
    );
  }
});
