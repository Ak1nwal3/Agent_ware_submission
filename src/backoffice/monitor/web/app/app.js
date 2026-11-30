/* App pages: sample behaviour only.
   No network, no storage, no HTML writes. The query string is data: it is compared
   with a fixed list of state names, and only the matched list entry is used.
   Page modules sit in the PAGES table so more pages can add one entry. */
(function () {
  "use strict";
  var main = document.getElementById("main");
  if (!main) { return; }
  var region = document.querySelector("[data-status-region]");
  var STATES = ["loading", "empty", "error", "paused", "disconnected", "lost"];
  var SAMPLE_TODO = "Sample only: this button does nothing yet.";
  var SAMPLE_TOAST = "Sample only: nothing is sent or saved.";
  var SAMPLE_SAVE = "Sample only: nothing is saved.";
  var paused = false;
  var current = "default";

  function list(sel, root) { return Array.prototype.slice.call((root || document).querySelectorAll(sel)); }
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

  /* Pause: in this page only. It sends nothing and stores nothing. */
  function setPaused(on) {
    paused = on;
    list("[data-when]").forEach(function (el) { el.hidden = (el.getAttribute("data-when") === "paused") !== on; });
    list("[data-paused-banner]").forEach(function (el) { el.hidden = !on; });
    list("[data-pause-label]").forEach(function (el) { el.textContent = on ? "Resume" : "Pause"; });
  }
  function togglePause() {
    setPaused(!paused);
    say(paused ? "The agent is paused. It sends no customer emails. You still get alerts on Telegram." : "The agent is running.");
    if (isHidden(document.activeElement) || document.activeElement === document.body) {
      focusEl(document.querySelector(".top [data-pause]"));
    }
  }

  /* Page states. Valid on a page only when the page has the container. */
  function hasState(name) { return !!main.querySelector('[data-state~="' + name + '"]'); }
  function applyState(want) {
    var i = STATES.indexOf(want);
    var name = i >= 0 ? STATES[i] : "default";
    if (name !== "default" && name !== "paused" && !hasState(name)) { name = "default"; }
    current = name;
    main.setAttribute("data-current", name);
    main.setAttribute("aria-busy", name === "loading" ? "true" : "false");
    list("[data-state]", main).forEach(function (el) {
      if (el.hasAttribute("data-paused-banner")) { return; }
      el.hidden = (" " + el.getAttribute("data-state") + " ").indexOf(" " + name + " ") < 0;
    });
    list("[data-content]", main).forEach(function (el) {
      el.hidden = name === "loading" || (name === "empty" && !el.querySelector("[data-keep]"));
    });
    var off = name === "disconnected";
    list("[data-tg]").forEach(function (el) { el.hidden = (el.getAttribute("data-tg") === "off") !== off; });
    setPaused(name === "paused");
  }

  /* Clicks that every page shares. */
  document.addEventListener("click", function (ev) {
    var t = ev.target;
    if (!t || !t.closest) { return; }
    var p = t.closest("[data-pause]");
    if (p) { togglePause(); return; }
    var d = t.closest("[data-todo]");
    if (d) { say(SAMPLE_TODO); }
  });

  /* Activity: filter chips, search, disclosure rows. */
  function initActivity() {
    var rows = list("[data-arow]");
    var chips = list("[data-filter]");
    var search = main.querySelector("[data-search]");
    var countLine = main.querySelector("[data-count-line]");
    var none = main.querySelector("[data-no-match]");
    var kind = "all";
    function apply(announce) {
      var q = search ? search.value.trim().toLowerCase() : "";
      var n = 0;
      rows.forEach(function (r) {
        var okKind = kind === "all" || r.getAttribute("data-kind") === kind || (kind === "flagged" && r.hasAttribute("data-flagged"));
        var ok = okKind && (!q || r.textContent.toLowerCase().indexOf(q) >= 0);
        r.hidden = !ok;
        if (ok) { n += 1; }
      });
      var line = "Showing " + n + " of 212";
      if (countLine) { countLine.textContent = line; }
      if (none) { none.hidden = n > 0; }
      if (announce) { say(n > 0 ? line : "No matching activity."); }
    }
    function pickKind(k) {
      kind = k;
      chips.forEach(function (c) { c.setAttribute("aria-pressed", c.getAttribute("data-filter") === k ? "true" : "false"); });
      apply(true);
    }
    chips.forEach(function (c) { c.addEventListener("click", function () { pickKind(c.getAttribute("data-filter")); }); });
    if (search) { search.addEventListener("input", function () { apply(true); }); }
    var failed = main.querySelector("[data-show-failed]");
    if (failed) {
      failed.addEventListener("click", function () {
        pickKind("failed");
        focusEl(main.querySelector('[data-filter="failed"]'));
      });
    }
    list(".arow-btn").forEach(function (b) {
      b.addEventListener("click", function () {
        var open = b.getAttribute("aria-expanded") !== "true";
        b.setAttribute("aria-expanded", open ? "true" : "false");
        var panel = document.getElementById(b.getAttribute("aria-controls"));
        if (panel) { panel.hidden = !open; }
      });
    });
  }

  /* Approvals: tabs, request list, decisions kept in this page only. */
  function initApprovals() {
    var tabs = list('[role="tab"]');
    var panels = tabs.map(function (t) { return document.getElementById(t.getAttribute("aria-controls")); });
    function selectTab(i, focus) {
      tabs.forEach(function (t, j) {
        t.setAttribute("aria-selected", i === j ? "true" : "false");
        t.setAttribute("tabindex", i === j ? "0" : "-1");
        if (panels[j]) { panels[j].hidden = i !== j; }
      });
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

    var ui = main.querySelector("[data-pending-ui]");
    var empty = main.querySelector('#panel-pending [data-state="empty"]');
    var toast = main.querySelector("[data-toast]");
    var histList = main.querySelector("[data-hist]");
    var tpl = document.getElementById("hist-tpl");
    var toastTimer = null;
    var MEANING = {
      approved: "Approved on this page.",
      edited: "Edited, then approved on this page.",
      rejected: "Rejected on this page."
    };

    function reqs() { return list("[data-req]", main); }
    function detailOf(btn) { return document.getElementById(btn.getAttribute("data-req")); }
    function updateCounts() {
      var n = reqs().length;
      list("[data-count]").forEach(function (el) {
        el.textContent = String(n);
        if (el.parentNode && el.parentNode.classList.contains("cnt")) { el.parentNode.hidden = n === 0; }
      });
    }
    function selectReq(btn) {
      reqs().forEach(function (b) {
        var on = b === btn;
        if (on) { b.setAttribute("aria-current", "true"); } else { b.removeAttribute("aria-current"); }
        var d = detailOf(b);
        if (d) { d.hidden = !on; }
      });
    }
    function showEmpty() {
      if (ui) { ui.hidden = true; }
      if (empty) { empty.hidden = false; }
    }
    reqs().forEach(function (b) { b.addEventListener("click", function () { selectReq(b); }); });

    function addHistory(title, status) {
      if (!tpl || !histList || !tpl.content) { return; }
      var row = tpl.content.firstElementChild.cloneNode(true);
      row.setAttribute("data-status", status);
      row.querySelector("[data-t]").textContent = title;
      row.querySelector("[data-m]").textContent = "Just now. " + MEANING[status];
      list("[data-badge]", row).forEach(function (b) {
        if (b.getAttribute("data-badge") !== status) { b.parentNode.removeChild(b); }
      });
      histList.insertBefore(row, histList.firstChild);
      applyHistFilter();
    }
    var hkind = "all";
    var hchips = list("[data-hfilter]");
    function applyHistFilter() {
      list(".hrow", histList).forEach(function (r) { r.hidden = !(hkind === "all" || r.getAttribute("data-status") === hkind); });
    }
    hchips.forEach(function (c) {
      c.addEventListener("click", function () {
        hkind = c.getAttribute("data-hfilter");
        hchips.forEach(function (o) { o.setAttribute("aria-pressed", o === c ? "true" : "false"); });
        applyHistFilter();
        say("Showing " + (hkind === "all" ? "all decisions." : hkind + " decisions."));
      });
    });

    function showToast() {
      if (!toast) { return; }
      toast.textContent = SAMPLE_TOAST;
      toast.hidden = false;
      say(SAMPLE_TOAST);
      if (toastTimer) { window.clearTimeout(toastTimer); }
      toastTimer = window.setTimeout(function () { toast.hidden = true; }, 6000);
    }
    function decide(status) {
      var all = reqs();
      var cur = null, idx = -1;
      all.forEach(function (b, i) { if (b.getAttribute("aria-current") === "true") { cur = b; idx = i; } });
      if (!cur) { return; }
      var title = cur.querySelector("[data-title]").textContent;
      var d = detailOf(cur);
      if (d) { d.hidden = true; }
      cur.parentNode.parentNode.removeChild(cur.parentNode);
      addHistory(title, status);
      updateCounts();
      showToast();
      var left = reqs();
      if (left.length) {
        var next = left[Math.min(idx, left.length - 1)];
        selectReq(next);
        next.focus();
      } else {
        showEmpty();
        focusEl(empty ? empty.querySelector("h2") : null);
      }
    }
    list("[data-decide]", main).forEach(function (b) {
      b.addEventListener("click", function () { decide(b.getAttribute("data-decide")); });
    });
    if (current === "empty") { showEmpty(); }
  }

  /* Telegram manage: in-page confirm panel. Nothing is disconnected. */
  function initTelegram() {
    var open = main.querySelector("[data-disc-open]");
    var panel = document.getElementById("disc-panel");
    var result = main.querySelector("[data-result]");
    if (!open || !panel) { return; }
    function close(back) {
      panel.hidden = true;
      open.setAttribute("aria-expanded", "false");
      if (back) { open.focus(); }
    }
    open.addEventListener("click", function () {
      panel.hidden = false;
      open.setAttribute("aria-expanded", "true");
      focusEl(panel.querySelector("h3"));
    });
    panel.addEventListener("keydown", function (ev) { if (ev.key === "Escape") { close(true); } });
    panel.querySelector("[data-disc-cancel]").addEventListener("click", function () { close(true); });
    panel.querySelector("[data-disc-confirm]").addEventListener("click", function () {
      close(false);
      list('[data-state~="disconnected"]', main).forEach(function (el) { el.hidden = false; });
      list("[data-tg]").forEach(function (el) { el.hidden = el.getAttribute("data-tg") !== "off"; });
      if (result) { result.textContent = SAMPLE_SAVE; result.hidden = false; }
      say(SAMPLE_SAVE);
      focusEl(main.querySelector('[data-state~="disconnected"] .abn-t') || open);
    });
  }

  /* Settings: edits stay in this page. Review lists them. Nothing is saved. */
  function initSettings(page) {
    var fields = list("[data-field]", main);
    var base = fields.map(function (el) { return el.type === "checkbox" ? el.checked : el.value; });
    var panel = main.querySelector("[data-review]");
    var openBtn = main.querySelector("[data-review-open]");
    var result = main.querySelector("[data-result]");
    var rlist = main.querySelector("[data-rev-list]");
    var none = main.querySelector("[data-rev-none]");
    var confirmBtn = main.querySelector("[data-rev-confirm]");
    var extra = { changes: function () { return []; }, reset: function () {} };

    function show(el, v) {
      if (el.type === "checkbox") { return v ? (el.getAttribute("data-on") || "On") : (el.getAttribute("data-off") || "Off"); }
      if (el.tagName === "SELECT") { return v; }
      return String(v).replace(/\s+/g, " ").trim();
    }
    function now(el) { return el.type === "checkbox" ? el.checked : el.value; }
    function syncDays() {
      list("[data-day]", main).forEach(function (row) {
        var on = row.querySelector("input[type=checkbox]").checked;
        row.querySelector("[data-times]").hidden = !on;
        row.querySelector("[data-closed]").hidden = on;
      });
    }
    function closePanel(back) {
      panel.hidden = true;
      openBtn.setAttribute("aria-expanded", "false");
      if (back) { openBtn.focus(); }
    }
    function changes() {
      var out = [];
      fields.forEach(function (el, i) {
        if (now(el) !== base[i]) {
          out.push((el.getAttribute("data-label") || "Field") + ": " + show(el, base[i]) + " to " + show(el, now(el)));
        }
      });
      return out.concat(extra.changes());
    }
    function reset() {
      fields.forEach(function (el, i) {
        if (el.type === "checkbox") { el.checked = base[i]; } else { el.value = base[i]; }
      });
      extra.reset();
      syncDays();
    }

    if (page === "settings-services") { extra = servicesModule(); }
    if (page === "settings-autonomy") { extra = autonomyModule(); }
    list("[data-daysw]", main).forEach(function (c) { c.addEventListener("change", syncDays); });

    openBtn.addEventListener("click", function () {
      var rows = changes();
      while (rlist.firstChild) { rlist.removeChild(rlist.firstChild); }
      rows.forEach(function (t) {
        var li = document.createElement("li");
        li.textContent = t;
        rlist.appendChild(li);
      });
      none.hidden = rows.length > 0;
      confirmBtn.hidden = rows.length === 0;
      if (result) { result.hidden = true; }
      panel.hidden = false;
      openBtn.setAttribute("aria-expanded", "true");
      focusEl(panel.querySelector("h2"));
    });
    panel.addEventListener("keydown", function (ev) { if (ev.key === "Escape") { closePanel(true); } });
    confirmBtn.addEventListener("click", function () {
      closePanel(true);
      if (result) { result.textContent = SAMPLE_SAVE; result.hidden = false; }
      say(SAMPLE_SAVE);
    });
    list("[data-cancel]", main).forEach(function (b) {
      b.addEventListener("click", function () {
        reset();
        closePanel(false);
        if (result) { result.hidden = true; }
        say("Changes cleared.");
        focusEl(openBtn);
      });
    });
  }

  /* Services: edit, delete, add. Rows live in this page only. */
  function servicesModule() {
    var ul = main.querySelector("[data-svc-list]");
    var tpl = document.getElementById("svc-tpl");
    var addBtn = main.querySelector("[data-add-service]");
    var pristine = ul.cloneNode(true);
    var seq = 0;
    function cells(row) { return list("input[data-edit]", row).map(function (i) { return i.value; }); }
    var LAB = ["name", "duration", "price"];
    var start = {};
    list("[data-svc]", ul).forEach(function (r) { start[r.getAttribute("data-svc")] = cells(r); });
    function sync(row) {
      var vals = list("[data-view]", row);
      list("input[data-edit]", row).forEach(function (inp, i) { vals[i].textContent = inp.value; });
      var nm = row.querySelector("input[data-edit]").value;
      row.querySelector("[data-edit-btn]").setAttribute("aria-label", "Edit " + nm);
      row.querySelector("[data-del-btn]").setAttribute("aria-label", "Delete " + nm);
    }
    function setEdit(row, on) {
      list("[data-view]", row).forEach(function (e) { e.hidden = on; });
      list("input[data-edit]", row).forEach(function (e) { e.hidden = !on; });
      row.querySelector("[data-edit-btn]").setAttribute("aria-pressed", on ? "true" : "false");
    }
    ul.addEventListener("input", function (ev) { var r = ev.target.closest("[data-svc]"); if (r) { sync(r); } });
    ul.addEventListener("click", function (ev) {
      var b = ev.target.closest("button");
      var row = b && b.closest("[data-svc]");
      if (!row) { return; }
      if (b.hasAttribute("data-edit-btn")) {
        setEdit(row, b.getAttribute("aria-pressed") !== "true");
        if (b.getAttribute("aria-pressed") === "true") { focusEl(row.querySelector("input[data-edit]")); }
      } else if (b.hasAttribute("data-del-btn")) {
        var nm = row.querySelector("input[data-edit]").value;
        var next = row.nextElementSibling || row.previousElementSibling;
        ul.removeChild(row);
        say(nm + " removed in this page.");
        focusEl(next ? next.querySelector("[data-del-btn]") : addBtn);
      }
    });
    addBtn.addEventListener("click", function () {
      if (!tpl || !tpl.content) { return; }
      var row = tpl.content.firstElementChild.cloneNode(true);
      seq += 1;
      row.setAttribute("data-svc", "new-" + seq);
      ul.appendChild(row);
      say("Sample row added.");
      focusEl(row.querySelector("input[data-edit]"));
    });
    return {
      changes: function () {
        var out = [], seen = {};
        list("[data-svc]", ul).forEach(function (r) {
          var id = r.getAttribute("data-svc"), v = cells(r);
          seen[id] = true;
          if (!start[id]) { out.push("Added: " + v.join(", ")); return; }
          v.forEach(function (x, i) {
            if (x !== start[id][i]) { out.push(start[id][0] + " " + LAB[i] + ": " + start[id][i] + " to " + x); }
          });
        });
        Object.keys(start).forEach(function (id) { if (!seen[id]) { out.push("Removed: " + start[id][0]); } });
        return out;
      },
      reset: function () {
        while (ul.firstChild) { ul.removeChild(ul.firstChild); }
        list("li", pristine).forEach(function (li) { ul.appendChild(li.cloneNode(true)); });
      }
    };
  }

  /* Autonomy: only the five marked items move, between two columns, by button. */
  function autonomyModule() {
    var cols = main.querySelector("[data-cols]");
    var NAMES = { acts: "Acts alone", asks: "Asks me first" };
    function colOf(li) { return li.parentNode.getAttribute("data-col"); }
    cols.addEventListener("click", function (ev) {
      var b = ev.target.closest("[data-move]");
      if (!b) { return; }
      var li = b.closest("[data-item]");
      var to = colOf(li) === "acts" ? "asks" : "acts";
      var target = cols.querySelector('[data-col="' + to + '"]');
      var name = li.getAttribute("data-name");
      target.appendChild(li);
      b.setAttribute("aria-label", "Move " + name + " to " + NAMES[to === "acts" ? "asks" : "acts"]);
      b.focus();
      say(name + " is now in " + NAMES[to] + ".");
    });
    return {
      changes: function () {
        var out = [];
        list("[data-item]", cols).forEach(function (li) {
          var h = li.getAttribute("data-home");
          if (colOf(li) !== h) { out.push(li.getAttribute("data-name") + ": " + NAMES[h] + " to " + NAMES[colOf(li)]); }
        });
        return out;
      },
      reset: function () {
        list("[data-item]", cols).sort(function (a, b) {
          return Number(a.getAttribute("data-order")) - Number(b.getAttribute("data-order"));
        }).forEach(function (li) {
          var h = li.getAttribute("data-home");
          cols.querySelector('[data-col="' + h + '"]').appendChild(li);
          var btn = li.querySelector("[data-move]");
          if (btn) { btn.setAttribute("aria-label", "Move " + li.getAttribute("data-name") + " to " + NAMES[h === "acts" ? "asks" : "acts"]); }
        });
      }
    };
  }

  var PAGES = { activity: initActivity, approvals: initApprovals, telegram: initTelegram };

  var wanted = new URLSearchParams(window.location.search).get("state");
  applyState(wanted);
  var pageId = main.getAttribute("data-page") || "";
  var init = PAGES[pageId];
  if (init) { init(); }
  if (pageId.indexOf("settings-") === 0) { initSettings(pageId); }
})();
