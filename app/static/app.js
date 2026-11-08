// SPDX-License-Identifier: AGPL-3.0-or-later
// Copyright (C) 2026 UncleJS
// Shared helpers: theme toggle, local-time timestamps, confirm dialogs, CSRF-aware fetch.

(function () {
  "use strict";

  // ---- theme
  var root = document.documentElement;
  var toggle = document.getElementById("theme-toggle");
  if (toggle) {
    toggle.addEventListener("click", function () {
      var next = root.getAttribute("data-theme") === "light" ? "dark" : "light";
      root.setAttribute("data-theme", next);
      try { localStorage.setItem("kbot-theme", next); } catch (e) {}
    });
  }

  // ---- timestamps: UTC ISO -> local "yyyy-MM-dd HH:mm:ss"
  function pad(n) { return String(n).padStart(2, "0"); }
  function formatLocal(iso) {
    var d = new Date(iso);
    if (isNaN(d.getTime())) return iso || "";
    return d.getFullYear() + "-" + pad(d.getMonth() + 1) + "-" + pad(d.getDate()) + " " +
      pad(d.getHours()) + ":" + pad(d.getMinutes()) + ":" + pad(d.getSeconds());
  }
  function localizeTimes(scope) {
    (scope || document).querySelectorAll("time.ts[datetime]").forEach(function (el) {
      el.textContent = formatLocal(el.getAttribute("datetime"));
      el.title = el.getAttribute("datetime") + " (UTC)";
    });
  }

  // ---- confirm before destructive form posts
  document.addEventListener("submit", function (ev) {
    var msg = ev.target.getAttribute && ev.target.getAttribute("data-confirm");
    if (msg && !window.confirm(msg)) ev.preventDefault();
  }, true);

  function csrf() { return document.body.getAttribute("data-csrf") || ""; }
  function api(url, opts) {
    opts = opts || {};
    opts.headers = Object.assign({ "X-CSRF-Token": csrf(), "Accept": "application/json" }, opts.headers || {});
    opts.credentials = "same-origin";
    return fetch(url, opts);
  }

  localizeTimes(document);
  window.KBOT = { formatLocal: formatLocal, localizeTimes: localizeTimes, csrf: csrf, api: api };
})();
