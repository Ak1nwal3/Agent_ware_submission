(function () {
  "use strict";
  var box = document.getElementById("status");
  var form = document.getElementById("connect-form");
  if (!box || !form) { return; }
  var timer = null;

  function show(text, cls) {
    box.textContent = text;
    box.className = "status" + (cls ? " " + cls : "");
  }
  function signInLink() {
    box.textContent = "";
    box.className = "status bad";
    var a = document.createElement("a");
    a.href = "/signin?next=/signup";
    a.textContent = "Sign in first";
    box.appendChild(a);
  }
  function render(d) {
    var s = d && d.state;
    if (s === "running") {
      show("Waiting for Google. Finish the steps in the new browser window.");
      if (!timer) { timer = setTimeout(function () { timer = null; poll(); }, 2000); }
    } else if (s === "connected") {
      show("Connected. Restart the agent to use Sheets and Docs.", "ok");
    } else if (s === "error") {
      show(typeof d.message === "string" ? d.message : "Something went wrong. Try again.", "bad");
    } else {
      show("");
    }
  }
  function handle(r) {
    if (r.status === 401) { signInLink(); return null; }
    if (r.status === 403) { show("Open this page on the computer that runs the agent.", "bad"); return null; }
    if (!r.ok) { show("Something went wrong. Try again.", "bad"); return null; }
    return r.json();
  }
  function poll() {
    fetch("/auth/google/status", { headers: { Accept: "application/json" }, credentials: "same-origin" })
      .then(handle).then(function (d) { if (d) { render(d); } })
      .catch(function () { show("Could not reach the agent.", "bad"); });
  }
  form.addEventListener("submit", function (ev) {
    ev.preventDefault();
    fetch("/auth/google/connect", { method: "POST", headers: { Accept: "application/json" }, credentials: "same-origin" })
      .then(handle).then(function (d) { if (d) { render(d); } })
      .catch(function () { show("Could not reach the agent.", "bad"); });
  });
  poll();
})();
