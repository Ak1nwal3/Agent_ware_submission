"""Sign-out form on the signed-in pages: exactly one static POST form to /auth/logout, no JS, none on public pages.

The logout route itself (303 /signin, bo_session cleared, /app/dashboard then redirects to /signin) is covered in
tests/test_local_auth.py::test_logout_expires_cookie_and_jar_applies_it and ::test_logout_clears_cookie_and_monitor_redirects.
"""
import re
from html.parser import HTMLParser
from pathlib import Path

import pytest

WEB = Path(__file__).resolve().parent.parent / "src" / "backoffice" / "monitor" / "web"
WITH_FORM = sorted(p.relative_to(WEB).as_posix() for p in [*(WEB / "app").glob("*.html"), *(WEB / "onboarding").glob("*.html"),
                                                     WEB / "signup.html"])
WITHOUT_FORM = ["index.html", "signin.html"]


class Forms(HTMLParser):
    def __init__(self, src):
        super().__init__()
        self.forms, self.buttons, self._cur, self._btn = [], [], None, False
        self.feed(src)

    def handle_starttag(self, tag, attrs):
        a = dict(attrs)
        if tag == "form":
            self._cur = a
            self.forms.append(a)
        elif tag == "button" and self._cur is not None:
            self._btn = True
            self.buttons.append([a, ""])

    def handle_data(self, data):
        if self._btn:
            self.buttons[-1][1] += data

    def handle_endtag(self, tag):
        if tag == "form":
            self._cur = None
        elif tag == "button":
            self._btn = False


def test_page_counts():
    assert len([p for p in WITH_FORM if p.startswith("app/")]) == 12
    assert len([p for p in WITH_FORM if p.startswith("onboarding/")]) == 7
    assert "signup.html" in WITH_FORM


@pytest.mark.parametrize("name", WITH_FORM)
def test_exactly_one_logout_form(name):
    src = (WEB / name).read_text(encoding="utf-8")
    f = Forms(src)
    logout = [x for x in f.forms if x.get("action") == "/auth/logout"]
    assert len(logout) == 1, name
    assert logout[0].get("method", "").lower() == "post"
    assert set(logout[0]) <= {"method", "action", "class"}  # nothing that submits or scripts by itself
    btn = [b for b in f.buttons if b[0].get("type") == "submit" and b[1].strip() == "Sign out"]
    assert len(btn) == 1, name
    assert not any(k.startswith("on") for k in btn[0][0])
    assert not re.search(r"javascript:", src, re.I)


@pytest.mark.parametrize("name", WITHOUT_FORM)
def test_no_logout_form_on_public_pages(name):
    src = (WEB / name).read_text(encoding="utf-8")
    assert "/auth/logout" not in src
    assert not any(x.get("action") == "/auth/logout" for x in Forms(src).forms)
