/* Onboarding pages: sample behaviour only.
   No network, no storage, no HTML writes. The query string is data: it is compared
   with values that exist in the page, and only the matched page value is used. */
(function () {
  "use strict";
  var main = document.getElementById("main");
  if (!main) { return; }
  var region = document.querySelector("[data-status-region]");
  var timers = [];
  var tick = null;
  var userActed = false;

  function tokens(el) { return (el.getAttribute("data-show") || "").split(" "); }
  function allStates() {
    var list = [];
    Array.prototype.forEach.call(main.querySelectorAll("[data-show]"), function (el) {
      tokens(el).forEach(function (t) { if (t && list.indexOf(t) < 0) { list.push(t); } });
    });
    return list;
  }
  function pick(list, wanted, fallback) {
    var i = list.indexOf(wanted);
    return i >= 0 ? list[i] : fallback;
  }
  function clearTimers() {
    timers.forEach(function (t) { window.clearTimeout(t); });
    timers = [];
    if (tick) { window.clearInterval(tick); tick = null; }
  }
  function pad(n) { return (n < 10 ? "0" : "") + n; }
  function showTime(el, sec) { el.textContent = Math.floor(sec / 60) + ":" + pad(sec % 60); }

  function show(state, announce, reason) {
    clearTimers();
    var status = "";
    Array.prototype.forEach.call(main.querySelectorAll("[data-show]"), function (el) {
      var on = tokens(el).indexOf(state) >= 0;
      el.hidden = !on;
      if (on && !status && el.getAttribute("data-status")) { status = el.getAttribute("data-status"); }
      if (on && el.hasAttribute("data-title")) {
        var h = document.getElementById("tg-title"), s = document.getElementById("tg-sub");
        if (h) { h.textContent = el.getAttribute("data-title"); }
        if (s) { s.textContent = el.getAttribute("data-sub"); }
      }
    });
    Array.prototype.forEach.call(main.querySelectorAll("[data-reason]"), function (el) {
      el.hidden = el.getAttribute("data-reason") !== reason;
    });
    var mode = state.indexOf("voice") === 0 ? "voice" : state.indexOf("image") === 0 ? "image" : "manual";
    Array.prototype.forEach.call(main.querySelectorAll("[data-mode]"), function (b) {
      b.setAttribute("aria-pressed", b.getAttribute("data-mode") === mode ? "true" : "false");
    });
    if (announce && region && status) { region.textContent = status; }
    motion(state, announce);
    return status;
  }

  /* Simulated sequences. They only change what the page shows. */
  function motion(state, byClick) {
    main.setAttribute("data-current", state);
    var t = main.querySelector('[data-show~="' + state + '"] [data-timer]');
    if (t) {
      var sec = byClick ? 0 : parseInt(t.getAttribute("data-timer"), 10) || 0;
      showTime(t, sec);
      tick = window.setInterval(function () {
        sec += 1; showTime(t, sec);
        if (sec >= 120) { go("voice-recorded", true, undefined, !userActed); }
      }, 1000);
    }
    if (!byClick) { return; }
    if (state === "voice-reading") { timers.push(window.setTimeout(function () { go("voice-filled", true); }, 2500)); }
    if (state === "image-reading") { timers.push(window.setTimeout(function () { go("image-filled", true); }, 2500)); }
    if (state === "waiting") { timers.push(window.setTimeout(function () { go("confirm", true); }, 4000)); }
  }

  var states = allStates();
  var reasons = Array.prototype.map.call(main.querySelectorAll("[data-reason]"), function (e) { return e.getAttribute("data-reason"); });
  var currentReason = reasons.length ? reasons[0] : "";

  function visible(el) { return !!el && !el.closest("[hidden]"); }
  function firstVisible(sel) {
    var list = main.querySelectorAll(sel);
    for (var i = 0; i < list.length; i++) { if (visible(list[i])) { return list[i]; } }
    return null;
  }

  function go(state, byClick, reasonKey, noFocus) {
    var s = pick(states, state, main.getAttribute("data-default"));
    if (reasonKey) { currentReason = pick(reasons, reasonKey, currentReason); }
    show(s, byClick, currentReason);
    if (byClick && !noFocus) {
      var q = '[data-show~="' + s + '"]';
      var target = firstVisible(q + ' [tabindex="-1"], ' + q + '[tabindex="-1"]');
      if (!target) { target = firstVisible(q + ' h2, ' + q + ' button, ' + q + ' a'); }
      if (!target) { target = document.getElementById("tg-title"); }
      if (target) { if (!target.hasAttribute("tabindex") && !/^(A|BUTTON|INPUT)$/.test(target.tagName)) { target.setAttribute("tabindex", "-1"); } target.focus(); }
    }
  }

  /* Initial state from the query string (matched against states in the page). */
  var params = new URLSearchParams(window.location.search);
  var wantedReason = params.get("reason");
  if (wantedReason) { currentReason = pick(reasons, wantedReason, currentReason); }
  var first = pick(states, params.get("state"), main.getAttribute("data-default"));
  if (first !== main.getAttribute("data-default") || reasons.length) { show(first, false, currentReason); }
  else { main.setAttribute("data-current", first); }

  main.addEventListener("click", function (ev) {
    var node = ev.target;
    while (node && node !== main && !(node.getAttribute && (node.hasAttribute("data-goto") || node.hasAttribute("data-mode") || node.hasAttribute("data-copy") || node.id === "add-service" || node.id === "add-card"))) { node = node.parentNode; }
    if (!node || node === main) { return; }
    userActed = true;
    if (node.hasAttribute("data-mode")) {
      var m = node.getAttribute("data-mode");
      go(m === "manual" ? "manual" : m + "-ready", true);
      node.focus();
      return;
    }
    if (node.hasAttribute("data-copy")) { copySample(node.getAttribute("data-copy")); return; }
    if (node.id === "add-service") { addService(); return; }
    if (node.id === "add-card") { addCard(); return; }
    var reasonKey = node.getAttribute("data-reason-goto");
    go(node.getAttribute("data-goto"), true, reasonKey);
  });

  function copySample(id) {
    var src = document.getElementById(id);
    if (!src) { return; }
    function notAvailable() { if (region) { region.textContent = "Copy not available"; } }
    try {
      if (navigator.clipboard && navigator.clipboard.writeText) {
        navigator.clipboard.writeText(src.textContent).then(function () {
          if (region) { region.textContent = "Link copied."; }
        }, notAvailable);
        return;
      }
    } catch (e) { /* fall through */ }
    notAvailable();
  }

  function addService() {
    var list = document.getElementById("svc-list");
    if (!list) { return; }
    var rows = list.querySelectorAll(".svc-row");
    var row = rows[rows.length - 1].cloneNode(true);
    Array.prototype.forEach.call(row.querySelectorAll("input"), function (i) { i.value = ""; });
    list.appendChild(row);
    var first = row.querySelector("input");
    if (first) { first.focus(); }
  }

  var cardCount = 0;
  function addCard() {
    var cards = main.querySelectorAll(".fcard");
    if (!cards.length) { return; }
    cardCount += 1;
    var card = cards[cards.length - 1].cloneNode(true);
    card.classList.remove("attn");
    Array.prototype.forEach.call(card.querySelectorAll(".tag"), function (t) { t.parentNode.removeChild(t); });
    var b = card.querySelector(".head b"); if (b) { b.textContent = "New service"; }
    Array.prototype.forEach.call(card.querySelectorAll("input"), function (i) {
      i.value = "";
      if (i.id) {
        var old = i.id; i.id = old + "-new" + cardCount;
        var l = card.querySelector('label[for="' + old + '"]'); if (l) { l.setAttribute("for", i.id); }
      }
    });
    cards[cards.length - 1].parentNode.appendChild(card);
    var f = card.querySelector("input"); if (f) { f.focus(); }
  }

  /* Opening hours: a switch hides or shows the times for that day. */
  Array.prototype.forEach.call(main.querySelectorAll(".day"), function (row) {
    var sw = row.querySelector('input[type="checkbox"]');
    if (!sw) { return; }
    sw.addEventListener("change", function () {
      Array.prototype.forEach.call(row.querySelectorAll("[data-open]"), function (e) { e.hidden = !sw.checked; });
      var c = row.querySelector("[data-closed]"); if (c) { c.hidden = sw.checked; }
      var t = row.querySelector("[data-sw-text]"); if (t) { t.textContent = sw.checked ? "Open" : "Closed"; }
    });
  });
})();
