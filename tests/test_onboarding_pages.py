"""M6 onboarding pages: static pages, routes, safety bans and no change to guarded routes.

Plans: docs/plans/m6-onboarding.md (28 criteria), updated by docs/plans/m6-onboarding-live.md: the pages are now
guarded by a session (Bearer here), fetch( is allowed in onboarding.js only, voice/image are "Coming soon" and the
sample labels are gone. The new live behaviour is tested in tests/test_onboarding_live.py. No network. No live API.
Manual-only: fit at 390 px, visual fidelity to the PNGs, JS behaviour in a real browser.
"""
import re
from html.parser import HTMLParser
from pathlib import Path

import pytest
from fakes import MONITOR_TOKEN, WEBHOOK_PATH, make_app_client, make_twilio_toolbox

ROOT = Path(__file__).resolve().parent.parent
WEB = ROOT / "src" / "backoffice" / "monitor" / "web"
ONB = WEB / "onboarding"
SLUGS = ["welcome", "profile", "services", "hours", "rules", "telegram", "review"]
STEP_PAGES = ["profile", "services", "hours", "rules", "telegram"]
MODE_PAGES = ["profile", "services", "hours", "rules"]
BEARER = {"Authorization": f"Bearer {MONITOR_TOKEN}"}
TG_STATES = ["intro", "connect", "waiting", "confirm", "connected", "failed"]
TG_REASONS = {"expired": "Link expired", "used": "Link already used", "unconfirmed": "Account not confirmed",
              "blocked": "Bot blocked", "unreachable": "Cannot reach Telegram"}


class Page(HTMLParser):
    def __init__(self, src):
        super().__init__(convert_charrefs=True)
        self.tags = []  # (tag, attrs)
        self.titles = []
        self.text = ""
        self._in_title = False
        self._label_depth = 0
        self.wrapped = []  # inputs inside a label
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
    return (ONB / f"{slug}.html").read_text(encoding="utf-8")


def js():
    return (ONB / "onboarding.js").read_text(encoding="utf-8")


def css():
    return (WEB / "styles.css").read_text(encoding="utf-8")


def tokens(value):
    return (value or "").split()


@pytest.fixture
def client(monkeypatch):
    tb, send, spy = make_twilio_toolbox()
    return tb, make_app_client(tb, monkeypatch)


@pytest.fixture(params=SLUGS)
def slug(request):
    return request.param


def _nav_items(src):
    """Return the progress list items as (attrs, text) pairs."""
    m = re.search(r'<nav[^>]*aria-label="Progress"[^>]*>(.*?)</nav>', src, re.S)
    assert m, "no progress nav"
    return re.findall(r"<li([^>]*)>(.*?)</li>", m.group(1), re.S)


# Criteria 1-3: HTML pages, now behind the session (m6-onboarding-live criterion 41).
def test_index_is_welcome_page(client):
    r = client[1].get("/onboarding", headers=BEARER)
    assert r.status_code == 200 and r.headers["content-type"].startswith("text/html")
    assert r.text == read("welcome")


def test_slug_pages_need_a_session(client, slug):
    assert client[1].get(f"/onboarding/{slug}").status_code == 401
    r = client[1].get(f"/onboarding/{slug}", headers=BEARER)
    assert r.status_code == 200 and r.headers["content-type"].startswith("text/html")
    assert r.text == read(slug)


@pytest.mark.parametrize("path", ["/onboarding", *[f"/onboarding/{s}" for s in SLUGS]])
def test_token_unset_needs_session_never_503(monkeypatch, path):
    tb, *_ = make_twilio_toolbox()
    c = make_app_client(tb, monkeypatch, monitor=None)
    assert c.get(path).status_code == 401
    assert c.get(path, headers=BEARER).status_code == 401  # Bearer needs MONITOR_TOKEN set
    c.cookies.set("bo_session", __import__("backoffice.app", fromlist=["x"])._make_session())
    assert c.get(path).status_code == 200


# Criterion 4: unknown and traversal slugs.
@pytest.mark.parametrize("path", ["/onboarding/nope", "/onboarding/..%2Fapp", "/onboarding/%2e%2e/app.py",
                                  "/onboarding/../x", "/onboarding/welcome.html", "/onboarding/Welcome",
                                  "/onboarding/..%2f..%2f.env", "/onboarding/%2e%2e%2fapp.py"])
def test_unknown_and_traversal_404(client, path):
    r = client[1].get(path, headers=BEARER, follow_redirects=False)
    assert r.status_code in (404, 307, 308), path
    if r.status_code in (307, 308):
        loc = r.headers.get("location", "")
        assert loc.rstrip("/").split("/")[-1] in SLUGS or loc.endswith("/onboarding"), loc
    else:
        assert "FastAPI(" not in r.text and "TWILIO" not in r.text


def test_page_files_are_exact_whitelist():
    assert sorted(p.stem for p in ONB.glob("*.html")) == sorted(SLUGS)


# Criterion 5: GET only.
@pytest.mark.parametrize("path", ["/onboarding", *[f"/onboarding/{s}" for s in SLUGS]])
def test_post_is_405(client, path):
    assert client[1].post(path).status_code == 405


# Criterion 6: script asset.
def test_script_served_as_javascript(client):
    r = client[1].get("/assets/onboarding/onboarding.js")
    assert r.status_code == 200 and "javascript" in r.headers["content-type"]
    assert r.text == js()


def test_missing_script_404(client):
    assert client[1].get("/assets/onboarding/nope.js").status_code == 404


# Criterion 7 (changed): the pages work now, so the sample label and the Planned tag are gone (copy row 9).
def test_no_sample_label_or_planned_tag(slug):
    text = Page(read(slug)).text
    assert "Design sample data" not in text and "Planned" not in text


# Criterion 8: progress bar.
@pytest.mark.parametrize("slug", STEP_PAGES)
def test_progress_bar(slug):
    items = _nav_items(read(slug))
    assert len(items) == 7
    step = STEP_PAGES.index(slug) + 2  # profile = step 2
    for i, (attrs, body) in enumerate(items, start=1):
        if i == step:
            assert 'aria-current="step"' in attrs, i
            assert f"Step {i} of 7, current" in body
        else:
            assert "aria-current" not in attrs
        if i < step:
            assert "done" in attrs and f"Step {i} of 7, done" in body
        elif i > step:
            assert "done" not in attrs and f"Step {i} of 7, to do" in body
    assert len(re.findall(r'<nav[^>]*aria-label="Progress"', read(slug))) == 1


def test_progress_has_ordered_list():
    for s in STEP_PAGES:
        assert re.search(r'<nav[^>]*aria-label="Progress"[^>]*>\s*<ol', read(s))


# Criteria 9-10: Back and Continue chain.
def _hrefs(slug):
    return [a.get("href") for a in Page(read(slug)).of("a") if (a.get("href") or "").startswith("/onboarding")]


@pytest.mark.parametrize("i,slug", list(enumerate(SLUGS)))
def test_chain_links(i, slug):
    hrefs = _hrefs(slug)
    if i > 0:
        assert f"/onboarding/{SLUGS[i - 1]}" in hrefs
    if i < len(SLUGS) - 1:
        assert f"/onboarding/{SLUGS[i + 1]}" in hrefs
    # Links to a non-neighbour step are allowed only on review (Edit links).
    if slug != "review":
        for h in hrefs:
            assert h.rsplit("/", 1)[-1] in {SLUGS[j] for j in (i - 1, i + 1) if 0 <= j < len(SLUGS)}, (slug, h)


def test_welcome_has_no_back_and_review_no_continue():
    assert not any(h.endswith("/onboarding") or h.endswith("/onboarding/welcome") for h in _hrefs("welcome"))
    assert "Continue" not in Page(read("review")).text


def test_review_sends_for_approval_and_links_the_monitor_after():
    p = Page(read("review"))
    assert "Send for approval on Telegram" in p.text and "Confirm and open the monitor" not in p.text
    assert "Nothing goes live until you approve it on Telegram." in p.text
    mon = [a for a in p.of("a") if a.get("href") == "/app/dashboard"]
    assert mon and all("hidden" in a for a in mon)  # shown only after the owner approved
    assert [a.get("id") for a in mon] == ["rv-monitor"] and not [a for a in p.of("a") if a.get("href") == "/monitor"]
    assert any(a.get("href") == "/signup" for a in p.of("a"))  # Connect Google


# Criterion 11: review lists answers and Connections with Telegram.
def test_review_content():
    p = Page(read("review"))
    for word in ("Business profile", "Services and prices", "Opening hours", "Connections", "Telegram"):
        assert word in p.text, word
    conns = re.findall(r'<ul class="conns">(.*?)</ul>', read("review"), re.S)
    assert conns and any("Telegram" in c for c in conns)


# Criterion 12: Telegram states and failure variants.
def _show_values(src):
    return [tokens(v) for v in re.findall(r'data-show="([^"]*)"', src)]


def test_telegram_states_and_reasons():
    src = read("telegram")
    flat = {t for v in _show_values(src) for t in v}
    assert set(TG_STATES) <= flat
    for reason, heading in TG_REASONS.items():
        m = re.search(rf'data-reason="{reason}"[^>]*>(.*?)</div>', src, re.S)
        assert m and heading in m.group(1), reason
    assert len(re.findall(r'data-reason="', src)) >= 5


def test_telegram_default_state_visible_without_js():
    src = read("telegram")
    tags = re.findall(r"<div[^>]*data-show=\"([^\"]*)\"([^>]*)>", src)
    for val, rest in tags:
        if "intro" in tokens(val):
            assert not re.search(r"(^|\s)hidden(\s|=|$)", rest), val
        else:
            assert re.search(r"(^|\s)hidden(\s|=|$)", rest), val
    # The intro container exists even when it holds no data-show (default content in HTML).
    assert "Connect Telegram" in Page(src).text


def test_telegram_sample_link_is_not_href():
    p = Page(read("telegram"))
    for a in p.of("a") + p.of("button"):
        assert "t.me" not in (a.get("href") or "")
    assert not re.search(r"""(?:href|src)\s*=\s*["'][^"']*t\.me""", read("telegram"))


# Criterion 13/14 (changed, m6-onboarding-live 47): voice and image are "Coming soon" and disabled.
@pytest.mark.parametrize("slug", MODE_PAGES)
def test_mode_buttons_voice_image_disabled(slug):
    src = read(slug)
    p = Page(src)
    modes = {a.get("data-mode"): a for a in p.of("button") if a.get("data-mode")}
    assert set(modes) == {"manual", "voice", "image"}
    for m in ("voice", "image"):
        assert "disabled" in modes[m] and modes[m].get("aria-disabled") == "true", m
    assert 'data-default="manual"' in src and modes["manual"].get("aria-pressed") == "true"
    assert p.text.count("Coming soon") >= 2


@pytest.mark.parametrize("slug", MODE_PAGES)
def test_no_voice_image_panels_banners_or_samples(slug):
    src = read(slug)
    assert not re.search(r'data-show="(?:voice|image)-', src)
    for gone in ("Filled from", "From image", "Drop a photo", "Playback is not part of this sample", "Saved just now"):
        assert gone not in Page(src).text, gone


# Criterion 15: banned brand words.
def test_no_whatsapp_or_twilio(slug):
    text = read(slug)
    assert not re.search(r"whatsapp|twilio", text, re.I)
    assert "whatsapp:" not in text.lower()


def test_no_whatsapp_or_twilio_in_js():
    assert not re.search(r"whatsapp|twilio", js(), re.I)


# Criterion 16: banned APIs.
BANNED_JS = ["XMLHttpRequest", "WebSocket", "sendBeacon", "getUserMedia", "MediaRecorder",
             "localStorage", "sessionStorage", "document.cookie", "indexedDB", "innerHTML", "eval("]


@pytest.mark.parametrize("word", BANNED_JS)
def test_banned_apis_absent(word):
    for text in [*(read(s) for s in SLUGS), js()]:
        assert word not in text


def test_fetch_only_in_the_script_and_only_to_api_or_auth():
    assert all("fetch(" not in read(s) for s in SLUGS)
    assert js().count("fetch(") == 1
    for m in re.findall(r'\bapi\(\s*"[A-Z]+"\s*,\s*("[^"]*"|[^,)]+)', js()):
        assert m.startswith(('"/api/', '"/auth/')), m


def test_js_no_dynamic_html_or_function_constructor():
    code = js()
    for word in ("outerHTML", "insertAdjacentHTML", "document.write", "new Function"):
        assert word not in code


LOGOUT_FORM = re.compile(
    r'<form method="post" action="/auth/logout" class="signout"><button type="submit" class="btn btn-ghost btn-sm">Sign out</button></form>')


def strip_logout(src):
    """Remove the one allowed sign-out form (post to /auth/logout, no JS); any other form stays visible to the checks."""
    return LOGOUT_FORM.sub("", src, count=1)


# Criterion 17 (changed): the form pages hold a script-driven form; it must not submit by itself.
def test_no_form_action_file_or_post(client):
    for s in SLUGS:
        src = strip_logout(read(s))
        p = Page(src)
        assert "<form" not in src.lower(), s  # original rule kept: a form with JS off would GET field values into the URL
        assert not re.search(r"(?<![\w-])action\s*=", src, re.I)  # data-action buttons are fine
        assert not any(i.get("type") == "file" for i in p.of("input"))
        assert not re.search(r"""method\s*=\s*["']?post""", src, re.I)
        r = client[1].get(f"/onboarding/{s}", headers=BEARER)
        assert "set-cookie" not in r.headers


def test_forms_if_any_never_submit_by_themselves():
    """Weaker companion of the check above: whatever form exists has no action/method and the script cancels submit."""
    for s in SLUGS:
        for form in re.findall(r"<form[^>]*>", strip_logout(read(s)), re.I):
            assert "novalidate" in form and not re.search(r"action\s*=|method\s*=", form, re.I), (s, form)
    assert "preventDefault" in js()


# Criterion 18: no external resource.
EXT = re.compile(r"""(?:src|href|action|data)\s*=\s*["']\s*(?:https?:)?//""", re.I)


@pytest.mark.parametrize("name", [*SLUGS, "onboarding.js"])
def test_no_external_urls(name):
    text = js() if name.endswith(".js") else read(name)
    assert not EXT.search(text)
    assert not re.search(r"https?://", text, re.I)
    assert not re.search(r"@import|url\(\s*[\"']?\s*(?:https?:)?//", text, re.I)


def test_styles_have_no_external_urls():
    text = css()
    assert not re.search(r"@import|url\(\s*[\"']?\s*(?:https?:)?//|https?://", text, re.I)


def test_only_allowed_script_iframe_and_css(slug):
    p = Page(read(slug))
    assert not p.of("iframe")
    for s in p.of("script"):
        assert s.get("src") in (None, "/assets/onboarding/onboarding.js")
    for link in p.of("link"):
        if "stylesheet" in (link.get("rel") or ""):
            assert link["href"] == "/assets/styles.css"
    assert "/assets/styles.css" in [l.get("href") for l in p.of("link")]


# Criterion 19: internal links resolve and fragments match ids.
def test_internal_links_resolve(client):
    links = set()
    for s in SLUGS:
        links |= {a["href"] for a in Page(read(s)).of("a") if (a.get("href") or "").startswith("/")}
    assert {"/app/dashboard", "/onboarding/profile"} <= links and "/monitor" not in links
    for href in sorted(links):
        code = client[1].get(href, headers=BEARER if href.startswith(("/onboarding", "/app", "/signup")) else {}).status_code
        assert code == 200, (href, code)


def test_fragment_links_match_ids(slug):
    p = Page(read(slug))
    ids = {a["id"] for _, a in p.tags if a.get("id")}
    for a in p.of("a"):
        h = a.get("href") or ""
        if h.startswith("#") and h != "#":
            assert h[1:] in ids, h


# Criterion 20 (changed): the Telegram buttons are real; no placeholder attributes remain.
def test_telegram_buttons_are_wired_not_placeholders():
    src = read("telegram")
    assert "data-todo" not in src
    for label in ("Open Telegram", "Copy link"):
        assert label in Page(src).text, label
    m = re.search(r'<a[^>]*id="tg-open"[^>]*>', src)
    assert m and "href" not in m.group(0)  # href is set at run time after the t.me check


# Criterion 21: no secrets.
def test_no_secrets(slug):
    text = read(slug)
    for word in ("MONITOR_TOKEN", "TWILIO_AUTH_TOKEN", "TELEGRAM_BOT_TOKEN", "TELEGRAM_WEBHOOK_SECRET", "OPENAI_API_KEY"):
        assert word not in text
    assert not re.search(r"sk-[A-Za-z0-9]", text)
    assert not re.search(r"\d{6,}:[A-Za-z0-9_-]{30,}", text)


def test_no_secrets_in_js():
    text = js()
    assert not re.search(r"sk-[A-Za-z0-9]|\d{6,}:[A-Za-z0-9_-]{30,}", text)
    for word in ("MONITOR_TOKEN", "TELEGRAM_BOT_TOKEN", "TELEGRAM_WEBHOOK_SECRET", "OPENAI_API_KEY"):
        assert word not in text


# Criterion 22: head basics, one h1, no skipped level.
def test_head_basics(slug):
    p = Page(read(slug))
    assert p.of("html")[0].get("lang") == "en"
    assert any(m.get("name") == "viewport" and m.get("content") == "width=device-width, initial-scale=1" for m in p.of("meta"))
    assert p.titles and p.titles[0].strip()
    assert len(p.of("main")) == 1


def test_heading_structure(slug):
    levels = [int(t[1]) for t, _ in Page(read(slug)).tags if re.fullmatch(r"h[1-6]", t)]
    assert levels.count(1) == 1
    top = 0
    for lv in levels:
        assert lv <= top + 1, levels
        top = max(top, lv)


# Criterion 23: labels and names.
def test_inputs_have_labels(slug):
    p = Page(read(slug))
    ids = {l.get("for") for l in p.of("label")}
    wrapped = {id(a) for a in p.wrapped}
    for c in p.of("input") + p.of("select") + p.of("textarea"):
        if c.get("type") == "hidden":
            continue
        assert c.get("aria-label") or c.get("id") in ids or id(c) in wrapped, c


def test_labels_point_to_existing_ids(slug):
    p = Page(read(slug))
    ids = {a["id"] for _, a in p.tags if a.get("id")}
    for l in p.of("label"):
        if l.get("for"):
            assert l["for"] in ids, l["for"]


def test_alt_and_icon_names(slug):
    p = Page(read(slug))
    assert all("alt" in i for i in p.of("img"))
    for s in p.of("svg"):
        assert s.get("aria-hidden") == "true" or s.get("aria-label") or s.get("role") == "img"


class _Names(HTMLParser):
    def __init__(self, src):
        super().__init__()
        self.stack, self.bad = [], []
        self.feed(src)

    def handle_starttag(self, tag, attrs):
        if tag in ("a", "button"):
            self.stack.append({"label": dict(attrs).get("aria-label"), "text": ""})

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


# Criterion 24: live region and hidden states.
@pytest.mark.parametrize("slug", STEP_PAGES)
def test_one_live_region(slug):
    assert len(re.findall(r'aria-live="polite"', read(slug))) == 1


def test_telegram_failed_is_alert():
    assert 'role="alert"' in read("telegram")


# Criterion 25: CSS.
def test_css_focus_and_motion():
    text = css()
    m = re.search(r":focus-visible\s*\{([^}]*)\}", text)
    assert m and re.search(r"outline\s*:|box-shadow\s*:", m.group(1))
    assert not re.search(r"outline\s*:\s*(none|0)\b", text)
    assert len(re.findall(r"@media\s*\(\s*max-width\s*:\s*640px\s*\)", text)) == 1
    assert "prefers-reduced-motion" in text


def _lum(hexv):
    ch = [int(hexv[i:i + 2], 16) / 255 for i in (1, 3, 5)]
    ch = [c / 12.92 if c <= 0.03928 else ((c + 0.055) / 1.055) ** 2.4 for c in ch]
    return 0.2126 * ch[0] + 0.7152 * ch[1] + 0.0722 * ch[2]


def _ratio(a, b):
    hi, lo = sorted((_lum(a), _lum(b)), reverse=True)
    return (hi + 0.05) / (lo + 0.05)


def _tok(name):
    return re.search(rf"--{name}:\s*(#[0-9A-Fa-f]{{6}})", css()).group(1)


@pytest.mark.parametrize("fg,bg", [("text", "bg"), ("text", "surface"), ("muted", "bg")])
def test_contrast_aa(fg, bg):
    assert _ratio(_tok(fg), _tok(bg)) >= 4.5


# Query string is data: JS must not write query values into the DOM.
def test_js_uses_no_dom_html_sinks():
    code = js()
    assert "textContent" in code or "hidden" in code
    assert not re.search(r"\.(?:innerHTML|outerHTML)\s*=", code)


# Criterion 26: existing routes unchanged.
@pytest.mark.parametrize("path", ["/", "/signin"])
def test_landing_routes_unchanged(client, path):
    assert client[1].get(path).status_code == 200


def test_signup_route_redirects_to_signin(client):
    r = client[1].get("/signup", follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"] == "/signin"


@pytest.mark.parametrize("verb,path", [("get", "/monitor"), ("get", "/audit"), ("post", "/pause"), ("post", "/resume")])
def test_guarded_routes_still_need_token(client, verb, path):
    tb, c = client
    assert getattr(c, verb)(path).status_code == 401
    assert not tb.store.is_paused()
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
    r = c.post("/webhooks/telegram", json={"update_id": 1})
    assert r.status_code == 403


# Criterion 27: routes do not touch the toolbox or store.
def test_onboarding_routes_do_not_use_toolbox_or_store(client):
    src = (ROOT / "src" / "backoffice" / "app.py").read_text(encoding="utf-8")
    for fn in ("onboarding_index", "onboarding_page"):
        m = re.search(rf"def {fn}\(.*?(?=\n(?:@app|def )|\Z)", src, re.S)
        assert m, fn
        assert "get_toolbox" not in m.group(0) and "get_store" not in m.group(0)
        assert "Depends" not in m.group(0)
    assert "ONBOARDING_SLUGS" in src


def test_page_get_writes_no_audit_rows(client):
    tb, c = client
    before = len(tb.store.audit_rows())
    for s in SLUGS:
        assert c.get(f"/onboarding/{s}", headers=BEARER).status_code == 200
    assert c.get("/onboarding", headers=BEARER).status_code == 200
    assert len(tb.store.audit_rows()) == before
