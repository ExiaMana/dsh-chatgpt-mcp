"""Resolve only desktop projects by stable sidebar ID and verified local paths."""
from contextlib import closing
import json
import os
from pathlib import Path
import sqlite3
import time
import uuid

import chat_follow

_SETUP = Path(__file__).with_name("project_setup.js").read_text(encoding="utf-8")


def _settings(home, *keys):
    """Read only the requested settings. Some desktop versions used the JSON file."""
    db = home / ".codex-global-state.sqlite"
    if db.is_file():
        try:
            with closing(sqlite3.connect(db.as_uri() + "?mode=ro", uri=True, timeout=.35)) as conn:
                marks = ",".join("?" for _ in keys)
                rows = conn.execute(
                    f"SELECT key, value FROM settings WHERE scope='global' AND key IN ({marks})", keys)
                result = {k: json.loads(v) for k, v in rows}
                if "local-projects" in keys:
                    result.setdefault("local-projects", {})
                return result
        except (OSError, sqlite3.Error, ValueError, TypeError):
            # Never replace an unreadable live store with a possibly stale backup.
            return {}
    try:
        source = json.loads((home / ".codex-global-state.json").read_text(encoding="utf-8-sig"))
        return {k: source[k] for k in keys if k in source}
    except (OSError, ValueError, TypeError):
        return {}


def _path(value):
    if not isinstance(value, str) or not value.strip() or "\0" in value:
        return None
    if os.name == "nt":
        value = value.replace("/", "\\")
        if value.lower().startswith("\\\\?\\unc\\"):
            value = "\\\\" + value[8:]
        else:
            value = value.removeprefix("\\\\?\\")
    return os.path.normpath(value) if Path(value).is_absolute() else None


def _identity(value):
    path = _path(value)
    if not path:
        return None
    try:
        resolved = os.path.realpath(path, strict=True)
        return os.path.normcase(resolved) if os.path.isdir(resolved) else None
    except (OSError, ValueError):
        return None


def catalog(rows, home=None):
    """Never join the app-server and GUI by display name or infer roots from thread titles."""
    home = home or chat_follow.ROOT
    projects = _settings(home, "local-projects").get("local-projects")
    projects = projects if isinstance(projects, dict) else {}
    result = []
    for row in rows:
        pid, label = row.get("id"), row.get("label")
        if not pid or not label or row.get("destination") not in (None, "", "local"):
            continue
        record = projects.get(pid)
        roots = []
        incomplete = False
        if isinstance(record, dict) and record.get("id", pid) == pid:
            paths = record.get("rootPaths")
            if isinstance(paths, list):
                parsed = [_path(p) for p in paths]
                incomplete = None in parsed
                roots = list(dict.fromkeys(p for p in parsed if p))
        entry = {"id": pid, "label": label, "roots": roots}
        if incomplete:
            entry["incompleteRoots"] = True
        result.append(entry)
    return result


def resolve(projects, project=None, workspace=None):
    """Explicit project ID/name/path wins. An implicit destination must match a real directory."""
    def blocked(reason, message, choices=None):
        return dict(matched=False, needsWorkspace=True, reason=reason, message=message,
                    workspacePath=workspace, choices=projects if choices is None else choices)

    if project is not None and not isinstance(project, str):
        return blocked("invalid_project", "请传项目名称、完整路径或侧栏 ID。")
    explicit = isinstance(project, str) and bool(project.strip())
    path_specified = False
    if explicit:
        target = project.strip()
        matches = [p for p in projects if p["id"] == target]
        if not matches and not _path(target):
            matches = [p for p in projects if p["label"].casefold() == target.casefold()]
        if not matches and _path(target):
            path_specified = True
            workspace = target
            ident = _identity(target)
            matches = [p for p in projects if ident and any(_identity(r) == ident for r in p["roots"])]
        if not matches:
            return blocked("project_not_found", "未找到指定的 ChatGPT 本地工作区，请核对名称、完整路径或侧栏 ID。")
    else:
        if not workspace:
            return blocked("missing_workspace", "未取得 DSH 会话目录。请传当前会话的绝对路径 workspacePath，或让用户指定项目。")
        ident = _identity(workspace)
        if not ident:
            return blocked("invalid_workspace", "DSH 工作目录不是可访问的本机绝对路径，请确认目标文件夹。")
        matches = [p for p in projects if any(_identity(root) == ident for root in p["roots"])]
        if not matches:
            return blocked("no_match", "ChatGPT 没有能确认与 DSH 同目录的工作区，请选择工作区或先添加该文件夹。")
    if len(matches) != 1:
        return blocked("ambiguous", "多个工作区匹配，请用用户选定的侧栏项目 ID 区分。", matches)
    chosen, = matches
    if not explicit or path_specified:
        if chosen.get("incompleteRoots") or len(chosen["roots"]) != 1:
            return blocked("multiple_roots", "无法确认唯一根目录，请确认要使用此项目。", matches)
    return dict(matched=True, project=chosen["label"], projectId=chosen["id"],
                roots=chosen["roots"], workspacePath=workspace,
                pathSpecified=path_specified,
                match="explicit" if explicit else "same_folder")


def landing(tid, route, home=None):
    """Check a newly submitted thread without ever opening another chat or resending."""
    home = home or chat_follow.ROOT
    assignments = _settings(home, "thread-project-assignments").get("thread-project-assignments")
    item = assignments.get(tid) if isinstance(assignments, dict) else None
    if not isinstance(item, dict) or not item.get("projectId"):
        return "pending"
    if item.get("projectKind", "local") != "local" or item["projectId"] != route["projectId"]:
        return "mismatch"
    if route.get("match") == "same_folder" or route.get("pathSpecified"):
        try:
            stores = sorted(home.glob("state_[0-9]*.sqlite"), key=lambda p: p.stat().st_mtime, reverse=True)
            for db in stores:
                with closing(sqlite3.connect(db.as_uri() + "?mode=ro", uri=True, timeout=.25)) as conn:
                    row = conn.execute("SELECT cwd FROM threads WHERE id=? AND archived=0", (tid,)).fetchone()
                if row:
                    expected = _identity(route["workspacePath"])
                    return "confirmed" if expected and _identity(row[0]) == expected else "mismatch"
            return "pending"
        except (OSError, sqlite3.Error, ValueError):
            return "pending"
    return "confirmed"


def _setup(gui, workspace, name, cancelled, *, commit):
    """Drop the existing folder into a blank local project and verify its full tooltip."""
    folder = Path(workspace).name
    ticket = dict(token=uuid.uuid4().hex, folder=folder, name=name)

    def step(mode, timeout=0):
        deadline = time.monotonic() + timeout
        js = _SETUP + "(" + json.dumps(dict(ticket, mode=mode)) + ")"
        while True:
            if mode not in ("cancel", "release") and cancelled():
                raise RuntimeError("已取消添加工作区。")
            result = gui.cdp.js(js)
            if result.get("error"):
                raise RuntimeError(result["error"])
            if not result.get("wait"):
                return result
            if time.monotonic() >= deadline:
                raise RuntimeError("无法确认本机创建项目窗口或源目录，请检查 ChatGPT 提示。")
            time.sleep(.1)

    submitted = False
    step("open")
    try:
        point = step("target", 3)
        for event in ("dragEnter", "dragOver", "drop"):
            if cancelled() or step("target", .35) != point:
                raise RuntimeError("放置目录前项目窗口已变化，已停止。")
            gui.cdp.call("Input.dispatchDragEvent", type=event, **point,
                         data={"items": [], "files": [workspace], "dragOperationsMask": 1})
            time.sleep(.08)
        point = step("prepare", 3)
        gui.cdp.call("Input.dispatchMouseEvent", type="mouseMoved", **point)
        actual = step("inspect", 3)["path"]
        expected = _identity(workspace)
        if not expected or _identity(actual) != expected:
            raise RuntimeError("项目窗口回读的路径与 DSH 文件夹不符。")
        if commit:
            step("commit")
            submitted = True
        return actual
    finally:
        # A dialog replaced by a user or a trust prompt cannot be cancelled.
        # Release our renderer-side ticket independently in that case.
        for cleanup in (("release",) if submitted else ("cancel", "release")):
            try:
                step(cleanup)
            except (OSError, RuntimeError):
                pass


def _new_name(records, workspace):
    folder = Path(workspace)
    if not folder.name:
        raise RuntimeError("无法根据磁盘根目录生成项目名，请指定项目。")
    names = {str(p.get("name", "")).casefold() for p in records.values() if isinstance(p, dict)}
    name = folder.name
    if name.casefold() in names:
        base = name + " (" + (folder.parent.name or folder.drive) + ")"
        name, index = base, 2
        while name.casefold() in names:
            name, index = base + " " + str(index), index + 1
    return name


def _add(gui, workspace, cancelled):
    # Check the entire store, including projects hidden by sidebar filters.
    records = _settings(chat_follow.ROOT, "local-projects").get("local-projects")
    if not isinstance(records, dict) or any(
            row.get("destination") in (None, "", "local") and row.get("id") not in records
            for row in gui.sections()["projects"]):
        raise RuntimeError("无法读取本机项目登记信息，已避免重复添加。")
    ident = _identity(workspace)
    if not ident:
        raise RuntimeError("文件夹已不可访问。")
    for pid, record in records.items():
        if (not isinstance(record, dict) or record.get("id", pid) != pid
                or not isinstance(record.get("rootPaths"), list)):
            raise RuntimeError("本机项目记录不完整，请先核对。")
        # An unrelated legacy relative root has no trustworthy base. Never
        # resolve it against server cwd, but still check its absolute siblings.
        # catalog/resolve keep the incompleteRoots guard for a matched project.
        if any(_identity(p) == ident for p in record["rootPaths"]):
            raise RuntimeError("同目录项目已登记但未在侧栏中唯一显示，请检查项目筛选或折叠状态。")
    folder = os.path.realpath(_path(workspace), strict=True)
    name = _new_name(records, folder)
    _setup(gui, folder, name, cancelled, commit=True)
    deadline = time.monotonic() + 7
    while time.monotonic() < deadline and not cancelled():
        time.sleep(.2)
        projects = catalog(gui.sections()["projects"])
        result = resolve(projects, workspace=workspace)
        if result["matched"]:
            return dict(result, added=True)
        if result["reason"] != "no_match":
            return result
    raise RuntimeError("已尝试添加，尚未确认侧栏和根目录。请检查 ChatGPT 是否还有待确认的窗口，勿重复创建。")


def route(gui, args, *, create=False, cancelled=lambda: False):
    """Caller holds the window queue throughout creation and new-chat selection."""
    projects = catalog(gui.sections()["projects"])
    result = resolve(projects, args.get("project"), args.get("workspacePath"))
    if result.get("reason") == "no_match":
        if create and args.get("autoAdd", True) is True:
            try:
                return _add(gui, args["workspacePath"], cancelled)
            except (OSError, RuntimeError, ValueError) as exc:
                if cancelled():
                    raise
                try:
                    refreshed = catalog(gui.sections()["projects"])
                    if refreshed:
                        result["choices"] = refreshed
                    again = resolve(refreshed, workspace=args.get("workspacePath"))
                    if again.get("matched"):
                        # The matching row may have appeared while a dialog was
                        # blocked. Never turn a failed action into a send.
                        result["choices"] = [p for p in refreshed if p["id"] == again["projectId"]]
                except (OSError, RuntimeError, ValueError):
                    pass
                result.update(reason="add_failed", message=str(exc), wouldAdd=False)
        else:
            result.update(wouldAdd=args.get("autoAdd", True) is True)
    return result
