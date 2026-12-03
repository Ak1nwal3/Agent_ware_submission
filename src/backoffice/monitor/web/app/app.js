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
    if (method === "POST") {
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
  function kv(pairs) {
    var dl = el("dl", "akv akv-w");
    pairs.forEach(function (p) {
      if (p[1] === null || p[1] === undefined || p[1] === "") { return; }
      add(dl, add(el("div"), el("dt", "", p[0]), el("dd", "", p[1])));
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

  /* ---------- settings (read-only) ---------- */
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
  function changeLine(host, href, text) {
    var p = el("p", "muted small");
    p.appendChild(document.createTextNode("To change this, use "));
    p.appendChild(link(href, text));
    p.appendChild(document.createTextNode(" or tell the agent on Telegram. Changes are confirmed on Telegram first."));
    host.appendChild(p);
  }
  function renderSettings(d) {
    setEmpty(false);
    var host = one("[data-setc]");
    clear(host);
    var sch = (S.summary && S.summary.schedule) || { daily_summary_hour: 18, weekly_report: { weekday: 0, hour: 8 } };
    var wk = sch.weekly_report || {};
    function pad(n) { return (n < 10 ? "0" : "") + n; }
    var sec;
    if (SETTINGS_SECTION === "business") {
      var ct = d.contact || {};
      sec = section("Business");
      sec.appendChild(kv([["Business name", d.name], ["Business email", ct.email], ["Business phone", ct.phone], ["Address", ct.address],
        ["Timezone", d.timezone], ["Currency", d.currency], ["Assistant name", d.assistant_name]]));
      host.appendChild(sec);
      sec = section("Email signature", "Added to every email the agent sends.");
      var pre = el("p", "", d.signature || "");
      pre.style.whiteSpace = "pre-wrap";
      sec.appendChild(pre);
      var note = el("p", "note");
      add(note, icon("lock"), el("span", "", "Every email says it was sent by an AI assistant on behalf of " + (d.name || "your business") + ". This line cannot be removed."));
      sec.appendChild(note);
      host.appendChild(sec);
      changeLine(host, d.edit_url || "/onboarding/profile", "the profile page");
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
      var row = el("p", "small");
      row.appendChild(link(d.edit_url || "/onboarding/services", "Add or change a service"));
      host.appendChild(row);
      changeLine(host, d.edit_url || "/onboarding/services", "the services page");
    } else if (SETTINGS_SECTION === "hours") {
      sec = section("Opening hours");
      var days = el("ul", "days");
      (d.days || []).forEach(function (dy) {
        var li = el("li", "dyr");
        var txt = dy.open && (dy.ranges || []).length ? dy.ranges.map(function (r) { return r.open + " to " + r.close; }).join(", ") : "Closed";
        add(li, el("span", "dy-n", dy.label), el("span", dy.open ? "dy-t" : "muted dy-c", txt));
        days.appendChild(li);
      });
      sec.appendChild(days);
      host.appendChild(sec);
      sec = section("Appointments");
      sec.appendChild(kv([["Default appointment length", d.appointment_minutes + " min"], ["Buffer between bookings", d.buffer_minutes + " min"]]));
      host.appendChild(sec);
      changeLine(host, d.edit_url || "/onboarding/hours", "the hours page");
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
      changeLine(host, d.edit_url || "/onboarding/rules", "the rules page");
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
  var settingsData = null;
  function fetchSettings() {
    return call("GET", "/api/app/settings/" + SETTINGS_SECTION).then(function (res) {
      if (good(res)) { setLost(false); S.ok = true; settingsData = res.data; renderSettings(res.data); }
      else { onFail(res); }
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
