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
    cancelled_window_queue_wakes()
    new_chat_requires_change()
    print("ALL REVIEW-FIX REGRESSIONS PASSED")
