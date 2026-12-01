(function () {
  "use strict";
  var btn = document.getElementById("signin-btn");
  var box = document.getElementById("status");
  if (!btn || !box) { return; }
  var NEXT_ALLOWED = ["/monitor", "/onboarding", "/app", "/app/dashboard", "/app/activity", "/app/approvals",
    "/app/integrations", "/app/telegram", "/app/settings/business", "/app/settings/services", "/app/settings/hours",
    "/app/settings/automation", "/app/settings/autonomy", "/app/settings/notifications", "/app/settings/telegram"];
  var next = new URLSearchParams(location.search).get("next") || "";
  if (NEXT_ALLOWED.indexOf(next) < 0) { next = ""; }
  var timer = null;

  function show(text, cls) {
    box.textContent = text;
    box.className = "status" + (cls ? " " + cls : "");
  }
  function stop() { if (timer) { clearTimeout(timer); timer = null; } btn.disabled = false; }
  var TEXT = {
    wrong_account: "Use the Google account that owns this agent.",
    partial: "Google did not grant all the permissions. Try again and allow every box.",
    cancelled: "Sign-in was cancelled. Try again.",
    error: "Something went wrong. Try again."
  };
  function render(d) {
    var s = d && d.state;
    if (s === "signed_in") {
      var to = NEXT_ALLOWED.indexOf(d.next) >= 0 ? d.next : "/monitor";
      show("Signed in. Opening your dashboard.", "ok");
      location.href = to;
    } else if (s === "pending" || s === "idle") {
      show("Waiting for Google. Finish the steps in the browser window that opened.");
      timer = setTimeout(poll, 1500);
    } else {
      stop();
      show(TEXT[s] || TEXT.error, "bad");
    }
  }
  function handle(r) {
    if (r.status === 403) { stop(); show("Sign in on the agent's computer.", "bad"); return null; }
    if (!r.ok) { stop(); show(TEXT.error, "bad"); return null; }
    return r.json();
  }
  function poll() {
    timer = null;
    var q = next ? "?next=" + encodeURIComponent(next) : "";
    fetch("/auth/google/signin/status" + q, { headers: { Accept: "application/json" }, credentials: "same-origin" })
      .then(handle).then(function (d) { if (d) { render(d); } })
      .catch(function () { stop(); show("Could not reach the agent.", "bad"); });
  }
  btn.addEventListener("click", function () {
    btn.disabled = true;
    show("Opening Google...");
    fetch("/auth/google/signin", { method: "POST", headers: { Accept: "application/json" }, credentials: "same-origin" })
      .then(handle).then(function (d) { if (d) { render(d); } })
      .catch(function () { stop(); show("Could not reach the agent.", "bad"); });
  });
})();
