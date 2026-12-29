"""Offline regression checks for issues found in the pre-upload review."""
import sys
import threading
import time
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "mcp"))

import chat_follow as f
import chatgui as cg
import server as s


def timeout_zero():
    class G:
        seen = None

        def wait_thread(self, thread=None, timeout=900):
            self.seen = timeout
            return {"status": "done"}

        def close(self):
            pass

    g = G()
    with patch.object(s, "_gui", lambda: g):
        s.tool_wait({"thread": "x", "timeout": 0})
    assert g.seen == 0, g.seen
    print("timeout=0 is preserved (not replaced by the 900s default): PASS")


def approval_requires_prompt_id():
    bad = [
        {"thread": "title", "decision": "approve", "promptId": "one"},
        {"thread": "A", "decision": "approve"},
        {"thread": "A", "decision": "decline"},
        {"decision": "approve", "promptId": "p"},
    ]
    for args in bad:
        try:
            s.tool_approve(args)
        except ValueError:
            continue
        raise AssertionError("approval without thread+promptId must be refused")
    print("approve/decline require explicit thread and promptId before any GUI call: PASS")


def effort_validation_fails_closed():
    try:
        cg.validate_effort("no-such-model-for-test", "low")
    except ValueError:
        pass
    else:
        raise AssertionError("unknown model must not accept an effort")
    with patch.object(cg, "effort_catalog", lambda: {}):
        try:
            cg.validate_effort("gpt-6.3-astra", "ultra")
        except ValueError:
            pass
        else:
            raise AssertionError("missing model catalog must fail closed")
    print("validate_effort fails closed for unknown model / missing catalog: PASS")


def expired_pending_and_stale_start():
    class G:
        def state(self):
            return {"tid": "t", "stop": False, "reply": "old"}

    m = f.Monitor()
    m.pending["t"] = ("oldturn", time.monotonic() - 100)
    with patch.object(f, "latest", return_value={
            "type": "task_complete", "turn_id": "oldturn", "last_agent_message": "old"}):
        row = m.snapshot(G(), "t", {})
    assert row["status"] == "done" and "t" not in m.pending, row

    m.submitted("t", "oldturn")
    m.pending["t"] = ("oldturn", time.monotonic() - 100)
    with patch.object(f, "latest", return_value={
            "type": "task_complete", "turn_id": "oldturn", "last_agent_message": "old"}):
        for _ in range(2):
            assert m.snapshot(G(), "t", {})["status"] == "unavailable"
    with patch.object(f, "latest", return_value={
            "type": "task_complete", "turn_id": "next", "last_agent_message": "new"}):
        assert m.snapshot(G(), "t", {})["reply"] == "new"

    with patch.object(f, "latest", return_value={"type": "task_started", "turn_id": "new"}), \
            patch.object(f, "_rollout_age", lambda tid: 100):
        row = f.Monitor().snapshot(G(), "t", {})
    assert row["status"] == "unavailable", row
    print("expired pending and stale task_started no longer pin the state: PASS")


def delayed_rollout_after_start_timeout():
    # The sidebar has advanced, but the old reply is still on disk when
    # the pending ticket expires. The next frame reports the new completion.
    old = dict(type="task_complete", turn_id="old", last_agent_message="stale")
    new = dict(type="task_complete", turn_id="new", last_agent_message="intended")
    working = {"t": {"indicator": "working"}}
    for first, status in ((old, "done"), (dict(type="task_started", turn_id="other"), "superseded")):
        m = f.Monitor()
        m.submitted("t", "old")
        m.pending["t"] = ("old", time.monotonic() - 11)
        with patch.object(m, "indicators", side_effect=[working, {}]), \
                patch.object(f, "latest", side_effect=[first, new]), patch.object(time, "sleep"):
            row, = m.collect(None, ["t"], 5)
        assert row["status"] == status, row
        if status == "done":
            assert row["turnId"] == "new" and row["reply"] == "intended", row
        else:
            assert row["turnId"] == "other" and "reply" not in row, row
        assert "t" not in m.pending and "t" not in m.previous_turn and not m.waiting
    print("delayed rollout does not pin the old reply, real supersession still detected: PASS")


def cancel_hint_submission():
    class Fake(s.ScheduledGUI):
        def __init__(self, cancel_at, event):
            self.cdp = self
            self.keys = []
            self.text = ""
            self.cancel_at = cancel_at
            self.event = event

        def find_thread_strict(self, thread):
            return {"id": thread}

        def state(self):
            return {"tid": "t", "stop": False}

        def open_thread(self, thread):
            assert thread == "t"
            return self.state()

        def draft(self):
            return {"real": self.text, "ghost": "" if self.text else "continue", "focused": True}

        def set_composer(self, text, **kwargs):
            assert text == ""
            self.text = text

        def _check_composer(self, text):
            super()._check_composer(text)
            if self.cancel_at == ("before_enter" if text else "before_tab"):
                self.event.set()

        def key(self, key, *args):
            self.keys.append(key)
            if key == "Tab":
                self.text = "continue"
                if self.cancel_at == "after_tab":
                    self.event.set()
            elif key == "Enter":
                self.text = ""

        def scroll_bottom(self):
            pass

        def _await_start(self, before, **kwargs):
            return {"tid": "t", "_started": True}

        def wait_thread(self, *args, **kwargs):
            return {"reply": "done"}

        def close(self):
            pass

    for point, keys in ((None, ["Tab", "Enter"]), ("before_tab", []),
                        ("after_tab", ["Tab"]), ("before_enter", ["Tab"])):
        event = threading.Event()
        gui = Fake(point, event)
        monitor = f.Monitor()
        with patch.object(s.request_context, "cancel", event, create=True), \
                patch.object(s, "_gui", return_value=gui), patch.object(s, "monitor", monitor), \
                patch.object(f, "latest", return_value=None), patch.object(time, "sleep"):
            result = s.tool_iterate(dict(thread="t", rounds=1, hint_wait=0))
        assert gui.keys == keys, (point, gui.keys)
        assert not s.cg.UI_LOCK.stats()["busy"]
        if point:
            assert result["stopped"] == "cancelled" and not result["count"], result
            assert not monitor.pending and gui.text == ("continue" if keys else "")
        else:
            assert result["count"] == 1 and result["rounds"][0]["reply"] == "done", result
            assert "t" in monitor.pending
    # Direct callers can provide cancellation on WindowQueue without using
    # the server's tool_iterate entry point. Cancellation arrives inside Tab.
    event = threading.Event()
    gui = Fake("after_tab", event)
    with patch.object(s.cg, "UI_LOCK", f.WindowQueue(event.is_set)), patch.object(time, "sleep"):
        try:
            s.cg.ChatGUI.accept_hint(gui, wait=False, hint_wait=0)
        except RuntimeError as exc:
            assert "取消" in str(exc), exc
        else:
            raise AssertionError("cancelled direct accept_hint must not submit")
        assert gui.keys == ["Tab"] and gui.text == "continue"
        assert not s.cg.UI_LOCK.stats()["busy"]
    print("iterate cancellation before Tab, after Tab and immediately before Enter: PASS")


def cancelled_window_queue_wakes():
    ev = threading.Event()
    seen = []
    lock = f.WindowQueue(ev.is_set)

    def wait_for_lock():
        try:
            with lock:
                pass
        except RuntimeError:
            seen.append("cancelled")

    with lock:
        t = threading.Thread(target=wait_for_lock)
        t.start()
        time.sleep(0.05)
        ev.set()
        t.join(1.5)
        assert not t.is_alive() and seen, "queued waiter was not woken by cancellation"
    print("cancelled WindowQueue waiter wakes without waiting for the owner: PASS")


def new_chat_requires_change():
    inst = object.__new__(cg.ChatGUI)
    st = {"tid": "", "turns": 0, "turnKey": None, "draftChat": True, "stop": False, "draft": ""}
    inst.state = lambda: dict(st)
    inst._js_click = lambda finder: "clicked"
    out = inst.new_chat(wait=0.05)
    assert out["fresh"] is False, out
    print("new_chat no longer treats an unchanged blank draft as fresh: PASS")


if __name__ == "__main__":
    timeout_zero()
    approval_requires_prompt_id()
    effort_validation_fails_closed()
    expired_pending_and_stale_start()
    delayed_rollout_after_start_timeout()
    cancel_hint_submission()
    cancelled_window_queue_wakes()
    new_chat_requires_change()
    print("ALL REVIEW-FIX REGRESSIONS PASSED")
