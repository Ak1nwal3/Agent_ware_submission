"""M4 criterion 1 (app wiring): the /monitor demo badge and the DEMO_MODE startup override.

No real Google/OpenAI/Twilio clients: `build_toolbox`'s collaborator factories are monkeypatched, so
`load_or_seed_config` still runs (yaml + in-memory store) and the clock carries the demo flag.
"""
import pytest
from fakes import MONITOR_TOKEN, NOW, FakeClock, make_app_client, make_toolbox

from backoffice.contracts.config import DemoMode
from backoffice.store.sqlite import SqliteStore

BEARER = {"Authorization": f"Bearer {MONITOR_TOKEN}"}


def monitor_html(tb, monkeypatch) -> str:
    return make_app_client(tb, monkeypatch).get("/monitor", headers=BEARER).text


@pytest.mark.parametrize("demo,badge", [
    (DemoMode(enabled=True, minutes_per_day=2), "Demo mode: 1 day = 2 min"),
    (DemoMode(enabled=True, minutes_per_day=0.5), "Demo mode: 1 day = 0.5 min"),
    (DemoMode(enabled=False, minutes_per_day=2), None),
    (None, None),
])
def test_monitor_demo_badge_only_when_the_injected_clock_has_it_enabled(monkeypatch, demo, badge):
    tb = make_toolbox(clock=FakeClock(NOW, demo=demo))
    html = monitor_html(tb, monkeypatch)
    assert ("Demo mode" in html) is (badge is not None)
    if badge:
        assert badge in html


def patched_app(monkeypatch):
    """app.build_toolbox with every live-API factory replaced; config + store stay real."""
    import backoffice.app as appmod
    from backoffice.core import openai_client
    from backoffice.tools import factory

    monkeypatch.setattr(appmod, "get_store", lambda: SqliteStore(":memory:"))
    monkeypatch.setattr(appmod, "_tools", None, raising=False)
    monkeypatch.setattr(factory, "build_tools", lambda cfg, store, clock: ("mail", "cal", "sheets"))
    monkeypatch.setattr(factory, "build_owner_channel", lambda cfg, store, clock: "owner")
    monkeypatch.setattr(openai_client, "OpenAILLM", lambda *a, **k: "llm")
    return appmod


@pytest.mark.parametrize("env,on", [("1", True), ("true", True), ("YES", True), ("0", False), ("", False)])
def test_build_toolbox_honours_demo_mode_env_and_audits_startup(monkeypatch, env, on):
    appmod = patched_app(monkeypatch)
    monkeypatch.setattr("dotenv.load_dotenv", lambda *a, **k: False)  # a local .env must not set DEMO_MODE
    if env:
        monkeypatch.setenv("DEMO_MODE", env)
    else:
        monkeypatch.delenv("DEMO_MODE", raising=False)

    tb = appmod.build_toolbox()
    assert tb.clock.demo is not None
    assert tb.clock.demo.enabled is on
    assert tb.clock.demo.minutes_per_day == 2  # from config
    assert tb.config.demo_mode.enabled is False  # the env flag overrides the clock only

    appmod._audit_startup(tb)
    decisions = [r.decision for r in tb.store.audit_rows()]
    assert decisions.count("demo_mode_on" if on else "demo_mode_off") == 1
    assert ("demo_mode_off" if on else "demo_mode_on") not in decisions


def test_startup_audit_tolerates_a_clock_without_demo(monkeypatch):
    appmod = patched_app(monkeypatch)
    tb = appmod.build_toolbox()

    class NoDemoClock:
        def now(self):
            return NOW

    tb.clock = NoDemoClock()
    appmod._audit_startup(tb)
    assert any(r.decision == "demo_mode_off" for r in tb.store.audit_rows())
