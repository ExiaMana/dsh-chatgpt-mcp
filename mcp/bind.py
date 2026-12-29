#!/usr/bin/env python3
"""Keep one DSH session bound to one ChatGPT thread.

Several DSH sessions share a single ChatGPT window, so "the current thread" is a
global, last-opened-wins pointer.  A binding file pins the thread id each DSH
session is supposed to talk to, so a message can never drift into a neighbour's
conversation by accident.

    python bind.py list
    python bind.py new    <slug> --thread <id|prefix|title> [--note "..."]
    python bind.py check  <slug>
    python bind.py retarget <slug> --thread <...> --why "user asked to switch"
    python bind.py show   <slug>

Environment:
    CHATGPT_BIND_DIR   directory holding the binding files
                       (default: ~/.chatgpt/bindings)

Encoding policy:
    * binding files are always read as UTF-8 (BOM tolerated) and written as UTF-8;
    * the Windows console codepage is switched to UTF-8 before printing, and both
      stdout/stderr fall back to backslash escapes, so any locale (cp936, cp932,
      cp1252, UTF-8 ...) can print Chinese titles without a traceback.
"""
import argparse
import datetime
import json
import os
import re
import sys
import tempfile

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)

BIND_DIR = (os.environ.get("CHATGPT_BIND_DIR")
            or os.path.join(os.path.expanduser("~"), ".chatgpt", "bindings"))

_ILLEGAL = re.compile(r'[<>:"/\\|?*\x00-\x1f]+')    # path-hostile characters only
_LEGACY = re.compile(r"[^A-Za-z0-9._-]+")           # old ASCII-only slug mangling


def configure_stdio():
    """Make printing unable to fail because of the console's encoding."""
    if os.name == "nt":
        try:
            import ctypes
            ctypes.windll.kernel32.SetConsoleOutputCP(65001)
        except Exception:
            pass
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="backslashreplace")
        except Exception:
            pass


def _gui():
    import server
    return server._gui()


def _key(slug):
    """Filename stem for a slug: Unicode stays, path separators do not."""
    s = _ILLEGAL.sub("-", str(slug))
    s = re.sub(r"\s+", " ", s).strip().strip(".")
    return s or "binding"


def _path(slug):
    return os.path.join(BIND_DIR, _key(slug) + ".md")


def _legacy_path(slug):
    s = _LEGACY.sub("-", str(slug)).strip().strip(".")
    return os.path.join(BIND_DIR, s + ".md") if s else None


def _resolve(slug):
    """Prefer the current naming scheme, fall back to pre-Unicode filenames."""
    p = _path(slug)
    if os.path.isfile(p):
        return p
    old = _legacy_path(slug)
    if old and old != p and os.path.isfile(old):
        return old
    return p


def _read(slug):
    p = _resolve(slug)
    if not os.path.isfile(p):
        raise SystemExit("binding not found: %s (%s)" % (slug, p))
    with open(p, encoding="utf-8-sig", newline="") as f:
        txt = f.read()
    header = _head(txt)
    if header.get("slug") and header["slug"] != _one_line(slug):
        raise SystemExit("binding filename collision, choose a different slug")
    return p, header, txt


def _head(txt):
    """Parse the leading '---' block, tolerating BOM and CRLF."""
    lines = txt.splitlines()
    if not lines or lines[0].strip() != "---":
        return {}
    head = {}
    for line in lines[1:]:
        if line.strip() == "---":
            break
        if ":" in line:
            k, v = line.split(":", 1)
            head[k.strip()] = v.strip().strip('"').strip("'")
    return head


def _changelog(txt):
    """List items under the last '## ' heading (heading text may be anything)."""
    lines = txt.splitlines()
    idx = max((i for i, l in enumerate(lines) if l.startswith("## ")), default=-1)
    if idx < 0:
        return []
    return [l[2:].strip() for l in lines[idx + 1:] if l.startswith("- ")]


def _one_line(value):
    return " ".join(str("" if value is None else value).split())


def _write(slug, tid, title, project, note, changelog=(), *, create=False):
    os.makedirs(BIND_DIR, exist_ok=True)
    p = _path(slug)
    now = datetime.datetime.now().strftime("%Y-%m-%d %H:%M")
    out = ["---",
           "slug: %s" % _one_line(slug),
           "thread_id: %s" % _one_line(tid),
           "title: %s" % _one_line(title),
           "project: %s" % _one_line(project),
           "updated: %s" % now,
           "---",
           "",
           "# ChatGPT 会话绑定：%s" % _one_line(slug),
           "",
           "本文件由 `bind.py` 维护，一个 DSH 会话只跟踪这里写着的这一个 thread。",
           "给 ChatGPT 发消息时**必须**把 `thread_id` 原样传给 MCP 的 `thread` 参数；",
           "发完核对返回的 `tid` 是否等于 `thread_id`，不等就停下报告，不要重试。",
           "",
           "## 变更记录",
           ""]
    for c in changelog:
        out.append("- %s" % _one_line(c))
    out.append("- %s 绑定 %s（%s）%s" % (now, _one_line(tid), _one_line(title),
                                       ("；" + _one_line(note)) if note else ""))
    _atomic_write(p, "\n".join(out) + "\n", create=create)
    return p


def _atomic_write(path, text, *, create=False):
    """Write through a temp file so a crash never leaves a half-written binding."""
    d = os.path.dirname(path) or "."
    fd, tmp = tempfile.mkstemp(prefix=".bind-", suffix=".tmp", dir=d)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as f:
            f.write(text)
        if create and os.name == 'nt':
            os.rename(tmp, path)  # Windows refuses an existing destination
        elif create:
            os.link(tmp, path)  # atomic create-if-absent, never replace another new binding
        else:
            os.replace(tmp, path)
    finally:
        try:
            os.unlink(tmp)
        except FileNotFoundError:
            pass


def cmd_list(args):
    if not os.path.isdir(BIND_DIR):
        print("no bindings yet (%s)" % BIND_DIR)
        return
    names = sorted(n for n in os.listdir(BIND_DIR)
                   if n.endswith(".md") and not n.startswith(("_", ".")))
    if not names:
        print("no bindings yet (%s)" % BIND_DIR)
        return
    g = _gui()
    try:
        rows = [r for r in g.sections()["threads"] if r["visible"]]
        live = {g._tid_key(r["id"]): r for r in rows}
        for name in names:
            slug = name[:-3]
            try:
                _, head, _ = _read(slug)
            except SystemExit as exc:
                print("%-28s %s" % (slug, exc))
                continue
            tid = head.get("thread_id") or ""
            row = live.get(g._tid_key(tid)) if tid else None
            print("%-28s %s  %s  %s" % (slug, tid,
                                        ("live: " + (row.get("title") or "")[:28]) if row else "MISSING",
                                        head.get("updated") or ""))
    finally:
        g.close()


def cmd_new(args):
    existing = _resolve(args.slug)
    if os.path.isfile(existing):
        raise SystemExit("binding already exists: %s (use `retarget` to change it and keep history)" % existing)
    g = _gui()
    try:
        row = g.find_thread_strict(args.thread)
        tid = row.get("id") or ""
        title = row.get("title") or ""
        p = _write(args.slug, tid, title, args.project, args.note, create=True)
        print(json.dumps({"binding": p, "thread_id": tid, "title": title}, ensure_ascii=False))
    finally:
        g.close()


def cmd_retarget(args):
    _, head, txt = _read(args.slug)
    g = _gui()
    try:
        row = g.find_thread_strict(args.thread)
        tid = row.get("id") or ""
        title = row.get("title") or ""
        p = _write(args.slug, tid, title, args.project or head.get("project"),
                   args.why, _changelog(txt))
        print(json.dumps({"binding": p, "thread_id": tid, "title": title}, ensure_ascii=False))
    finally:
        g.close()


def cmd_check(args):
    _, head, _ = _read(args.slug)
    tid = head.get("thread_id") or ""
    if not tid:
        raise SystemExit("binding has no thread_id: %s" % args.slug)
    g = _gui()
    try:
        rows = [r for r in g.sections()["threads"] if r["visible"]]
        k = g._tid_key(tid)
        live = next((r for r in rows if g._tid_key(r["id"]) == k), None)
        st = g.state()
        out = {"slug": args.slug, "thread_id": tid,
               "title": head.get("title"), "exists": bool(live),
               "live_title": (live or {}).get("title"),
               "currently_open": g._tid_key(st.get("tid")) == k,
               "open_thread": st.get("tid"), "open_title": st.get("title"),
               "generating": bool(st.get("stop"))}
        print(json.dumps(out, ensure_ascii=False))
        if not live:
            raise SystemExit(2)
    finally:
        g.close()


def cmd_show(args):
    _, _, txt = _read(args.slug)
    print(txt)


def main():
    ap = argparse.ArgumentParser()
    sub = ap.add_subparsers(dest="cmd", required=True)

    s = sub.add_parser("list"); s.set_defaults(fn=cmd_list)

    s = sub.add_parser("new"); s.add_argument("slug"); s.add_argument("--thread", required=True)
    s.add_argument("--project"); s.add_argument("--note"); s.set_defaults(fn=cmd_new)

    s = sub.add_parser("retarget"); s.add_argument("slug"); s.add_argument("--thread", required=True)
    s.add_argument("--project"); s.add_argument("--why", required=True); s.set_defaults(fn=cmd_retarget)

    s = sub.add_parser("check"); s.add_argument("slug"); s.set_defaults(fn=cmd_check)

    s = sub.add_parser("show"); s.add_argument("slug"); s.set_defaults(fn=cmd_show)

    args = ap.parse_args()
    args.fn(args)


if __name__ == "__main__":
    configure_stdio()
    try:
        main()
    except BrokenPipeError:
        os._exit(0)
    except KeyboardInterrupt:
        os._exit(130)
