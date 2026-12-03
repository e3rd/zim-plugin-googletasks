"""PendingTasks: a task cut by send_as_task is journaled on disk until it is safe – a power cut does not lose it.
Confirmed, it is queued until Google can be reached, or until the user puts it back."""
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
    c.worker = None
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


class Worker:
    """ Runs a job at once (in the main thread, as on_main expects), counts the queued tasks shown """

    def __init__(self):
        self.queued = None

    def submit(self, job, name=None):
        job()
        return True

    def set_queued(self, number):
        self.queued = number

    def set_offline(self, offline):
        pass


TASK = {"title": "Call Bob", "notes": "about the roof", "due": "2026-12-04T08:00:00.000Z"}


def _queueing(gt, monkeypatch, tmp_path, *results):
    """ A controller whose submit_task answers by `results` one by one (an exception is raised). """
    journal = Page("Journal", ["Journal\n", "\n", "typed meanwhile\n"])
    c = make_controller(gt, monkeypatch, Page("Home", ["Home\n"]), journal)
    c.info = lambda text: None
    c.worker = Worker()
    c.pending = gt.PendingTasks(tmp_path / "googletasks.pending")
    monkeypatch.setattr(gt, "network_available", lambda: True)
    c.sent = []
    answers = list(results)

    def submit_task(task, claim=False):
        c.sent.append((task["title"], claim))
        answer = answers.pop(0) if answers else None
        if answer:
            raise answer

    c.submit_task = submit_task
    return c, journal


def test_confirmed_task_is_sent_and_leaves_the_journal(gt, monkeypatch, tmp_path):
    c, journal = _queueing(gt, monkeypatch, tmp_path)
    key = c.pending.add("Journal", "[ ] Call Bob")
    c.queue_task({**TASK, "_pending": key, "_markup": "[ ] Call Bob"}, "Journal", "[ ] Call Bob\nabout the roof")
    assert c.sent == [("Call Bob", True)]  # the user has just confirmed it, OAuth may run
    assert c.pending._read() == {} and c.worker.queued == 0 and journal.parsed is None


def test_offline_task_stays_queued_quietly_and_goes_later(gt, monkeypatch, tmp_path):
    c, journal = _queueing(gt, monkeypatch, tmp_path, TimeoutError("timed out"), TimeoutError("timed out"))
    c.queue_task(dict(TASK), "Journal", "[ ] Call Bob")
    c.queue_task({**TASK, "title": "Pay"}, None, "[ ] Pay")
    assert c.sent == [("Call Bob", True), ("Call Bob", True)]  # the first failure stops the rest
    queued = list(c.pending.queued().values())
    assert [e["task"]["title"] for e in queued] == ["Call Bob", "Pay"]
    assert queued[0]["error"] == "timed out" and queued[1]["page"] == "Home"
    assert "_pending" not in queued[0]["task"]
    assert c.worker.queued == 2 and c.offline and not c.failed and journal.parsed is None
    assert c.pending.left() == {}  # not put back at startup
    c.submit_queued()
    assert c.sent[2:] == [("Call Bob", False), ("Pay", False)]
    assert c.pending._read() == {} and c.worker.queued == 0


def test_server_error_keeps_it_queued(gt, monkeypatch, tmp_path):
    c, journal = _queueing(gt, monkeypatch, tmp_path, gt.HttpError(types.SimpleNamespace(status=503), b""))
    c.queue_task(dict(TASK), "Journal", "[ ] Call Bob")
    assert len(c.pending.queued()) == 1 and not c.failed and journal.parsed is None


def test_refused_task_goes_back_to_its_page(gt, monkeypatch, tmp_path):
    c, journal = _queueing(gt, monkeypatch, tmp_path, gt.HttpError(types.SimpleNamespace(status=400), b"Bad"),
                           None)
    c.queue_task(dict(TASK), "Journal", "[ ] Call Bob")
    c.queue_task({**TASK, "title": "Pay"}, "Journal", "[ ] Pay")
    assert journal.parsed == "Journal\n\n[ ] Call Bob\ntyped meanwhile\n"
    assert c.failed and c.pending._read() == {} and c.sent[-1] == ("Pay", True)


def test_refused_task_not_put_back_waits_to_be_put_back(gt, monkeypatch, tmp_path):
    c, journal = _queueing(gt, monkeypatch, tmp_path, LookupError("no list"))
    c.notebook.operation = types.SimpleNamespace(message="Updating index")
    c.queue_task(dict(TASK), "Journal", "[ ] Call Bob")
    assert c.sent == [("Call Bob", True)]  # not sent again and again
    assert list(c.pending.left().values()) == [{"page": "Journal", "text": "[ ] Call Bob", "error": "no list"}]
    assert c.worker.queued == 1


def test_user_puts_queued_tasks_back(gt, monkeypatch, tmp_path):
    c, journal = _queueing(gt, monkeypatch, tmp_path, TimeoutError(), TimeoutError())
    c.queue_task(dict(TASK), "Journal", "[ ] Call Bob")
    c.queue_task({**TASK, "title": "Pay"}, "Journal", "[ ] Pay")
    bob, pay = c.pending.queued()
    gt.PendingTasks.busy.add(pay)  # being sent right now
    assert c.put_back_queued([bob, pay]) == 1
    assert journal.parsed == "Journal\n\n[ ] Call Bob\ntyped meanwhile\n"
    assert list(c.pending.queued()) == [pay] and c.worker.queued == 1
    c.submit_queued()  # nor is it sent twice
    assert len(c.sent) == 2
    gt.PendingTasks.busy.clear()


def test_dialog_ok_queues_the_task_as_edited(gt, tmp_path):
    queued = []
    controller = types.SimpleNamespace(queue_task=lambda *args: queued.append(args), preferences={
        "include_start_date": False}, list_icon=lambda _: "✋", get_task_text=lambda task, *_: "[ ] " + task["title"])
    d = object.__new__(gt.GoogletasksNewTaskDialog)
    d.controller, d.page_name, d.destroy, d._load_task = controller, "Journal", lambda: None, lambda: None
    d.task = {"title": "Call Bob!"}
    d.label_due = types.SimpleNamespace(get_text=lambda: "")
    d.do_response_ok()
    assert queued == [({"title": "Call Bob!"}, "Journal", "[ ] Call Bob!")]


def test_submitted_update_does_not_send_the_status(gt, monkeypatch):
    calls = []

    class Request:
        def __init__(self, name, kwargs):
            calls.append((name, kwargs))

        def execute(self, num_retries=0):
            return {}

    tasks = types.SimpleNamespace(patch=lambda **kw: Request("patch", kw), insert=lambda **kw: Request("insert", kw))
    c = make_controller(gt, monkeypatch, Page("Home", ["Home\n"]))
    c.info = lambda text: None
    c.api = types.SimpleNamespace(get_service=lambda **kw: calls.append(kw) or types.SimpleNamespace(
        tasks=lambda: tasks))
    c.submit_task({"id": "t1", "_list_id": "L1", "title": "Call Bob", "status": "needsAction", "due": "x"})
    assert calls[0]["claim"] is False
    assert calls[1] == ("patch", {"tasklist": "L1", "task": "t1", "body": {"id": "t1", "title": "Call Bob",
                                                                           "due": "x"}})


def test_transient_errors(gt):
    assert gt.is_transient_error(TimeoutError())
    assert gt.is_transient_error(OSError("EOF occurred in violation of protocol"))
    assert gt.is_transient_error(gt.HttpError(types.SimpleNamespace(status=429), b""))
    assert gt.is_transient_error(gt.client.Error("Connection reset"))
    assert not gt.is_transient_error(gt.client.HttpAccessTokenRefreshError("invalid_grant: Token has been revoked."))
    assert not gt.is_transient_error(gt.HttpError(types.SimpleNamespace(status=404), b""))
    assert not gt.is_transient_error(LookupError(gt.TASKS_MISSING))


def test_title_shows_the_queued_tasks(gt):
    from test_background import Window
    window = Window()
    worker = gt.Worker(window, None)
    worker.set_queued(3)
    worker.set_offline(True)
    assert window.title == "Home - Notes 📤 3" + gt.OFFLINE_SUFFIX
    worker.set_queued(2)
    worker.set_offline(False)
    assert window.title == "Home - Notes 📤 2"
    worker.set_queued(0)
    assert window.title == "Home - Notes"
