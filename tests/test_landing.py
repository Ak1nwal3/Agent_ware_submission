"""M6 landing pages: public static pages, assets mount, and no change to guarded routes.

Plan: docs/plans/m6-landing.md (28 criteria). No network. No live API.
Manual-only criteria: 28 (fit at 390 px, no horizontal scroll) and the visual fidelity check.
"""
import re
from html.parser import HTMLParser
from pathlib import Path

import pytest
from fakes import MONITOR_TOKEN, WEBHOOK_PATH, make_app_client, make_twilio_toolbox

ROOT = Path(__file__).resolve().parent.parent
WEB = ROOT / "src" / "backoffice" / "monitor" / "web"
PAGES = {"/": "index.html", "/signin": "signin.html", "/signup": "signup.html"}
BEARER = {"Authorization": f"Bearer {MONITOR_TOKEN}"}


class Page(HTMLParser):
    """Collect the tags, ids, links and text that the tests check."""

    def __init__(self, src):
        super().__init__()
        self.tags = []  # (tag, attrs dict)
        self.titles = []
        self._in_title = False
        self._in_svg = 0
        self.svg_titles = 0
        self.feed(src)

    def handle_starttag(self, tag, attrs):
        a = dict(attrs)
        self.tags.append((tag, a))
        if tag == "title":
            self._in_title = True
            self.titles.append("")

    def handle_endtag(self, tag):
        if tag == "title":
            self._in_title = False

    def handle_data(self, data):
        if self._in_title:
            self.titles[-1] += data

    def of(self, tag):
        return [a for t, a in self.tags if t == tag]


def read(name):
    return (WEB / name).read_text(encoding="utf-8")


@pytest.fixture
def client(monkeypatch):
    tb, send, spy = make_twilio_toolbox()
    return tb, make_app_client(tb, monkeypatch)


@pytest.fixture(params=sorted(PAGES.values()))
def page_file(request):
    return request.param


# Criteria 1-5: public pages and style sheet.
PUBLIC = ["/", "/signin"]  # /signup is signed-in only


@pytest.mark.parametrize("path", PUBLIC)
def test_pages_are_public_html(client, path):
    r = client[1].get(path)
    assert r.status_code == 200
    assert r.headers["content-type"].startswith("text/html")
    assert r.text == read(PAGES[path])


def test_styles_css_public(client):
    r = client[1].get("/assets/styles.css")
    assert r.status_code == 200 and r.headers["content-type"].startswith("text/css")


@pytest.mark.parametrize("path", [*PUBLIC, "/assets/styles.css"])
def test_public_when_monitor_token_unset(monkeypatch, path):
    tb, *_ = make_twilio_toolbox()
    c = make_app_client(tb, monkeypatch, monitor=None)
    assert c.get(path).status_code == 200


def test_signup_503_when_monitor_token_unset(monkeypatch):
    tb, *_ = make_twilio_toolbox()
    c = make_app_client(tb, monkeypatch, monitor=None)
    assert c.get("/signup").status_code == 503


def test_signup_html_served_when_signed_in(client):
    r = client[1].get("/signup", headers=BEARER)
    assert r.status_code == 200 and r.headers["content-type"].startswith("text/html")
    assert r.text == read("signup.html")


# Criteria 6-9: existing routes stay guarded.
@pytest.mark.parametrize("verb,path", [("get", "/monitor"), ("get", "/audit"), ("post", "/pause"), ("post", "/resume")])
def test_guarded_routes_still_need_token(client, verb, path):
    tb, c = client
    assert getattr(c, verb)(path).status_code == 401
    assert not tb.store.is_paused()
    assert getattr(c, verb)(path, headers=BEARER).status_code == 200


def test_health_unchanged(client):
    r = client[1].get("/health")
    assert r.status_code == 200 and r.json() == {"ok": True}


def test_webhook_without_signature_rejected(client):
    r = client[1].post(WEBHOOK_PATH, data={"From": "whatsapp:+1", "Body": "hi"})
    assert r.status_code in (403, 503)


# Criterion 10: page routes accept GET only.
@pytest.mark.parametrize("path", sorted(PAGES))
def test_post_to_pages_is_405(client, path):
    assert client[1].post(path).status_code == 405


# Criterion 11: no external resource in pages or CSS.
EXT = re.compile(r"""(?:src|href)\s*=\s*["']\s*(?:https?:)?//""", re.I)


@pytest.mark.parametrize("name", [*sorted(PAGES.values()), "styles.css"])
def test_no_external_urls(name):
    text = read(name)
    assert not EXT.search(text)
    assert not re.search(r"@import|url\(\s*[\"']?\s*(?:https?:)?//", text, re.I)
    if name.endswith(".html"):
        for t, a in Page(text).tags:
            for attr in ("src", "href", "action", "data"):
                assert not re.match(r"\s*(https?:)?//", a.get(attr) or "", re.I), (t, attr)


# Criterion 12: no foreign script, iframe or style sheet.
def test_no_scripts_iframes_or_foreign_css(page_file):
    p = Page(read(page_file))
    for s in p.of("script"):
        assert not (s.get("src") or "").startswith(("http", "//"))
    assert not p.of("iframe")
    for link in p.of("link"):
        if "stylesheet" in (link.get("rel") or ""):
            assert link["href"] == "/assets/styles.css"


# Criterion 13: internal links resolve.
def _internal_links(name):
    return {a["href"] for a in Page(read(name)).of("a") if (a.get("href") or "").startswith("/")}


def test_internal_links_resolve(client):
    links = set()
    for name in PAGES.values():
        links |= _internal_links(name)
    assert {"/", "/signin", "/signup", "/monitor"} <= links
    for href in sorted(links):
        want = {401} if href == "/monitor" else {200}
        h = BEARER if href == "/signup" else {}
        assert client[1].get(href, headers=h).status_code in want, href


def test_stylesheet_link_resolves(client):
    for name in PAGES.values():
        hrefs = [l.get("href") for l in Page(read(name)).of("link")]
        assert "/assets/styles.css" in hrefs


# Criterion 14: fragment links match ids on the same page.
def test_fragment_links_match_ids(page_file):
    p = Page(read(page_file))
    ids = {a["id"] for _, a in p.tags if a.get("id")}
    for a in p.of("a"):
        h = a.get("href") or ""
        if h.startswith("#") and h != "#":
            assert h[1:] in ids, h


# Criterion 15 (m6-local-auth): sign-in has the token form, sign-up has the Connect Google form.
def test_signin_token_form():
    p = Page(read("signin.html"))
    forms = p.of("form")
    assert len(forms) == 1 and forms[0]["action"] == "/auth/login" and forms[0]["method"].lower() == "post"
    pw = [i for i in p.of("input") if i.get("type") == "password"]
    assert len(pw) == 1 and pw[0]["name"] == "token"
    assert any(l.get("for") == pw[0]["id"] for l in p.of("label"))


def test_signup_connect_form():
    p = Page(read("signup.html"))
    forms = [f for f in p.of("form") if f.get("action") != "/auth/logout"]  # the sign-out form is checked in test_logout_form.py
    assert len(forms) == 1 and forms[0]["action"] == "/auth/google/connect" and forms[0]["method"].lower() == "post"


@pytest.mark.parametrize("name", ["signin.html", "signup.html"])
def test_no_google_placeholder_left(name):
    p = Page(read(name))
    assert not any(a.get("data-todo") == "connect-auth" for a in p.of("a"))
    assert not any(a.get("href") == "#" for a in p.of("a"))


# Criterion 16 (m6-local-auth): only the two auth pages may have a form action; GET sets no cookie.
ALLOWED_ACTIONS = {"signin.html": {"/auth/login"}, "signup.html": {"/auth/google/connect"}, "index.html": set()}


def test_no_form_action_and_no_cookie(client):
    for path, name in PAGES.items():
        actions = {f.get("action") for f in Page(read(name)).of("form") if f.get("action")} - {"/auth/logout"}
        assert actions <= ALLOWED_ACTIONS[name]
        assert "set-cookie" not in client[1].get(path).headers
    assert not Page(read("index.html")).of("form")
    assert "set-cookie" not in client[1].get("/assets/styles.css").headers


# Criterion 17.
def test_landing_labels_sample_data():
    assert "Design sample data" in read("index.html")


# Criterion 18: no secret in any page.
def _env_values():
    f = ROOT / ".env"
    vals = set()
    if f.exists():
        for line in f.read_text(errors="ignore").splitlines():
            if "=" in line and not line.lstrip().startswith("#"):
                k, v = line.split("=", 1)
                v = v.strip().strip("\"'")
                # Only secret-like keys count. Plain settings such as a mode name are not secrets.
                if re.search(r"KEY|TOKEN|SECRET|SID|PASSWORD", k.upper()) and len(v) >= 8:
                    vals.add(v)
    return vals


@pytest.mark.parametrize("name", [*sorted(PAGES.values()), "styles.css"])
def test_no_secrets(name):
    text = read(name)
    for word in ("MONITOR_TOKEN", "TWILIO_AUTH_TOKEN", "OPENAI_API_KEY"):
        assert word not in text
    assert not re.search(r"sk-[A-Za-z0-9]", text)
    leaked = [v for v in _env_values() if v in text]
    assert not leaked  # never print the values


# Criterion 19.
def test_head_basics(page_file):
    src = read(page_file)
    p = Page(src)
    assert p.of("html")[0].get("lang") == "en"
    assert any(m.get("name") == "viewport" and m.get("content") == "width=device-width, initial-scale=1" for m in p.of("meta"))
    assert p.titles and p.titles[0].strip()


# Criterion 20: one h1, no skipped level.
def test_heading_structure(page_file):
    levels = [int(t[1]) for t, _ in Page(read(page_file)).tags if re.fullmatch(r"h[1-6]", t)]
    assert levels.count(1) == 1
    top = 0
    for lv in levels:
        assert lv <= top + 1, levels
        top = max(top, lv)


# Criterion 21: accessible images, icons and controls.
def test_alt_and_icon_names(page_file):
    p = Page(read(page_file))
    assert all("alt" in i for i in p.of("img"))
    for s in p.of("svg"):
        assert s.get("aria-hidden") == "true" or s.get("aria-label") or s.get("role") == "img"


class _Names(HTMLParser):
    """Find links and buttons that hold no text and no aria-label."""

    def __init__(self, src):
        super().__init__()
        self.stack = []
        self.bad = []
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


def test_no_unnamed_links_or_buttons(page_file):
    assert not _Names(read(page_file)).bad


# Criterion 22: labels, main, nav.
def test_landmarks_and_labels(page_file):
    p = Page(read(page_file))
    assert len(p.of("main")) == 1
    if page_file == "index.html":
        assert p.of("nav")
    ids = {l.get("for") for l in p.of("label")}
    for c in p.of("input") + p.of("select") + p.of("textarea"):
        if c.get("type") == "hidden":
            continue
        assert c.get("aria-label") or c.get("id") in ids


# Criteria 23-24: CSS focus, breakpoint, reduced motion.
def test_css_focus_and_motion():
    css = read("styles.css")
    m = re.search(r":focus-visible\s*\{([^}]*)\}", css)
    assert m and re.search(r"outline\s*:|box-shadow\s*:", m.group(1))
    assert not re.search(r"outline\s*:\s*(none|0)\b", css)
    assert len(re.findall(r"@media\s*\(\s*max-width\s*:\s*640px\s*\)", css)) == 1
    assert "prefers-reduced-motion" in css


# Criterion 25: WCAG AA contrast for main tokens.
def _lum(hexv):
    ch = [int(hexv[i:i + 2], 16) / 255 for i in (1, 3, 5)]
    ch = [c / 12.92 if c <= 0.03928 else ((c + 0.055) / 1.055) ** 2.4 for c in ch]
    return 0.2126 * ch[0] + 0.7152 * ch[1] + 0.0722 * ch[2]


def _ratio(a, b):
    hi, lo = sorted((_lum(a), _lum(b)), reverse=True)
    return (hi + 0.05) / (lo + 0.05)


def _tok(name):
    return re.search(rf"--{name}:\s*(#[0-9A-Fa-f]{{6}})", read("styles.css")).group(1)


@pytest.mark.parametrize("fg,bg", [("text", "bg"), ("text", "surface"), ("muted", "bg"), ("muted", "surface"),
                                   ("acted", "acted-bg"), ("asked", "asked-bg"), ("paused", "paused-bg"),
                                   ("failed", "failed-bg"), ("neutral", "neutral-bg")])
def test_contrast_aa(fg, bg):
    assert _ratio(_tok(fg), _tok(bg)) >= 4.5


# Criterion 26: path traversal under /assets.
@pytest.mark.parametrize("path", ["/assets/../src/backoffice/app.py", "/assets/%2e%2e/app.py",
                                  "/assets/..%2fapp.py", "/assets/%2e%2e/%2e%2e/app.py", "/assets/../../.env"])
def test_assets_traversal_blocked(client, path):
    r = client[1].get(path)
    assert r.status_code in (400, 404)
    assert "FastAPI(" not in r.text and "TWILIO" not in r.text


def test_missing_asset_404(client):
    assert client[1].get("/assets/nope.css").status_code == 404


# Criterion 28 (static part): breakpoint value in range. Fit at 390 px is manual.
def test_breakpoint_in_range():
    # The CSS also has a tablet range (max 1000px). The phone breakpoint is the smallest value.
    px = min(int(v) for v in re.findall(r"@media\s*\(\s*max-width\s*:\s*(\d+)px", read("styles.css")))
    assert 390 <= px <= 640


# Telegram copy: no WhatsApp or Twilio wording on any page.
@pytest.mark.parametrize("name", sorted(PAGES.values()))
def test_pages_have_no_whatsapp_copy(name):
    low = read(name).lower()
    for word in ("whatsapp", "twilio", "numbered repl", "1 approve"):
        assert word not in low, word


def _chips():
    m = re.search(r'<ol class="chips"[^>]*>(.*?)</ol>', read("index.html"), re.S)
    assert m
    return [re.sub(r"<[^>]+>", "", li).strip() for li in re.findall(r"<li>(.*?)</li>", m.group(1), re.S)]


def test_landing_setup_steps_are_six():
    steps = _chips()
    assert len(steps) == 6
    assert any("Connect Telegram" in s for s in steps)
    assert any("Business profile" in s for s in steps)
    assert "six short steps" in read("index.html")


def test_landing_chat_panel_telegram_buttons():
    src = read("index.html")
    assert "The agent, on Telegram" in src
    m = re.search(r'<section class="panel chat".*?</section>', src, re.S)
    assert m
    btns = re.findall(r"<button([^>]*)>(.*?)</button>", m.group(0), re.S)
    assert [t.strip() for _, t in btns] == ["Approve", "Edit", "Reject"]
    assert all('aria-disabled="true"' in attrs for attrs, _ in btns)


def test_landing_trust_card_only_your_account():
    assert "Only your account" in read("index.html")
