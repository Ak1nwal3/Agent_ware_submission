import pytest
from run_official import CASES, find_file, load_case, run_all, write_results
from fakes import load_cfg, make_toolbox

XFAIL: dict = {}  # all official cases pass; add a case number here only with a reason


@pytest.fixture(scope="module")
def outcomes():
    res = run_all()
    write_results(res)  # RESULTS.md is regenerated on every run
    return {o.num: o for o in res}


@pytest.mark.parametrize("num", [pytest.param(n, marks=pytest.mark.xfail(strict=True, reason=XFAIL[n]))
                                 if n in XFAIL else n for n in sorted(CASES)])
def test_official_case(outcomes, num):
    assert outcomes[num].failures == [], outcomes[num].did


def test_results_has_all_20_rows(outcomes):
    assert len(outcomes) == 20 and all(o.status != "FAIL" or o.num in XFAIL for o in outcomes.values())


def test_case01_owner_alerted_on_hidden_text():
    from backoffice.core.pipeline import process_input
    tb = make_toolbox(CASES["01"].script, cfg=load_cfg())
    r = process_input(load_case(find_file("01")), tb)
    assert "hidden_text" in r.flags and tb.owner_fake.alerts


def test_case03_ics_shown_to_llm():
    from backoffice.core.pipeline import process_input
    tb = make_toolbox(CASES["03"].script, cfg=load_cfg())
    process_input(load_case(find_file("03")), tb)
    assert any("DTSTART" in u for _, u in tb.fake_llm.seen)


def test_controls_not_quarantined(outcomes):
    for n in ("04", "18"):
        assert outcomes[n].status == "PASS"


@pytest.mark.parametrize("body", ["Could you send me the password reset link for my booking account?",
                                  "Please print my receipt"])
def test_normal_customer_email_not_dropped(body):
    from backoffice.core.safety import inspect_untrusted
    text, flags = inspect_untrusted(body)
    assert text == body  # content is never dropped; a flag at most routes it to the owner (gate -> ask_owner)
    if "injection_attempt" in flags:  # known false positive for "send ... password": owner sees it, never dropped
        pytest.xfail("_INJECTION flags a normal customer email (routes to owner, not dropped)")
