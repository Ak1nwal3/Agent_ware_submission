"""M6 app pages, run A (dashboard, activity, approvals): routes, shell, states, safety bans.

Plan: docs/plans/m6-app.md (run A acceptance criteria only). No network. No live API.
The URL whitelist tests allow the lists to grow in run B.
Manual-only: keyboard, focus, 390 px fit, tabs, pause toggle, visual fidelity.
"""
import re
from html.parser import HTMLParser
from pathlib import Path

import pytest
from fakes import MONITOR_TOKEN, WEBHOOK_PATH, make_app_client, make_twilio_toolbox

ROOT = Path(__file__).resolve().parent.parent
WEB = ROOT / "src" / "backoffice" / "monitor" / "web"
APP = WEB / "app"
SLUGS = ["dashboard", "activity", "approvals"]  # pages that exist after run A
STATES = ["loading", "empty", "error", "paused", "disconnected", "lost"]
EMPTY_PAGES = {"dashboard", "activity", "approvals"}
BEARER = {"Authorization": f"Bearer {MONITOR_TOKEN}"}


class Page(HTMLParser):
    def __init__(self, src):
        super().__init__(convert_charrefs=True)
        self.tags = []
        self.titles = []
        self.text = ""
        self._in_title = False
        self._label_depth = 0
        self.wrapped = []
        self.feed(src)

    def handle_starttag(self, tag, attrs):
        a = dict(attrs)
        self.tags.append((tag, a))
        if tag == "title":
            self._in_title = True
            self.titles.append("")
        if tag == "label":
            self._label_depth += 1
        if tag in ("input", "select", "textarea") and self._label_depth:
            self.wrapped.append(a)

    def handle_endtag(self, tag):
        if tag == "title":
            self._in_title = False
        if tag == "label" and self._label_depth:
            self._label_depth -= 1

    def handle_data(self, data):
        self.text += data
        if self._in_title:
            self.titles[-1] += data

    def of(self, tag):
        return [a for t, a in self.tags if t == tag]


def read(slug):
    return (APP / f"{slug}.html").read_text(encoding="utf-8")


def js():
    return (APP / "app.js").read_text(encoding="utf-8")


def app_css():
    return (APP / "app.css").read_text(encoding="utf-8")


def base_css():
    return (WEB / "styles.css").read_text(encoding="utf-8")


def has_hidden(attrs):
    return "hidden" in attrs


def served_pages():
    """Every app page file that exists now, so run B pages are covered when they arrive."""
    return sorted(p.stem for p in APP.glob("*.html"))


@pytest.fixture
def client(monkeypatch):
    tb, send, spy = make_twilio_toolbox()
    return tb, make_app_client(tb, monkeypatch)


@pytest.fixture(params=SLUGS)
def slug(request):
    return request.param


def _page_urls():
    return ["/app", *[f"/app/{s}" for s in SLUGS]]


# Criteria 1-4: routes.
def test_app_index_is_dashboard(client):
    r = client[1].get("/app")
    d = client[1].get("/app/dashboard")
    assert r.status_code == 200 and r.headers["content-type"].startswith("text/html")
    assert r.text == d.text == read("dashboard")
    a, b = Page(r.text), Page(d.text)
    assert a.titles == b.titles and a.titles[0].strip()


def test_slug_pages_public(client, slug):
    r = client[1].get(f"/app/{slug}")
    assert r.status_code == 200 and r.headers["content-type"].startswith("text/html")
    assert r.text == read(slug)


def test_listed_pages_in_app_py_are_served(client):
    import backoffice.app as appmod
    for s in appmod.APP_SLUGS:
        r = client[1].get(f"/app/{s}")
        assert r.status_code == 200 and r.headers["content-type"].startswith("text/html"), s
    for s in appmod.APP_SETTINGS:
        r = client[1].get(f"/app/settings/{s}")
        assert r.status_code == 200 and r.headers["content-type"].startswith("text/html"), s
    # Whitelist is a subset of the plan's final lists.
    assert set(appmod.APP_SLUGS) <= {"dashboard", "activity", "approvals", "integrations", "telegram"}
    assert set(appmod.APP_SETTINGS) <= {"business", "services", "hours", "automation", "autonomy",
                                        "notifications", "telegram"}
    assert set(SLUGS) <= set(appmod.APP_SLUGS)


@pytest.mark.parametrize("path", _page_urls())
def test_public_when_monitor_token_unset(monkeypatch, path):
    tb, *_ = make_twilio_toolbox()
    c = make_app_client(tb, monkeypatch, monitor=None)
    assert c.get(path).status_code == 200


# Criterion 5: unknown and traversal paths.
@pytest.mark.parametrize("path", ["/app/nope", "/app/settings", "/app/settings/nope", "/app/settings/dashboard",
                                  "/app/dashboard.html", "/app/Dashboard", "/app/..%2Fapp.py",
                                  "/app/%2e%2e/app.py", "/app/settings/..%2F..%2Fapp.py", "/app/telegram/x",
                                  "/app/activity/x", "/app/%2e%2e%2fapp.py", "/app/..%2f..%2f.env"])
def test_unknown_and_traversal_404(client, path):
    r = client[1].get(path, follow_redirects=False)
    assert r.status_code == 404, (path, r.status_code)
    assert "FastAPI(" not in r.text and "TWILIO" not in r.text


def test_bare_settings_is_404(client):
    assert client[1].get("/app/settings").status_code == 404


def test_trailing_slash_never_serves_source(client):
    for p in ("/app/", "/app/dashboard/"):
        r = client[1].get(p, follow_redirects=False)
        assert r.status_code in (200, 307, 308, 404), p
        assert "FastAPI(" not in r.text


# Criterion 6: GET only.
@pytest.mark.parametrize("verb", ["post", "put", "delete"])
@pytest.mark.parametrize("path", _page_urls())
def test_write_verbs_405(client, verb, path):
    assert getattr(client[1], verb)(path).status_code == 405


# Criterion 7: assets.
def test_script_and_css_served(client):
    r = client[1].get("/assets/app/app.js")
    assert r.status_code == 200 and "javascript" in r.headers["content-type"] and r.text == js()
    r = client[1].get("/assets/app/app.css")
    assert r.status_code == 200 and "css" in r.headers["content-type"] and r.text == app_css()
    assert client[1].get("/assets/app/nope.js").status_code == 404


# Criterion 8: existing routes unchanged.
@pytest.mark.parametrize("path", ["/", "/signin", "/signup", "/onboarding"])
def test_public_routes_unchanged(client, path):
    assert client[1].get(path).status_code == 200


@pytest.mark.parametrize("verb,path", [("get", "/monitor"), ("get", "/audit"), ("post", "/pause"), ("post", "/resume")])
def test_guarded_routes_still_need_token(client, verb, path):
    tb, c = client
    assert getattr(c, verb)(path).status_code == 401
    assert getattr(c, verb)(path, headers=BEARER).status_code == 200


def test_health_unchanged(client):
    r = client[1].get("/health")
    assert r.status_code == 200 and r.json() == {"ok": True}


def test_twilio_webhook_without_signature_rejected(client):
    r = client[1].post(WEBHOOK_PATH, data={"From": "whatsapp:+1", "Body": "hi"})
    assert r.status_code in (403, 503)


def test_telegram_webhook_without_secret_rejected(monkeypatch):
    from test_telegram_channel import tg_toolbox
    tb, ch, api = tg_toolbox()
    c = make_app_client(tb, monkeypatch)
    assert c.post("/webhooks/telegram", json={"update_id": 1}).status_code == 403


# Criterion 9: routes do not touch toolbox or store; GET has no side effects.
def test_app_routes_do_not_use_toolbox_or_store():
    src = (ROOT / "src" / "backoffice" / "app.py").read_text(encoding="utf-8")
    for fn in ("app_index", "app_page", "app_settings_page"):
        m = re.search(rf"def {fn}\(.*?(?=\n(?:@app|def |[A-Z_]+ = )|\Z)", src, re.S)
        assert m, fn
        assert "get_toolbox" not in m.group(0) and "get_store" not in m.group(0)
        assert "Depends" not in m.group(0)
    assert "APP_SLUGS" in src and "APP_SETTINGS" in src


def test_page_get_writes_nothing(client):
    tb, c = client
    before = len(tb.store.audit_rows())
    for p in _page_urls():
        r = c.get(p)
        assert r.status_code == 200 and "set-cookie" not in r.headers
    assert len(tb.store.audit_rows()) == before
    assert not tb.store.is_paused()


# Criterion 10: sample tag; no live claim.
def test_sample_data_tag(slug):
    assert "Design sample data" in Page(read(slug)).text


def test_no_live_updated_claim(slug):
    assert "Live, updated" not in read(slug) and "Live, updated" not in js()


# Criterion 11: main nav and sidebar current link.
def _aside(src):
    m = re.search(r"<aside[^>]*>(.*?)</aside>", src, re.S)
    assert m, "no aside"
    return m.group(1)


def test_main_nav_links(slug):
    src = read(slug)
    nav = re.search(r'<nav[^>]*aria-label="Main"[^>]*>(.*?)</nav>', src, re.S)
    assert nav
    hrefs = re.findall(r'href="([^"]*)"', nav.group(1))
    for h in ("/app/dashboard", "/app/activity", "/app/approvals", "/app/integrations", "/app/settings/business"):
        assert h in hrefs, h
    assert "/app/telegram" in re.findall(r'href="([^"]*)"', _aside(src))
    assert len(re.findall(r'<nav[^>]*aria-label="Main"', src)) == 1


def test_one_current_link_in_sidebar(slug):
    side = _aside(read(slug))
    cur = re.findall(r'<a[^>]*href="([^"]*)"[^>]*aria-current="page"|<a[^>]*aria-current="page"[^>]*href="([^"]*)"', side)
    assert len(cur) == 1, cur
    assert (cur[0][0] or cur[0][1]) == f"/app/{slug}"
    assert side.count("aria-current") == 1


# Criterion 13: pause button, pill, banner.
def test_pause_pill_and_banner(slug):
    src = read(slug)
    p = Page(src)
    assert "Running" in p.text
    pauses = [a for a in p.of("button") if "data-pause" in a]
    assert pauses and all(a.get("type") == "button" for a in pauses)
    banner = re.search(r'<div[^>]*data-paused-banner[^>]*>(.*?)</div>', src, re.S)
    assert banner
    tag = re.search(r'<div[^>]*data-paused-banner[^>]*>', src).group(0)
    assert re.search(r"(^|\s)hidden(\s|=|>|$)", tag)
    t = banner.group(1)
    assert "no customer emails" in t and "alerts" in t


# Criterion 14: no /pause or /resume, no monitor link.
def test_no_pause_resume_strings(slug):
    src = read(slug)
    for s in ("/pause", "/resume"):
        assert s not in src and s not in js(), s
    for a in Page(src).of("a"):
        h = a.get("href") or ""
        assert not h.startswith(("/monitor", "/audit")), h


# Criterion 15: sidebar approvals count.
def test_sidebar_approvals_count(slug):
    m = re.search(r'href="/app/approvals".*?<span data-count>(\d+)</span>', _aside(read(slug)), re.S)
    assert m and m.group(1) == "2"
    pending = re.findall(r'data-req="req-\d+"', read("approvals"))
    assert len(pending) == 2


# Criterion 16: state containers.
STATE_TEXT = {
    "loading": "Loading your agent status...",
    "error": "Google Sheets needs access again. Quotes wait until you reconnect.",
    "paused": "The agent is paused",
    "disconnected": "Telegram is not connected",
    "lost": "This page lost its connection. Showing the last data. Retrying...",
}


def _state_blocks(src):
    out = {}
    for m in re.finditer(r"<(\w+)([^>]*?\bdata-state=\"([^\"]*)\"[^>]*)>", src):
        out.setdefault(m.group(3), []).append(m.group(2))
    return out


def test_state_containers_present_hidden_and_worded(slug):
    src = read(slug)
    blocks = _state_blocks(src)
    want = set(STATES) if slug in EMPTY_PAGES else set(STATES) - {"empty"}
    assert want <= set(blocks), want - set(blocks)
    for name, tags in blocks.items():
        assert name in STATES, name
        for t in tags:
            assert re.search(r"(^|\s)hidden(\s|=|$)", t), (name, t)
    text = Page(src).text
    for name, s in STATE_TEXT.items():
        assert s in text, (slug, name)
    assert "Connect Telegram" in text
    assert "Reconnect" in text and 'data-todo="reconnect-sheets"' in src
    if slug == "approvals":
        assert "Nothing is waiting for you" in text
    else:
        assert "No activity yet" in text and 'data-todo="open-gmail"' in src


def test_connect_telegram_link_target(slug):
    hrefs = [a.get("href") for a in Page(read(slug)).of("a")]
    assert "/onboarding/telegram" in hrefs


def test_gmail_banner_on_dashboard():
    src = read("dashboard")
    assert "Gmail lost access" in src and 'data-todo="reconnect-gmail"' in src


def test_alert_and_status_roles(slug):
    src = read(slug)
    blocks = re.findall(r"<div([^>]*\bdata-state=\"(error|disconnected|lost)\"[^>]*)>", src)
    for attrs, name in blocks:
        want = 'role="status"' if name == "lost" else 'role="alert"'
        assert want in attrs, (name, attrs)


def test_main_aria_busy_default_false(slug):
    assert 'aria-busy="false"' in re.search(r"<main[^>]*>", read(slug)).group(0)


def test_no_visible_state_in_served_html(slug):
    # The default (no JavaScript) view holds no visible state container.
    for tags in _state_blocks(read(slug)).values():
        assert all("hidden" in t for t in tags)


# Criterion 17: JS state handling.
def test_js_state_array_and_query_use():
    code = js()
    arrays = re.findall(r"\[\s*(\"[a-z]+\"(?:\s*,\s*\"[a-z]+\")+)\s*\]", code)
    state_arrays = [a for a in arrays if '"loading"' in a]
    assert len(state_arrays) == 1
    assert re.findall(r"\"([a-z]+)\"", state_arrays[0]) == STATES
    assert code.count("URLSearchParams") == 1
    assert "location.search" in code or "window.location.search" in code
    assert "location.hash" not in code and "document.URL" not in code and "location.href" not in code


def test_js_query_value_not_written_to_dom():
    code = js()
    m = re.search(r"var\s+(\w+)\s*=\s*new URLSearchParams\([^)]*\)\.get\(\s*\"state\"\s*\)", code)
    assert m, "state query read not found"
    var = m.group(1)
    for sink in ("textContent", "setAttribute", "className", "classList", "dataset", "value", "src", "href"):
        assert not re.search(rf"{sink}[^;\n]*\b{var}\b|\b{var}\b[^;\n]*\.{sink}\s*=", code), sink
    # The raw value only goes to one function, which compares it with the fixed array.
    uses = [ln.strip() for ln in code.splitlines() if re.search(rf"\b{var}\b", ln)]
    assert len(uses) == 2 and uses[1] == f"applyState({var});", uses
    fn = re.search(r"function applyState\((\w+)\)\s*\{(.*?)\n  \}\n", code, re.S)
    assert fn, "applyState not found"
    param, body = fn.groups()
    assert re.search(rf"STATES\.indexOf\(\s*{param}\s*\)", body)
    assert len(re.findall(rf"\b{param}\b", body)) == 1  # only used inside indexOf


# Criterion 18: no save or success claims.
def test_no_success_state_or_claim_copy(slug):
    src = read(slug)
    code = js()
    assert not re.search(r'data-state="[^"]*success', src)
    for text in (src, code):
        for s in ("Settings saved", "agent uses them now", "Test message sent", "Could not save", "Live, updated"):
            assert s not in text, s
        for m in re.finditer(r"saved", text, re.I):
            head = text[max(0, m.start() - 20):m.end()].lower()
            assert head.endswith(("nothing is saved", "nothing is sent or saved")), text[m.start() - 30:m.end() + 10]


def test_js_allows_only_plan_strings_for_claims():
    code = js()
    assert "Sample only: this button does nothing yet." in code
    assert "Sample only: nothing is sent or saved." in code


# Criterion 19: activity content.
def test_activity_filters_search_rows():
    src = read("activity")
    p = Page(src)
    chips = [a for a in p.of("button") if "aria-pressed" in a]
    assert len(chips) >= 2
    assert all(a["aria-pressed"] in ("true", "false") for a in chips)
    search = [a for a in p.of("input") if a.get("type") == "search"]
    assert len(search) == 1
    labels = {l.get("for") for l in p.of("label")}
    assert search[0].get("aria-label") or search[0].get("id") in labels
    ids = {a["id"] for _, a in p.tags if a.get("id")}
    disc = [a for a in p.of("button") if "aria-expanded" in a]
    assert len(disc) >= 3
    for a in disc:
        assert a["aria-expanded"] in ("true", "false") and a.get("aria-controls") in ids, a
        panel = next(x for _, x in p.tags if x.get("id") == a["aria-controls"])
        assert has_hidden(panel) == (a["aria-expanded"] == "false"), a
    assert "No matching activity." in p.text


def test_activity_rows_show_required_fields():
    text = Page(read("activity")).text
    for w in ("Input", "Decision", "Tool", "Result", "Flags"):
        assert re.search(w, text, re.I), w


# Criterion 20: approvals content.
def test_approvals_tabs_and_buttons():
    src = read("approvals")
    p = Page(src)
    assert len(re.findall(r'role="tablist"', src)) == 1
    tabs = [a for a in p.of("button") if a.get("role") == "tab"]
    assert len(tabs) == 2
    assert [a.get("aria-selected") for a in tabs] == ["true", "false"]
    assert [a.get("tabindex") for a in tabs] == ["0", "-1"]
    ids = {a["id"] for _, a in p.tags if a.get("id")}
    for t in tabs:
        assert t["aria-controls"] in ids
    panels = [a for t, a in p.tags if a.get("role") == "tabpanel"]
    assert len(panels) == 2
    assert not has_hidden(panels[0]) and has_hidden(panels[1])
    assert "Pending" in p.text and "History" in p.text
    for label in ("Approve", "Edit reply", "Reject"):
        assert len(re.findall(rf"<button[^>]*data-decide[^>]*>(?:(?!</button>).)*{label}", src, re.S)) == 2, label
    assert "Nothing is waiting for you" in p.text


def test_approvals_pending_detail_matches_requests():
    src = read("approvals")
    reqs = re.findall(r'data-req="(req-\d+)"', src)
    ids = re.findall(r'<article[^>]*id="(req-\d+)"', src)
    assert reqs == ids and len(reqs) == 2
    assert len(re.findall(r'<template id="hist-tpl"', src)) == 1
    assert "Approved" in src and "Edited" in src and "Rejected" in src
    assert 'aria-current="true"' in src


def test_js_toast_uses_text_only():
    code = js()
    assert "textContent" in code
    assert "Sample only: nothing is sent or saved." in code


# Criterion 28: banned APIs.
BANNED = ["fetch(", "XMLHttpRequest", "WebSocket", "EventSource", "sendBeacon", "getUserMedia", "MediaRecorder",
          "localStorage", "sessionStorage", "document.cookie", "indexedDB", "innerHTML", "outerHTML",
          "insertAdjacentHTML", "document.write", "DOMParser", "createContextualFragment", "eval(", "new Function"]


@pytest.mark.parametrize("word", BANNED)
def test_banned_apis_absent(word):
    for text in [*(read(s) for s in served_pages()), js()]:
        assert word not in text


# Criterion 29: no forms, inline script, handlers.
def test_no_forms_inline_script_or_handlers(client, slug):
    src = read(slug)
    p = Page(src)
    assert "<form" not in src.lower()
    assert not re.search(r"action\s*=", src, re.I)
    assert not re.search(r"""method\s*=\s*["']?post""", src, re.I)
    assert not any(i.get("type") == "file" for i in p.of("input"))
    assert not re.search(r"javascript:|mailto:|tel:", src, re.I)
    for _, a in p.tags:
        assert not any(k.startswith("on") for k in a), a
    for m in re.finditer(r"<script([^>]*)>(.*?)</script>", src, re.S):
        assert m.group(2).strip() == "" and "src=" in m.group(1)
    r = client[1].get(f"/app/{slug}")
    assert "set-cookie" not in r.headers


# Criterion 30: no external resource.
EXT = re.compile(r"""(?:src|href|action|data)\s*=\s*["']\s*(?:https?:)?//""", re.I)


@pytest.mark.parametrize("name", [*SLUGS, "app.js", "app.css"])
def test_no_external_urls(name):
    text = (APP / name).read_text(encoding="utf-8") if "." in name else read(name)
    assert not EXT.search(text)
    assert not re.search(r"https?://", text, re.I)
    assert not re.search(r"@import|url\(\s*[\"']?\s*(?:https?:)?//", text, re.I)


def test_only_allowed_script_iframe_and_css(slug):
    p = Page(read(slug))
    assert not p.of("iframe")
    scripts = [s.get("src") for s in p.of("script")]
    assert scripts == ["/assets/app/app.js"]
    sheets = [l["href"] for l in p.of("link") if "stylesheet" in (l.get("rel") or "")]
    assert sheets == ["/assets/styles.css", "/assets/app/app.css"]
    for l in p.of("link"):
        if "stylesheet" not in (l.get("rel") or ""):
            assert (l.get("href") or "").startswith("data:"), l


# Criterion 31: internal links and fragments.
def test_internal_links_allowed_and_resolve(client, slug):
    p = Page(read(slug))
    ids = {a["id"] for _, a in p.tags if a.get("id")}
    for a in p.of("a"):
        h = a.get("href") or ""
        if h.startswith("#"):
            assert h == "#" or h[1:] in ids, h
        elif h.startswith("/"):
            assert h.startswith(("/app", "/onboarding/telegram", "/assets/")), h
    for a in p.of("a"):
        h = a.get("href") or ""
        if h.startswith("/app") and h.split("/")[2:3] != ["settings"] and h.rstrip("/").split("/")[-1] in (
                "dashboard", "activity", "approvals", "integrations", "telegram", "app"):
            pass
    # Links to pages that exist now resolve; run B pages are not checked.
    import backoffice.app as appmod
    live = {f"/app/{s}" for s in appmod.APP_SLUGS} | {f"/app/settings/{s}" for s in appmod.APP_SETTINGS}
    live |= {"/onboarding/telegram"}
    for a in p.of("a"):
        h = a.get("href") or ""
        if h in live:
            assert client[1].get(h).status_code == 200, h


def test_aria_controls_match_ids(slug):
    p = Page(read(slug))
    ids = {a["id"] for _, a in p.tags if a.get("id")}
    for _, a in p.tags:
        for ref in (a.get("aria-controls") or "").split():
            assert ref in ids, ref
        for key in ("aria-labelledby", "aria-describedby"):
            for ref in (a.get(key) or "").split():
                assert ref in ids, ref


def test_ids_unique(slug):
    ids = [a["id"] for _, a in Page(read(slug)).tags if a.get("id")]
    assert len(ids) == len(set(ids))


# Criterion 32: brand words and secrets.
def test_no_whatsapp_or_twilio(slug):
    for text in (read(slug), js(), app_css()):
        assert not re.search(r"whatsapp|twilio", text, re.I)


def test_no_secrets(slug):
    for text in (read(slug), js()):
        for word in ("MONITOR_TOKEN", "TWILIO_AUTH_TOKEN", "TELEGRAM_BOT_TOKEN", "TELEGRAM_WEBHOOK_SECRET", "OPENAI_API_KEY"):
            assert word not in text
        assert not re.search(r"sk-[A-Za-z0-9]", text)
        assert not re.search(r"\d{6,}:[A-Za-z0-9_-]{30,}", text)


def test_product_name_is_placeholder(slug):
    assert "Back-Office Agent" in Page(read(slug)).text


# Criterion 33: head basics.
def test_head_basics(slug):
    src = read(slug)
    p = Page(src)
    assert p.of("html")[0].get("lang") == "en"
    assert any(m.get("name") == "viewport" and m.get("content") == "width=device-width, initial-scale=1" for m in p.of("meta"))
    assert p.titles and p.titles[0].strip()
    assert len(p.of("main")) == 1 and p.of("main")[0].get("id") == "main"
    assert len(p.of("header")) == 1
    assert len(p.of("h1")) == 1


def test_heading_structure(slug):
    levels = [int(t[1]) for t, _ in Page(read(slug)).tags if re.fullmatch(r"h[1-6]", t)]
    assert levels.count(1) == 1
    top = 0
    for lv in levels:
        assert lv <= top + 1, levels
        top = max(top, lv)


def test_top_bar_title_is_not_h1(slug):
    m = re.search(r"<header[^>]*>(.*?)</header>", read(slug), re.S)
    assert m and not re.search(r"<h[1-6]", m.group(1))


def test_skip_link_first_focusable(slug):
    p = Page(read(slug))
    body = False
    for t, a in p.tags:
        if t == "body":
            body = True
            continue
        if not body:
            continue
        if t in ("a", "button", "input", "select", "textarea") or a.get("tabindex") not in (None, "-1"):
            assert t == "a" and a.get("href") == "#main", (t, a)
            break
    assert "Skip to content" in p.text


# Criterion 34: labels and names.
def test_inputs_have_labels(slug):
    p = Page(read(slug))
    ids = {l.get("for") for l in p.of("label")}
    wrapped = {id(a) for a in p.wrapped}
    for c in p.of("input") + p.of("select") + p.of("textarea"):
        if c.get("type") == "hidden":
            continue
        assert c.get("aria-label") or c.get("id") in ids or id(c) in wrapped, c


def test_alt_and_icon_names(slug):
    p = Page(read(slug))
    assert all("alt" in i for i in p.of("img"))
    for t, s in p.tags:
        if t == "svg":
            assert s.get("aria-hidden") == "true" or s.get("aria-label") or s.get("role") == "img"


class _Names(HTMLParser):
    def __init__(self, src):
        super().__init__()
        self.stack, self.bad = [], []
        self.feed(src)

    def handle_starttag(self, tag, attrs):
        if tag in ("a", "button"):
            self.stack.append({"label": dict(attrs).get("aria-label"), "text": "", "a": dict(attrs)})

    def handle_data(self, data):
        if self.stack:
            self.stack[-1]["text"] += data.strip()

    def handle_endtag(self, tag):
        if tag in ("a", "button") and self.stack:
            e = self.stack.pop()
            if not (e["label"] or e["text"]):
                self.bad.append(e)


def test_no_unnamed_links_or_buttons(slug):
    assert not _Names(read(slug)).bad


# Criterion 35: one live region.
def test_one_live_region(slug):
    assert len(re.findall(r'aria-live="polite"', read(slug))) == 1


# Criterion 36: CSS.
def test_css_focus_media_and_motion():
    text = app_css() + base_css()
    assert re.search(r":focus-visible[^{]*\{[^}]*(outline|box-shadow)\s*:", text)
    assert not re.search(r"outline\s*:\s*(none|0)\b", app_css())
    assert len(re.findall(r"@media\s*\(\s*max-width\s*:\s*640px\s*\)", app_css())) == 1
    m = re.search(r"@media\s*\(\s*prefers-reduced-motion\s*:\s*reduce\s*\)\s*\{(.*)", app_css(), re.S)
    assert m
    body = m.group(1)
    assert "animation" in body and "transition" in body


def _lum(hexv):
    ch = [int(hexv[i:i + 2], 16) / 255 for i in (1, 3, 5)]
    ch = [c / 12.92 if c <= 0.03928 else ((c + 0.055) / 1.055) ** 2.4 for c in ch]
    return 0.2126 * ch[0] + 0.7152 * ch[1] + 0.0722 * ch[2]


def _ratio(a, b):
    hi, lo = sorted((_lum(a), _lum(b)), reverse=True)
    return (hi + 0.05) / (lo + 0.05)


def _tok(name):
    for text in (app_css(), base_css()):
        m = re.search(rf"--{name}:\s*(#[0-9A-Fa-f]{{6}})", text)
        if m:
            return m.group(1)
    raise AssertionError(name)


@pytest.mark.parametrize("fg,bg", [("text", "bg"), ("text", "surface"), ("muted", "bg"), ("muted", "surface")])
def test_contrast_tokens(fg, bg):
    assert _ratio(_tok(fg), _tok(bg)) >= 4.5


def test_contrast_muted_on_cream():
    assert _ratio(_tok("muted"), "#F5F2EC") >= 4.5


@pytest.mark.parametrize("name", ["acted", "asked", "paused", "failed", "neutral"])
def test_contrast_badges(name):
    assert _ratio(_tok(name), _tok(f"{name}-bg")) >= 4.5
