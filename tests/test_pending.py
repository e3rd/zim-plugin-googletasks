"""PendingTasks: a task cut by send_as_task is journaled on disk until it is safe – a power cut does not lose it."""
import json
import types

from test_revert import Page, make_controller


def test_journal_survives_a_new_process(gt, tmp_path):
    pending = gt.PendingTasks(tmp_path / "googletasks.pending")
    key = pending.add("Journal", "[ ] Call Bob")
    assert pending.left() == {}  # its dialog runs in this process
    gt.PendingTasks.active.clear()  # the process is gone
    assert pending.left() == {key: {"page": "Journal", "text": "[ ] Call Bob"}}
    pending.remove(key)
    assert pending.left() == {}
    assert json.loads((tmp_path / "googletasks.pending").read_text()) == {}


def test_corrupt_journal_is_ignored(gt, tmp_path):
    path = tmp_path / "googletasks.pending"
    path.write_text("{nonsense")
    assert gt.PendingTasks(path).left() == {}
    path.write_text(json.dumps({"a": {"page": "P"}, "b": {"page": "P", "text": "x"}, "c": 1}))
    assert gt.PendingTasks(path).left() == {"b": {"page": "P", "text": "x"}}


def _restoring(gt, monkeypatch, tmp_path, journal):
    c = make_controller(gt, monkeypatch, Page("Home", ["Home\n"]), journal)
    c.info = lambda text: None
    c.background = lambda job, name=None: job()
    c.pending = gt.PendingTasks(tmp_path / "googletasks.pending")
    return c


def test_left_task_is_put_back_at_startup(gt, monkeypatch, tmp_path):
    journal = Page("Journal", ["Journal\n", "\n", "typed meanwhile\n"])
    c = _restoring(gt, monkeypatch, tmp_path, journal)
    c.pending.add("Journal", "[ ] Call Bob\nabout the roof")
    running = c.pending.add("Journal", "[ ] In a dialog now")
    gt.PendingTasks.active.discard(next(k for k in c.pending._read() if k != running))
    c.restore_pending_tasks()
    assert journal.parsed == "Journal\n\n[ ] Call Bob\nabout the roof\ntyped meanwhile\n"
    assert list(c.pending._read()) == [running]


def test_left_task_stays_journaled_when_the_notebook_is_busy(gt, monkeypatch, tmp_path):
    journal = Page("Journal", ["Journal\n", "\n"])
    c = _restoring(gt, monkeypatch, tmp_path, journal)
    c.notebook.operation = types.SimpleNamespace(message="Updating index")
    c.pending.add("Journal", "[ ] Call Bob")
    gt.PendingTasks.active.clear()
    c.restore_pending_tasks()
    assert journal.parsed is None
    assert len(c.pending.left()) == 1


def test_submitted_task_leaves_the_journal(gt, monkeypatch, tmp_path):
    pending = gt.PendingTasks(tmp_path / "googletasks.pending")
    key = pending.add("Journal", "[ ] Call Bob")
    results = []
    controller = types.SimpleNamespace(submit_task=lambda task: True, pending=pending,
                                       background=lambda job: job())
    d = object.__new__(gt.GoogletasksNewTaskDialog)
    d.controller, d.task, d.destroy, d._load_task = controller, {"_pending": key}, lambda: None, lambda: None
    d.label_due = types.SimpleNamespace(get_text=lambda: "")
    d.do_response_cancel = lambda: results.append("cancel")
    d.do_response_ok()
    assert pending._read() == {} and results == []
    controller.submit_task = lambda task: False
    d.task = {"_pending": pending.add("Journal", "[ ] Call Bob")}
    d.do_response_ok()
    assert results == ["cancel"] and len(pending._read()) == 1
