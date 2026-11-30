import pytest
from backoffice.contracts.gates import compute_self_check
from backoffice.contracts.pipeline import InboundItem
from fakes import load_cfg

CFG = load_cfg()


def _item():
    return InboundItem.model_construct(sender="a@b.com")


def _check(body, line_items=()):
    return compute_self_check(CFG, _item(), to="a@b.com", body=body + "\n" + CFG.ai_disclosure, tone_polite=True,
                              line_items=line_items, redact=lambda s: s)


CAUGHT = ["That is 5k", "It costs 5,000", "ngn 9000", "five thousand naira", "we will refund you",
          "we'll get your money back", "it is on the house", "a cheaper option", "the fee is waived"]
OK = ["See you at 5pm", "On 12 March 2026", "Feel free to reply", "At 10:30", "Call 08012345678", "About 10km away",
      "Your refund request is noted; the owner will review it", "Turn off the lights"]


@pytest.mark.parametrize("body", CAUGHT)
def test_caught(body):
    assert not _check(body).price_matches_list, body


@pytest.mark.parametrize("body", OK)
def test_not_caught(body):
    assert _check(body).price_matches_list, body


def test_line_item_price_allowed():
    svc = CFG.services[0]
    r = _check(f"{svc.name} costs NGN {svc.price:,.0f}", [(svc.name, svc.price)])
    assert r.price_matches_list, r.issues
