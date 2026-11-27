// SPDX-License-Identifier: AGPL-3.0-or-later
// Register the service worker where the browser allows it (secure context only).
if ("serviceWorker" in navigator && window.isSecureContext) {
  navigator.serviceWorker.register("/sw.js").catch(function () { /* the app works without it */ });
}
