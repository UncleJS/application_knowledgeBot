// SPDX-License-Identifier: AGPL-3.0-or-later
// Copyright (C) 2026 UncleJS
// Chat page: conversations, streaming answers over SSE (fetch + ReadableStream), citations.

(function () {
  "use strict";
  var K = window.KBOT;
  var $ = function (id) { return document.getElementById(id); };
  var messagesEl = $("messages"), form = $("chat-form"), q = $("question"), sendBtn = $("send");
  var convEl = $("conversations"), sourcesEl = $("sources"), sourcesEmpty = $("sources-empty");
  var state = { convId: null, busy: false };

  // ---------------------------------------------------------------- minimal safe Markdown
  function esc(s) {
    return s.replace(/&/g, "&amp;").replace(/</g, "&lt;").replace(/>/g, "&gt;").replace(/"/g, "&quot;");
  }
  function inline(s) {
    return s
      .replace(/`([^`]+)`/g, "<code>$1</code>")
      .replace(/\*\*([^*]+)\*\*/g, "<strong>$1</strong>")
      .replace(/(^|[^*])\*([^*\s][^*]*)\*/g, "$1<em>$2</em>")
      .replace(/\[(\d{1,2})\]/g, '<a href="#" class="cite" data-n="$1">$1</a>');
  }
  function renderMarkdown(src) {
    var lines = esc(src || "").split("\n"), out = [], i = 0;
    while (i < lines.length) {
      var line = lines[i];
      if (/^```/.test(line)) {
        var code = []; i++;
        while (i < lines.length && !/^```/.test(lines[i])) { code.push(lines[i]); i++; }
        i++; out.push("<pre><code>" + code.join("\n") + "</code></pre>"); continue;
      }
      if (/^\s*\|.*\|\s*$/.test(line) && i + 1 < lines.length && /^\s*\|[\s:|-]+\|\s*$/.test(lines[i + 1])) {
        var cells = function (l) { return l.trim().replace(/^\||\|$/g, "").split("|"); };
        var html = "<table><thead><tr>" + cells(line).map(function (c) { return "<th>" + inline(c.trim()) + "</th>"; }).join("") + "</tr></thead><tbody>";
        i += 2;
        while (i < lines.length && /^\s*\|.*\|\s*$/.test(lines[i])) {
          html += "<tr>" + cells(lines[i]).map(function (c) { return "<td>" + inline(c.trim()) + "</td>"; }).join("") + "</tr>"; i++;
        }
        out.push(html + "</tbody></table>"); continue;
      }
      var m = line.match(/^(#{1,4})\s+(.*)$/);
      if (m) { out.push("<p><strong>" + inline(m[2]) + "</strong></p>"); i++; continue; }
      if (/^\s*([-*]|\d+[.)])\s+/.test(line)) {
        var ordered = /^\s*\d+[.)]\s+/.test(line), items = [];
        while (i < lines.length && /^\s*([-*]|\d+[.)])\s+/.test(lines[i])) {
          items.push("<li>" + inline(lines[i].replace(/^\s*([-*]|\d+[.)])\s+/, "")) + "</li>"); i++;
        }
        out.push((ordered ? "<ol>" : "<ul>") + items.join("") + (ordered ? "</ol>" : "</ul>")); continue;
      }
      if (!line.trim()) { i++; continue; }
      var para = [];
      while (i < lines.length && lines[i].trim() && !/^```|^\s*([-*]|\d+[.)])\s+|^#{1,4}\s/.test(lines[i])) { para.push(lines[i]); i++; }
      out.push("<p>" + inline(para.join("<br>")) + "</p>");
    }
    return out.join("");
  }

  // ---------------------------------------------------------------- sources panel
  function showSources(sources, highlight) {
    sourcesEl.innerHTML = "";
    sourcesEmpty.style.display = sources && sources.length ? "none" : "";
    (sources || []).forEach(function (s) {
      var li = document.createElement("li");
      li.id = "src-" + s.n;
      var href = "/documents/" + s.document_id + "/file" + (s.is_pdf && s.page_from ? "#page=" + s.page_from : "");
      li.innerHTML =
        '<div class="src-head"><span class="cite">' + s.n + '</span>' +
        '<a href="' + href + '" target="_blank" rel="noopener">' + esc(s.filename) + "</a>" +
        (s.page_label ? ' <small class="muted">' + esc(s.page_label) + "</small>" : "") + "</div>" +
        (s.heading ? '<div class="src-heading">' + esc(s.heading) + "</div>" : "") +
        '<div class="snippet">' + esc(s.snippet) + "</div>";
      sourcesEl.appendChild(li);
    });
    if (highlight) {
      var el = $("src-" + highlight);
      if (el) { el.classList.add("flash-hl"); el.scrollIntoView({ block: "nearest", behavior: "smooth" }); }
    }
  }

  function selectMessage(wrap) {
    messagesEl.querySelectorAll(".msg.assistant.selected").forEach(function (e) { e.classList.remove("selected"); });
    wrap.classList.add("selected");
    showSources(wrap._sources || []);
  }

  // ---------------------------------------------------------------- messages
  function addMessage(role, content, sources, createdUTC) {
    var empty = $("empty-state");
    if (empty) empty.remove();
    var wrap = document.createElement("div");
    wrap.className = "msg " + role;
    var meta = document.createElement("div");
    meta.className = "meta";
    meta.textContent = (role === "user" ? "You" : "Assistant") + (createdUTC ? " · " + K.formatLocal(createdUTC) : "");
    var bubble = document.createElement("div");
    bubble.className = "bubble";
    if (role === "user") bubble.textContent = content; else bubble.innerHTML = renderMarkdown(content);
    wrap.appendChild(meta); wrap.appendChild(bubble);
    wrap._sources = sources || [];
    if (role === "assistant") {
      wrap.addEventListener("click", function (ev) {
        var c = ev.target.closest(".cite");
        if (c) ev.preventDefault();
        selectMessage(wrap);
        if (c) showSources(wrap._sources, c.getAttribute("data-n"));
      });
    }
    messagesEl.appendChild(wrap);
    messagesEl.scrollTop = messagesEl.scrollHeight;
    return { wrap: wrap, bubble: bubble, meta: meta };
  }

  function clearMessages() {
    messagesEl.innerHTML = '<div class="empty-state" id="empty-state"><h2>Ask about your documents</h2>' +
      '<p class="muted">Answers come only from the indexed documents, with numbered citations you can open.</p></div>';
    showSources([]);
  }

  // ---------------------------------------------------------------- conversations
  function loadConversations() {
    return K.api("/api/conversations").then(function (r) { return r.json(); }).then(function (list) {
      convEl.innerHTML = "";
      list.forEach(function (c) {
        var li = document.createElement("li");
        if (c.id === state.convId) li.className = "active";
        var a = document.createElement("a");
        a.href = "?c=" + c.id; a.textContent = c.title; a.title = c.title + "\n" + K.formatLocal(c.updated_UTC);
        a.addEventListener("click", function (e) { e.preventDefault(); openConversation(c.id); });
        var del = document.createElement("button");
        del.type = "button"; del.title = "Delete conversation"; del.textContent = "×";
        del.addEventListener("click", function () {
          if (!confirm("Delete this conversation?")) return;
          K.api("/api/conversations/" + c.id, { method: "DELETE" }).then(function () {
            if (state.convId === c.id) newChat(); else loadConversations();
          });
        });
        li.appendChild(a); li.appendChild(del); convEl.appendChild(li);
      });
    });
  }

  function openConversation(id) {
    state.convId = id;
    history.replaceState(null, "", "?c=" + id);
    clearMessages();
    K.api("/api/conversations/" + id + "/messages").then(function (r) {
      if (!r.ok) throw new Error("not found");
      return r.json();
    }).then(function (msgs) {
      var last = null;
      msgs.forEach(function (m) {
        var v = addMessage(m.role, m.content, m.sources, m.created_UTC);
        if (m.role === "assistant") last = v.wrap;
      });
      if (last) selectMessage(last);
      loadConversations();
    }).catch(function () { newChat(); });
  }

  function newChat() {
    state.convId = null;
    history.replaceState(null, "", "/");
    clearMessages();
    loadConversations();
    q.focus();
  }

  // ---------------------------------------------------------------- streaming
  function parseSSE(buffer, onEvent) {
    var parts = buffer.split("\n\n");
    var rest = parts.pop();
    parts.forEach(function (block) {
      var ev = "message", data = "";
      block.split("\n").forEach(function (l) {
        if (l.indexOf("event: ") === 0) ev = l.slice(7);
        else if (l.indexOf("data: ") === 0) data += l.slice(6);
      });
      if (data) { try { onEvent(ev, JSON.parse(data)); } catch (e) { /* ignore */ } }
    });
    return rest;
  }

  function ask(text) {
    state.busy = true; sendBtn.disabled = true;
    addMessage("user", text, null, new Date().toISOString());
    var view = addMessage("assistant", "", []);
    var answer = "";
    view.bubble.innerHTML = '<span class="status-line typing">Thinking…</span>';
    selectMessage(view.wrap);

    function onEvent(ev, data) {
      if (ev === "conversation") {
        if (!state.convId) { state.convId = data.id; history.replaceState(null, "", "?c=" + data.id); loadConversations(); }
      } else if (ev === "status") {
        if (!answer) view.bubble.innerHTML = '<span class="status-line typing">' + esc(data.text) + "</span>";
      } else if (ev === "sources") {
        view.wrap._sources = data; showSources(data);
      } else if (ev === "token") {
        answer += data.t;
        view.bubble.innerHTML = renderMarkdown(answer);
        view.bubble.classList.add("typing");
        messagesEl.scrollTop = messagesEl.scrollHeight;
      } else if (ev === "done") {
        view.bubble.classList.remove("typing");
        view.meta.textContent = "Assistant · " + K.formatLocal(new Date().toISOString());
      } else if (ev === "error") {
        view.bubble.classList.remove("typing");
        view.bubble.innerHTML = renderMarkdown(answer) + '<p class="err-text">Error: ' + esc(data.error) + "</p>";
      }
    }

    K.api("/api/chat", {
      method: "POST",
      headers: { "Content-Type": "application/json", "Accept": "text/event-stream" },
      body: JSON.stringify({ message: text, conversation_id: state.convId }),
    }).then(function (r) {
      if (!r.ok) {
        return r.json().catch(function () { return {}; }).then(function (j) {
          if (r.status === 401) { location.href = "/login"; }
          throw new Error(j.error || j.detail || ("HTTP " + r.status));
        });
      }
      var reader = r.body.getReader(), dec = new TextDecoder(), buf = "";
      function pump() {
        return reader.read().then(function (res) {
          if (res.done) { parseSSE(buf + "\n\n", onEvent); return; }
          buf = parseSSE(buf + dec.decode(res.value, { stream: true }), onEvent);
          return pump();
        });
      }
      return pump();
    }).catch(function (e) {
      onEvent("error", { error: e.message || String(e) });
    }).finally(function () {
      state.busy = false; sendBtn.disabled = false; q.focus();
    });
  }

  form.addEventListener("submit", function (e) {
    e.preventDefault();
    var text = q.value.trim();
    if (!text || state.busy) return;
    q.value = "";
    ask(text);
  });
  q.addEventListener("keydown", function (e) {
    if (e.key === "Enter" && !e.shiftKey) { e.preventDefault(); form.requestSubmit(); }
  });
  $("new-chat").addEventListener("click", newChat);

  var initial = new URLSearchParams(location.search).get("c");
  if (initial && /^\d+$/.test(initial)) openConversation(parseInt(initial, 10)); else loadConversations();
})();
