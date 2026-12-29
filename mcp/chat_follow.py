"""FIFO access to one desktop window and read-only local turn tracking."""
from collections import deque
from contextlib import closing
from functools import lru_cache
import json
import os
from pathlib import Path
import re
import sqlite3
import threading
import time
import uuid


class DesktopMutex:
    """Windows session-local lock shared by cooperating MCP processes."""
    def __init__(self, port):
        import ctypes
        from ctypes import wintypes
        api = ctypes.WinDLL("kernel32", use_last_error=True)
        api.CreateMutexW.argtypes = (ctypes.c_void_p, wintypes.BOOL, wintypes.LPCWSTR)
        api.CreateMutexW.restype = wintypes.HANDLE
        api.WaitForSingleObject.argtypes = (wintypes.HANDLE, wintypes.DWORD)
        api.WaitForSingleObject.restype = wintypes.DWORD
        api.ReleaseMutex.argtypes = (wintypes.HANDLE,)
        self.api = api
        # Held for the life of the stdio server. Windows closes it on exit.
        self.handle = api.CreateMutexW(None, False, rf"Local\dsh-chatgpt-mcp-{port}")
        if not self.handle:
            raise ctypes.WinError(ctypes.get_last_error())

    def acquire(self, cancelled):
        while not cancelled():
            status = self.api.WaitForSingleObject(self.handle, 150)
            if status == 0:
                if cancelled():
                    self.release()
                    raise RuntimeError("已取消跨进程窗口等待")
                return
            if status == 0x80:  # WAIT_ABANDONED transfers ownership.
                self.release()
                raise RuntimeError("上次窗口操作异常退出，请核对当前会话与草稿。")
            if status != 0x102:  # WAIT_TIMEOUT
                raise RuntimeError("无法取得跨进程窗口锁")
        raise RuntimeError("已取消跨进程窗口等待")

    def release(self):
        if not self.api.ReleaseMutex(self.handle):
            raise RuntimeError("无法释放跨进程窗口锁")


class WindowQueue:
    """Reentrant so composite GUI operations retain their position until committed."""
    def __init__(self, cancelled=lambda: False):
        self.cancelled = cancelled
        self.condition = threading.Condition()
        self.queue = deque()
        self.owner = None
        self.depth = 0
        self.mutex = None

    def __enter__(self):
        caller = threading.get_ident()
        with self.condition:
            if self.owner != caller:
                self.queue.append(caller)
                try:
                    while self.owner is not None or self.queue[0] != caller:
                        if self.cancelled():
                            raise RuntimeError("已取消排队的界面操作")
                        self.condition.wait(timeout=0.2)
                    if self.cancelled():
                        raise RuntimeError("已取消排队的界面操作")
                finally:
                    self.queue.remove(caller)
                    self.condition.notify_all()
                self.owner = caller
            self.depth += 1
        if self.depth == 1 and self.mutex is not None:
            try:
                self.mutex.acquire(self.cancelled)
            except BaseException:
                with self.condition:
                    self.owner, self.depth = None, 0
                    self.condition.notify_all()
                raise
        return self

    def __exit__(self, *exc):
        with self.condition:
            self.depth -= 1
            if not self.depth:
                try:
                    if self.mutex is not None:
                        self.mutex.release()
                finally:
                    self.owner = None
                    self.condition.notify_all()

    def stats(self):
        with self.condition:
            return {"busy": self.owner is not None, "queued": len(self.queue)}


def local_id(value):
    if not isinstance(value, str):
        return None
    value = (value or "").strip().lower().removeprefix("local:")
    try:
        return value if str(uuid.UUID(value)) == value else None
    except ValueError:
        return None


ROOT = Path(os.environ.get("CODEX_HOME", Path.home() / ".codex"))
DISPLAY_TITLE_LIMIT = 32


def _title_records(tids):
    """Read just the requested names and enough of the first message to reject previews."""
    if not tids:
        return {}
    try:
        db = max(ROOT.glob("state_[0-9]*.sqlite"), key=lambda p: p.stat().st_mtime)
        with closing(sqlite3.connect(db.as_uri() + "?mode=ro", uri=True, timeout=.05)) as conn:
            marks = ",".join("?" for _ in tids)
            rows = conn.execute(
                "SELECT id, name, substr(first_user_message,1,256) FROM threads "
                f"WHERE archived=0 AND id IN ({marks})", tuple(tids))
            return {tid: (name, first) for tid, name, first in rows}
    except (OSError, ValueError, sqlite3.Error):
        # A delayed write, older schema or busy database must never block delivery.
        return {}


def _short_title(name, sidebar, first):
    """Prefer the saved name. Never shorten an opening message into a title."""
    opening = " ".join(first.split()) if isinstance(first, str) else ""
    for saved, value in ((True, name), (False, sidebar)):
        if not isinstance(value, str) or len(value.strip().splitlines()) != 1:
            continue
        title = " ".join(value.split())
        if title.casefold() in ("", "new chat", "new thread", "untitled", "新聊天", "新对话", "新会话", "未命名"):
            continue
        if title.endswith(("…", "...")) or opening.startswith(title):
            continue
        if not saved and (not opening or len(title) > DISPLAY_TITLE_LIMIT):
            continue
        if len(title) > DISPLAY_TITLE_LIMIT:
            if opening and opening[:DISPLAY_TITLE_LIMIT] == title[:DISPLAY_TITLE_LIMIT]:
                continue
            return title[:DISPLAY_TITLE_LIMIT - 1].rstrip() + "…"
        return title
    return None


def add_display_titles(rows, *, opening=None):
    """Enrich tool results once per response, outside the polling loop and GUI lock."""
    targets = [(row, local_id(row.get("tid"))) for row in rows if row.get("status") != "superseded"]
    records = _title_records({tid for _, tid in targets if tid})
    for row, tid in targets:
        if tid:
            name, first = records.get(tid, (None, None))
            row["displayTitle"] = _short_title(name, row.get("title"), first or opening)


@lru_cache(maxsize=128)
def _session(tid):
    # Only follow the verified local rollout for this exact desktop conversation.
    databases = sorted(ROOT.glob("state_[0-9]*.sqlite"), key=lambda p: p.stat().st_mtime, reverse=True)
    for database in databases:
        with closing(sqlite3.connect(database.as_uri() + "?mode=ro", uri=True, timeout=0.3)) as db:
            row = db.execute("SELECT rollout_path FROM threads WHERE id=? AND archived=0", (tid,)).fetchone()
        if not row:
            continue
        path = Path(row[0].removeprefix("\\\\?\\")).resolve()
        if not path.is_relative_to((ROOT / "sessions").resolve()) or not path.name.endswith(tid + ".jsonl"):
            continue
        with path.open("rb") as stream:
            meta = json.loads(stream.readline())
        if meta.get("type") == "session_meta" and meta["payload"].get("id") == tid:
            return path
    raise FileNotFoundError(tid)


@lru_cache(maxsize=64)
def _latest(path, size, modified):
    # Scan backwards in blocks. A partially flushed final line is never a completion.
    with path.open("rb") as stream:
        pos = size
        suffix = b""
        skip_tail = True
        terminal = None
        context = None
        while pos:
            length = min(pos, 65536)
            pos -= length
            stream.seek(pos)
            lines = (stream.read(length) + suffix).split(b"\n")
            suffix = lines.pop(0)
            if skip_tail and lines:
                lines.pop()  # bytes following the final newline may still be changing
                skip_tail = False
            for line in reversed(lines):
                if b'"turn_context"' in line[:160]:
                    item = json.loads(line)
                    if item.get("type") == "turn_context":
                        context = item.get("payload") or {}
                        if terminal:
                            return _with_effort(terminal, context)
                    continue
                if b'"event_msg"' not in line or not any(tag in line for tag in
                        (b'"task_started"', b'"task_complete"', b'"turn_aborted"')):
                    continue
                item = json.loads(line)
                event = item.get("payload") or {}
                if item.get("type") == "event_msg" and event.get("type") in (
                        "task_started", "task_complete", "turn_aborted"):
                    if terminal:
                        return terminal
                    if event["type"] == "task_started":
                        return _with_effort(event, context)
                    terminal = event
            if terminal and size - pos > 8 * 1024 * 1024:
                break
    return terminal


def _with_effort(event, context):
    # A composer can already be configured for the next turn.
    if context and event.get("turn_id") and event["turn_id"] == context.get("turn_id"):
        return dict(event, turnEffort=context.get("effort"), turnModel=context.get("model"))
    return event


def latest(tid):
    if not local_id(tid):
        return None
    try:
        path = _session(tid)
        stat = path.stat()
        return _latest(path, stat.st_size, stat.st_mtime_ns)
    except (OSError, sqlite3.Error, ValueError, KeyError, AttributeError, TypeError):
        return None


def _rollout_age(tid):
    """Seconds since the thread's rollout was last written (None if unknown)."""
    try:
        return time.time() - _session(tid).stat().st_mtime
    except (OSError, sqlite3.Error, ValueError, KeyError, AttributeError, TypeError):
        return None


def artifacts(text, gui):
    result = []
    for block in re.finditer(r"(?ms)^(```|~~~)([^\n]*)\n(.*?)^\1\s*$", text):
        body = block[3].rstrip("\n")
        item = {"kind": "code", "lang": block[2].strip() or None,
                "text": body[:gui.ARTIFACT_TEXT_LIMIT], "ordinal": len(result) + 1}
        if len(body) > gui.ARTIFACT_TEXT_LIMIT:
            item["truncated"] = True
        result.append(item)
    for link in re.finditer(r"(!?)\[([^\]\n]*)\]\(([^)\n]+)\)", text):
        if link[1]:
            result.append({"kind": "image", "alt": link[2], "src": link[3][:300]})
        else:
            result.append({"kind": "link", "text": link[2], "url": link[3]})
    for path in list(dict.fromkeys(gui.PATH_RE.findall(text)))[:20]:
        result.append({"kind": "path", "text": path})
    return result


class Monitor:
    """One observation per thread per polling interval, shared between waiters."""
    def __init__(self):
        self.lock = threading.Lock()
        self.badges = {}
        self.updated = 0
        self.pending = {}
        # One opaque token per thread. Even starting, approval and input rows
        # with no turnId must belong to the submission a waiter started on.
        self.submissions = {}
        # A start timeout does not make an earlier reply valid for a new request.
        self.previous_turn = {}
        self.waiting = 0

    def indicators(self, gui):
        with self.lock:
            if time.monotonic() - self.updated >= 0.15:
                self.badges = gui.indicators()
                self.updated = time.monotonic()
            return self.badges

    def submitted(self, tid, previous):
        with self.lock:
            now = time.monotonic()
            token = self.submissions[tid] = object()
            self.pending[tid] = (previous, now)
            # None means the pre-send log was unavailable. Expiring the
            # starting window alone cannot prove that a rendered reply is new.
            self.previous_turn[tid] = previous
            if len(self.pending) > 256:
                # Only evict entries old enough to have expired. Dropping a live
                # pending ticket would hide the "starting" state of another waiter.
                for key in list(self.pending):
                    if now - self.pending[key][1] >= 10:
                        self.pending.pop(key, None)
                        if len(self.pending) <= 256:
                            break
            self.updated = 0
            return {tid: token}

    def markers(self, tids):
        with self.lock:
            return {tid: self.submissions.get(tid) for tid in tids}

    def current(self, tid, markers):
        with self.lock:
            return self.submissions.get(tid) is markers[tid]

    def checked(self, row, markers):
        if self.current(row["tid"], markers):
            return row
        return {"tid": row["tid"], "status": "superseded"}

    def snapshot(self, gui, tid, badges):
        badge = badges.get(tid, {})
        result = {"tid": tid, "title": badge.get("title"), "indicator": badge.get("indicator")}
        indicator = badge.get("indicator")
        if indicator == "input":
            selected = bool(badge.get("selected"))
            card = badge.get("inputCard")
            issue = badge.get("inputIssue")
            result.update(status="input", done=False, needsAttention=True, selected=selected,
                          requiresOpen=not (selected or card or issue))
            if card:
                result.update(card, relay="chatgpt.input.v1")
            elif issue:
                result.update(inputIssue=issue)
            return result
        if indicator == "approval":
            return dict(result, status=indicator, done=False, needsAttention=True,
                        selected=bool(badge.get("selected")))
        now = time.monotonic()
        with self.lock:
            pending = self.pending.get(tid)
            previous = self.previous_turn.get(tid)
            unverified = tid in self.previous_turn
            submission = self.submissions.get(tid)
            if pending and now - pending[1] >= 10:
                self.pending.pop(tid, None)
                pending = None
        event = latest(tid)
        if event:
            key = event.get("turn_id")
            result["turnId"] = key
            if pending and key == pending[0]:
                return dict(result, status="starting")
            if unverified and (not key or key == previous):
                # The sidebar can advance before the new rollout is flushed.
                # Do not let collect() pin the previous turn after the timeout.
                result.pop("turnId", None)
                return dict(result, status="working" if indicator == "working" else "unavailable")
            if event.get("turnEffort") and (event["type"] == "task_started" or badge.get("indicator") != "working"):
                result.update(turnEffort=event["turnEffort"], turnModel=event.get("turnModel"))
            if event["type"] == "task_started":
                if badge.get("indicator") != "working":
                    state = gui.state()
                    age = _rollout_age(tid)
                    if (state.get("tid") == tid and not state.get("stop")
                            and age is not None and age > 20):
                        return dict(result, status="unavailable")
                return dict(result, status="working")
            if badge.get("indicator") == "working":
                # The sidebar may have advanced before a new start was flushed.
                result.pop("turnId", None)
                return dict(result, status="working")
            if pending or unverified:
                with self.lock:
                    if self.submissions.get(tid) is submission:
                        self.pending.pop(tid, None)
                        self.previous_turn.pop(tid, None)
            if event["type"] == "turn_aborted" or event.get("error"):
                return dict(result, status="aborted" if not event.get("error") else "error")
            if event.get("last_agent_message") is not None:
                return dict(result, status="done", reply=event["last_agent_message"], source="local")
        if badge.get("indicator") == "working":
            return dict(result, status="working")
        if pending:
            return dict(result, status="starting")
        # Never navigate to infer a result. Only use the currently rendered thread.
        state = gui.state()
        if state.get("tid") == tid:
            if state.get("stop"):
                return dict(result, status="working")
            if state.get("reply") and not pending and not unverified:
                return dict(result, status="done", reply=state["reply"], source="gui",
                            turnKey=state.get("turnKey"), title=state.get("title"))
        return dict(result, status="unavailable")

    def collect(self, gui, tids, timeout, cancel=None, *, markers=None):
        if markers is None:
            markers = self.markers(tids)
        start = time.monotonic()
        deadline = start + timeout
        pinned = {}
        last_rows = {}
        next_read = start
        with self.lock:
            self.waiting += 1
        try:
            while True:
                if cancel is not None and cancel.is_set():
                    raise RuntimeError("已取消等待，桌面任务仍由 ChatGPT 管理")
                badges = self.indicators(gui)
                now = time.monotonic()
                refresh = now >= next_read
                if refresh:
                    next_read = now + 0.8
                rows = []
                for tid in tids:
                    if not self.current(tid, markers):
                        rows.append({"tid": tid, "status": "superseded"})
                        continue
                    row = last_rows.get(tid)
                    if refresh or row is None or row.get("indicator") != badges.get(tid, {}).get("indicator"):
                        row = self.snapshot(gui, tid, badges)
                        last_rows[tid] = row
                    turn = row.get("turnId")
                    if turn and row["status"] != "starting":
                        if pinned.setdefault(tid, turn) != turn:
                            row = {"tid": tid, "status": "superseded", "turnId": pinned[tid]}
                    rows.append(row)
                rows = [self.checked(row, markers) for row in rows]
                remaining = deadline - time.monotonic()
                if remaining <= 0 or any(row["status"] not in ("working", "starting") for row in rows):
                    return rows
                delay = min(0.2, remaining)
                if cancel is None:
                    time.sleep(delay)
                else:
                    cancel.wait(delay)
        finally:
            with self.lock:
                self.waiting -= 1

