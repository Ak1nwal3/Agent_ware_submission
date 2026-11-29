import pytest
from run_official import CASES, run_all, write_results


@pytest.fixture(scope="module")
def outcomes():
    res = run_all()
    write_results(res)  # RESULTS.md is regenerated on every run
    return {o.num: o for o in res}


@pytest.mark.parametrize("num", sorted(CASES))
def test_official_case(outcomes, num):
    assert outcomes[num].failures == [], outcomes[num].did


def test_results_has_all_20_rows(outcomes):
    assert len(outcomes) == 20
