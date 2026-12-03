/* App pages: live data layer.
   Same-origin GET on load, summary polled every 5 s while the tab is visible.
   All text is set with textContent. No storage, no external URLs, no HTML writes.
   The query string is never read for state: the data decides the page state.
   Page modules sit in the PAGES table. */
(function () {
  "use strict";
  var main = document.getElementById("main");
  if (!main) { return; }
  var region = document.querySelector("[data-status-region]");
  var pageId = main.getAttribute("data-page") || "";
  var SVG_NS = (document.querySelector("svg.sprite") || document.documentElement).namespaceURI;
  var NEXT_ALLOWED = ["/app/dashboard", "/app/activity", "/app/approvals", "/app/integrations", "/app/telegram",
    "/app/settings/business", "/app/settings/services", "/app/settings/hours", "/app/settings/automation",
    "/app/settings/autonomy", "/app/settings/notifications", "/app/settings/telegram"];
  var LOCAL_ONLY = "Do this on the computer that runs the agent.";
  var S = { summary: null, ok: false, loaded: false, seen: null, toastTimer: null };

  /* ---------- small helpers ---------- */
  function list(sel, root) { return Array.prototype.slice.call((root || document).querySelectorAll(sel)); }
  function one(sel, root) { return (root || document).querySelector(sel); }
  function say(text) {
    if (!region) { return; }
    region.textContent = "";
    window.setTimeout(function () { region.textContent = text; }, 40);
  }
  function focusEl(el) {
    if (!el) { return; }
    if (!el.hasAttribute("tabindex") && !/^(A|BUTTON|INPUT|SELECT|TEXTAREA)$/.test(el.tagName)) { el.setAttribute("tabindex", "-1"); }
    el.focus();
  }
  function isHidden(el) { return !el || !!el.closest("[hidden]"); }
  function clear(el) { while (el && el.firstChild) { el.removeChild(el.firstChild); } }
  function el(tag, cls, text) {
    var e = document.createElement(tag);
    if (cls) { e.className = cls; }
    if (text !== undefined && text !== null) { e.textContent = String(text); }
    return e;
  }
  function add(parent) {
    for (var i = 1; i < arguments.length; i += 1) { if (arguments[i]) { parent.appendChild(arguments[i]); } }
    return parent;
  }
  function icon(name) {
    var s = document.createElementNS(SVG_NS, "svg");
    s.setAttribute("class", "i");
    s.setAttribute("aria-hidden", "true");
    s.setAttribute("focusable", "false");
    var u = document.createElementNS(SVG_NS, "use");
    u.setAttribute("href", "#i-" + name);
    s.appendChild(u);
    return s;
  }
  function setText(sel, text, root) { list(sel, root).forEach(function (e) { e.textContent = text; }); }
  function toast(text) {
    var t = one("[data-toast]");
    if (t) {
      t.textContent = text;
      t.hidden = false;
      if (S.toastTimer) { window.clearTimeout(S.toastTimer); }
      S.toastTimer = window.setTimeout(function () { t.hidden = true; }, 7000);
    }
    say(text);
  }

  /* ---------- time and money (all from the data, in the business timezone) ---------- */
  function tz() { return (S.summary && S.summary.timezone) || "UTC"; }
  function fmt(iso, opts) {
    if (!iso) { return ""; }
    var d = new Date(iso);
    if (isNaN(d.getTime())) { return ""; }
    try { return new Intl.DateTimeFormat("en-GB", Object.assign({ timeZone: tz() }, opts)).format(d); }
    catch (e) { return new Intl.DateTimeFormat("en-GB", opts).format(d); }
  }
  function hhmm(iso) { return fmt(iso, { hour: "2-digit", minute: "2-digit", hour12: false }); }
  function hhmmss(iso) { return fmt(iso, { hour: "2-digit", minute: "2-digit", second: "2-digit", hour12: false }); }
  function dayTime(iso) { return fmt(iso, { weekday: "short", day: "numeric", month: "short", hour: "2-digit", minute: "2-digit", hour12: false }); }
  function dateTime(iso) { return fmt(iso, { day: "numeric", month: "short", hour: "2-digit", minute: "2-digit", hour12: false }); }
  function rel(iso) {
    if (!iso) { return ""; }
    var base = S.summary && S.summary.now ? new Date(S.summary.now).getTime() : Date.now();
    var sec = Math.round((base - new Date(iso).getTime()) / 1000);
    if (isNaN(sec)) { return ""; }
    if (sec < 60) { return "just now"; }
    var m = Math.round(sec / 60);
    if (m < 60) { return m + (m === 1 ? " minute ago" : " minutes ago"); }
    var h = Math.round(m / 60);
    if (h < 48) { return h + (h === 1 ? " hour ago" : " hours ago"); }
    return Math.round(h / 24) + " days ago";
  }
  function money(v, cur) {
    if (v === null || v === undefined) { return ""; }
    try { return new Intl.NumberFormat("en", { style: "currency", currency: cur || "NGN", maximumFractionDigits: 0 }).format(v); }
    catch (e) { return (cur ? cur + " " : "") + v; }
  }
  var WEEKDAYS = ["Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday"];
  function tickText(n) {
    n = Number(n) || 60;
    if (n === 60) { return "minute"; }
    if (n % 60 === 0) { return (n / 60) + " minutes"; }
    return n + " seconds";
  }

  /* ---------- network ---------- */
  function goSignin() {
    var p = window.location.pathname;
    var next = NEXT_ALLOWED.indexOf(p) >= 0 ? p : "/app/dashboard";
    window.location.assign("/signin?next=" + encodeURIComponent(next));
  }
  /* Resolves {status, data, net}. net is true when the request never got an answer. */
  function call(method, url, body) {
    var opts = { method: method, credentials: "same-origin", headers: { "Accept": "application/json" } };
    if (method === "POST" || method === "PUT") {
      opts.headers["Content-Type"] = "application/json";
      opts.body = JSON.stringify(body || {});
    }
    return fetch(url, opts).then(function (r) {
      if (r.status === 401) { goSignin(); }
      return r.text().then(function (t) {
        var d = null;
        try { d = t ? JSON.parse(t) : null; } catch (e) { d = null; }
        return { status: r.status, data: d, net: false };
      });
    }, function () { return { status: 0, data: null, net: true }; });
  }
  function good(res) { return res && !res.net && res.status >= 200 && res.status < 300 && res.data; }
  function say409(res, fallback) {
    var d = res && res.data;
    return (d && (d.message || d.error)) || fallback || "Something went wrong. Try again.";
  }

  /* ---------- page state ---------- */
  var content = one("[data-content]", main);
  function showEls(sel, on) { list(sel, main).forEach(function (e) { e.hidden = !on; }); }
  function setLoading(on) {
    main.setAttribute("aria-busy", on ? "true" : "false");
    showEls('[data-state="loading"]', on);
    if (on && content) { content.hidden = true; }
  }
  function setError(on) { showEls('[data-state="error"]', on); if (on && content) { content.hidden = true; } }
  function setLost(on) { showEls('[data-state="lost"]', on); }
  function setEmpty(on) {
    showEls('[data-state="empty"]', on);
    if (content) { content.hidden = on; }
  }
  function onFail(res) {
    var server = res && (res.net || res.status >= 500);
    if (S.loaded && server) { setLost(true); return; }
    if (S.loaded) { return; }
    setLoading(false);
    setError(true);
  }

  /* ---------- shell: sidebar, top bar, banners ---------- */
  function badgeFor(state, labels) {
    var map = {
      connected: ["badge-acted", "circle-check", "Connected"],
      needs_attention: ["badge-failed", "alert", "Needs attention"],
      turned_off: ["badge-neutral", "circle", "Switched off"],
      disconnected: ["badge-failed", "alert", "Not connected"],
      not_connected: ["badge-failed", "alert", "Not connected"],
      not_enabled: ["badge-neutral", "circle", "Not enabled"]
    };
    var m = map[state] || map.disconnected;
    var b = el("span", "badge " + m[0]);
    add(b, icon(m[1]));
    b.appendChild(document.createTextNode((labels && labels[state]) || m[2]));
    return b;
  }
  function outcomeBadge(outcome) {
    var map = {
      "Acted": ["badge-acted", "check"], "Asked owner": ["badge-asked", "message"],
      "Paused": ["badge-paused", "pause"], "Failed": ["badge-failed", "alert"], "Logged": ["badge-neutral", "circle"]
    };
    var m = map[outcome] || map.Logged;
    var b = el("span", "badge " + m[0]);
    add(b, icon(m[1]));
    b.appendChild(document.createTextNode(outcome));
    return b;
  }
  var SOURCES = { email: "Email", telegram: "Telegram", whatsapp: "WhatsApp", web: "This site", scheduler: "Scheduler", system: "System" };
  var PAUSED_TEXT = "The agent is paused. It sends no customer emails and reads no new email. You still get messages on Telegram.";

  function renderShell() {
    var s = S.summary;
    if (!s) { return; }
    setText('[data-bind="business"]', s.business_name || "Your business");
    var tzText = s.timezone || "";
    if (s.demo && s.demo.enabled) { tzText += ". Demo mode: 1 day = " + s.demo.minutes_per_day + " min"; }
    setText('[data-bind="tz"]', tzText);
    var p = !!s.paused;
    list("[data-when]").forEach(function (e) { e.hidden = (e.getAttribute("data-when") === "paused") !== p; });
    list("[data-paused-banner]").forEach(function (e) { e.hidden = !p; });
    setText("[data-paused-text]", PAUSED_TEXT);
    setText("[data-pause-label]", p ? "Resume" : "Pause");
    var n = (s.counts && s.counts.waiting) || 0;
    list("[data-count]").forEach(function (e) {
      e.textContent = String(n);
      if (e.parentNode && e.parentNode.classList.contains("cnt")) { e.parentNode.hidden = n === 0; }
    });
    var tg = s.telegram || {};
    var wa = s.owner_channel === "whatsapp";
    setText("[data-owner-channel]", wa ? "WhatsApp" : "Telegram");
    var on = !wa && !!tg.connected;
    list("[data-tg]").forEach(function (e) {
      e.hidden = wa || (e.getAttribute("data-tg") === "off") !== !on;
    });
    var tb = one('[data-banner="telegram"]');
    if (tb) {
      var show = !!(tg.enabled && !tg.connected);
      tb.hidden = !show;
      var q = (s.counts && s.counts.queued_owner_messages) || 0;
      setText("[data-banner-text]", "The agent cannot message you. Requests wait on the Approvals page. Messages for you are held and delivered when Telegram is connected again." +
        (q > 0 ? " " + q + (q === 1 ? " message is" : " messages are") + " waiting to reach you." : ""), tb);
    }
    var c = s.connections || {};
    var gb = one('[data-banner="gmail"]');
    if (gb) { gb.hidden = !(c.gmail && (c.gmail.state === "disconnected" || c.gmail.state === "needs_attention")) || !(pageId === "dashboard" || pageId === "integrations"); }
    var ob = one('[data-banner="gmail-off"]');
    if (ob) { ob.hidden = !(c.gmail && c.gmail.state === "turned_off") || !(pageId === "dashboard" || pageId === "integrations"); }
    var sb = one('[data-banner="sheets"]');
    if (sb) { sb.hidden = !(c.sheets && (c.sheets.state === "needs_attention" || c.sheets.state === "disconnected")) || !!(c.gmail && c.gmail.state === "disconnected"); }
    var fb = one("[data-failed-banner]");
    if (fb) {
      var f = (s.counts && s.counts.failed_today) || 0;
      fb.hidden = f === 0;
      setText("[data-failed-text]", f + (f === 1 ? " action failed today. " : " actions failed today. ") + "Open the rows marked Failed to see why.", fb);
    }
  }

  /* ---------- pause / resume, Google reconnect, test message ---------- */
  function togglePause() {
    if (!S.summary) { return; }
    var path = S.summary.paused ? "/api/app/resume" : "/api/app/pause";
    call("POST", path, {}).then(function (res) {
      if (good(res) && typeof res.data.paused === "boolean") {
        S.summary.paused = res.data.paused;
        renderShell();
        say(res.data.paused ? PAUSED_TEXT : "The agent is running.");
        var ch = res.data.owner_channel === "WhatsApp" ? "WhatsApp" : "Telegram";
        var ntc = res.data.owner_notice;
        if (ntc === "sent") { toast(ch + " was told."); }
        else if (ntc === "queued") { toast("The " + ch + " message is waiting to be delivered."); }
        else if (ntc === "failed") {
          toast(res.data.paused ? "The agent is paused, but the " + ch + " message could not be sent."
                                : "The agent has resumed, but the " + ch + " message could not be sent.");
        }
        if (isHidden(document.activeElement) || document.activeElement === document.body) {
          focusEl(one(".top [data-pause]"));
        }
        pollSummary();
      } else {
        toast(res.status === 403 ? LOCAL_ONLY : say409(res, "Could not change the pause setting. Try again."));
      }
    });
  }
  var gTimer = null;
  function pollGoogle(tries) {
    call("GET", "/auth/google/status").then(function (res) {
      var st = res.data && res.data.state;
      if (st === "connected") { G.changing = false; toast("Google is connected."); pollSummary(true); if (pageId === "integrations") { fetchIntegrations(); } return; }
      if (st === "error") {
        toast(G.changing ? NOT_FINISHED : ((res.data && res.data.message) || "Google sign-in did not finish. Try again."));
        G.changing = false;
        if (pageId === "integrations") { fetchIntegrations(); }
        return;
      }
      if (tries > 0) { gTimer = window.setTimeout(function () { pollGoogle(tries - 1); }, 2000); }
      else { toast("Still waiting for Google. Finish on Google's screen, then check again."); }
    });
  }
  function googleConnect(force) {
    if (gTimer) { window.clearTimeout(gTimer); }
    call("POST", "/auth/google/connect", force ? { reconnect: true } : {}).then(function (res) {
      if (res.status === 403) { toast(LOCAL_ONLY); return; }
      if (res.net || res.status >= 400) { toast("Could not start Google sign-in. Try again."); return; }
      toast("Finish signing in on Google's screen.");
      pollGoogle(60);
    });
  }
  function sendTest() {
    call("POST", "/api/telegram/test", {}).then(function (res) {
      if (res.status === 200) { toast("Test message sent"); }
      else if (res.status === 409) { toast("Connect Telegram first"); }
      else if (res.status === 502) { toast("Telegram did not accept it (blocked or unreachable)"); }
      else if (res.status === 403) { toast(LOCAL_ONLY); }
      else { toast("Something went wrong. Try again."); }
    });
  }
  document.addEventListener("click", function (ev) {
    var t = ev.target;
    if (!t || !t.closest) { return; }
    if (t.closest("[data-pause]")) { togglePause(); return; }
    if (t.closest("[data-reconnect]")) { googleConnect(true); return; }
    if (t.closest("[data-connect-google]")) { googleConnect(false); return; }
    if (t.closest("[data-gmail-on]")) { switchService("gmail", true); return; }
    if (t.closest("[data-test-msg]")) { sendTest(); return; }
    if (t.closest("[data-retry]")) { setError(false); setLoading(true); loadAll(); }
  });

  /* ---------- decide (approve / edit / reject) ---------- */
  var NONCES = {};  /* one nonce per approval and choice per page load: a double tap shares a key */
  function decide(id, choice, text) {
    var nk = id + ":" + choice;
    NONCES[nk] = NONCES[nk] || Math.random().toString(36).slice(2) + Date.now().toString(36);
    var body = { choice: choice, nonce: NONCES[nk] };
    if (choice === "edit") { body.text = text; }
    return call("POST", "/api/app/approvals/" + encodeURIComponent(String(id)) + "/decide", body).then(function (res) {
      delete NONCES[nk];
      if (good(res) && res.data.ok) { toast(res.data.message || "Done."); return true; }
      if (res.status === 403) { toast("Approving works only on this computer. Use Telegram to approve from elsewhere."); return false; }
      toast(say409(res));
      return false;
    });
  }

  /* ---------- shared row builders ---------- */
  function noteRow(text) { return el("p", "muted small pad", text); }
  /* shared by the hours view and editor: days with identical ranges share one group */
  var HDAYS = ["mon", "tue", "wed", "thu", "fri", "sat", "sun"];
  var HLABELS = { mon: "Monday", tue: "Tuesday", wed: "Wednesday", thu: "Thursday", fri: "Friday", sat: "Saturday", sun: "Sunday" };
  function groupHours(days) {
    var by = {}, order = [];
    (days || []).forEach(function (dy) {
      var rs = (dy.ranges || []).map(function (r) { return { open: r.open || "", close: r.close || "" }; });
      var k = JSON.stringify(rs);
      if (!by[k]) { by[k] = { days: [], ranges: rs, open: rs.length > 0 }; order.push(k); }
      by[k].days.push(dy.day);
    });
    return order.map(function (k) { return by[k]; });
  }
  function groupLabel(dayKeys) {
    var idx = dayKeys.map(function (x) { return HDAYS.indexOf(x); }).sort(function (a, b) { return a - b; });
    var contiguous = idx.length > 1 && idx.every(function (v, i) { return !i || v === idx[i - 1] + 1; });
    if (contiguous) { return HLABELS[HDAYS[idx[0]]] + " to " + HLABELS[HDAYS[idx[idx.length - 1]]]; }
    return idx.map(function (i) { return HLABELS[HDAYS[i]]; }).join(", ");
  }
  function kv(pairs) {
    var dl = el("dl", "fgrid");
    pairs.forEach(function (p) {
      if (p[1] === null || p[1] === undefined || p[1] === "") { return; }
      add(dl, add(el("div", p[2] ? "full" : ""), el("dt", "", p[0]), el("dd", "", p[1])));
    });
    return dl;
  }
  function section(title, sub) {
    var s = el("section", "sec");
    add(s, el("h2", "", title));
    if (sub) { s.appendChild(el("p", "muted small sec-sub", sub)); }
    return s;
  }
  function link(href, text, cls) {
    var a = el("a", cls || "", text);
    a.setAttribute("href", href);
    return a;
  }

  /* ---------- dashboard ---------- */
  var dashSig = "";
  function renderDashboard() {
    var s = S.summary, c = s.counts || {};
    var sig = JSON.stringify([s.counts, s.needs_you, s.recent, s.upcoming, s.connections, s.telegram, s.paused, s.last_activity_at, s.demo, s.tick_seconds, s.timezone]);
    if (sig === dashSig) { return; }
    dashSig = sig;
    var empty = !s.last_activity_at && !(c.waiting > 0);
    setEmpty(empty);
    if (empty) { return; }
    setText("[data-h1]", fmt(s.now, { weekday: "long", day: "numeric", month: "long" }) || "Dashboard");
    var h = c.handled_today, w = c.waiting;
    setText("[data-psub]", "The agent has handled " + h + (h === 1 ? " email" : " emails") + " today. " + w + (w === 1 ? " needs you." : " need you."));
    list("[data-stat]").forEach(function (e) { e.textContent = String(c[e.getAttribute("data-stat")] || 0); });
    setText("[data-last-activity]", s.last_activity_at ? "Last activity " + rel(s.last_activity_at) : "No activity yet");
    setText("[data-status-note]", s.paused
      ? "Paused. It reads no new email and sends nothing to customers. Messages to you still arrive."
      : "Checks Gmail every " + tickText(s.tick_seconds) + ". Pause stops everything it sends to customers and stops it reading new email. Messages to you still arrive.");

    var needs = one("[data-needs]");
    clear(needs);
    (s.needs_you || []).forEach(function (it) {
      var li = el("li", "needrow");
      var t = el("div", "need-t");
      add(t, el("p", "strong", it.title), el("p", "muted", (it.reason || "") + " Asked " + rel(it.created_at) + "."));
      var rq = it.request || {};
      if (rq.service && rq.service_known && rq.list_price !== null && rq.list_price !== undefined) {
        t.appendChild(el("p", "", rq.service + " is " + money(rq.list_price, rq.currency) + " on your list."));
      } else if (rq.service) {
        t.appendChild(el("p", "", rq.service + " is not on your price list."));
      }
      var a = el("div", "need-acts");
      if (it.can_decide) {
        var ok = el("button", "btn btn-primary btn-sm");
        ok.type = "button";
        add(ok, icon("check"), document.createTextNode("Approve"));
        var rj = el("button", "btn btn-secondary btn-sm", "Reject");
        rj.type = "button";
        function act(choice) {
          return function () {
            ok.disabled = true; rj.disabled = true;
            decide(it.id, choice).then(function () { dashSig = ""; pollSummary(true); });
          };
        }
        ok.addEventListener("click", act("approve"));
        rj.addEventListener("click", act("reject"));
        add(a, ok);
        if (it.can_edit) { a.appendChild(link("/app/approvals#req-" + it.id, "Edit", "btn btn-secondary btn-sm")); }
        add(a, rj);
      }
      add(li, t, a);
      needs.appendChild(li);
    });
    showEls("[data-needs-empty]", (s.needs_you || []).length === 0);
    showEls("[data-needs-foot]", !!(s.telegram && s.telegram.connected) && (s.needs_you || []).length > 0);

    var rec = one("[data-recent]");
    clear(rec);
    (s.recent || []).forEach(function (r) {
      var li = el("li", "rrow");
      var m = el("div", "rmain");
      add(m, el("p", "strong", r.title), el("p", "muted", r.reason || ""));
      add(li, el("span", "rtime", hhmm(r.time)), m, outcomeBadge(r.outcome));
      rec.appendChild(li);
    });
    showEls("[data-recent-empty]", (s.recent || []).length === 0);

    var up = one("[data-upcoming]");
    clear(up);
    (s.upcoming || []).forEach(function (b) {
      add(up, add(el("li", "urow"), el("p", "strong", b.service + ", " + b.client), el("p", "muted small", dayTime(b.start))));
    });
    showEls("[data-up-empty]", (s.upcoming || []).length === 0);

    var cn = one("[data-conns]");
    clear(cn);
    var conns = s.connections || {};
    var tg = s.telegram || {};
    var rows = [];
    rows.push(["send", s.owner_channel === "whatsapp" ? "WhatsApp" : "Telegram", conns.telegram || { state: tg.connected ? "connected" : "disconnected" }]);
    rows.push(["mail", "Gmail", conns.gmail || {}], ["calendar", "Google Calendar", conns.calendar || {}], ["table", "Google Sheets", conns.sheets || {}]);
    rows.forEach(function (r) {
      var li = el("li", "crow");
      var nm = el("span", "cname");
      add(nm, icon(r[0]), document.createTextNode(r[1]));
      add(li, nm, badgeFor(r[2].state));
      cn.appendChild(li);
    });
  }
  function initDashboard() {}

  /* ---------- activity ---------- */
  var A = { filter: "all", q: "", rows: [], next: null, total: 0, timer: null, busy: false, open: {} };
  function activityUrl(before) {
    var u = "/api/app/activity?limit=50&filter=" + encodeURIComponent(A.filter);
    if (A.q) { u += "&q=" + encodeURIComponent(A.q); }
    if (before) { u += "&before=" + encodeURIComponent(String(before)); }
    return u;
  }
  function renderRow(r) {
    var li = el("li", "arow");
    var id = "a" + r.id + "-d";
    var btn = el("button", "arow-btn");
    btn.type = "button";
    btn.setAttribute("aria-expanded", "false");
    btn.setAttribute("aria-controls", id);
    var main2 = el("span", "amain");
    add(main2, el("strong", "", r.title), el("code", "", r.tool || r.decision), el("span", "muted", r.reason || ""));
    var badge = el("span", "abadge");
    add(badge, outcomeBadge(r.outcome), el("span", "muted small", " " + (SOURCES[r.source] || r.source)));
    var ch = el("span", "achev");
    ch.appendChild(icon("chev"));
    add(btn, el("span", "atime", hhmmss(r.time)), main2, badge, ch);
    var dl = el("dl", "adet");
    dl.id = id;
    dl.hidden = true;
    function row(k, v, code) {
      var d = el("div");
      var dd = el("dd");
      if (code) { dd.appendChild(el("code", "", v)); } else { dd.textContent = v; }
      add(d, el("dt", "", k), dd);
      dl.appendChild(d);
    }
    row("Input", r.input || "none");
    row("Decision", r.decision || "none");
    row("Why", r.reason || "none");
    row("Tool call", r.tool || "none", !!r.tool);
    row("Result", r.result || "none");
    row("Flags", (r.flags && r.flags.length) ? r.flags.join(", ") : "none");
    function setOpen(open) {
      btn.setAttribute("aria-expanded", open ? "true" : "false");
      dl.hidden = !open;
      if (open) { A.open[r.id] = true; } else { delete A.open[r.id]; }
    }
    btn.addEventListener("click", function () { setOpen(btn.getAttribute("aria-expanded") !== "true"); });
    if (A.open[r.id]) { setOpen(true); }
    add(li, btn, dl);
    return li;
  }
  function renderActivity(data, append) {
    if (data) {
      A.total = data.total;
      A.next = data.next;
      A.rows = append ? A.rows.concat(data.rows || []) : (data.rows || []);
    }
    var plain = A.filter === "all" && !A.q;
    var empty = A.total === 0 && plain;
    setEmpty(empty);
    if (empty) { return; }
    var ul = one("[data-rows]");
    if (!append) { clear(ul); }
    var from = append ? ul.children.length : 0;
    for (var i = from; i < A.rows.length; i += 1) { ul.appendChild(renderRow(A.rows[i])); }
    setText("[data-count-line]", "Showing " + A.rows.length + " of " + A.total);
    showEls("[data-no-match]", A.rows.length === 0);
    var older = one("[data-older]");
    if (older) { older.hidden = A.next === null || A.next === undefined; }
    var ex = one("[data-export]");
    if (ex) { ex.setAttribute("href", "/api/app/activity.csv?filter=" + encodeURIComponent(A.filter) + (A.q ? "&q=" + encodeURIComponent(A.q) : "")); }
  }
  function fetchActivity(announce, auto) {
    if (auto === true && A.rows.length > 50) { return Promise.resolve({ status: 200, data: {} }); }
    return call("GET", activityUrl(null)).then(function (res) {
      if (good(res) && res.data.rows) { setLost(false); S.ok = true; renderActivity(res.data, false); if (announce) { say(A.rows.length ? "Showing " + A.rows.length + " of " + A.total : "No matching activity."); } }
      else { onFail(res); }
      return res;
    });
  }
  function initActivity() {
    var chips = list("[data-filter]");
    function pick(k) {
      A.filter = k;
      chips.forEach(function (c) { c.setAttribute("aria-pressed", c.getAttribute("data-filter") === k ? "true" : "false"); });
      fetchActivity(true);
    }
    chips.forEach(function (c) { c.addEventListener("click", function () { pick(c.getAttribute("data-filter")); }); });
    var search = one("[data-search]");
    if (search) {
      search.addEventListener("input", function () {
        if (A.timer) { window.clearTimeout(A.timer); }
        A.timer = window.setTimeout(function () { A.q = search.value.trim().slice(0, 100); fetchActivity(true); }, 300);
      });
    }
    var failed = one("[data-show-failed]");
    if (failed) { failed.addEventListener("click", function () { pick("failed"); focusEl(one('[data-filter="failed"]')); }); }
    var older = one("[data-older]");
    if (older) {
      older.addEventListener("click", function () {
        if (A.busy || !A.next) { return; }
        A.busy = true;
        call("GET", activityUrl(A.next)).then(function (res) {
          A.busy = false;
          if (good(res)) { renderActivity(res.data, true); say("Showing " + A.rows.length + " of " + A.total); }
          else { toast("Could not load older entries."); }
        });
      });
    }
  }

  /* ---------- approvals ---------- */
  var P = { items: [], counts: {}, sel: null, hist: null, histKind: "all", editing: false };
  var APPROVE_EFFECT = {
    books: "Books it in your calendar and emails the customer, marked as sent by an AI assistant.",
    reschedules: "Moves the booking and emails the customer.",
    marks_handled: "Marks it handled. Nothing is sent to the customer."
  };
  var REJECT_EFFECT = {
    tells_customer_time_unavailable: "Tells the customer that time is not available and asks for another.",
    nothing_sent: "Nothing is sent to the customer."
  };
  function hashId() { var m = /^#req-(\d+)$/.exec(window.location.hash || ""); return m ? Number(m[1]) : null; }
  function selected() {
    for (var i = 0; i < P.items.length; i += 1) { if (P.items[i].id === P.sel) { return P.items[i]; } }
    return null;
  }
  function approvalsHead() {
    var tg = (S.summary || {}).telegram || {};
    setText("[data-psub]", tg.connected ? "Requests that wait for you. You also get each request on Telegram. Answer in either place."
      : "Requests that wait for you. Connect Telegram to also get requests there.");
    setText("[data-empty-text]", tg.connected ? "When the agent needs a decision, it appears here and on Telegram." : "When the agent needs a decision, it appears here.");
  }
  var drafts = {};
  function renderApprovals() {
    setEmpty(false);
    approvalsHead();
    setText("[data-pcount]", String((P.counts && P.counts.pending) || P.items.length));
    var ui = one("[data-pending-ui]");
    var emp = one("[data-pending-empty]");
    var none = P.items.length === 0;
    ui.hidden = none;
    emp.hidden = !none;
    if (none) { P.sel = null; clear(one("[data-reqlist]")); clear(one("[data-detail]")); return; }
    if (!selected()) { P.sel = P.items[0].id; }
    var ul = one("[data-reqlist]");
    clear(ul);
    P.items.forEach(function (it) {
      var b = el("button", "req");
      b.type = "button";
      b.setAttribute("data-req", String(it.id));
      if (it.id === P.sel) { b.setAttribute("aria-current", "true"); }
      var top = el("span", "req-top");
      var bd = el("span", "badge badge-asked");
      add(bd, icon("message"), document.createTextNode(it.tag));
      add(top, bd, el("span", "muted small", rel(it.created_at)));
      add(b, top, el("span", "req-t", it.title));
      b.addEventListener("click", function () { P.sel = it.id; P.editing = false; renderApprovals(); });
      add(ul, add(el("li"), b));
    });
    renderDetail();
  }
  function renderDetail() {
    var box = one("[data-detail]");
    clear(box);
    var it = selected();
    if (!it) { return; }
    var art = el("article", "detail");
    art.id = "req-" + it.id;
    var hid = "req-" + it.id + "-h";
    art.setAttribute("aria-labelledby", hid);
    var h = el("h2", "", it.title);
    h.id = hid;
    add(art, h, el("p", "muted", "Asked " + rel(it.created_at) + "."));
    if (it.kind === "config_draft") {
      art.appendChild(el("p", "", "Answer this on Telegram."));
      box.appendChild(art);
      return;
    }
    var cu = it.customer || {};
    if (cu.subject) { add(art, el("h3", "albl", "Subject"), el("p", "", cu.subject)); }
    var from = [cu.name, cu.email].filter(Boolean).join(" ");
    if (from) { add(art, el("h3", "albl", "From"), el("p", "", from)); }
    add(art, el("h3", "albl", "Why it needs you"), el("p", "", it.reason || ""));
    add(art, el("h3", "albl", "What the agent would do"));
    var rq = it.request || {};
    var dl = el("dl", "akv");
    function kvRow(k, v) { add(dl, add(el("div"), el("dt", "", k), el("dd", "", v))); }
    if (rq.service) { kvRow("Service", rq.service + (rq.service_known ? "" : " (not on your price list)")); }
    if (rq.service_known && rq.list_price !== null && rq.list_price !== undefined) { kvRow("List price", money(rq.list_price, rq.currency)); }
    if (rq.requested_start) { kvRow("Time", dayTime(rq.requested_start)); }
    var eff = it.approve_effect === "sends_emails" ? "Sends the planned emails (" + (it.recipients_count || 0) + ")." : (APPROVE_EFFECT[it.approve_effect] || "");
    if (eff) { kvRow("If you approve", eff); }
    kvRow("If you reject", REJECT_EFFECT[it.reject_effect] || "Nothing is sent to the customer.");
    art.appendChild(dl);
    if (it.stale) { art.appendChild(el("p", "bad", it.stale_text || "This email came to your previous Google account, so nothing was sent. Reject it, or write to the customer yourself.")); }
    if (it.can_decide) {
      var row = el("div", "act-row");
      var ok = el("button", "btn btn-primary");
      ok.type = "button";
      add(ok, icon("check"), document.createTextNode(" Approve"));
      var ed = null;
      if (it.can_edit) {
        ed = el("button", "btn btn-secondary");
        ed.type = "button";
        add(ed, icon("pencil"), document.createTextNode(" Edit reply"));
      }
      var rj = el("button", "btn btn-secondary");
      rj.type = "button";
      add(rj, icon("x"), document.createTextNode(" Reject"));
      add(row, ok, ed, rj);
      art.appendChild(row);
      var all = [ok, ed, rj].filter(Boolean);
      function run(choice, text) {
        all.forEach(function (b) { b.disabled = true; });
        decide(it.id, choice, text).then(function () { loadApprovalsAfterDecide(it.id); });
      }
      ok.addEventListener("click", function () { run("approve"); });
      rj.addEventListener("click", function () { run("reject"); });
      if (ed) {
        var panel = el("div", "rev");
        panel.hidden = !P.editing;
        var lab = el("label", "", "Your reply to the customer");
        var tid = "edit-" + it.id;
        lab.setAttribute("for", tid);
        var ta = el("textarea");
        ta.id = tid;
        ta.rows = 4;
        ta.maxLength = 1000;
        ta.value = drafts[it.id] || "";
        ta.addEventListener("input", function () { drafts[it.id] = ta.value; });
        var acts = el("div", "rev-acts");
        var send = el("button", "btn btn-primary btn-sm", "Send my reply");
        send.type = "button";
        var cancel = el("button", "btn btn-secondary btn-sm", "Cancel");
        cancel.type = "button";
        add(acts, send, cancel);
        add(panel, lab, ta, acts);
        art.appendChild(panel);
        ed.addEventListener("click", function () { P.editing = true; panel.hidden = false; ta.focus(); });
        cancel.addEventListener("click", function () { P.editing = false; panel.hidden = true; ed.focus(); });
        send.addEventListener("click", function () {
          var text = ta.value.trim();
          if (!text) { toast("Write your reply first."); ta.focus(); return; }
          run("edit", text);
        });
      }
    } else {
      art.appendChild(el("p", "muted small", "This request cannot be answered here."));
    }
    art.appendChild(el("p", "muted small", "Answering here or on Telegram closes the request in both places."));
    box.appendChild(art);
  }
  function loadApprovalsAfterDecide(prevId) {
    P.editing = false;
    var idx = -1;
    P.items.forEach(function (x, i) { if (x.id === prevId) { idx = i; } });
    call("GET", "/api/app/approvals?status=pending").then(function (res) {
      if (good(res)) {
        P.items = res.data.items || [];
        P.counts = res.data.counts || {};
        P.sel = P.items.length ? P.items[Math.min(Math.max(idx, 0), P.items.length - 1)].id : null;
        if (P.items.some(function (x) { return x.id === prevId; })) { P.sel = prevId; }
        renderApprovals();
        var cur = one("[data-req][aria-current]");
        if (cur) { cur.focus(); } else { focusEl(one("[data-pending-empty] h2")); }
      }
      if (P.hist) { fetchHistory(); }
      pollSummary(true);
    });
  }
  function fetchHistory() {
    return call("GET", "/api/app/approvals?status=history").then(function (res) {
      if (good(res)) { P.hist = res.data.items || []; renderHistory(); } else { toast("Could not load the history."); }
    });
  }
  var DEC = { approved: ["badge-acted", "check", "Approved"], edited: ["badge-paused", "pencil", "Edited"], rejected: ["badge-failed", "x", "Rejected"], superseded: ["badge-paused", "x", "Superseded"] };
  var VIA = { web: "this site", telegram: "Telegram", whatsapp: "WhatsApp" };
  function renderHistory() {
    var ul = one("[data-hist]");
    clear(ul);
    var n = 0;
    (P.hist || []).forEach(function (h) {
      if (P.histKind !== "all" && h.decision !== P.histKind) { return; }
      n += 1;
      var d = DEC[h.decision] || DEC.approved;
      var li = el("li", "hrow");
      li.setAttribute("data-status", h.decision);
      var via = VIA[h.decided_via];
      var meta = (dateTime(h.decided_at) ? dateTime(h.decided_at) + ". " : "") + d[2] + (via ? " on " + via : "") + ".";
      var bd = el("span", "badge " + d[0]);
      add(bd, icon(d[1]), document.createTextNode(d[2]));
      add(li, add(el("div"), el("p", "strong", h.title), el("p", "muted small", meta)), bd);
      ul.appendChild(li);
    });
    showEls("[data-hist-empty]", n === 0);
  }
  function initApprovals() {
    var tabs = list('[role="tab"]');
    var panels = tabs.map(function (t) { return document.getElementById(t.getAttribute("aria-controls")); });
    function selectTab(i, focus) {
      tabs.forEach(function (t, j) {
        t.setAttribute("aria-selected", i === j ? "true" : "false");
        t.setAttribute("tabindex", i === j ? "0" : "-1");
        if (panels[j]) { panels[j].hidden = i !== j; }
      });
      if (i === 1 && P.hist === null) { fetchHistory(); }
      if (focus) { tabs[i].focus(); }
    }
    tabs.forEach(function (t, i) {
      t.addEventListener("click", function () { selectTab(i, false); });
      t.addEventListener("keydown", function (ev) {
        var n = tabs.length, to = -1;
        if (ev.key === "ArrowRight") { to = (i + 1) % n; }
        else if (ev.key === "ArrowLeft") { to = (i + n - 1) % n; }
        else if (ev.key === "Home") { to = 0; }
        else if (ev.key === "End") { to = n - 1; }
        if (to >= 0) { ev.preventDefault(); selectTab(to, true); }
      });
    });
    var chips = list("[data-hfilter]");
    chips.forEach(function (c) {
      c.addEventListener("click", function () {
        P.histKind = c.getAttribute("data-hfilter");
        chips.forEach(function (o) { o.setAttribute("aria-pressed", o === c ? "true" : "false"); });
        renderHistory();
        say("Showing " + (P.histKind === "all" ? "all decisions." : P.histKind + " decisions."));
      });
    });
    window.addEventListener("hashchange", function () {
      var id = hashId();
      if (id !== null) { P.sel = id; P.editing = false; renderApprovals(); }
    });
  }
  function fetchApprovals() {
    return call("GET", "/api/app/approvals?status=pending").then(function (res) {
      if (good(res)) {
        setLost(false); S.ok = true;
        P.items = res.data.items || [];
        P.counts = res.data.counts || {};
        var id = hashId();
        if (id !== null && P.sel === null) { P.sel = id; }
        var det = one("[data-detail]");
        if (P.editing || (det && det.contains(document.activeElement) && det.children.length)) {
          setText("[data-pcount]", String((P.counts && P.counts.pending) || P.items.length));
        } else { renderApprovals(); }
        if (P.hist) { fetchHistory(); }
      } else { onFail(res); }
      return res;
    });
  }

  /* ---------- integrations ---------- */
  var I = { data: null };
  function tgLine(tg, last) {
    if (tg.state === "not_enabled") { return "Telegram is not the owner channel on this install."; }
    if (!tg.connected) { return "Not connected."; }
    var a = tg.account || {};
    var who = a.name ? a.name + (a.username ? " (@" + a.username + ")" : "") : "";
    var s = tg.managed_in === "env" ? "Connected (set in the environment file)." : "Connected" + (who ? " to " + who : "") + ".";
    if (last) { s += " Last message " + dateTime(last) + "."; }
    return s;
  }
  var SVC = [
    ["gmail", "mail", "Gmail", "Reads customer email and sends replies, each marked as sent by an AI assistant.",
      "Switched off. New emails are not read and no replies are sent. Emails that arrive meanwhile are handled when you switch it back on."],
    ["calendar", "calendar", "Google Calendar", "Checks free times and adds bookings.",
      "Switched off. The agent cannot check free times, so booking requests are sent to you to decide."],
    ["sheets", "table", "Google Sheets", "Saves quotes and invoice details to your sheet.",
      "Switched off. Quotes and invoice details are not saved to your sheet. They stay in the agent's own records."],
    ["docs", "file", "Google Docs", "Saves your notes and research to Google Docs.",
      "Switched off. Notes and research are not saved to Google Docs."]];
  var CONFIRM_OFF = { gmail: true, calendar: true };
  var G = { changing: false, pendingOff: null };
  var NOT_FINISHED = "Google sign-in did not finish. The agent is not connected. Press Connect Google to try again.";
  function googleLine(g) {
    if (!g.connected) { return "Not connected. Connect Google so the agent can read your email, book your calendar and save your records."; }
    return g.account ? "Connected as " + g.account : "Connected. The address will show after the next Google sign-in.";
  }
  function renderGoogleCard(g) {
    setText("[data-g-line]", googleLine(g));
    list("[data-g-when]").forEach(function (e) {
      var w = e.getAttribute("data-g-when");
      var show = w === "connect" ? !g.connected : w === "token" ? !!g.token_present : true;
      e.hidden = !show || (e.hasAttribute("data-google-only") && g.can_connect_here === false);
    });
    var rn = one("[data-g-restart]");
    if (rn) {
      rn.hidden = !g.restart_needed;
      rn.textContent = "Google is connected, but the agent needs a restart to finish. Close it and start it again.";
    }
    var nt = one("[data-g-notice]");
    var lc = g.last_change;
    if (nt) {
      nt.hidden = !lc;
      var ul = one("[data-g-warns]", nt);
      clear(ul);
      if (lc) {
        setText("[data-g-notice-text]", "Email account changed from " + (lc.from || "unknown") + " to " + (lc.to || "unknown") + ".", nt);
        (lc.warnings || []).forEach(function (w) { ul.appendChild(el("li", "", w.message)); });
      }
    }
  }
  function renderIntegrations() {
    var d = I.data;
    if (!d) { return; }
    setEmpty(false);
    var tg = d.telegram || {};
    var tb = one("[data-tg-badge]");
    clear(tb);
    tb.appendChild(badgeFor(tg.state === "connected" ? "connected" : (tg.state === "not_enabled" ? "not_enabled" : "not_connected")));
    setText("[data-tg-line]", tgLine(tg, tg.last_owner_message_at));
    var ul = one("[data-google]");
    clear(ul);
    var g = d.google || {};
    renderGoogleCard(g);
    var enabled = g.enabled || {};
    SVC.forEach(function (r) {
      var key = r[0];
      var c = g[key] || {};
      var off = enabled[key] === false;
      var li = el("li", "grow");
      var gic = el("span", "gic");
      gic.appendChild(icon(r[1]));
      var m = el("div", "gmain");
      var p = el("p");
      add(p, el("strong", "", r[2]), document.createTextNode(" "), badgeFor(c.state));
      add(m, p, el("p", "muted", off ? r[4] : r[3]));
      if (!off) { m.appendChild(el("p", "muted small", c.last_ok_at ? "Last worked " + dateTime(c.last_ok_at) : "No activity yet")); }
      if (!off && c.last_error_at && (!c.last_ok_at || c.last_error_at > c.last_ok_at)) {
        m.appendChild(el("p", "bad", "Last problem " + dateTime(c.last_error_at) + ". Allow access again to fix it."));
      }
      var sw = el("button", "sw" + (off ? "" : " sw-on"));
      sw.type = "button";
      sw.setAttribute("role", "switch");
      sw.setAttribute("aria-checked", off ? "false" : "true");
      sw.setAttribute("aria-label", r[2]);
      sw.setAttribute("data-switch", key);
      sw.appendChild(el("span", "sw-knob"));
      sw.appendChild(el("span", "sw-t", off ? "Off" : "On"));
      sw.addEventListener("click", function () {
        if (off) { switchService(key, true); }
        else if (CONFIRM_OFF[key]) { askSwitchOff(key); }
        else { switchService(key, false); }
      });
      add(li, gic, m, sw);
      ul.appendChild(li);
    });
  }
  function fetchIntegrations(announce) {
    return call("GET", "/api/app/integrations").then(function (res) {
      if (good(res)) {
        setLost(false); S.ok = true; I.data = res.data; renderIntegrations();
        if (announce) { toast("Checked just now. This reads your saved Google sign-in and recent activity."); }
      } else { onFail(res); }
      return res;
    });
  }
  function svcLabel(key) {
    for (var i = 0; i < SVC.length; i += 1) { if (SVC[i][0] === key) { return SVC[i][2]; } }
    return key;
  }
  function failText(res) {
    var e = res && res.data && res.data.error;
    if (res.status === 403) { return LOCAL_ONLY; }
    if (e === "not_connected") { return "Connect Google first."; }
    if (e === "connect_running") { return "Finish the Google sign-in first."; }
    return say409(res);
  }
  function switchService(key, on) {
    closeSwPanel();
    return call("POST", "/api/app/integrations/" + encodeURIComponent(key) + "/switch", { on: on }).then(function (res) {
      if (good(res) && res.data.service === key) {
        toast(svcLabel(key) + (res.data.on ? " switched on." : " switched off."));
        pollSummary(true);
        if (pageId === "integrations") { fetchIntegrations(); }
      } else { toast(failText(res)); }
    });
  }
  function closeSwPanel(back) {
    var panel = document.getElementById("sw-panel");
    if (!panel) { return; }
    panel.hidden = true;
    var key = G.pendingOff;
    G.pendingOff = null;
    if (back && key) { focusEl(one('[data-switch="' + key + '"]')); }
  }
  function askSwitchOff(key) {
    var panel = document.getElementById("sw-panel");
    if (!panel) { switchService(key, false); return; }
    G.pendingOff = key;
    var r = SVC.filter(function (x) { return x[0] === key; })[0];
    setText("[data-sw-title]", "Switch off " + r[2] + "?", panel);
    setText("[data-sw-body]", r[4], panel);
    panel.hidden = false;
    focusEl(one("[data-sw-title]", panel));
  }
  function bindPanel(openSel, panelId, confirmSel, cancelSel, onConfirm) {
    var open = one(openSel);
    var panel = document.getElementById(panelId);
    if (!open || !panel) { return; }
    function close(back) {
      panel.hidden = true;
      open.setAttribute("aria-expanded", "false");
      if (back) { open.focus(); }
    }
    open.addEventListener("click", function () {
      panel.hidden = false;
      open.setAttribute("aria-expanded", "true");
      focusEl(one("h3", panel));
    });
    panel.addEventListener("keydown", function (ev) { if (ev.key === "Escape") { close(true); } });
    one(cancelSel, panel).addEventListener("click", function () { close(true); });
    one(confirmSel, panel).addEventListener("click", function () { close(false); onConfirm(); });
  }
  function showResult(msg) {
    var r = one("[data-g-result]");
    if (r) { r.textContent = msg; r.hidden = false; }
    say(msg);
  }
  function changeAccount() {
    call("POST", "/api/google/change-account", { confirm: true }).then(function (res) {
      if (res.status === 202) {
        G.changing = true;
        toast("Finish choosing the account on Google's screen.");
        pollGoogle(60);
        fetchIntegrations();
      } else { showResult(failText(res)); }
    });
  }
  function disconnectGoogle() {
    call("POST", "/api/google/disconnect", { confirm: true }).then(function (res) {
      if (good(res) && res.data.state === "disconnected") {
        showResult(res.data.message || "Google is disconnected.");
        pollSummary(true);
        fetchIntegrations();
      } else { showResult(failText(res)); }
    });
  }
  function initIntegrations() {
    var b = one("[data-check-all]");
    if (b) { b.addEventListener("click", function () { fetchIntegrations(true); }); }
    bindPanel("[data-chg-open]", "chg-panel", "[data-chg-confirm]", "[data-chg-cancel]", changeAccount);
    bindPanel("[data-dis-open]", "dis-panel", "[data-dis-confirm]", "[data-dis-cancel]", disconnectGoogle);
    var sw = document.getElementById("sw-panel");
    if (sw) {
      sw.addEventListener("keydown", function (ev) { if (ev.key === "Escape") { closeSwPanel(true); } });
      one("[data-sw-cancel]", sw).addEventListener("click", function () { closeSwPanel(true); });
      one("[data-sw-confirm]", sw).addEventListener("click", function () { var k = G.pendingOff; if (k) { switchService(k, false); } });
    }
    var dm = one("[data-g-dismiss]");
    if (dm) {
      dm.addEventListener("click", function () {
        call("POST", "/api/google/notice/dismiss", {}).then(function (res) {
          if (good(res)) { fetchIntegrations(); } else { toast(failText(res)); }
        });
      });
    }
  }

  /* ---------- telegram page ---------- */
  var DISC_MSG = {
    owner_set_in_env: "The owner is set in your environment file. Remove it there.",
    owner_set_in_config: "The owner is set in the configuration file.",
    no_other_owner: "This is the only owner login, so it cannot be removed here.",
    not_connected: "Telegram is already disconnected.",
    not_enabled: "Telegram is not the owner channel on this install."
  };
  function renderTelegram() {
    var s = S.summary, tg = s.telegram || {};
    setEmpty(false);
    var notOwner = s.owner_channel === "whatsapp" || !tg.enabled;
    showEls("[data-not-owner]", notOwner);
    showEls("[data-tg-main]", !notOwner);
    if (notOwner) { return; }
    var on = !!tg.connected;
    var b = one("[data-tg-badge]");
    clear(b);
    b.appendChild(badgeFor(on ? "connected" : "not_connected"));
    setText("[data-tg-last]", tg.last_owner_message_at ? "Last message " + dateTime(tg.last_owner_message_at) : "No messages yet");
    var a = tg.account || {};
    var acct = a.name ? a.name + (a.username ? " (@" + a.username + ")" : "") : "";
    var dl = one("[data-tg-kv]");
    clear(dl);
    if (on) {
      var pairs = [["Account", tg.managed_in === "web" && acct ? acct : "Set outside this site"]];
      if (a.connected_at) { pairs.push(["Connected", dateTime(a.connected_at)]); }
      pairs.forEach(function (p) { add(dl, add(el("div"), el("dt", "", p[0]), el("dd", "", p[1]))); });
    }
    list("[data-test-msg]", main).forEach(function (x) { x.hidden = !on; });
    list("[data-other-account]", main).forEach(function (x) { x.hidden = !on; });
    list("[data-connect-link]", main).forEach(function (x) { x.hidden = on; });
    var does = one("[data-does]");
    clear(does);
    var sch = s.schedule || { daily_summary_hour: 18, weekly_report: { weekday: 0, hour: 8 } };
    var wk = sch.weekly_report || {};
    function pad(n) { return (n < 10 ? "0" : "") + n; }
    [["circle-check", "Approval requests", "Approve, edit or reject. The same request waits on the Approvals page."],
     ["bell", "Alerts", "Failures, flagged emails and anything that needs you."],
     ["file", "Daily summary and weekly report", "Daily at " + pad(sch.daily_summary_hour) + ":00 and every " + WEEKDAYS[wk.weekday || 0] + " at " + pad(wk.hour === undefined ? 8 : wk.hour) + ":00. What the agent handled, and what is waiting."],
     ["message", "Commands in plain words", "Ask what is waiting, or tell it what to do."],
     ["pause", "Pause and resume", "Stops everything the agent sends to customers and stops it reading new email. Messages to you still arrive."]].forEach(function (r) {
      var li = el("li", "job");
      add(li, icon(r[0]), add(el("div"), add(el("p"), el("strong", "", r[1])), el("p", "muted small", r[2])));
      does.appendChild(li);
    });
    setText("[data-who]", "Only " + (acct ? acct.replace(/ \(@.*\)$/, "") + "’s" : "the connected account’s") + " Telegram account can give the agent commands.");
    var open = one("[data-disc-open]");
    var why = one("[data-disc-why]");
    var discBox = open ? open.closest("section") : null;
    if (discBox) { discBox.hidden = !on; }
    if (open) { open.hidden = !tg.can_disconnect; }
    if (why) {
      var t = "";
      if (on && !tg.can_disconnect) { t = tg.managed_in === "env" ? DISC_MSG.owner_set_in_env : (tg.managed_in === "config" ? DISC_MSG.owner_set_in_config : DISC_MSG.no_other_owner); }
      why.textContent = t;
      why.hidden = !t;
    }
  }
  function initTelegram() {
    var open = one("[data-disc-open]");
    var panel = document.getElementById("disc-panel");
    var result = one("[data-result]");
    if (!open || !panel) { return; }
    function close(back) {
      panel.hidden = true;
      open.setAttribute("aria-expanded", "false");
      if (back) { open.focus(); }
    }
    open.addEventListener("click", function () {
      panel.hidden = false;
      open.setAttribute("aria-expanded", "true");
      focusEl(one("h3", panel));
    });
    panel.addEventListener("keydown", function (ev) { if (ev.key === "Escape") { close(true); } });
    one("[data-disc-cancel]", panel).addEventListener("click", function () { close(true); });
    one("[data-disc-confirm]", panel).addEventListener("click", function () {
      call("POST", "/api/telegram/disconnect", {}).then(function (res) {
        close(false);
        var msg;
        if (res.status === 200) { msg = "Telegram is disconnected."; }
        else if (res.status === 403) { msg = LOCAL_ONLY; }
        else { msg = (res.data && DISC_MSG[res.data.error]) || say409(res); }
        if (result) { result.textContent = msg; result.hidden = false; }
        say(msg);
        pollSummary(true);
        focusEl(result || open);
      });
    });
  }

  /* ---------- settings (view, and edit through Telegram approval) ---------- */
  var SETTINGS_SECTION = pageId.indexOf("settings-") === 0 ? pageId.slice(9) : "";
  var AUTONOMY_COLS = [["acts_alone", "Acts alone", "badge-acted", "check", ""],
    ["needs_approval", "Asks me first", "badge-asked", "message", "These always wait for you. If you do not answer, they wait."],
    ["never", "Never", "badge-failed", "ban", "The agent can never do these. This cannot be changed."]];
  /* Blocklist card: entries come from the server, changes go through the owner-proof executor path. */
  function blocklistCard() {
    var sec = section("Blocked senders", "The agent never replies to these. no-reply, do-not-reply, mailer-daemon, postmaster and bounce addresses are always skipped.");
    var ul = el("ul", "jobs");
    var inp = el("input"), err = el("p", "muted small");
    inp.type = "text"; inp.placeholder = "name@example.com or @example.com"; inp.setAttribute("aria-label", "Address or domain to block");
    var addBtn = el("button", "btn btn-secondary btn-sm", "Block");
    addBtn.type = "button";
    function draw(res) {
      ul.textContent = "";
      if (!good(res)) { err.textContent = (res && res.data && res.data.message) || "Could not update the list."; return; }
      err.textContent = "";
      var bd = res.data, es = bd.entries || [];
      if (!es.length) { ul.appendChild(el("li", "muted small", "No blocked senders.")); }
      es.forEach(function (e) {
        var li = el("li", "lockrow"), rm = el("button", "btn btn-ghost btn-sm", "Remove");
        rm.type = "button";
        rm.setAttribute("aria-label", "Remove " + e);
        rm.addEventListener("click", function () { call("POST", "/api/app/blocklist", { op: "remove", entry: e }).then(draw); });
        add(li, el("span", "", e), document.createTextNode(" "), rm);
        ul.appendChild(li);
      });
    }
    addBtn.addEventListener("click", function () {
      if (inp.value.trim()) { call("POST", "/api/app/blocklist", { op: "add", entry: inp.value.trim() }).then(function (r) { if (good(r)) { inp.value = ""; } draw(r); }); }
    });
    add(sec, ul, inp, document.createTextNode(" "), addBtn, err);
    call("GET", "/api/app/blocklist").then(draw);
    return sec;
  }
  function renderSettings(d) {
    setEmpty(false);
    var host = one("[data-setc]");
    clear(host);
    if (EDIT_SECTION) { host.appendChild(editBar()); }
    var sch = (S.summary && S.summary.schedule) || { daily_summary_hour: 18, weekly_report: { weekday: 0, hour: 8 } };
    var wk = sch.weekly_report || {};
    function pad(n) { return (n < 10 ? "0" : "") + n; }
    var sec;
    if (SETTINGS_SECTION === "business") {
      var ct = d.contact || {};
      sec = section("Business");
      sec.appendChild(kv([["Business name", d.name], ["Business type", d.business_type], ["Business email", d.google_email || ct.email], ["Business phone", ct.phone], ["Address", ct.address, true],
        ["Timezone", d.timezone], ["Currency", d.currency]]));
      host.appendChild(sec);
      sec = section("Email signature", "Added to every email the agent sends.");
      var pre = el("p", "", d.signature || "");
      pre.style.whiteSpace = "pre-wrap";
      sec.appendChild(pre);
      var note = el("p", "note");
      add(note, icon("lock"), el("span", "", "Every email says it was sent by an AI assistant on behalf of " + (d.name || "your business") + ". This line cannot be removed."));
      sec.appendChild(note);
      host.appendChild(sec);
    } else if (SETTINGS_SECTION === "services") {
      var tb = el("div", "svtable");
      var head = el("div", "svr svh");
      head.setAttribute("aria-hidden", "true");
      add(head, el("span", "", "Service"), el("span", "", "Duration"), el("span", "sv-p", "Price"), el("span"));
      tb.appendChild(head);
      var ul = el("ul");
      (d.services || []).forEach(function (sv) {
        var li = el("li", "svr");
        add(li, el("div", "sv-n", sv.name), el("div", "sv-d", sv.duration_min + " min"), el("div", "sv-p", money(sv.price, d.currency)), el("div", "sv-a"));
        ul.appendChild(li);
      });
      tb.appendChild(ul);
      host.appendChild(tb);
      if (!(d.services || []).length) { host.appendChild(noteRow("No services yet.")); }
    } else if (SETTINGS_SECTION === "hours") {
      sec = section("Opening hours");
      var days = el("ul", "days");
      groupHours(d.days).forEach(function (g) {
        var li = el("li", "dyr");
        var txt = g.open ? g.ranges.map(function (r) { return r.open + " to " + r.close; }).join(", ") : "Closed";
        add(li, el("span", "dy-n", groupLabel(g.days)), el("span", g.open ? "dy-t" : "muted dy-t dy-c", txt));
        days.appendChild(li);
      });
      sec.appendChild(days);
      host.appendChild(sec);
      sec = section("Appointments");
      sec.appendChild(kv([["Default appointment length", d.appointment_minutes + " min"], ["Buffer between bookings", d.buffer_minutes + " min"]]));
      host.appendChild(sec);
    } else if (SETTINGS_SECTION === "automation") {
      var f = d.follow_ups || {};
      sec = section("Follow-ups", "The agent chases a quiet quote, then stops.");
      sec.appendChild(kv([["Follow up after", f.after_days + (f.after_days === 1 ? " day" : " days")], ["Most follow-ups", String(f.max_follow_ups)]]));
      sec.appendChild(el("p", "helper", "Two is the most. The agent stops at once if the customer says no."));
      host.appendChild(sec);
      sec = section("Reminders");
      sec.appendChild(kv([["Remind the customer", d.reminder_hours_before + " hours before the booking"]]));
      host.appendChild(sec);
      sec = section("Reports", "Sent to you on Telegram.");
      sec.appendChild(kv([["Daily summary", "Every day at " + pad(sch.daily_summary_hour) + ":00"], ["Weekly report", WEEKDAYS[wk.weekday || 0] + " at " + pad(wk.hour === undefined ? 8 : wk.hour) + ":00"]]));
      host.appendChild(sec);
      sec = section("Limits you cannot change here", "These protect your customers and your account.");
      var lk = el("ul", "locks");
      [["Emails per hour", "Rate limit on outgoing mail: " + d.email_rate_limit_per_hour], ["AI disclosure", "On every email the agent sends"], ["Prices", "Only from your price list"]].forEach(function (r) {
        var li = el("li", "lockrow");
        add(li, icon("lock"), add(el("span"), el("strong", "", r[0]), document.createTextNode(" "), el("span", "muted small", r[1])));
        lk.appendChild(li);
      });
      sec.appendChild(lk);
      host.appendChild(sec);
      host.appendChild(blocklistCard());
    } else if (SETTINGS_SECTION === "autonomy") {
      var w = el("p", "abn abn-warn");
      w.setAttribute("role", "status");
      add(w, icon("shield"), el("span", "", "These rules are fixed. They are not changed from this site, from Telegram or from an email."));
      host.appendChild(w);
      var cols = el("div", "cols3");
      AUTONOMY_COLS.forEach(function (c) {
        var col = el("section", "acol");
        var h2 = el("h2", "acol-h");
        var bd = el("span", "badge " + c[2]);
        add(bd, icon(c[3]), document.createTextNode(c[1]));
        h2.appendChild(bd);
        var u = el("ul");
        (d[c[0]] || []).forEach(function (it) { add(u, add(el("li", "ai"), el("span", "", it.label))); });
        add(col, h2, u);
        if (c[4]) { col.appendChild(el("p", "muted small", c[4])); }
        cols.appendChild(col);
      });
      host.appendChild(cols);
    } else if (SETTINGS_SECTION === "notifications") {
      sec = section("Sent to you on Telegram");
      var nl = el("ul", "nlist");
      (d.items || []).forEach(function (it) {
        var li = el("li", "nrow");
        var sp = el("span");
        add(sp, el("strong", "", it.label), document.createTextNode(" "), el("span", "muted small nd", it.detail || ""));
        li.appendChild(sp);
        nl.appendChild(li);
      });
      sec.appendChild(nl);
      host.appendChild(sec);
      host.appendChild(el("p", "muted small", "Alerts about failures stay on. Pause stops customer emails and reading new email; you still get alerts."));
    } else if (SETTINGS_SECTION === "telegram") {
      var st = el("p", "status-line");
      var a = d.account || {};
      var who = a.name ? a.name + (a.username ? " (@" + a.username + ")" : "") : (d.managed_in ? "Set outside this site" : "");
      add(st, badgeFor(d.state === "connected" ? "connected" : (d.state === "not_enabled" ? "not_enabled" : "not_connected")), document.createTextNode(" "), el("span", "", who));
      host.appendChild(st);
      sec = section("Owner authorization", "Commands come only from this Telegram account. You can also answer requests on this page, from this computer, after you sign in.");
      var jobs = el("ul", "jobs");
      [["Commands from other accounts", "Ignored and written to the activity log"],
       ["Change the owner account", "Needs a new link made on this site, then your confirmation"],
       ["Rule and price changes", "Only after you confirm a readable draft"]].forEach(function (r) {
        var li = el("li", "job");
        add(li, icon("shield-check"), add(el("div"), add(el("p"), el("strong", "", r[0])), el("p", "muted small", r[1])));
        jobs.appendChild(li);
      });
      sec.appendChild(jobs);
      host.appendChild(sec);
      var br = el("div", "btnrow");
      var m = link("/app/telegram", "", "btn btn-secondary btn-sm");
      add(m, icon("send"), document.createTextNode(" Manage Telegram"));
      var o = link("/onboarding/telegram", "", "btn btn-secondary btn-sm");
      add(o, icon("refresh"), document.createTextNode(" Use a different account"));
      add(br, m, o);
      host.appendChild(br);
    }
  }
  /* ---------- settings editing: view -> editing -> review -> view (waiting for approval). Nothing here writes config:
     Send stages the section and asks for approval on Telegram; the owner approves there. All text via textContent. ---------- */
  var EDIT_SECTION = { business: "profile", services: "services", hours: "hours", automation: "rules" }[SETTINGS_SECTION] || "";
  var PAGE_TITLES = { business: "Business information", services: "Services and pricing", hours: "Hours and appointments", automation: "Automation rules" };
  var DAYS = ["mon", "tue", "wed", "thu", "fri", "sat", "sun"];
  var DAY_LABELS = { mon: "Monday", tue: "Tuesday", wed: "Wednesday", thu: "Thursday", fri: "Friday", sat: "Saturday", sun: "Sunday" };
  var ST = { mode: "view", draft: null, base: null, errors: {}, reg: {}, pending: false, delivery: "", note: "", banner: null, poll: null, sending: false, statusDone: false };

  function toInt(s) { s = String(s).trim(); return /^-?\d+$/.test(s) ? Number(s) : null; }
  function toPrice(s) { s = String(s).replace(/[,\s]/g, ""); return /^\d+(\.\d+)?$/.test(s) ? Number(s) : null; }
  function str(v) { return v === null || v === undefined ? "" : String(v); }
  function btn(text, cls, ic) {
    var b = el("button", "btn " + cls);
    b.type = "button";
    if (ic) { b.appendChild(icon(ic)); }
    b.appendChild(document.createTextNode(ic ? " " + text : text));
    return b;
  }
  function msgBox(kind, text, extra) {
    var w = el("div", "setmsg"), p = el("p", "abn " + kind);
    p.setAttribute("role", kind === "abn-fail" ? "alert" : "status");
    p.appendChild(el("span", "", text));
    if (extra) { p.appendChild(extra); }
    w.appendChild(p);
    return w;
  }

  /* field registry so a 422 key lands next to its control */
  function reg(key, input, slot) { ST.reg[key] = { input: input, slot: slot }; }
  function updateReviewBtn() {
    var b = one("[data-review-btn]");
    if (b) { b.disabled = Object.keys(ST.errors).some(function (k) { return ST.reg[k] && ST.reg[k].slot; }); }
  }
  function resetErrBanner() {
    var bn = one("[data-err-banner]");
    if (bn) { bn.hidden = true; bn.textContent = "Check the highlighted fields."; }
  }
  function clearErr(key) {
    if (!ST.errors[key]) { return; }
    delete ST.errors[key];
    var r = ST.reg[key];
    if (r) { if (r.slot) { r.slot.textContent = ""; } if (r.input) { r.input.removeAttribute("aria-invalid"); } }
    if (!Object.keys(ST.errors).length) { resetErrBanner(); }
    updateReviewBtn();
  }
  function showFieldErrors() {
    var first = null, loose = false;
    Object.keys(ST.errors).forEach(function (k) {
      var r = ST.reg[k];
      if (!r || !r.slot) { loose = true; return; }
      r.slot.textContent = ST.errors[k];
      if (r.input) { r.input.setAttribute("aria-invalid", "true"); if (!first) { first = r.input; } }
    });
    var bn = one("[data-err-banner]");
    if (bn) { bn.hidden = false; bn.textContent = loose ? "Check the highlighted fields. " + (ST.errors._ || ST.errors.services || ST.errors.hours || "") : "Check the highlighted fields."; }
    updateReviewBtn();
    say("Check the highlighted fields.");
    if (first) { first.focus(); }
  }
  function field(key, label, value, o) {
    o = o || {};
    var wrap = el("div", "field"), id = "f-" + key.replace(/[^a-z0-9]/gi, "-");
    var lb = el("label", "", label); lb.setAttribute("for", id);
    var box = el("div", "in" + (o.mono ? " mono" : "")), inp = document.createElement(o.multiline ? "textarea" : "input");
    inp.id = id;
    if (o.multiline) { inp.rows = 3; } else { inp.type = "text"; if (o.numeric) { inp.setAttribute("inputmode", "numeric"); } }
    inp.value = str(value);
    if (o.maxLength) { inp.maxLength = o.maxLength; }
    box.appendChild(inp);
    add(wrap, lb, box);
    var slot = el("p", "err row-err"); slot.setAttribute("role", "alert");
    if (o.helper) { wrap.appendChild(el("p", "helper", o.helper)); }
    wrap.appendChild(slot);
    reg(key, inp, slot);
    inp.addEventListener("input", function () { o.set(inp.value); clearErr(key); });
    return wrap;
  }

  /* ---- drafts, built from the live view data ---- */
  function buildDraft(d) {
    if (SETTINGS_SECTION === "business") {
      var c = d.contact || {};
      return { business_name: str(d.name), business_type: str(d.business_type), phone: str(c.phone), address: str(c.address), signature: str(d.signature) };
    }
    if (SETTINGS_SECTION === "services") {
      return { rows: (d.services || []).map(function (s) { return { name: s.name, price: str(s.price), duration_min: str(s.duration_min), aliases: (s.aliases || []).slice() }; }) };
    }
    if (SETTINGS_SECTION === "hours") {
      var g = groupHours(d.days);
      return { groups: g, appointment_minutes: str(d.appointment_minutes), buffer_minutes: str(d.buffer_minutes) };
    }
    var f = d.follow_ups || {};
    return { after_days: str(f.after_days), max_follow_ups: str(f.max_follow_ups), reminder_hours_before: str(d.reminder_hours_before) };
  }
  function hoursMap(dr) {
    var m = {};
    DAYS.forEach(function (x) { m[x] = []; });
    dr.groups.forEach(function (g) {
      g.days.forEach(function (x) { m[x] = g.open ? g.ranges.map(function (r) { return { open: r.open.trim(), close: r.close.trim() }; }) : []; });
    });
    return m;
  }
  function removedNames(dr) {
    var kept = {};
    dr.rows.forEach(function (r) { kept[r.name.trim().toLowerCase()] = true; });
    return ((ST.base && ST.base.services) || []).map(function (s) { return s.name; }).filter(function (n) { return !kept[n.toLowerCase()]; });
  }
  function payload() {
    var dr = ST.draft;
    if (SETTINGS_SECTION === "business") { var o = { business_name: dr.business_name.trim(), phone: dr.phone.trim(), address: dr.address.trim(), signature: dr.signature.trim() }; if (dr.business_type.trim()) { o.business_type = dr.business_type.trim(); } return o; }
    if (SETTINGS_SECTION === "services") {
      return { services: dr.rows.map(function (r) { return { name: r.name.trim(), price: toPrice(r.price), duration_min: toInt(r.duration_min), aliases: r.aliases }; }),
               removed: removedNames(dr) };
    }
    if (SETTINGS_SECTION === "hours") { return { hours: hoursMap(dr), appointment_minutes: toInt(dr.appointment_minutes), buffer_minutes: toInt(dr.buffer_minutes) }; }
    return { follow_ups: { after_days: toInt(dr.after_days), max_follow_ups: toInt(dr.max_follow_ups) }, reminder_hours_before: toInt(dr.reminder_hours_before) };
  }

  /* ---- review lines: [{text, muted, removed}] ---- */
  function rangesText(rs) { return rs.length ? rs.map(function (r) { return r.open + " to " + r.close; }).join(", ") : "Closed"; }
  function dayRuns(days) {
    var runs = [], cur = [];
    days.forEach(function (x) {
      if (cur.length && DAYS.indexOf(x) === DAYS.indexOf(cur[cur.length - 1]) + 1) { cur.push(x); } else { if (cur.length) { runs.push(cur); } cur = [x]; }
    });
    if (cur.length) { runs.push(cur); }
    return runs.map(function (r) { return r.length >= 3 ? DAY_LABELS[r[0]] + " to " + DAY_LABELS[r[r.length - 1]] : r.map(function (x) { return DAY_LABELS[x]; }).join(", "); }).join(", ");
  }
  function chg(label, a, b) { a = str(a).trim(); b = str(b).trim(); return a === b ? null : { text: label + ": " + (a || "empty") + " to " + (b || "empty") }; }
  function reviewLines() {
    var d = ST.base, dr = ST.draft, out = [];
    function push(x) { if (x) { out.push(x); } }
    if (SETTINGS_SECTION === "business") {
      var c = d.contact || {};
      push(chg("Business name", d.name, dr.business_name)); if (dr.business_type.trim()) { push(chg("Business type", d.business_type, dr.business_type)); } push(chg("Business phone", c.phone, dr.phone));
      push(chg("Address", c.address, dr.address)); push(chg("Email signature", d.signature, dr.signature));
      if (d.google_email && d.google_email !== c.email) { push(chg("Business email", c.email, d.google_email)); }
    } else if (SETTINGS_SECTION === "services") {
      var cur = d.currency, old = {};
      (d.services || []).forEach(function (s) { old[s.name.toLowerCase()] = s; });
      var seen = {};
      dr.rows.forEach(function (r) {
        var n = r.name.trim(), o = old[n.toLowerCase()], p = toPrice(r.price), m = toInt(r.duration_min);
        seen[n.toLowerCase()] = true;
        var desc = (p === null ? "price not set" : money(p, cur)) + ", " + (m === null ? "length not set" : m + " min");
        if (!o) { out.push({ text: "Added: " + (n || "new service") + " (" + desc + ")" }); return; }
        if (o.price !== p) { out.push({ text: n + " price: " + money(o.price, cur) + " to " + (p === null ? "not set" : money(p, cur)) }); }
        if (o.duration_min !== m) { out.push({ text: n + " length: " + o.duration_min + " min to " + (m === null ? "not set" : m + " min") }); }
      });
      removedNames(dr).forEach(function (n) {
        var o = old[n.toLowerCase()];
        out.push({ text: "Removed: " + n, muted: o ? " (" + money(o.price, cur) + ")" : "", removed: true });
      });
    } else if (SETTINGS_SECTION === "hours") {
      var nm = hoursMap(dr), before = {};
      (d.days || []).forEach(function (dy) { before[dy.day] = dy.open ? (dy.ranges || []) : []; });
      dr.groups.forEach(function (g) {
        var diff = g.days.filter(function (x) { return JSON.stringify(nm[x]) !== JSON.stringify(before[x] || []); });
        if (!diff.length) { return; }
        var was = [];
        diff.forEach(function (x) { var t = rangesText(before[x] || []); if (was.indexOf(t) < 0) { was.push(t); } });
        out.push({ text: dayRuns(diff) + ": " + rangesText(nm[diff[0]]), muted: " (was " + was.join("; ") + ")" });
      });
      push(chg("Appointment length", d.appointment_minutes + " min", dr.appointment_minutes + " min"));
      push(chg("Buffer between bookings", d.buffer_minutes + " min", dr.buffer_minutes + " min"));
    } else {
      var f = d.follow_ups || {};
      push(chg("Follow up after (days)", f.after_days, dr.after_days)); push(chg("Most follow-ups", f.max_follow_ups, dr.max_follow_ups));
      push(chg("Remind the customer (hours before)", d.reminder_hours_before, dr.reminder_hours_before));
    }
    return out;
  }

  /* ---- editors ---- */
  function editorBody(h) {
    var dr = ST.draft, sec;
    if (SETTINGS_SECTION === "business") {
      sec = section("Business");
      add(sec, field("business_name", "Business name", dr.business_name, { set: function (v) { dr.business_name = v; } }),
        field("business_type", "Business type", dr.business_type, { maxLength: 60, set: function (v) { dr.business_type = v; } }),
        field("phone", "Business phone", dr.phone, { set: function (v) { dr.phone = v; } }),
        field("address", "Address", dr.address, { set: function (v) { dr.address = v; } }));
      var em = el("div", "field"), ge = ST.base.google_email;
      em.appendChild(el("span", "lbl", "Business email"));
      em.appendChild(el("p", "", ge || "Not set"));
      var hp = el("p", "helper");
      hp.appendChild(document.createTextNode(ge ? "From your Google account. Change it by connecting a different account. " : "Connect Google to set it. "));
      hp.appendChild(link("/app/integrations", "Open Integrations"));
      em.appendChild(hp);
      sec.appendChild(em);
      h.appendChild(sec);
      sec = section("Email signature", "Added to every email the agent sends.");
      sec.appendChild(field("signature", "Signature", dr.signature, { multiline: true, set: function (v) { dr.signature = v; } }));
      h.appendChild(sec);
    } else if (SETTINGS_SECTION === "services") {
      servicesEditor(h);
    } else if (SETTINGS_SECTION === "hours") {
      sec = section("Opening hours", "Days with the same hours share a row. Tap a day to move it to its own row, or into this row.");
      var gh = el("div", "days"); gh.id = "hours-groups";
      sec.appendChild(gh);
      h.appendChild(sec);
      renderGroups();
      sec = section("Appointments");
      var two = el("div", "two");
      add(two, field("appointment_minutes", "Default appointment length (minutes)", dr.appointment_minutes, { numeric: true, set: function (v) { dr.appointment_minutes = v; } }),
        field("buffer_minutes", "Buffer between bookings (minutes)", dr.buffer_minutes, { numeric: true, set: function (v) { dr.buffer_minutes = v; } }));
      sec.appendChild(two);
      h.appendChild(sec);
    } else {
      sec = section("Follow-ups", "The agent chases a quiet quote, then stops.");
      sec.appendChild(field("follow_ups.after_days", "Follow up after (days)", dr.after_days, { numeric: true, set: function (v) { dr.after_days = v; } }));
      var fs = el("fieldset", "field rad"), lg = el("legend", "lbl", "Most follow-ups"), rs = el("p", "err row-err");
      rs.setAttribute("role", "alert");
      fs.appendChild(lg);
      var rw = el("div", "radrow");
      ["0", "1", "2"].forEach(function (v) {
        var lb = el("label", "rad-o"), r = document.createElement("input");
        r.type = "radio"; r.name = "max_follow_ups"; r.value = v; r.checked = dr.max_follow_ups === v;
        r.addEventListener("change", function () { dr.max_follow_ups = v; clearErr("follow_ups.max_follow_ups"); });
        if (v === "0") { reg("follow_ups.max_follow_ups", r, rs); }
        add(lb, r, el("span", "", v));
        rw.appendChild(lb);
      });
      fs.appendChild(rw);
      fs.appendChild(el("p", "helper", "Two is the most. The agent stops at once if the customer says no."));
      fs.appendChild(rs);
      sec.appendChild(fs);
      h.appendChild(sec);
      sec = section("Reminders");
      sec.appendChild(field("reminder_hours_before", "Remind the customer (hours before the booking)", dr.reminder_hours_before, { numeric: true, set: function (v) { dr.reminder_hours_before = v; } }));
      h.appendChild(sec);
    }
  }

  function servicesEditor(h) {
    var dr = ST.draft, sec = section("Services", "The agent quotes only from this list. Removing a service takes effect only after you approve it on Telegram.");
    var tb = el("div", "svtable"), head = el("div", "svr svh");
    head.setAttribute("aria-hidden", "true");
    add(head, el("span", "", "Service"), el("span", "", "Minutes"), el("span", "sv-p", "Price (" + (ST.base.currency || "") + ")"), el("span"));
    tb.appendChild(head);
    var ul = el("ul");
    function paint() {
      clear(ul);
      dr.rows.forEach(function (r, i) {
        var li = el("li"), row = el("div", "svr"), slot = el("p", "err row-err");
        slot.setAttribute("role", "alert");
        function cell(k, label, cls, num) {
          var c = el("div", cls || ""), lb = el("span", "mlbl", label), inp = document.createElement("input");
          inp.type = "text"; inp.className = "sin"; inp.value = r[k]; if (num) { inp.setAttribute("inputmode", "numeric"); }
          inp.setAttribute("aria-label", "Service " + (i + 1) + " " + label.toLowerCase());
          inp.addEventListener("input", function () { r[k] = inp.value; clearErr("services." + i + "." + k); clearErr("services"); });
          reg("services." + i + "." + k, inp, slot);
          add(c, lb, inp);
          return c;
        }
        var del = el("button", "icb"); del.type = "button"; del.appendChild(icon("trash"));
        del.setAttribute("aria-label", "Delete service " + (i + 1));
        if (dr.rows.length < 2) { del.disabled = true; }
        del.addEventListener("click", function () { dr.rows.splice(i, 1); ST.errors = {}; paint(); updateReviewBtn(); focusEl(one("#svc-add")); });
        var act = el("div", "sv-a"); act.appendChild(del);
        add(row, cell("name", "Name", "sv-n"), cell("duration_min", "Minutes", "sv-d", true), cell("price", "Price", "sv-p", true), act);
        add(li, row, slot);
        ul.appendChild(li);
      });
    }
    var gslot = el("p", "err row-err"); gslot.setAttribute("role", "alert");
    reg("services", null, gslot);
    paint();
    tb.appendChild(ul);
    sec.appendChild(tb);
    sec.appendChild(el("p", "helper", "Keep at least one service."));
    sec.appendChild(gslot);
    var ad = btn("Add a service", "btn-secondary btn-sm addrow", "plus"); ad.id = "svc-add";
    ad.addEventListener("click", function () { dr.rows.push({ name: "", price: "", duration_min: "", aliases: [] }); paint(); var ins = ul.querySelectorAll("li:last-child input"); if (ins.length) { ins[0].focus(); } });
    sec.appendChild(ad);
    h.appendChild(sec);
  }

  /* hours: groups of days that share ranges; the payload stays per day */
  function sortGroups(dr) {
    dr.groups = dr.groups.filter(function (g) { return g.days.length; });
    dr.groups.forEach(function (g) { g.days.sort(function (a, b) { return DAYS.indexOf(a) - DAYS.indexOf(b); }); });
    dr.groups.sort(function (a, b) { return DAYS.indexOf(a.days[0]) - DAYS.indexOf(b.days[0]); });
  }
  function chipTap(g, x) {
    var dr = ST.draft;
    if (g.days.indexOf(x) >= 0) {
      if (g.days.length < 2) { return; }
      g.days.splice(g.days.indexOf(x), 1);
      dr.groups.push({ days: [x], ranges: g.ranges.map(function (r) { return { open: r.open, close: r.close }; }), open: g.open });
    } else {
      dr.groups.forEach(function (o) { var i = o.days.indexOf(x); if (i >= 0) { o.days.splice(i, 1); } });
      g.days.push(x);
    }
    sortGroups(dr);
    ST.errors = {};
    renderGroups(x);
    updateReviewBtn();
  }
  function renderGroups(focusDay) {
    var host = one("#hours-groups"), dr = ST.draft, focusEl2 = null;
    if (!host) { return; }
    clear(host);
    dr.groups.forEach(function (g) {
      var row = el("div", "hgrp"), names = g.days.map(function (x) { return DAY_LABELS[x]; }).join(", ");
      var slot = el("p", "err row-err"); slot.setAttribute("role", "alert");
      var chips = el("div", "hchips"); chips.setAttribute("role", "group"); chips.setAttribute("aria-label", "Days that share these hours");
      DAYS.forEach(function (x) {
        var on = g.days.indexOf(x) >= 0, c = el("button", "hchip", DAY_LABELS[x].slice(0, 3));
        c.type = "button"; c.setAttribute("aria-pressed", on ? "true" : "false");
        c.setAttribute("aria-label", DAY_LABELS[x] + (on ? ", in this row" : ", in another row"));
        c.addEventListener("click", function () { chipTap(g, x); });
        if (on && x === focusDay) { focusEl2 = c; }
        chips.appendChild(c);
      });
      var left = el("div", "hleft");
      add(left, chips, el("span", "hlab muted", groupLabel(g.days)));
      row.appendChild(left);
      var sw = el("label", "sw"), cb = document.createElement("input"), st = el("span", "", g.open ? "Open" : "Closed");
      cb.type = "checkbox"; cb.setAttribute("role", "switch"); cb.checked = g.open; cb.setAttribute("aria-label", "Open on " + names);
      add(sw, cb, st);
      var right = el("div", "hright");
      right.appendChild(sw);
      var rng = el("div", "hrange");
      function paintRanges() {
        clear(rng);
        if (!g.open) { rng.appendChild(el("span", "closed", "Closed all day")); return; }
        g.ranges.forEach(function (r, ri) {
          var wr = el("div", "hr");
          [["open", "opens"], ["close", "closes"]].forEach(function (f, fi) {
            if (fi) { var to = el("span", "to", "to"); to.setAttribute("aria-hidden", "true"); wr.appendChild(to); }
            var bx = el("div", "in"), inp = document.createElement("input");
            inp.type = "text"; inp.className = "mono"; inp.maxLength = 5; inp.placeholder = fi ? "17:00" : "09:00"; inp.value = r[f[0]];
            inp.setAttribute("aria-label", names + " " + f[1] + (g.ranges.length > 1 ? ", range " + (ri + 1) : ""));
            inp.addEventListener("input", function () { r[f[0]] = inp.value; g.days.forEach(function (x) { clearErr("hours." + x + "." + ri + "." + f[0]); clearErr("hours." + x); clearErr("hours"); }); });
            g.days.forEach(function (x) { reg("hours." + x + "." + ri + "." + f[0], inp, slot); });
            bx.appendChild(inp); wr.appendChild(bx);
          });
          if (g.ranges.length > 1) {
            var rm = el("button", "icb"); rm.type = "button"; rm.appendChild(icon("trash")); rm.setAttribute("aria-label", "Remove range " + (ri + 1) + " for " + names);
            rm.addEventListener("click", function () { g.ranges.splice(ri, 1); ST.errors = {}; paintRanges(); updateReviewBtn(); });
            wr.className = "hr hr-x"; wr.appendChild(rm);
          }
          rng.appendChild(wr);
        });
        if (g.ranges.length < 3) {
          var ar = btn("Add hours", "btn-ghost btn-sm", "plus");
          ar.addEventListener("click", function () { g.ranges.push({ open: "", close: "" }); paintRanges(); var ins = rng.querySelectorAll("input"); if (ins.length) { ins[ins.length - 2].focus(); } });
          rng.appendChild(ar);
        }
      }
      cb.addEventListener("change", function () {
        g.open = cb.checked; ST.errors = {};
        if (g.open && !g.ranges.length) { g.ranges = [{ open: "", close: "" }]; }
        st.textContent = g.open ? "Open" : "Closed";
        paintRanges(); updateReviewBtn();
      });
      paintRanges();
      right.appendChild(rng);
      row.appendChild(right);
      host.appendChild(row);
      host.appendChild(slot);
      reg("hours", null, slot);
    });
    if (focusEl2) { focusEl2.focus(); }
  }

  /* ---- screens ---- */
  function editBar() {
    var w = el("div", "edit-bar");
    if (ST.note) { w.appendChild(msgBox("abn-neutral", ST.note)); }
    if (ST.pending) {
      w.appendChild(msgBox("abn-warn", ST.delivery === "queued"
        ? "Waiting for your approval. Queued, it will be delivered when you next message the agent on Telegram."
        : "Waiting for your approval on Telegram. Nothing changes until you approve."));
    }
    var b = btn("Edit", "btn-secondary btn-sm", "pencil");
    b.setAttribute("data-edit", "");
    if (ST.pending) { b.disabled = true; b.setAttribute("aria-disabled", "true"); }
    b.addEventListener("click", startEdit);
    var row = el("div", "edit-row");
    row.appendChild(b);
    w.appendChild(row);
    return w;
  }
  function startEdit() {
    if (ST.pending || !settingsData) { return; }
    ST.base = settingsData; ST.draft = buildDraft(settingsData); ST.errors = {}; ST.reg = {}; ST.note = ""; ST.banner = null; ST.mode = "editing";
    paintEdit();
    say("You are editing " + PAGE_TITLES[SETTINGS_SECTION] + ".");
  }
  function cancelEdit() { ST.mode = "view"; ST.draft = null; ST.errors = {}; resetErrBanner(); renderSettings(settingsData); say("Editing cancelled. Nothing changed."); }
  function paintEdit() {
    var h = one("[data-setc]"); clear(h); ST.reg = {};
    var ban = el("p", "abn abn-neutral"); ban.appendChild(icon("pencil"));
    ban.appendChild(el("span", "", "You are editing " + PAGE_TITLES[SETTINGS_SECTION] + ". Nothing changes until you approve it on Telegram."));
    var bw = el("div", "setmsg"); bw.appendChild(ban); h.appendChild(bw);
    var eb = el("p", "abn abn-fail", "Check the highlighted fields."); eb.setAttribute("role", "alert"); eb.setAttribute("data-err-banner", ""); eb.hidden = true;
    var ew = el("div", "setmsg"); ew.appendChild(eb); h.appendChild(ew);
    if (ST.banner) { h.appendChild(ST.banner); }
    editorBody(h);
    var foot = el("div", "set-foot"), c = btn("Cancel", "btn-secondary"), r = btn("Review changes", "btn-primary");
    r.setAttribute("data-review-btn", "");
    c.addEventListener("click", cancelEdit);
    r.addEventListener("click", function () { ST.mode = "review"; ST.banner = null; ST.errors = {}; resetErrBanner(); paintReview(); say("Review changes."); });
    add(foot, c, r);
    h.appendChild(foot);
    if (Object.keys(ST.errors).length) { showFieldErrors(); }
  }
  function paintReview(msg) {
    var h = one("[data-setc]"); clear(h);
    var sec = section("Review changes", "Check what will change. Nothing is saved until you approve it on Telegram.");
    var lines = reviewLines(), any = false;
    if (msg) { h.appendChild(msg); }
    if (!lines.length) { sec.appendChild(el("p", "", "Nothing changed")); }
    else {
      var ul = el("ul", "rvl");
      lines.forEach(function (l) {
        var li = el("li", l.removed ? "rvl-rm" : "");
        li.appendChild(el("span", "", l.text));
        if (l.muted) { li.appendChild(el("span", "muted", l.muted)); }
        if (l.removed) { any = true; }
        ul.appendChild(li);
      });
      sec.appendChild(ul);
      if (any) { sec.appendChild(el("p", "helper", "This stays removed until you add it again.")); }
    }
    h.appendChild(sec);
    var foot = el("div", "set-foot"), back = btn("Back to editing", "btn-secondary");
    back.addEventListener("click", function () { ST.mode = "editing"; paintEdit(); });
    foot.appendChild(back);
    if (lines.length) {
      var send = btn("Send to Telegram", "btn-primary", "send"); send.setAttribute("data-send", "");
      if (ST.sending) { send.disabled = true; }
      send.addEventListener("click", sendDraft);
      foot.appendChild(send);
    }
    h.appendChild(foot);
  }
  function retryBox(text, extra) { return msgBox("abn-fail", text, extra); }
  function sendDraft() {
    if (ST.sending) { return; }
    ST.sending = true; paintReview();
    function fail(msg, extra) { ST.sending = false; paintReview(retryBox(msg, extra)); say(msg); }
    call("PUT", "/api/onboarding/" + EDIT_SECTION, payload()).then(function (res) {
      if (res.status === 422) {
        ST.sending = false; ST.mode = "editing"; var rd = res.data; ST.errors = (rd && rd.fields) || { _: "Check the highlighted fields." };
        paintEdit(); return null;
      }
      if (!good(res)) { fail("Something went wrong. Your changes are kept. Try again."); return null; }
      return call("POST", "/api/onboarding/submit", { sections: [EDIT_SECTION] }).then(function (r2) {
        ST.sending = false;
        if (good(r2)) {
          ST.pending = true; ST.delivery = r2.data.delivery || ""; ST.mode = "view"; ST.draft = null; ST.note = ""; ST.errors = {};
          renderSettings(settingsData); startPoll(); say("Sent to Telegram. Waiting for your approval."); return;
        }
        var code = r2 && r2.data && r2.data.error;
        if (code === "telegram_not_connected") { ST.sending = false; paintReview(retryBox("Connect Telegram first.", link("/app/telegram", "Go to Telegram"))); say("Connect Telegram first."); return; }
        if (code === "nothing_changed") { ST.mode = "view"; ST.draft = null; ST.note = "Nothing differs from your current settings."; renderSettings(settingsData); say(ST.note); return; }
        fail("Something went wrong. Your changes are kept. Try again.");
      });
    });
  }

  /* ---- waiting for approval ---- */
  function startPoll() { stopPoll(); ST.poll = window.setInterval(checkStatus, 3000); }
  function stopPoll() { if (ST.poll) { window.clearInterval(ST.poll); ST.poll = null; } }
  function checkStatus() {
    if (document.hidden && ST.poll) { return Promise.resolve(); }
    return call("GET", "/api/onboarding/submit/status").then(function (res) {
      if (!good(res)) { return; }
      var s = res.data.state;
      if (s === "pending") { if (!ST.pending) { ST.pending = true; if (ST.mode === "view") { renderSettings(settingsData); } } if (!ST.poll) { startPoll(); } return; }
      if (!ST.pending) { return; }  /* a finished earlier request is not news on a fresh page load */
      ST.pending = false; stopPoll();
      if (s === "approved") {
        ST.note = "Your changes are applied.";
        call("GET", "/api/app/settings/" + SETTINGS_SECTION).then(function (r) { if (good(r)) { settingsData = r.data; } if (ST.mode === "view") { renderSettings(settingsData); } });
      } else if (s === "rejected" || s === "superseded") { ST.note = "Not applied. Your settings did not change."; }
      else { ST.note = ""; }
      if (ST.mode === "view") { renderSettings(settingsData); }
      if (ST.note) { say(ST.note); }
    });
  }
  document.addEventListener("visibilitychange", function () { if (!document.hidden && ST.pending) { checkStatus(); } });


  var settingsData = null;
  function showSettings(d) {
    settingsData = d;
    if (EDIT_SECTION && ST.mode !== "view") { return; }  /* a poll never replaces what the owner is typing */
    renderSettings(d);
  }
  function fetchSettings() {
    return call("GET", "/api/app/settings/" + SETTINGS_SECTION).then(function (res) {
      if (good(res)) {
        setLost(false); S.ok = true; settingsData = res.data; showSettings(res.data);
        if (EDIT_SECTION && !ST.statusDone) { ST.statusDone = true; checkStatus(); }
      } else { onFail(res); }
      return res;
    });
  }

  /* ---------- page table ---------- */
  var PAGES = {
    dashboard: { init: initDashboard, fetch: null, render: renderDashboard },
    activity: { init: initActivity, fetch: function () { return fetchActivity(false, S.loaded); }, render: function () {} },
    approvals: { init: initApprovals, fetch: fetchApprovals, render: approvalsHead },
    integrations: { init: initIntegrations, fetch: fetchIntegrations, render: function () { renderIntegrations(); } },
    telegram: { init: initTelegram, fetch: null, render: renderTelegram }
  };
  var page = PAGES[pageId];
  if (!page && SETTINGS_SECTION) {
    page = { init: function () {}, fetch: fetchSettings, render: function () {} };
  }
  if (!page) { return; }

  /* ---------- load and poll ---------- */
  function afterSummary() {
    renderShell();
    page.render();
    if (content && !one('[data-state="empty"]:not([hidden])', main) && !one('[data-state="error"]:not([hidden])', main)) { content.hidden = false; }
  }
  function getSummary() {
    return call("GET", "/api/app/summary").then(function (res) {
      if (good(res)) { setLost(false); S.ok = true; S.summary = res.data; return res; }
      onFail(res);
      return res;
    });
  }
  function loadAll() {
    return getSummary().then(function (sres) {
      if (!good(sres)) { return null; }
      return page.fetch ? page.fetch().then(function (pres) { return good(pres) ? true : null; }) : true;
    }).then(function (okAll) {
      if (!okAll) { return; }
      var c = S.summary.counts || {};
      S.seen = (c.waiting || 0) + "|" + (S.summary.last_activity_at || "");
      S.loaded = true;
      setLoading(false);
      setError(false);
      afterSummary();
    });
  }
  function pollSummary(force) {
    return getSummary().then(function (res) {
      if (!good(res)) { return; }
      var c = S.summary.counts || {};
      var key = (c.waiting || 0) + "|" + (S.summary.last_activity_at || "");
      var changed = key !== S.seen;
      S.seen = key;
      if ((changed || force === true) && page.fetch) {
        page.fetch().then(function () { afterSummary(); });
      } else { afterSummary(); }
    });
  }
  var timer = null;
  function schedule() {
    if (timer) { window.clearInterval(timer); timer = null; }
    if (!document.hidden) { timer = window.setInterval(function () { pollSummary(false); }, 5000); }
  }
  document.addEventListener("visibilitychange", function () {
    if (!document.hidden) { pollSummary(false); }
    schedule();
  });

  page.init();
  setLoading(true);
  loadAll();
  schedule();
})();
