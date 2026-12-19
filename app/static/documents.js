// SPDX-License-Identifier: AGPL-3.0-or-later
// Copyright (C) 2026 UncleJS
// Documents page: drag & drop upload and live status refresh while jobs are running.

(function () {
  "use strict";
  var zone = document.getElementById("dropzone");
  var input = document.getElementById("files");
  var label = document.getElementById("dropzone-text");

  function showCount() {
    var n = input.files ? input.files.length : 0;
    label.textContent = n ? n + " file(s) selected" : "Drop files here or click to choose";
  }
  if (zone && input) {
    input.addEventListener("change", showCount);
    ["dragenter", "dragover"].forEach(function (t) {
      zone.addEventListener(t, function (e) { e.preventDefault(); zone.classList.add("over"); });
    });
    ["dragleave", "drop"].forEach(function (t) {
      zone.addEventListener(t, function (e) { e.preventDefault(); zone.classList.remove("over"); });
    });
    zone.addEventListener("drop", function (e) {
      if (e.dataTransfer && e.dataTransfer.files.length) { input.files = e.dataTransfer.files; showCount(); }
    });
  }

  // Checkboxes that save their form on change (no inline handlers: the CSP forbids them).
  document.addEventListener("change", function (e) {
    var el = e.target;
    if (el && el.hasAttribute && el.hasAttribute("data-autosubmit") && el.form) el.form.submit();
  });

  var box = document.getElementById("documents-table");
  function busy() {
    var t = box && box.querySelector("table[data-busy]");
    return t && t.getAttribute("data-busy") === "1";
  }
  function refresh() {
    if (!box) return;
    if (!busy()) { setTimeout(refresh, 10000); return; }
    window.KBOT.api(box.getAttribute("data-refresh"), { headers: { Accept: "text/html" } })
      .then(function (r) { return r.ok ? r.text() : null; })
      .then(function (html) {
        if (html !== null) { box.innerHTML = html; window.KBOT.localizeTimes(box); }
      })
      .catch(function () {})
      .finally(function () { setTimeout(refresh, 3000); });
  }
  setTimeout(refresh, 3000);
})();
