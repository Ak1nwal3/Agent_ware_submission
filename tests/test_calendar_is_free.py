"""exec-p3: GoogleCalendarClient.is_free(ignore_event_id=...) lists events (own event ignored, cancelled and transparent
events never block); without an id the freebusy path is unchanged."""
from fakes import NOW, load_cfg

from backoffice.tools.calendar import GoogleCalendarClient


class FakeService:
    def __init__(self, items, busy=()):
        self.items, self.busy, self.listed, self.freebusy_calls = items, list(busy), 0, 0

    def events(self):
        return self

    def list(self, **kw):
        self.kw = kw
        return self

    def freebusy(self):
        return self

    def query(self, body):
        self.freebusy_calls += 1
        return self

    def execute(self):
        if self.freebusy_calls and not self.listed and not hasattr(self, "kw"):
            return {"calendars": {"primary": {"busy": self.busy}}}
        self.listed += 1
        return {"items": self.items}


def free(items, ignore="own"):
    svc = FakeService(items)
    cli = GoogleCalendarClient(load_cfg(), service=svc, calendar_id="primary")
    return cli.is_free(NOW, NOW.replace(hour=NOW.hour + 1), ignore_event_id=ignore), svc


def test_own_event_alone_is_free():
    ok, svc = free([{"id": "own", "status": "confirmed"}])
    assert ok and svc.listed == 1 and svc.freebusy_calls == 0 and svc.kw["singleEvents"] is True


def test_another_overlapping_event_is_busy():
    assert free([{"id": "own"}, {"id": "other", "status": "confirmed"}])[0] is False


def test_cancelled_and_transparent_events_do_not_block():
    assert free([{"id": "x", "status": "cancelled"}, {"id": "y", "transparency": "transparent"}, {"id": "own"}])[0]


def test_no_events_is_free():
    assert free([])[0] is True


def test_without_an_id_the_freebusy_path_is_used():
    svc = FakeService([], busy=[{"start": "a", "end": "b"}])
    cli = GoogleCalendarClient(load_cfg(), service=svc, calendar_id="primary")
    assert cli.is_free(NOW, NOW.replace(hour=NOW.hour + 1)) is False and svc.freebusy_calls == 1 and svc.listed == 0


class PagedService:
    """events().list(pageToken=...) returns the next page of `pages` (a list of (items, nextPageToken)); records tokens."""
    def __init__(self, pages=None, endless=False):
        self.pages, self.endless, self.tokens = pages or [], endless, []

    def events(self):
        return self

    def list(self, **kw):
        self.tokens.append(kw.get("pageToken"))
        return self

    def execute(self):
        n = len(self.tokens) - 1
        if self.endless:
            return {"items": [{"id": "own"}], "nextPageToken": f"t{n + 1}"}
        items, nxt = self.pages[n]
        return {"items": items, **({"nextPageToken": nxt} if nxt else {})}


def paged(svc):
    cli = GoogleCalendarClient(load_cfg(), service=svc, calendar_id="primary")
    return cli.is_free(NOW, NOW.replace(hour=NOW.hour + 1), ignore_event_id="own")


def test_own_event_on_page_one_other_event_on_page_two_is_busy():
    svc = PagedService([([{"id": "own"}], "t1"), ([{"id": "other", "status": "confirmed"}], None)])
    assert paged(svc) is False and svc.tokens == [None, "t1"]


def test_empty_second_page_is_free():
    svc = PagedService([([{"id": "own"}], "t1"), ([], None)])
    assert paged(svc) is True and svc.tokens == [None, "t1"]


def test_endless_page_tokens_fail_closed_after_exactly_ten_list_calls():
    svc = PagedService(endless=True)
    assert paged(svc) is False and len(svc.tokens) == 10
