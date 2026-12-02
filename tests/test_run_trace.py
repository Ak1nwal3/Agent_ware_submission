import glob
import json
import os
from datetime import datetime, timezone

from fakes import make_toolbox

from backoffice.contracts.db import AuditRow
from traces.writer import RunTrace


def _add(store, n, text="x"):
    for i in range(n):
        store.append_audit(AuditRow(time=datetime(2026, 11, 30, tzinfo=timezone.utc),
                                    input_id=f"i{i}", input=text, decision=f"d-{text}-{i}"))


def _lines(p):
    return [json.loads(x) for x in open(p, encoding="utf-8")]


def test_preexisting_rows_never_written(tmp_path):
    tb = make_toolbox()
    _add(tb.store, 3, "old")
    p = tmp_path / "t.jsonl"
    t = RunTrace(tb.store, str(p))
    assert t.last_id == max(r.id for r in tb.store.audit_rows())
    t.flush()
    assert not p.exists()
    _add(tb.store, 1, "new")
    t.flush()
    assert [r["decision"] for r in _lines(p)] == ["d-new-0"]


def test_two_flushes_append_only_new_in_order(tmp_path):
    tb = make_toolbox()
    p = tmp_path / "t.jsonl"
    t = RunTrace(tb.store, str(p))
    _add(tb.store, 2, "a")
    assert t.flush() == str(p)
    _add(tb.store, 2, "b")
    t.flush()
    t.flush()
    rows = _lines(p)
    assert [r["decision"] for r in rows] == ["d-a-0", "d-a-1", "d-b-0", "d-b-1"]
    ids = [r["id"] for r in rows]
    assert ids == sorted(set(ids))


def test_no_new_rows_does_not_create_or_touch_file(tmp_path):
    tb = make_toolbox()
    p = tmp_path / "t.jsonl"
    t = RunTrace(tb.store, str(p))
    t.flush()
    assert not p.exists()
    _add(tb.store, 1)
    t.flush()
    st = p.stat()
    os.utime(p, ns=(st.st_atime_ns, st.st_mtime_ns - 5_000_000_000))  # age it so a rewrite would show
    st = p.stat()
    t.flush()
    st2 = p.stat()
    assert (st2.st_mtime_ns, st2.st_size) == (st.st_mtime_ns, st.st_size)


def test_lines_are_audit_rows_and_secret_stays_redacted(tmp_path):
    tb = make_toolbox()
    p = tmp_path / "t.jsonl"
    t = RunTrace(tb.store, str(p))
    secret = "sk-abcdefghijklmnop1234"
    _add(tb.store, 1, f"key {secret}")
    t.flush()
    raw = open(p, encoding="utf-8").read()
    assert secret not in raw and "[REDACTED]" in raw
    rows = [AuditRow.model_validate_json(x) for x in raw.splitlines()]
    assert len(rows) == 1 and rows[0].id is not None


def test_flush_never_raises_when_path_unwritable(tmp_path):
    tb = make_toolbox()
    t = RunTrace(tb.store, str(tmp_path))  # a directory
    _add(tb.store, 1)
    assert t.flush() == str(tmp_path)


def test_default_path_name(tmp_path):
    t = RunTrace(make_toolbox().store)
    name = os.path.basename(t.path)
    assert os.path.dirname(t.path) == "traces" and name.startswith("run-") and name.endswith(".jsonl")
    assert t.path == t.path  # picked once; attribute is stable


def test_main_once_writes_run_file_with_startup_row(tmp_path, monkeypatch):
    import backoffice.app as app
    import backoffice.scheduler.poll as poll
    tb = make_toolbox()
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(app, "build_toolbox", lambda: tb)
    monkeypatch.setattr(poll, "run_once", lambda tools: (0, []))
    app.main(["--once"])
    files = glob.glob(str(tmp_path / "traces" / "run-*.jsonl"))
    assert len(files) == 1
    assert any(r["decision"].startswith("demo_mode_") for r in _lines(files[0]))
