/* Onboarding pages. Same-origin fetch to /api/* only. All server text is written with textContent.
   Nothing is stored in the browser: no cookies read, no web storage. A saved step is only a draft; the
   owner's Approve on Telegram is what makes it live. */
(function () {
  "use strict";
  var main = document.getElementById("main");
  if (!main) { return; }
  var page = main.getAttribute("data-page") || "";
  var region = document.querySelector("[data-status-region]");
  var SIGNIN = "/signin?next=/onboarding";
  var LOCAL_MSG = "Open this page on the computer that runs the agent.";
  var WRONG_MSG = "Something went wrong. Try again.";

  function say(text) { if (region) { region.textContent = text; } }
  function $(id) { return document.getElementById(id); }
  function all(sel, root) { return Array.prototype.slice.call((root || main).querySelectorAll(sel)); }
  function pad(n) { return (n < 10 ? "0" : "") + n; }
  function clock(sec) { sec = Math.max(0, sec); return Math.floor(sec / 60) + ":" + pad(sec % 60); }
  function el(tag, text, cls) {
    var n = document.createElement(tag);
    if (text !== undefined && text !== null) { n.textContent = String(text); }
    if (cls) { n.className = cls; }
    return n;
  }
  function setText(sel, text) { all(sel).forEach(function (n) { n.textContent = text; }); }

  /* ---- network ---- */
  function api(method, path, body) {
    var opts = {
      method: method,
      credentials: "same-origin",
      headers: { "Accept": "application/json", "Content-Type": "application/json" }
    };
    if (method !== "GET") { opts.body = JSON.stringify(body === undefined ? {} : body); }
    return fetch(path, opts).then(function (res) {
      if (res.status === 401) { window.location.assign(SIGNIN); }
      return res.text().then(function (txt) {
        var json = null;
        try { json = txt ? JSON.parse(txt) : null; } catch (e) { json = null; }
        return { status: res.status, json: json };
      });
    }, function () { return { status: 0, json: null }; });
  }

  /* ---- state toggling (the telegram page) ---- */
  function tokens(n) { return (n.getAttribute("data-show") || "").split(" "); }
  var states = [];
  all("[data-show]").forEach(function (n) {
    tokens(n).forEach(function (t) { if (t && states.indexOf(t) < 0) { states.push(t); } });
  });
  var currentView = main.getAttribute("data-default") || "";
  var currentReason = "";

  function show(state, announce, reason) {
    var status = "";
    currentView = state;
    if (reason !== undefined) { currentReason = reason; }
    all("[data-show]").forEach(function (n) {
      var on = tokens(n).indexOf(state) >= 0;
      n.hidden = !on;
      if (on && !status && n.getAttribute("data-status")) { status = n.getAttribute("data-status"); }
      if (on && n.hasAttribute("data-title")) {
        var h = $("tg-title"), s = $("tg-sub");
        if (h) { h.textContent = n.getAttribute("data-title"); }
        if (s) { s.textContent = n.getAttribute("data-sub"); }
      }
    });
    all("[data-reason]").forEach(function (n) { n.hidden = n.getAttribute("data-reason") !== currentReason; });
    main.setAttribute("data-current", state);
    if (announce && status) { say(status); }
  }
  function visible(n) { return !!n && !n.closest("[hidden]"); }
  function go(state, byUser, reason) {
    if (states.indexOf(state) < 0) { return; }
    show(state, byUser, reason);
    if (!byUser) { return; }
    var q = '[data-show~="' + state + '"]';
    var target = null;
    all(q + " h2, " + q + " button, " + q + " a").some(function (n) { if (visible(n)) { target = n; return true; } return false; });
    if (!target) { target = $("tg-title"); }
    if (target) {
      if (!target.hasAttribute("tabindex") && !/^(A|BUTTON|INPUT)$/.test(target.tagName)) { target.setAttribute("tabindex", "-1"); }
      target.focus();
    }
  }

  /* ---- forms (profile, services, hours, rules) ---- */
  var DAYS = ["mon", "tue", "wed", "thu", "fri", "sat", "sun"];
  var svcTemplate = null;

  function input(name) { return main.querySelector('[name="' + name + '"]'); }
  function val(name) { var n = input(name); return n ? n.value.trim() : ""; }
  function setVal(name, v) { var n = input(name); if (n) { n.value = (v === undefined || v === null) ? "" : String(v); } }
  function toInt(s) { s = String(s).trim(); return /^-?\d+$/.test(s) ? Number(s) : null; }
  function toPrice(s) { s = String(s).replace(/[,\s]/g, ""); return /^\d+(\.\d+)?$/.test(s) ? Number(s) : null; }
  function setSaved(text) { setText("[data-saved]", text); }

  function clearErrors() {
    all("[data-error-for]").forEach(function (n) { n.textContent = ""; });
    all(".row-err").forEach(function (n) { n.textContent = ""; });
    var fe = $("form-error"); if (fe) { fe.textContent = ""; }
    all("[aria-invalid]").forEach(function (n) { n.removeAttribute("aria-invalid"); });
  }
  function errorSlot(key) {
    var found = null, parts = key.split(".");
    all("[data-error-for]").some(function (n) { if (n.getAttribute("data-error-for") === key) { found = n; return true; } return false; });
    if (found) { return { slot: found, field: input(key) }; }
    var alt = "";
    if (parts[0] === "hours" && parts.length > 1) {
      var g = groups.filter(function (x) { return x.days.indexOf(parts[1]) >= 0; })[0];
      var gel = g && g.el;
      if (gel) {
        var fld = gel.querySelector('[data-range="' + (parts[2] || "0") + '"][data-field="' + (parts[3] === "close" ? "close" : "open") + '"]') || gel.querySelector("input[data-field]");
        var sl = gel.nextElementSibling;
        return { slot: sl && sl.classList.contains("row-err") ? sl : $("form-error"), field: fld, row: gel };
      }
    }
    else if (parts[0] === "follow_ups" && parts.length > 1) { alt = parts[1]; }
    if (alt) {
      all("[data-error-for]").some(function (n) { if (n.getAttribute("data-error-for") === alt) { found = n; return true; } return false; });
      if (found) { return { slot: found, field: input(alt) }; }
    }
    if (parts[0] === "services" && parts.length > 2 && /^\d+$/.test(parts[1])) {
      var rows = all(".svc-row"), row = rows[Number(parts[1])];
      if (row) {
        var slot = row.nextElementSibling;
        if (!slot || !slot.classList.contains("row-err")) { slot = null; }
        return { slot: slot, field: row.querySelector('[name="' + parts[2] + '"]'), row: row };
      }
    }
    return { slot: $("form-error"), field: null };
  }
  function showErrors(fields) {
    clearErrors();
    var first = null;
    Object.keys(fields || {}).forEach(function (key) {
      var t = errorSlot(key), msg = String(fields[key]);
      if (t.slot) { t.slot.textContent = t.slot.textContent ? t.slot.textContent + " " + msg : msg; }
      if (t.field) { t.field.setAttribute("aria-invalid", "true"); if (!first) { first = t.field; } }
    });
    if (!first) { first = $("form-error"); if (first && !first.hasAttribute("tabindex")) { first.setAttribute("tabindex", "-1"); } }
    if (first) { first.focus(); }
    say("Check the highlighted fields.");
  }

  function addServiceRow(data) {
    var list = $("svc-list");
    if (!list || !svcTemplate) { return null; }
    var row = svcTemplate.cloneNode(true);
    all("input", row).forEach(function (i) { i.value = ""; });
    if (data) {
      row.querySelector('[name="name"]').value = data.name || "";
      row.querySelector('[name="price"]').value = data.price === undefined ? "" : String(data.price);
      row.querySelector('[name="duration_min"]').value = data.duration_min === undefined ? "" : String(data.duration_min);
      row.querySelector('[name="aliases"]').value = (data.aliases || []).join(", ");
    }
    list.appendChild(row);
    var slot = el("p", "", "err row-err"); slot.setAttribute("role", "alert");
    list.appendChild(slot);
    return row;
  }

  /* ---- opening hours: days with identical hours share one row; the payload stays per day ---- */
  var DAY_LABELS = { mon: "Monday", tue: "Tuesday", wed: "Wednesday", thu: "Thursday", fri: "Friday", sat: "Saturday", sun: "Sunday" };
  var groups = [];

  function buildGroups(hours) {
    var by = {}, order = [];
    groups = [];
    DAYS.forEach(function (d) {
      var r = (hours[d] || []).map(function (x) { return { open: x.open || "", close: x.close || "" }; });
      var key = JSON.stringify(r);
      if (!by[key]) { by[key] = { days: [], ranges: r, open: r.length > 0 }; order.push(key); }
      by[key].days.push(d);
    });
    order.forEach(function (k) { groups.push(by[k]); });
    sortGroups();
  }
  function sortGroups() {
    groups = groups.filter(function (g) { return g.days.length; });
    groups.forEach(function (g) { g.days.sort(function (a, b) { return DAYS.indexOf(a) - DAYS.indexOf(b); }); });
    groups.sort(function (a, b) { return DAYS.indexOf(a.days[0]) - DAYS.indexOf(b.days[0]); });
  }
  function expandGroups() {
    var hours = {};
    DAYS.forEach(function (d) { hours[d] = []; });
    groups.forEach(function (g) {
      g.days.forEach(function (d) {
        hours[d] = g.open ? g.ranges.map(function (r) { return { open: r.open.trim(), close: r.close.trim() }; }) : [];
      });
    });
    return hours;
  }
  function chipTap(g, d) {
    if (g.days.indexOf(d) >= 0) {
      if (g.days.length < 2) { return; }
      g.days.splice(g.days.indexOf(d), 1);
      groups.push({ days: [d], ranges: g.ranges.map(function (r) { return { open: r.open, close: r.close }; }), open: g.open });
    } else {
      groups.forEach(function (o) { var i = o.days.indexOf(d); if (i >= 0) { o.days.splice(i, 1); } });
      g.days.push(d);
    }
    sortGroups();
    renderGroups(d);
  }
  function renderGroups(focusDay) {
    var host = $("hours-groups");
    if (!host) { return; }
    while (host.firstChild) { host.removeChild(host.firstChild); }
    var focusEl = null;
    groups.forEach(function (g, gi) {
      var row = el("div", "", "hgrp"); g.el = row;
      var chips = el("div", "", "hchips"); chips.setAttribute("role", "group");
      chips.setAttribute("aria-label", "Days that share these hours");
      DAYS.forEach(function (d) {
        var on = g.days.indexOf(d) >= 0;
        var c = el("button", DAY_LABELS[d].slice(0, 3), "hchip"); c.type = "button";
        c.setAttribute("aria-pressed", on ? "true" : "false");
        c.setAttribute("aria-label", DAY_LABELS[d] + (on ? ", in this row" : ", in another row"));
        c.addEventListener("click", function () { chipTap(g, d); });
        if (d === focusDay && on) { focusEl = c; }
        chips.appendChild(c);
      });
      row.appendChild(chips);
      var sw = el("label", "", "sw"), cb = document.createElement("input");
      cb.type = "checkbox"; cb.setAttribute("role", "switch"); cb.checked = g.open;
      cb.setAttribute("aria-label", "Open on " + g.days.map(function (d) { return DAY_LABELS[d]; }).join(", "));
      var st = el("span", g.open ? "Open" : "Closed");
      sw.appendChild(cb); sw.appendChild(st); row.appendChild(sw);
      var rng = el("div", "", "hrange");
      function paintRanges() {
        while (rng.firstChild) { rng.removeChild(rng.firstChild); }
        if (!g.open) { rng.appendChild(el("span", "Closed all day", "closed")); return; }
        g.ranges.forEach(function (r, ri) {
          var wrap = el("div", "", "hr");
          [["open", "opens"], ["close", "closes"]].forEach(function (f, fi) {
            if (fi) { var to = el("span", "to", "to"); to.setAttribute("aria-hidden", "true"); wrap.appendChild(to); }
            var box = el("div", "", "in"), inp = document.createElement("input");
            inp.type = "text"; inp.className = "mono"; inp.maxLength = 5; inp.placeholder = f[0] === "open" ? "09:00" : "17:00";
            inp.value = r[f[0]]; inp.setAttribute("data-range", String(ri)); inp.setAttribute("data-field", f[0]);
            inp.setAttribute("aria-label", g.days.map(function (d) { return DAY_LABELS[d]; }).join(", ") + " " + f[1]);
            inp.addEventListener("input", function () { r[f[0]] = inp.value; });
            box.appendChild(inp); wrap.appendChild(box);
          });
          rng.appendChild(wrap);
        });
      }
      cb.addEventListener("change", function () {
        g.open = cb.checked;
        if (g.open && !g.ranges.length) { g.ranges = [{ open: "", close: "" }]; }
        st.textContent = g.open ? "Open" : "Closed";
        paintRanges();
      });
      paintRanges();
      row.appendChild(rng);
      host.appendChild(row);
      var slot = el("p", "", "err row-err"); slot.setAttribute("role", "alert"); host.appendChild(slot);
    });
    if (focusEl) { focusEl.focus(); }
  }

  function fill(section, cfg, staged) {
    var s = staged && staged[section] ? staged[section].data : null;
    if (section === "profile") {
      var p = s || { business_name: cfg.business_name, business_type: cfg.business_type, phone: cfg.contact.phone,
                     address: cfg.contact.address, signature: cfg.signature };
      ["business_name", "business_type", "phone", "address", "signature"].forEach(function (k) { setVal(k, p[k]); });
      setText('[data-config="timezone"]', cfg.timezone);
      setText('[data-config="currency"]', cfg.currency);
    } else if (section === "services") {
      var list = (s && s.services) || cfg.services || [];
      setText('[data-config="currency"]', cfg.currency);
      var sl = $("svc-list");
      if (sl && !svcTemplate) { svcTemplate = sl.querySelector(".svc-row"); svcTemplate.parentNode.removeChild(svcTemplate); }
      all(".svc-row").forEach(function (n) { n.parentNode.removeChild(n); });
      all(".row-err").forEach(function (n) { n.parentNode.removeChild(n); });
      if (!list.length) { list = [null]; }
      list.forEach(function (d) { addServiceRow(d); });
    } else if (section === "hours") {
      var h = s || { hours: cfg.hours, appointment_minutes: cfg.appointment_minutes, buffer_minutes: cfg.buffer_minutes };
      buildGroups(h.hours || {});
      renderGroups();
      setVal("appointment_minutes", h.appointment_minutes);
      setVal("buffer_minutes", h.buffer_minutes);
    } else if (section === "rules") {
      var r = s || { follow_ups: cfg.follow_ups, reminder_hours_before: cfg.reminder_hours_before };
      setVal("after_days", r.follow_ups.after_days);
      setVal("reminder_hours_before", r.reminder_hours_before);
      all('input[name="max_follow_ups"]').forEach(function (i) { i.checked = i.value === String(r.follow_ups.max_follow_ups); });
    }
    setSaved(staged && staged[section] ? "Draft saved" : "Not saved yet");
  }

  function collect(section) {
    if (section === "profile") {
      return { business_name: val("business_name"), business_type: val("business_type"), phone: val("phone"),
               address: val("address"), signature: val("signature") };
    }
    if (section === "services") {
      var out = [];
      all(".svc-row").forEach(function (row) {
        function f(k) { return row.querySelector('[name="' + k + '"]').value.trim(); }
        var blank = !f("name") && !f("price") && !f("duration_min") && !f("aliases");
        if (blank && all(".svc-row").length > 1) { return; }
        var aliases = f("aliases") ? f("aliases").split(",").map(function (a) { return a.trim(); }).filter(function (a) { return a; }) : [];
        out.push({ name: f("name"), price: toPrice(f("price")), duration_min: toInt(f("duration_min")), aliases: aliases });
      });
      return { services: out };
    }
    if (section === "hours") {
      var hours = expandGroups();
      return { hours: hours, appointment_minutes: toInt(val("appointment_minutes")), buffer_minutes: toInt(val("buffer_minutes")) };
    }
    var chosen = main.querySelector('input[name="max_follow_ups"]:checked');
    return { follow_ups: { after_days: toInt(val("after_days")), max_follow_ups: chosen ? Number(chosen.value) : null },
             reminder_hours_before: toInt(val("reminder_hours_before")) };
  }

  function formPage() {
    var next = $("next");
    api("GET", "/api/onboarding/state").then(function (r) {
      if (r.status !== 200 || !r.json) { say(WRONG_MSG); return; }
      fill(page, r.json.config, r.json.staged);
    });
    var form = $("onb-form");
    if (form) {
      /* Defensive: no <form> exists on these pages, but never allow a native submit. */
      form.addEventListener("submit", function (ev) { ev.preventDefault(); });
      form.addEventListener("keydown", function (ev) {
        if (ev.key !== "Enter" || ev.isComposing) { return; }
        var t = ev.target;
        if (!t || t.tagName !== "INPUT" || (t.type !== "text" && t.type !== "number")) { return; }
        ev.preventDefault();
        if (next) { next.click(); }
      });
    }
    var add = $("add-service");
    if (add) {
      add.addEventListener("click", function () {
        var row = addServiceRow(null);
        if (row) { row.querySelector("input").focus(); }
      });
    }
    if (!next) { return; }
    next.addEventListener("click", function (ev) {
      ev.preventDefault();
      if (next.getAttribute("aria-disabled") === "true") { return; }
      next.setAttribute("aria-disabled", "true");
      var href = next.getAttribute("href");
      api("PUT", "/api/onboarding/" + page, collect(page)).then(function (r) {
        next.removeAttribute("aria-disabled");
        if (r.status === 200) { setSaved("Draft saved"); window.location.assign(href); return; }
        if (r.status === 422 && r.json) { showErrors(r.json.fields || {}); return; }
        clearErrors();
        var fe = $("form-error"); if (fe) { fe.textContent = WRONG_MSG; }
        say(WRONG_MSG);
      });
    });
  }

  /* ---- telegram page ---- */
  var tg = { url: "", bot: "", expiresAt: 0, poll: null, tick: null, started: false };

  function safeUrl(u) {
    try {
      var p = new URL(u);
      return p.protocol === "https:" && p.hostname === "t.me" ? p.href : "";
    } catch (e) { return ""; }
  }
  function setBot(name) {
    if (name) { tg.bot = name; }
    setText("[data-bot]", tg.bot);
    var row = $("tg-bot-row"); if (row) { row.hidden = !tg.bot; }
  }
  function renderCountdown() {
    var left = Math.round((tg.expiresAt - Date.now()) / 1000);
    setText("[data-countdown]", clock(tg.expiresAt ? left : 0));
  }
  function startTick() {
    if (tg.tick) { window.clearInterval(tg.tick); }
    renderCountdown();
    tg.tick = window.setInterval(renderCountdown, 1000);
  }
  function stopPoll() { if (tg.poll) { window.clearInterval(tg.poll); tg.poll = null; } }
  function polling() { return currentView === "connect" || currentView === "waiting" || currentView === "confirm"; }
  function startPoll() {
    stopPoll();
    tg.poll = window.setInterval(function () { if (!document.hidden && polling()) { refresh(); } }, 2000);
  }
  function fillAccount(acct) {
    var name = acct && acct.name ? acct.name : "", user = acct && acct.username ? acct.username : "";
    var label = name ? name + (user ? " (@" + user + ")" : "") : (user ? "@" + user : "Connected");
    var a = $("tg-account"); if (a) { a.textContent = label; }
    var when = acct && acct.connected_at ? acct.connected_at : "";
    var wr = $("tg-when-row"), w = $("tg-when");
    if (wr && w) {
      var d = new Date(when);
      w.textContent = isNaN(d.getTime()) ? when : d.toLocaleString();
      wr.hidden = !when;
    }
    setBot("");
  }
  function fillCandidate(acct) {
    var name = acct && acct.name ? acct.name : "", user = acct && acct.username ? acct.username : "";
    var nameEl = $("tg-name"), userEl = $("tg-user"), av = $("tg-avatar");
    if (nameEl) { nameEl.textContent = name || "Telegram user"; }
    if (userEl) { userEl.textContent = user ? "@" + user : ""; userEl.hidden = !user; }
    if (av) { av.textContent = Array.from(name || "?").slice(0, 2).join("").toUpperCase(); }
  }
  function failView(reason) {
    stopPoll();
    go("failed", true, reason);
  }
  function httpFail(r) {
    if (r.status === 403) { failView("local"); return true; }
    if (r.status === 0 || r.status >= 500) { failView("error"); return true; }
    return false;
  }
  function apply(j, initial) {
    if (!j) { return; }
    if (j.expires_in !== null && j.expires_in !== undefined) { tg.expiresAt = Date.now() + j.expires_in * 1000; startTick(); }
    if (j.state === "connected") {
      stopPoll(); fillAccount(j.account); go("connected", !initial);
    } else if (j.state === "confirm") {
      fillCandidate(j.account);
      if (currentView !== "confirm") { go("confirm", true); }
      if (!tg.poll) { startPoll(); }
    } else if (j.state === "waiting") {
      if (initial) { go("waiting", false); }
      else if (currentView !== "connect" && currentView !== "waiting") { go("waiting", true); }
      if (!tg.poll) { startPoll(); }
    } else if (j.state === "expired" || j.state === "used" || j.state === "blocked" || j.state === "unreachable") {
      if (initial && !tg.started) { go("intro", false); return; }
      var reason = j.state === "used" ? (j.reason === "unconfirmed" ? "unconfirmed" : "used") : j.state;
      failView(reason);
    } else if (initial) {
      go("intro", false);
    }
  }
  function refresh(initial, done) {
    return api("GET", "/api/telegram/link/status").then(function (r) {
      if (r.status === 200) { apply(r.json, initial); }
      else if (initial) {
        if (r.status === 403) { go("failed", false, "local"); } else { go("intro", false); }
      } else { httpFail(r); }
      if (done) { done(r); }
    });
  }
  function makeLink() {
    tg.started = true;
    return api("POST", "/api/telegram/link").then(function (r) {
      if (r.status === 200 && r.json) {
        tg.url = r.json.url || "";
        setBot(r.json.bot);
        var code = $("tg-code"); if (code) { code.textContent = r.json.code || ""; }
        var link = $("tg-link"); if (link) { link.hidden = true; link.textContent = ""; }
        var open = $("tg-open"), safe = safeUrl(tg.url);
        if (open) {
          if (safe) { open.setAttribute("href", safe); open.hidden = false; }
          else { open.removeAttribute("href"); open.hidden = true; }
        }
        tg.expiresAt = Date.now() + (r.json.expires_in || 600) * 1000;
        startTick();
        go("connect", true, "");
        startPoll();
      } else if (r.status === 409 && r.json && r.json.error === "owner_set_in_env") {
        refresh(false);
      } else if (r.status === 409) {
        failView("disabled");
      } else if (r.status === 502) {
        failView("unreachable");
      } else if (!httpFail(r)) {
        failView("error");
      }
    });
  }
  function copyLink() {
    var link = $("tg-link");
    function notAvailable() {
      if (link) { link.textContent = safeUrl(tg.url); link.hidden = false; }
      say("Copy not available. Select the link and copy it.");
    }
    try {
      if (navigator.clipboard && navigator.clipboard.writeText && safeUrl(tg.url)) {
        navigator.clipboard.writeText(safeUrl(tg.url)).then(function () { say("Link copied."); }, notAvailable);
        return;
      }
    } catch (e) { /* fall through */ }
    notAvailable();
  }
  function answer(yes) {
    return api("POST", "/api/telegram/link/confirm", { answer: yes ? "yes" : "no" }).then(function (r) {
      if (r.status === 200 && r.json) {
        if (yes) { stopPoll(); fillAccount(r.json.account); go("connected", true); }
        else { failView("unconfirmed"); }
      } else if (r.status === 410) { failView("expired"); }
      else if (r.status === 502 && r.json) { failView(r.json.error === "blocked" ? "blocked" : "unreachable"); }
      else if (r.status === 409) { refresh(false); }
      else if (!httpFail(r)) { failView("error"); }
    });
  }
  function sendTest() {
    return api("POST", "/api/telegram/test").then(function (r) {
      if (r.status === 200) { say("Test message sent. Check Telegram."); }
      else if (r.status === 409) { say("Connect Telegram first."); }
      else if (r.status === 403) { say(LOCAL_MSG); }
      else if (r.status === 502 && r.json && r.json.reason === "blocked") { say("Telegram says the bot is blocked. Unblock it and try again."); }
      else if (r.status === 502) { say("We could not reach Telegram. Try again in a moment."); }
      else { say(WRONG_MSG); }
    });
  }
  function telegramPage() {
    main.addEventListener("click", function (ev) {
      var node = ev.target;
      while (node && node !== main && !(node.getAttribute && (node.hasAttribute("data-action") || node.id === "tg-open"))) { node = node.parentNode; }
      if (!node || node === main) { return; }
      if (node.id === "tg-open") { go("waiting", true); return; }
      var act = node.getAttribute("data-action");
      if (act === "link") { makeLink(); }
      else if (act === "copy") { copyLink(); }
      else if (act === "reopen") { var u = safeUrl(tg.url); if (u) { window.open(u, "_blank", "noopener,noreferrer"); } else { makeLink(); } }
      else if (act === "yes") { answer(true); }
      else if (act === "no") { answer(false); }
      else if (act === "test") { sendTest(); }
      else if (act === "check") { refresh(false); }
    });
    document.addEventListener("visibilitychange", function () { if (!document.hidden && polling()) { refresh(false); } });
    refresh(true);
  }

  /* ---- review page ---- */
  var DAY_NAMES = { mon: "Monday", tue: "Tuesday", wed: "Wednesday", thu: "Thursday", fri: "Friday", sat: "Saturday", sun: "Sunday" };
  var submitPoll = null;

  function dl(id, rows) {
    var list = $(id); if (!list) { return; }
    while (list.firstChild) { list.removeChild(list.firstChild); }
    rows.forEach(function (r) {
      var d = el("div"); d.appendChild(el("dt", r[0])); d.appendChild(el("dd", r[1] === "" ? "Not set" : r[1])); list.appendChild(d);
    });
  }
  function note(slug, staged) {
    var n = main.querySelector('[data-rv-note="' + slug + '"]');
    if (n) { n.textContent = staged ? "Draft saved. Not live yet." : "Not changed. This shows your current settings."; }
  }
  function badge(id, ok, yes, no) {
    var b = $(id); if (!b) { return; }
    b.textContent = ok ? yes : no;
    b.className = "badge " + (ok ? "badge-acted" : "badge-paused");
  }
  function render(j) {
    var cfg = j.config, st = j.staged || {};
    var p = st.profile ? st.profile.data : { business_name: cfg.business_name, business_type: cfg.business_type, phone: cfg.contact.phone, address: cfg.contact.address, signature: cfg.signature };
    dl("rv-profile-list", [["Business", p.business_name], ["Business type", p.business_type], ["Google account email", j.google_email || (j.google && j.google.email) || ""], ["Phone", p.phone], ["Address", p.address],
      ["Signature", p.signature], ["Timezone and currency", cfg.timezone + ", " + cfg.currency]]);
    note("profile", !!st.profile);
    var sv = st.services ? st.services.data.services : cfg.services;
    var svRows = sv.map(function (s) { return [s.name, cfg.currency + " " + s.price + " (" + s.duration_min + " min)" + (s.aliases && s.aliases.length ? ", also: " + s.aliases.join(", ") : "")]; });
    ((st.services && st.services.data.removed) || []).forEach(function (n) { svRows.push(["Removed: " + n, "Not live until you approve"]); });
    dl("rv-services-list", svRows);
    note("services", !!st.services);
    var h = st.hours ? st.hours.data : { hours: cfg.hours, appointment_minutes: cfg.appointment_minutes, buffer_minutes: cfg.buffer_minutes };
    var rows = DAYS.map(function (d) {
      var r = (h.hours && h.hours[d]) || [];
      return [DAY_NAMES[d], r.length ? r.map(function (x) { return x.open + " to " + x.close; }).join(", ") : "Closed"];
    });
    rows.push(["Appointments", h.appointment_minutes + " min with a " + h.buffer_minutes + " min buffer"]);
    dl("rv-hours-list", rows);
    note("hours", !!st.hours);
    var ru = st.rules ? st.rules.data : { follow_ups: cfg.follow_ups, reminder_hours_before: cfg.reminder_hours_before };
    dl("rv-rules-list", [["Follow-up", "After " + ru.follow_ups.after_days + " days, at most " + ru.follow_ups.max_follow_ups],
      ["Reminder", ru.reminder_hours_before + " hours before"]]);
    note("rules", !!st.rules);
    setText('[data-config="business_name"]', p.business_name);
    setSaved(Object.keys(st).length ? "Draft saved" : "Nothing saved yet");
    var tgOk = !!(j.telegram && j.telegram.state === "connected");
    var tgOn = !!(j.telegram && j.telegram.enabled);
    badge("rv-tg-badge", tgOk, "Connected", tgOn ? "Not connected" : "Not used");
    var tl = $("rv-tg-link"); if (tl) { tl.hidden = tgOk || !tgOn; }
    var tw = $("rv-tg-warn"); if (tw) { tw.hidden = tgOk || !tgOn; }
    var gOk = !!(j.google && j.google.connected);
    badge("rv-g-badge", gOk, "Connected", "Not connected");
    var gl = $("rv-g-link"); if (gl) { gl.hidden = gOk; }
  }
  function result(text, links) {
    var box = $("rv-result"); if (!box) { return; }
    box.hidden = false;
    setText("[data-result]", text);
    ["rv-monitor", "rv-tg-back"].forEach(function (id) { var a = $(id); if (a) { a.hidden = (links || []).indexOf(id) < 0; } });
    say(text);
  }
  function pollSubmit() {
    if (submitPoll) { window.clearInterval(submitPoll); }
    submitPoll = window.setInterval(function () {
      api("GET", "/api/onboarding/submit/status").then(function (r) {
        if (r.status !== 200 || !r.json) { return; }
        var s = r.json.state;
        if (s === "approved") { window.clearInterval(submitPoll); submitPoll = null; result("Saved. Your settings are live.", ["rv-monitor"]); }
        else if (s === "rejected") { window.clearInterval(submitPoll); submitPoll = null; result("You rejected it on Telegram. Nothing changed."); }
        else if (s === "superseded") { window.clearInterval(submitPoll); submitPoll = null; result("A newer request replaced this one. Check Telegram."); }
      });
    }, 3000);
  }
  function reviewPage() {
    var btn = $("rv-submit");
    api("GET", "/api/onboarding/state").then(function (r) {
      if (r.status !== 200 || !r.json) { say(WRONG_MSG); return; }
      render(r.json);
      var s = r.json.submit && r.json.submit.state;
      if (s === "pending") { result("Waiting for your approval on Telegram."); pollSubmit(); }
      else if (s === "approved") { result("Saved. Your settings are live.", ["rv-monitor"]); }
    });
    if (!btn) { return; }
    btn.addEventListener("click", function () {
      btn.disabled = true;
      var fe = $("form-error"); if (fe) { fe.textContent = ""; }
      api("POST", "/api/onboarding/submit").then(function (r) {
        btn.disabled = false;
        if (r.status === 200 && r.json) {
          result(r.json.delivery === "queued"
            ? "Queued. The request reaches Telegram when you next message the bot."
            : "Sent. Approve it on Telegram to make it live.");
          pollSubmit();
        } else if (r.status === 409 && r.json && r.json.error === "telegram_not_connected") {
          result("Connect Telegram first.", ["rv-tg-back"]);
        } else if (r.status === 409 && r.json) {
          result(String(r.json.message || WRONG_MSG));
        } else { result(WRONG_MSG); }
      });
    });
  }

  if (page === "telegram") { telegramPage(); }
  else if (page === "review") { reviewPage(); }
  else if (page === "profile" || page === "services" || page === "hours" || page === "rules") { formPage(); }
})();
