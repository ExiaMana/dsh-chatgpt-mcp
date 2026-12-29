
"""chatgui.py - drive the local ChatGPT desktop app (Codex) through its own GUI over CDP.

Why: the app-server path leaves the desktop UI stale until restart; driving the real UI
keeps the window in sync. Everything here talks to the renderer via the Chrome
DevTools Protocol on a local port.

Usage (see --help for all flags):
    python chatgui.py app                 # is the app reachable over CDP?
    python chatgui.py --restart app       # relaunch the app WITH the debug port
    python chatgui.py list                # projects / sections + threads
    python chatgui.py open "Example thread"  # open a thread by title substring or id
    python chatgui.py new --project MyProject [--model "GPT-6.1 Terra"] [--effort low]
    python chatgui.py new --project MyProject --text "..." --json      # create + send in one go
    python chatgui.py send "..." [--thread T] [--model M] [--effort E] [--progress] [--json]
    python chatgui.py set --model "GPT-6.2 Sol" --effort high
    python chatgui.py watch [--timeout 900]
    python chatgui.py transcript [--limit 5] [--json]
    python chatgui.py state
"""
from __future__ import annotations

import argparse
import difflib
import functools
import json
import os
import re
import subprocess
import sys
import threading
import time
import http.client
from urllib.parse import urlsplit
from pathlib import Path
from typing import Any, Dict, List, Optional

try:
    import websocket  # websocket-client
except ImportError:  # pragma: no cover
    sys.exit("need websocket-client: pip install websocket-client")

ARTIFACT_TEXT_LIMIT = 8000
PATH_RE = re.compile(r"""(?:[A-Za-z]:\\[^\n"'<>|*?]+?|(?:\.{1,2}/|/)[^\s"'<>|*?]+?)\.(?:ps1|py|js|mjs|ts|tsx|json|jsonl|md|txt|csv|tsv|log|xlsx|docx|pptx|pdf|png|jpe?g|svg|zip|html|ya?ml|toml|ini|sql|sh|bat|cmd)\b""", re.I)

DEFAULT_PORT = 9222
APP_EXE = "ChatGPT.exe"

# The desktop app has ONE composer shared by every thread, so two callers that
# type / click at the same time would interleave their keystrokes. Every short
# UI mutation takes this re-entrant lock; long polls (waiting for a reply) run
# outside it so a second thread can still be driven while the first generates.
UI_LOCK = threading.RLock()

EFFORT_LABELS = {"low": "轻度", "medium": "中", "high": "高", "xhigh": "极高",
                 "max": "Max", "ultra": "Ultra", "persistent": "持续"}
EFFORT_ALIASES = {label.lower(): key for key, label in EFFORT_LABELS.items()}
EFFORT_ALIASES.update({"轻": "low", "低": "low", "light": "low", "中等": "medium",
                       "标准": "medium", "超高": "xhigh", "極高": "xhigh", "extrahigh": "xhigh",
                       "最大": "max", "持续模式": "persistent", "持續": "persistent", "輕度": "low"})


def normalize_effort(value):
    key = re.sub(r"[\s_-]+", "", value.casefold())
    return EFFORT_ALIASES.get(key, key)


def model_key(name):
    return re.sub(r"[\s_-]+", "-", (name or "").strip().casefold())


@functools.lru_cache(maxsize=2)
def _read_catalog(path, modified):
    models = json.loads(path.read_bytes())["models"]
    return {m["slug"]: [v["effort"] for v in m["supported_reasoning_levels"]]
            for m in models if m.get("visibility") == "list" and m.get("supported_reasoning_levels")}


def effort_catalog():
    path = Path(os.environ.get("CODEX_HOME", Path.home() / ".codex")) / "models_cache.json"
    try:
        return _read_catalog(path, path.stat().st_mtime_ns)
    except (OSError, ValueError, KeyError, TypeError):
        return {}


def validate_effort(model, value):
    target = normalize_effort(value)
    catalog = effort_catalog()
    levels = catalog.get(model_key(model))
    if not levels:
        raise ValueError(
            f"无法确认模型 {model!r} 的可用推理档位（models_cache.json 缺失或没有这个模型），已中止。")
    if not target or target not in levels:
        raise ValueError(f"{model or '当前模型'} 不支持推理档位 {value!r}，可选 {levels}")
    return target


def _ui_locked(fn):
    @functools.wraps(fn)
    def wrapper(*a, **kw):
        with UI_LOCK:
            return fn(*a, **kw)
    return wrapper


# --------------------------------------------------------------------------- CDP
def _desktop_url(url):
    """Only accept a packaged desktop shell, never a browser tab or substring."""
    u = urlsplit(url)
    if u.scheme == "file" and not u.netloc:
        return bool(re.search(r"/resources/app\.asar/(?:webview/)?index\.html$", u.path, re.I))
    return (u.scheme in {"app", "codex", "chatgpt"} and
            u.netloc.lower() in {"-", "localhost", "codex", "chatgpt"} and
            u.path in {"/index.html", "/webview/index.html"})


def _desktop_target(targets, port):
    candidates = []
    for target in targets:
        if not isinstance(target, dict) or target.get("type") != "page":
            continue
        try:
            if not _desktop_url(target.get("url") or ""):
                continue
            ws = urlsplit(target.get("webSocketDebuggerUrl") or "")
            target_id = target.get("id")
            if (not isinstance(target_id, str) or not re.fullmatch(r"[a-zA-Z0-9_-]+", target_id)
                    or ws.scheme != "ws" or ws.netloc.lower() not in {f"localhost:{port}", f"127.0.0.1:{port}"}
                    or ws.path != "/devtools/page/" + target_id or ws.query or ws.fragment):
                continue
        except (ValueError, TypeError, AttributeError):
            continue
        candidates.append(target)
    if len(candidates) != 1:
        raise RuntimeError(f"expected one ChatGPT desktop CDP target on port {port}, found {len(candidates)}")
    return candidates[0]


def _discover(port, timeout=5):
    # Use a direct loopback connection. Do not follow redirects or proxy settings.
    if type(port) is not int or not 1 <= port <= 65535:
        raise ValueError("invalid CDP port")
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=timeout)
    try:
        conn.request("GET", "/json/list")
        response = conn.getresponse()
        if response.status != 200:
            raise RuntimeError("CDP target list unavailable")
        targets = json.loads(response.read(2**20))
        if not isinstance(targets, list):
            raise RuntimeError("invalid CDP target list")
        return _desktop_target(targets, port)
    finally:
        conn.close()


class CDP:
    def __init__(self, port: int = DEFAULT_PORT, timeout: float = 30.0):
        self.port = port
        self.msg_id = 0
        self.target = _discover(port)
        endpoint = f"ws://127.0.0.1:{port}/devtools/page/{self.target['id']}"
        self.ws = websocket.create_connection(endpoint, timeout=timeout, redirect_limit=0,
                                              http_no_proxy=["127.0.0.1"])
        self._init_deadline = time.monotonic() + min(10.0, timeout)
        try:
            self.call("Runtime.enable")
            self.call("Page.enable")
            self._wait_for_shell()
            self._init_deadline = None
            self.ws.settimeout(timeout)
        except Exception:
            self.close()
            raise

    def _wait_for_shell(self):
        # /json/list can expose the packaged renderer before React mounts.
        # Only poll a recognized page on this exact target, never navigate.
        while True:
            shell = self.js("""({url:location.href, app:!!document.querySelector(
              '[data-app-action-sidebar-thread-id],[data-app-action-sidebar-project-row],'
              + '[data-composer-navigation-target],[data-app-shell-active-page],'
              + '[data-selected-reasoning-effort],[data-app-action-sidebar-section-heading]')})""")
            if (not isinstance(shell, dict) or not _desktop_url(shell.get("url") or "")
                    or urlsplit(shell["url"])[:3] != urlsplit(self.target["url"])[:3]):
                raise RuntimeError("unrecognized ChatGPT desktop shell")
            if shell.get("app") is True:
                return
            remaining = self._init_deadline - time.monotonic()
            if remaining <= 0:
                raise RuntimeError("ChatGPT desktop shell did not become ready in time")
            time.sleep(min(.15, remaining))

    def _limit_init_io(self):
        if self._init_deadline is not None:
            remaining = self._init_deadline - time.monotonic()
            if remaining <= 0:
                raise RuntimeError("ChatGPT desktop shell initialization timed out")
            self.ws.settimeout(remaining)

    # -- low level
    def call(self, method: str, **params: Any) -> Dict[str, Any]:
        self.msg_id += 1
        mid = self.msg_id
        self._limit_init_io()
        self.ws.send(json.dumps({"id": mid, "method": method, "params": params}))
        while True:
            self._limit_init_io()
            msg = json.loads(self.ws.recv())
            if msg.get("id") == mid:
                if "error" in msg:
                    raise RuntimeError(f"{method}: {msg['error']}")
                return msg.get("result", {})

    def js(self, expression: str, await_promise: bool = False) -> Any:
        r = self.call("Runtime.evaluate", expression=expression, returnByValue=True,
                      awaitPromise=await_promise, userGesture=True)
        if "exceptionDetails" in r:
            d = r["exceptionDetails"]
            desc = (d.get("exception") or {}).get("description") or d.get("text")
            raise RuntimeError(f"JS error: {desc}")
        return r["result"].get("value")

    def json(self, expression: str) -> Any:
        v = self.js(expression)
        return json.loads(v) if isinstance(v, str) else v

    # -- input
    def click(self, x: float, y: float) -> None:
        self.call("Input.dispatchMouseEvent", type="mouseMoved", x=x, y=y, button="none")
        for t in ("mousePressed", "mouseReleased"):
            self.call("Input.dispatchMouseEvent", type=t, x=x, y=y, button="left", clickCount=1)

    def type_text(self, text: str) -> None:
        self.call("Input.insertText", text=text)

    def key(self, key: str, code: Optional[str] = None, keycode: Optional[int] = None,
            modifiers: int = 0) -> None:
        code = code or key
        kc = keycode if keycode is not None else {"Enter": 13, "Escape": 27, "a": 65,
                                                  "Backspace": 8}.get(key, 0)
        base = dict(key=key, code=code, windowsVirtualKeyCode=kc, nativeVirtualKeyCode=kc,
                    modifiers=modifiers)
        self.call("Input.dispatchKeyEvent", type="rawKeyDown", **base)
        self.call("Input.dispatchKeyEvent", type="keyUp", **base)

    def close(self) -> None:
        try:
            self.ws.close()
        except Exception:
            pass


# ------------------------------------------------------------------ DOM plumbing
JS_SECTIONS = r"""(() => {
  const R = e => e.getBoundingClientRect();
  const heads = [...document.querySelectorAll('[data-app-action-sidebar-section-heading]')]
    .map(e => {
      const proj = e.querySelector('[data-app-action-sidebar-project-label]');
      const label = proj ? proj.getAttribute('data-app-action-sidebar-project-label')
                         : ((e.innerText || '').trim().split('\n')[0] || '').trim();
      return {y: Math.round(R(e).top), label, project: !!proj};
    })
    .filter(h => h.y > 0)
    .sort((a, b) => a.y - b.y);
  const rows = [...document.querySelectorAll('[data-app-action-sidebar-thread-row]')]
    .map(e => {
      const r = R(e);
      return {
        id: e.getAttribute('data-app-action-sidebar-thread-id') || '',
        title: e.getAttribute('data-app-action-sidebar-thread-title') || '',
        kind: e.getAttribute('data-app-action-sidebar-thread-kind') || '',
        selected: e.getAttribute('data-app-action-sidebar-thread-selected') === 'true',
        x: Math.round(r.left + r.width / 2), y: Math.round(r.top + r.height / 2),
        top: Math.round(r.top), visible: r.height > 0 && r.top > 0
      };
    });
  const sectionOf = (top) => {
    let cur = null;
    for (const h of heads) if (h.y <= top) cur = h;
    return cur ? {label: cur.label, project: cur.project} : null;
  };
  for (const r of rows) {
    const s = sectionOf(r.top);
    r.section = s ? s.label : null;
    r.inProject = !!(s && s.project);
  }
  const projs = [...document.querySelectorAll('[data-app-action-sidebar-project-row]')]
    .map(e => {
      const r = R(e);
      return {id: e.getAttribute('data-app-action-sidebar-project-id') || '',
              label: e.getAttribute('data-app-action-sidebar-project-label') || '',
              destination: e.getAttribute('data-sidebar-project-destination') || '',
              collapsed: e.getAttribute('data-app-action-sidebar-project-collapsed') === 'true',
              x: Math.round(r.left + r.width / 2), y: Math.round(r.top + r.height / 2)};
    });
  return JSON.stringify({sections: heads, threads: rows, projects: projs});
})()"""


_QUESTION_CARD = Path(__file__).with_name("question_card.js").read_text(encoding="utf-8")
_INDICATOR_SCRIPT = r"""(() => {
  const rows = [...document.querySelectorAll('[data-app-action-sidebar-thread-id]')];
  const out = {};
  for (const r of rows) {
    const id = (r.getAttribute('data-app-action-sidebar-thread-id') || '').replace(/^local:/, '');
    if (!id) continue;
    const row = out[id] ||= {title: null, indicator: null, selected: false};
    row.title ||= r.getAttribute('data-app-action-sidebar-thread-title');
    row.selected ||= r.getAttribute('data-app-action-sidebar-thread-selected') === 'true';
    const badge = r.getAttribute('data-sidebar-indicator');
    if (badge && (!row.indicator || badge === 'approval' ||
                  (badge === 'input' && row.indicator !== 'approval'))) row.indicator = badge;
  }
  const visibleCard = [...document.querySelectorAll('[data-codex-approval-surface]')]
    .some(e => !e.closest('[data-app-shell-active-page="false"],[inert],[hidden]') &&
               e.getBoundingClientRect().height > 4 && e.getBoundingClientRect().width > 4);
  if (visibleCard) {
    const selected = Object.values(out).filter(row => row.selected);
    if (selected.length === 1 && selected[0].indicator !== 'input') selected[0].indicator = 'approval';
  }
  return JSON.stringify(QUESTION_READER(out, QUESTION_ACTION));
})()""".replace("QUESTION_READER", _QUESTION_CARD)

JS_INDICATORS = _INDICATOR_SCRIPT.replace("QUESTION_ACTION", "null")

# Shared by the state reader and the action scripts. Prefer accessible names,
# ignore hidden copies, and avoid choosing between multiple matching controls.
JS_UI = r"""
  const shown = el => {
    const r = el.getBoundingClientRect();
    return r.width > 4 && r.height > 4 &&
      !el.closest('[data-app-shell-active-page="false"],[hidden],[inert],[aria-hidden="true"]') &&
      (typeof getComputedStyle !== 'function' || getComputedStyle(el).visibility === 'visible');
  };
  const uiName = el => (el.getAttribute('aria-label') || el.getAttribute('title') ||
    el.innerText || '').trim().replace(/\s+/g,' ');
  const only = arr => arr.length === 1 ? arr[0] : null;
  const actionable = el => shown(el) && !el.disabled && el.getAttribute('aria-disabled') !== 'true';
  const stopButton = el => /^(?:停止(?:生成(?:回复|回答)?|回复|回覆|回答|响应|回應|工作|任务|任務)?|stop(?: generating(?: response)?| response| generation| turn| task| working| streaming)?)(?:\s*\([^)]*\))?$/i
    .test((el.getAttribute('aria-label') || '').trim()) && actionable(el);
  const moreButton = el => actionable(el) &&
    /^(?:更多(?:操作|选项|選項)?|more(?: actions| options| message actions)?)$/i.test(uiName(el));
  const selectedId = () => only([...new Set([...document.querySelectorAll('[data-app-action-sidebar-thread-selected="true"]')]
    .map(el => (el.getAttribute('data-app-action-sidebar-thread-id') || '').replace(/^local:/,'')).filter(Boolean))]);
  const newLabel = /^(?:(?:(?:开始|開始|创建|建立)?新|新建)(?:聊天|对话|對話)|(?:(?:start|create) (?:a )?)?new (?:chat|thread|conversation))(?:\s*\([^)]*\))?$/i;
"""

JS_NEW_CHAT = "(() => {" + JS_UI + r"""
  return only([...document.querySelectorAll('button,[role="button"]')].filter(el =>
    actionable(el) && !el.closest('[data-app-action-sidebar-project-row],[data-app-action-sidebar-thread-row],[data-app-action-sidebar-thread-id],[data-turn-key]') &&
    !el.hasAttribute('aria-haspopup') && newLabel.test(uiName(el))));
})()"""

JS_CLICK_STOP = "(() => {" + JS_UI + r"""
  if (selectedId() !== EXPECTED_THREAD) return null;
  const b = only([...document.querySelectorAll('button')].filter(stopButton));
  if (!b) return null;
  const r = b.getBoundingClientRect();
  const o = {bubbles: true, cancelable: true, clientX: r.left + r.width / 2,
             clientY: r.top + r.height / 2, button: 0, pointerId: 1, isPrimary: true};
  b.dispatchEvent(new PointerEvent('pointerdown', Object.assign({pointerType: 'mouse'}, o)));
  b.dispatchEvent(new MouseEvent('mousedown', o));
  b.dispatchEvent(new PointerEvent('pointerup', Object.assign({pointerType: 'mouse'}, o)));
  b.dispatchEvent(new MouseEvent('mouseup', o));
  b.dispatchEvent(new MouseEvent('click', o));
  return 'clicked';
})()"""

# hover the assistant message of turn N (1-based, negative counts from the end)
# and report the centre of its "more actions" button
JS_BRANCH_HOVER = "(() => {" + JS_UI + r"""
  const R = e => e.getBoundingClientRect();
  const sel = document.querySelector('[data-app-action-sidebar-thread-selected="true"]');
  const raw = sel ? (sel.getAttribute('data-app-action-sidebar-thread-id') || '') : '';
  const tid = raw.indexOf('local:') === 0 ? raw.slice(6) : raw;
  const all = [...document.querySelectorAll('[data-turn-key]')];
  const mine = all.filter(t => {
    const e = t.querySelector('[data-response-update-thread]');
    return e && shown(t) && (e.getAttribute('data-response-update-thread') || '').replace(/^local:/,'') === tid;
  });
  if (!mine.length) return JSON.stringify({error: 'no turns'});
  let idx = TURN_INDEX;
  if (idx < 0) idx = mine.length + idx;
  if (idx < 0 || idx >= mine.length) return JSON.stringify({error: 'turn out of range', turns: mine.length});
  const t = mine[idx];
  t.scrollIntoView({block: 'center'});
  const asst = [...t.querySelectorAll('[data-markdown-text-style="assistant-message"]')];
  const host = asst.length ? asst[asst.length - 1] : t;
  const hr = host.getBoundingClientRect();
  const o = {bubbles: true, clientX: hr.left + 30, clientY: hr.top + 10};
  host.dispatchEvent(new PointerEvent('pointerover', Object.assign({pointerType: 'mouse'}, o)));
  host.dispatchEvent(new MouseEvent('mouseover', o));
  host.dispatchEvent(new PointerEvent('pointermove', Object.assign({pointerType: 'mouse'}, o)));
  host.dispatchEvent(new MouseEvent('mousemove', o));
  const more = only([...t.querySelectorAll('button,[role="button"]')].filter(moreButton));
  if (!more) return JSON.stringify({error: 'no more-actions button', turns: mine.length});
  const r = more.getBoundingClientRect();
  return JSON.stringify({turns: mine.length, index: idx, x: Math.round(r.left + r.width / 2),
                         y: Math.round(r.top + r.height / 2),
                         key:t.getAttribute('data-turn-key'), tid,
                         user: (t.innerText || '').replace(/\s+/g, ' ').trim().slice(0, 60)});
})()"""

JS_BRANCH_CLICK = "(() => {" + JS_UI + r"""
  if (selectedId() !== EXPECTED_THREAD) return JSON.stringify({error:'thread changed'});
  const items = [...document.querySelectorAll('[role="menuitem"]')]
    .filter(actionable);
  const it = only(items.filter(e =>
    /^(?:在新(?:聊天|对话|對話)中(?:创建|建立)分支|分支到新(?:对话|對話|聊天)|(?:branch (?:in(?:to)?|to)|create (?:a )?branch in) (?:a )?new (?:chat|thread|conversation))(?:…|\.{3})?$/i.test(uiName(e))));
  if (!it) return JSON.stringify({error: 'branch item not found',
                                  items: items.map(e => (e.innerText || '').trim().slice(0, 20))});
  const r = it.getBoundingClientRect();
  const o = {bubbles: true, cancelable: true, clientX: r.left + r.width / 2,
             clientY: r.top + r.height / 2, button: 0, pointerId: 1, isPrimary: true};
  it.dispatchEvent(new PointerEvent('pointerdown', Object.assign({pointerType: 'mouse'}, o)));
  it.dispatchEvent(new MouseEvent('mousedown', o));
  it.dispatchEvent(new PointerEvent('pointerup', Object.assign({pointerType: 'mouse'}, o)));
  it.dispatchEvent(new MouseEvent('mouseup', o));
  it.dispatchEvent(new MouseEvent('click', o));
  return JSON.stringify({clicked: (it.innerText || '').trim().slice(0, 30)});
})()"""

JS_TURNS = r"""(() => {
  const R = e => e.getBoundingClientRect();
  const sel = document.querySelector('[data-app-action-sidebar-thread-selected="true"]');
  const tid = sel ? (sel.getAttribute('data-app-action-sidebar-thread-id') || '').replace(/^local:/, '') : null;
  const all = [...document.querySelectorAll('[data-turn-key]')];
  const turns = all.filter(t => {
    const r = R(t);
    if (r.height < 4 || r.width < 100) return false;      // stale thread keeps collapsed copies in the DOM
    const th = t.querySelector('[data-response-update-thread]');
    const id = th ? th.getAttribute('data-response-update-thread') : null;
    return !id || !tid || id === tid;
  });
  return JSON.stringify({tid, turns});
})()"""

JS_COMPOSER = "(() => {" + JS_UI + r"""
  return only([...document.querySelectorAll('[contenteditable="true"][role="textbox"]')]
    .filter(x => { const r = x.getBoundingClientRect(); return shown(x) && r.width > 120 && r.height > 12; }));
})()"""

JS_READ_DRAFT = r"""(e => {
  if (!e) return {real: '', ghost: '', hasGhost: false, focused:false, missing:true};
  // Codex shows an auto-generated suggestion ("灰字草稿", Tab to accept) as a
  // ProseMirror widget: <span data-cumberbatch inert aria-hidden="true"
  // contenteditable="false"> inside the empty paragraph. It is NOT user input
  // and must never be treated as a draft, nor typed over blindly.
  const ghosts = [...e.querySelectorAll('[data-cumberbatch]')];
  const ghost = ghosts.map(g => (g.innerText || g.textContent || '').trim()).join('\n').trim();
  let real = '';
  if (e.children?.length && [...e.children].every(p => p.tagName === 'P')) {
    // innerText on a group of <p> elements introduces paragraph margins as
    // extra line breaks. Read each ProseMirror paragraph exactly once.
    real = [...e.children].map(p => {
      if (!p.querySelector('[data-cumberbatch]')) return (p.innerText || '').replace(/\n$/, '');
      const clone = p.cloneNode(true);
      clone.querySelectorAll('[data-cumberbatch]').forEach(n => n.remove());
      clone.querySelectorAll('br').forEach(n => n.replaceWith('\n'));
      return (clone.textContent || '').replace(/\n$/, '');
    }).join('\n');
  } else if (ghosts.length) {
    const c = e.cloneNode(true);
    c.querySelectorAll('[data-cumberbatch]').forEach(n => n.remove());
    real = c.innerText || c.textContent || '';
  } else {
    real = e.innerText || '';
  }
  return {real, ghost, hasGhost: ghosts.length > 0, focused: document.activeElement === e};
})"""

JS_DRAFT = "JSON.stringify(" + JS_READ_DRAFT + "(" + JS_COMPOSER + "))"

JS_REASONING_CHIP = r"""[...document.querySelectorAll(
    'button[data-selected-reasoning-effort],button[data-composer-navigation-target="reasoning"]'
  )].find(e => {
    const r = e.getBoundingClientRect();
    return r.width > 4 && r.height > 4 && !e.closest('[data-app-shell-active-page="false"],[hidden],[inert]');
  })"""

JS_STATE = "(() => {" + JS_UI + r"""
  const R = e => e.getBoundingClientRect();
  const sel = document.querySelector('[data-app-action-sidebar-thread-selected="true"]');
  const raw = sel ? (sel.getAttribute('data-app-action-sidebar-thread-id') || '') : '';
  const tid = raw.indexOf('local:') === 0 ? raw.slice(6) : raw;
  const isDraft = !tid || tid.indexOf('client-new-thread') === 0;
  const all = [...document.querySelectorAll('[data-turn-key]')];
  const vis = t => { const r = R(t); return r.height > 4 && r.width > 100; };
  const idOf = t => {
    const th = t.querySelector('[data-response-update-thread]');
    return th ? th.getAttribute('data-response-update-thread') : null;
  };
  // Turns of other threads stay mounted but collapsed, so prefer the thread id
  // and fall back to geometry when the attribute is missing (draft chats).
  const turns = isDraft ? all.filter(vis)
                        : all.filter(t => { const id = idOf(t); return id ? id === tid : vis(t); });
  const btn = [...document.querySelectorAll('button')];
  // Buttons of inactive threads stay mounted but collapsed (0x0), so only a
  // visible stop control belongs to the thread on screen.
  const stop = btn.some(stopButton);
  const last = turns.length ? turns[turns.length - 1] : null;
  const asst = last ? [...last.querySelectorAll('[data-markdown-text-style="assistant-message"]')] : [];
  const lastAsst = asst.length ? asst[asst.length - 1] : null;
  const text = lastAsst ? (lastAsst.innerText || '') : '';
  const eff = """ + JS_REASONING_CHIP + r""";
  const lines = (eff?.innerText || '').split('\n').map(s=>s.trim()).filter(Boolean);
  const model = lines[0] || null;
  const perm = only(btn.filter(b => shown(b) &&
    /^(?:(?:更改|修改|变更|變更|切换|切換)(?:权限|權限)|(?:change|edit|switch) permissions?(?: mode)?)$/i.test(uiName(b))));
  const input = """ + JS_READ_DRAFT + "(" + JS_COMPOSER + r""");
  return JSON.stringify({
    stop, turns: turns.length, mounted: all.length, draftChat: isDraft, tid,
    turnKey: last ? last.getAttribute('data-turn-key') : null,
    reply: text, replyLen: text.length,
    effort: eff ? eff.getAttribute('data-selected-reasoning-effort') : null,
    effortLabel: lines.length > 1 ? lines.at(-1) : null,
    model, permission: perm ? (perm.innerText || '').trim().split('\n')[0] : null,
    title: sel ? (sel.getAttribute('data-app-action-sidebar-thread-title') || '').trim() : null,
    draft: input.missing ? null : input.real.replace(/\s+/g, ' ').trim().slice(0, 200),
    ghost: input.missing ? null : input.ghost.slice(0, 120),
    hasGhost: input.hasGhost,
    url: location.href, ready: !document.querySelector('.startup-loader')
  });
})()"""

JS_ARTIFACTS = r"""(() => {
  const R = e => e.getBoundingClientRect();
  const sel = document.querySelector('[data-app-action-sidebar-thread-selected="true"]');
  const raw = sel ? (sel.getAttribute('data-app-action-sidebar-thread-id') || '') : '';
  const tid = raw.indexOf('local:') === 0 ? raw.slice(6) : raw;
  const isDraft = !tid || tid.indexOf('client-new-thread') === 0;
  const all = [...document.querySelectorAll('[data-turn-key]')];
  const vis = t => { const r = R(t); return r.height > 4 && r.width > 100; };
  const idOf = t => {
    const th = t.querySelector('[data-response-update-thread]');
    return th ? th.getAttribute('data-response-update-thread') : null;
  };
  const turns = isDraft ? all.filter(vis)
                        : all.filter(t => { const id = idOf(t); return id ? id === tid : vis(t); });
  const last = turns.length ? turns[turns.length - 1] : null;
  const asst = last ? [...last.querySelectorAll('[data-markdown-text-style="assistant-message"]')] : [];
  const el = asst.length ? asst[asst.length - 1] : null;
  if (!el) return JSON.stringify({text: '', turnKey: null, artifacts: []});
  const text = el.innerText || '';
  const out = [];
  [...el.querySelectorAll('[data-code-block="true"], pre')].forEach((cb, i) => {
    const codeEl = cb.querySelector('code');
    // innerText is unreliable for these code surfaces (it can be empty while the
    // <code> text is present); textContent keeps the code verbatim.
    let t = ((codeEl ? codeEl.textContent : cb.textContent) || '').replace(/\n+$/, '');
    let lang = null;
    const head = cb.querySelector('[data-markdown-copy="exclude"]');
    if (head) {
      const line = (head.textContent || '').split('\n').map(s => s.trim()).filter(Boolean)[0] || '';
      if (line && line.length < 24) lang = line;
    }
    if (!lang) {
      const m = (((codeEl && codeEl.className) || '') + ' ' + (cb.className || '')).match(/language-([\w+#.-]+)/i);
      if (m) lang = m[1];
    }
    if (!t.trim()) return;
    out.push({kind: 'code', lang: lang, text: t, ordinal: i + 1});
  });
  const seen = new Set();
  [...el.querySelectorAll('a[href]')].forEach(a => {
    const href = a.getAttribute('href') || '';
    if (!href || href.startsWith('javascript:') || seen.has(href)) return;
    seen.add(href);
    out.push({kind: 'link', text: (a.innerText || '').trim(), url: href});
  });
  [...el.querySelectorAll('img[src]')].forEach(img => {
    const src = img.getAttribute('src') || '';
    if (!src || seen.has(src)) return;
    out.push({kind: 'image', alt: img.alt || '', src: src.slice(0, 300)});
  });
  return JSON.stringify({text: text, turnKey: last ? last.getAttribute('data-turn-key') : null, artifacts: out});
})()"""

JS_SCROLL_BOTTOM = "(() => {" + JS_UI + r"""
  const b = [...document.querySelectorAll('button')]
    .find(x => /^(?:滚动到底部|捲動到底部|跳到底部|(?:scroll|jump) to (?:the )?bottom)$/i.test(uiName(x)) && actionable(x));
  if (b) {
    const r = b.getBoundingClientRect();
    if (r.width > 4 && r.height > 4) {
      const o = {bubbles: true, cancelable: true, clientX: r.left + r.width / 2,
                 clientY: r.top + r.height / 2, button: 0, pointerId: 1, isPrimary: true};
      b.dispatchEvent(new PointerEvent('pointerdown', Object.assign({pointerType: 'mouse'}, o)));
      b.dispatchEvent(new MouseEvent('mousedown', o));
      b.dispatchEvent(new PointerEvent('pointerup', Object.assign({pointerType: 'mouse'}, o)));
      b.dispatchEvent(new MouseEvent('mouseup', o));
      b.dispatchEvent(new MouseEvent('click', o));
      return 'clicked';
    }
  }
  const all = [...document.querySelectorAll('[data-turn-key]')].filter(shown);
  const last = all[all.length - 1];
  if (last) last.scrollIntoView({block: 'end'});
  return last ? 'scrolled' : 'none';
})()"""

JS_TRANSCRIPT = r"""(() => {
  const R = e => e.getBoundingClientRect();
  const sel = document.querySelector('[data-app-action-sidebar-thread-selected="true"]');
  const raw = sel ? (sel.getAttribute('data-app-action-sidebar-thread-id') || '') : '';
  const tid = raw.indexOf('local:') === 0 ? raw.slice(6) : raw;
  const isDraft = !tid || tid.indexOf('client-new-thread') === 0;
  const vis = t => { const r = R(t); return r.height > 4 && r.width > 100; };
  const idOf = t => {
    const th = t.querySelector('[data-response-update-thread]');
    return th ? th.getAttribute('data-response-update-thread') : null;
  };
  const all = [...document.querySelectorAll('[data-turn-key]')];
  const turns = isDraft ? all.filter(vis)
                        : all.filter(t => { const id = idOf(t); return id ? id === tid : vis(t); });
  return JSON.stringify(turns.map(t => {
    const u = t.querySelector('[data-markdown-text-tone="user-message"]');
    const as = [...t.querySelectorAll('[data-markdown-text-style="assistant-message"]')];
    const a = as.length ? as[as.length - 1] : null;
    const status = [...t.querySelectorAll('[data-turn-disclosure-button]')]
      .map(e => (e.innerText || '').replace(/\s+/g, ' ').trim())[0] || null;
    return {
      turnKey: t.getAttribute('data-turn-key'),
      user: u ? (u.innerText || '').trim() : '',
      assistant: a ? (a.innerText || '').trim() : '',
      status
    };
  }));
})()"""

JS_PROGRESS = "(() => {" + JS_UI + r"""
  const R = e => e.getBoundingClientRect();
  const sel = document.querySelector('[data-app-action-sidebar-thread-selected="true"]');
  const tid = sel ? (sel.getAttribute('data-app-action-sidebar-thread-id') || '').replace(/^local:/, '') : null;
  const turns = [...document.querySelectorAll('[data-turn-key]')].filter(t => {
    const r = R(t);
    if (r.height < 4 || r.width < 100) return false;
    const th = t.querySelector('[data-response-update-thread]');
    const id = th ? th.getAttribute('data-response-update-thread') : null;
    return !id || !tid || id === tid;
  });
  const last = turns.length ? turns[turns.length - 1] : null;
  const out = {lines: [], stop: [...document.querySelectorAll('button')].some(stopButton)};
  if (!last) return JSON.stringify(out);
  const seen = new Set();
  for (const e of last.querySelectorAll('*')) {
    const r = R(e);
    if (r.height < 8 || r.width < 20) continue;
    const own = [...e.childNodes].filter(n => n.nodeType === 3).map(n => n.textContent.trim()).join(' ').trim();
    if (!own || own.length < 2) continue;
    if (seen.has(own)) continue;
    seen.add(own);
    out.lines.push({y: Math.round(r.top), t: own.slice(0, 160)});
  }
  out.lines = out.lines.sort((a, b) => a.y - b.y).slice(-60);
  const disc = last.querySelector('[data-turn-disclosure-button]');
  out.disclosure = disc ? (disc.innerText || '').replace(/\s+/g, ' ').trim().slice(0, 120) : null;
  const a = last.querySelector('[data-markdown-text-style="assistant-message"]');
  out.replyLen = a ? (a.innerText || '').length : 0;
  return JSON.stringify(out);
})()"""


# ------------------------------------------------------------------- app control
def cdp_alive(port: int = DEFAULT_PORT) -> bool:
    try:
        _discover(port, timeout=2)
        return True
    except Exception:
        return False


def app_running() -> bool:
    # tasklist is often denied to a sandboxed caller, so try psutil first
    try:
        import psutil
        for p in psutil.process_iter(["name"]):
            if (p.info.get("name") or "").lower() == APP_EXE.lower():
                return True
        return False
    except Exception:
        pass
    try:
        out = subprocess.run(["tasklist", "/FI", f"IMAGENAME eq {APP_EXE}", "/NH"],
                             capture_output=True, text=True, timeout=20).stdout
        return APP_EXE.lower() in out.lower()
    except Exception:
        return False


def relaunch_with_debug(port: int = DEFAULT_PORT, wait: float = 90.0) -> str:
    """Explicit CLI-only restart. Use the same validated launcher as the shortcut."""
    from pwsh7 import find_pwsh
    launcher = Path(__file__).with_name("start-chatgpt-debug.ps1")
    result = subprocess.run([find_pwsh(), "-NoProfile", "-NonInteractive",
                             "-File", str(launcher), "-Restart", "-Port", str(port),
                             "-WaitSeconds", str(max(1, int(wait)))],
                            capture_output=True, text=True, errors="replace", timeout=wait + 60)
    if result.returncode or not cdp_alive(port):
        raise RuntimeError(f"CDP launcher failed: {result.stderr or result.stdout}")
    return result.stdout.strip()


def connect(port: int = DEFAULT_PORT, auto_restart: bool = False) -> CDP:
    try:
        return CDP(port)
    except ConnectionRefusedError:
        if not auto_restart:
            raise SystemExit(
                f"ChatGPT app is not reachable on CDP port {port}.\n"
                f"run: python {os.path.basename(__file__)} --restart app   "
                f"(this closes and reopens the app)")
        relaunch_with_debug(port)
        return CDP(port)


def wait_ready(c: CDP, timeout: float = 90.0) -> Dict[str, Any]:
    deadline = time.time() + timeout
    st = {}
    while time.time() < deadline:
        st = c.json(JS_STATE)
        if st.get("ready") and st.get("title") is not None:
            return st
        time.sleep(0.5)
    return st


# ------------------------------------------------------------------------ The API
def project_button(pid, label):
    """Find the button inside one identified row, never by a global title substring."""
    return "(([id, label]) => {" + JS_UI + r"""
      const rows = [...document.querySelectorAll('[data-app-action-sidebar-project-row]')]
        .filter(r => r.getAttribute('data-app-action-sidebar-project-id') === id &&
          r.getAttribute('data-app-action-sidebar-project-label') === label &&
          ['', 'local'].includes(r.getAttribute('data-sidebar-project-destination') || '') &&
          shown(r));
      if (rows.length !== 1) return null;
      const buttons = [...rows[0].querySelectorAll('button,[role="button"]')].filter(b => {
        if (!actionable(b) || b.hasAttribute('aria-haspopup')) return false;
        const name = uiName(b);
        if (newLabel.test(name)) return true;
        // Ignore the project name itself, including names containing "New chat".
        const action = name.replace(label, '').replace(/[“”「」"‘’']/g,'').trim()
          .replace(/^(?:在|为|為)\s*(?:中|下)?\s*/,'').replace(/\s+(?:in|for)\s*$/i,'').trim();
        return newLabel.test(action);
      });
      return buttons.length === 1 ? buttons[0] : null;
    })(""" + json.dumps([pid, label]) + ")"


class ChatGUI:
    def __init__(self, port: int = DEFAULT_PORT, auto_restart: bool = False):
        self.cdp = connect(port, auto_restart)
        self.pending_msgs: List[str] = []

    # -- reading
    def sections(self) -> Dict[str, Any]:
        return self.cdp.json(JS_SECTIONS)

    def projects(self) -> List[str]:
        return [p["label"] for p in self.sections()["projects"]]

    def threads(self, project: Optional[str] = None) -> List[Dict[str, Any]]:
        data = self.sections()
        rows = data["threads"]
        if project:
            rows = [r for r in rows if r.get("section") == project]
        seen, out = set(), []
        for r in rows:
            if r["id"] in seen:
                continue
            seen.add(r["id"])
            out.append(r)
        return out

    def state(self) -> Dict[str, Any]:
        st = self.cdp.json(JS_STATE)
        if not st.get("effort") and st.get("effortLabel"):
            parsed = normalize_effort(st["effortLabel"])
            if parsed in EFFORT_LABELS:
                st["effort"] = parsed
        st["supportedEfforts"] = effort_catalog().get(model_key(st.get("model")), [])
        st["ghost"] = self._clean_ghost(st.get("ghost"))
        return st

    def transcript(self) -> List[Dict[str, Any]]:
        return self.cdp.json(JS_TRANSCRIPT)

    def scroll_bottom(self) -> str:
        """Keep the newest turn mounted: the transcript is virtualised, and a
        scrolled-up view makes every read (reply, artifacts) return an old turn."""
        try:
            return self.cdp.js(JS_SCROLL_BOTTOM) or "none"
        except Exception:
            return "none"

    def artifacts(self) -> List[Dict[str, Any]]:
        """Structured key artifacts of the last assistant message.

        Code blocks, links, images come from the DOM; file paths are parsed out
        of the rendered text (a code block or a "saved to ..." sentence).
        """
        try:
            raw = self.cdp.json(JS_ARTIFACTS)
        except Exception:
            return []
        out = list(raw.get("artifacts") or [])
        for a in out:
            t = a.get("text")
            if a.get("kind") == "code" and isinstance(t, str) and len(t) > ARTIFACT_TEXT_LIMIT:
                a["truncated"] = True
                a["text"] = t[:ARTIFACT_TEXT_LIMIT]
        seen = {a.get("text") for a in out if a.get("kind") == "path"}
        added = 0
        for p in PATH_RE.findall(raw.get("text") or ""):
            p = p.strip().strip(".,;:)")
            if not p or p in seen or added >= 20:
                continue
            seen.add(p)
            out.append({"kind": "path", "text": p})
            added += 1
        return out

    def last_reply(self, thread: Optional[str] = None) -> Dict[str, Any]:
        """The last assistant reply verbatim, plus its key artifacts."""
        if thread:
            self.open_thread(thread)
        self.scroll_bottom()
        st = self.state()
        arts = self.artifacts()
        return {"tid": st.get("tid"), "title": st.get("title"),
                "turnKey": st.get("turnKey"), "model": st.get("model"),
                "effort": st.get("effort"), "text": st.get("reply") or "",
                "artifacts": arts, "artifactCount": len(arts)}

    def _attach_artifacts(self, res: Dict[str, Any]) -> Dict[str, Any]:
        try:
            arts = self.artifacts()
        except Exception:
            arts = []
        res["artifacts"] = arts
        res["artifactCount"] = len(arts)
        return res

    def find_thread(self, needle: str) -> Optional[Dict[str, Any]]:
        needle_l = needle.lower()
        rows = [r for r in self.sections()["threads"] if r["visible"]]
        for r in rows:
            if r["id"].lower() == needle_l or r["id"].lower() == f"local:{needle_l}":
                return r
        # client-new-thread ids are long; a short id fragment is the useful handle
        frag = [r for r in rows if needle_l in r["id"].lower()]
        if frag:
            return frag[0]
        exact = [r for r in rows if r["title"].strip().lower() == needle_l]
        if exact:
            return exact[0]
        subs = [r for r in rows if needle_l in r["title"].lower()]
        return subs[0] if subs else None

    @staticmethod
    def _tid_key(value: Optional[str]) -> str:
        """Normalise a thread id so state() and sidebar ids compare equal."""
        v = (value or "").strip().lower()
        if v.startswith("local:"):
            v = v[len("local:"):]
        return v

    def find_thread_strict(self, needle: str) -> Dict[str, Any]:
        """Resolve a handle to exactly one thread, or refuse to guess.

        Titles are rewritten by the app and are not unique ("X" vs "X (2)"), so
        picking the first substring match is exactly how a message ends up in the
        wrong conversation.  Tiers: exact id, id prefix/fragment, exact title,
        unique title fragment.  Every ambiguous tier raises and lists candidates.
        """
        needle = (needle or "").strip().lstrip("@")
        if not needle:
            raise RuntimeError("thread handle is empty")
        n = self._tid_key(needle) if ":" in needle or len(needle) >= 8 else needle.lower()
        rows = [r for r in self.sections()["threads"] if r["visible"]]
        if not rows:
            raise RuntimeError("侧栏里没有可见会话；先用 list 看看有哪些")

        def ids(r):
            raw = (r.get("id") or "").lower()
            return {raw, self._tid_key(raw)}

        tiers = [
            ("id", [r for r in rows if n in ids(r)]),
            ("id-fragment", [r for r in rows if n and n in self._tid_key(r.get("id"))]),
            ("title-exact", [r for r in rows if (r.get("title") or "").strip().lower() == needle.lower()]),
            ("title-fragment", [r for r in rows if needle.lower() in (r.get("title") or "").lower()]),
        ]
        if needle.lower().startswith("local:") or re.fullmatch(r"[\da-f]{8}(?:-[\da-f]{4}){3}-[\da-f]{12}", n):
            # A missing ID must never resolve to a title containing that ID.
            tiers = tiers[:1] if len(n) == 36 else tiers[:2]
        for label, cands in tiers:
            uniq = {self._tid_key(c["id"]): c for c in cands}
            if len(uniq) == 1:
                return list(uniq.values())[0]
            if len(uniq) > 1:
                raise RuntimeError(
                    "会话句柄 %r 不唯一（%s 命中 %d 个）：%s；请改用完整 id。"
                    % (needle, label, len(uniq),
                       "；".join("%s [%s]" % ((c.get("title") or "")[:30], c.get("id"))
                                 for c in list(uniq.values())[:6])))
        # a hand-typed uuid is easy to get wrong by a character or two; say so
        # instead of leaving the caller staring at "not found".
        near = difflib.get_close_matches(needle.lower(),
                                         [self._tid_key(r["id"]) for r in rows],
                                         n=3, cutoff=0.6)
        hint = ("；最相近的是：%s" % "、".join(near)) if near else ""
        have = "；".join("%s [%s]" % ((r.get("title") or "")[:24], r.get("id")) for r in rows[:8])
        raise RuntimeError("找不到会话 %r%s；侧栏现在有：%s" % (needle, hint, have))

    # -- actions
    ROW_RECT_JS = r"""(() => {
        const tid = window.__openTid;
        if (!tid) return null;
        const els = [].slice.call(document.querySelectorAll('[data-app-action-sidebar-thread-id]'));
        const el = els.find(function (e) {
            const v = (e.getAttribute('data-app-action-sidebar-thread-id') || '').toLowerCase();
            return v === tid || v.replace(/^local:/, '') === tid.replace(/^local:/, '');
        });
        if (!el) return null;
        el.scrollIntoView({block: 'center'});
        const r = el.getBoundingClientRect();
        if (!r.width || !r.height) return null;
        return {x: Math.round(r.left + Math.min(24, r.width / 2)), y: Math.round(r.top + r.height / 2),
                title: (el.innerText || '').replace(/\s+/g, ' ').trim().slice(0, 40)};
    })()"""

    def _row_point(self, tid: str) -> Optional[Dict[str, Any]]:
        """Fresh centre of a sidebar row, right now.

        The sidebar re-sorts and scrolls (a thread jumps to the top when it gets a
        new message), so a coordinate captured one second ago can belong to a
        different row - which is how a click opens the wrong conversation.
        """
        self.cdp.js("window.__openTid = %s; true" % json.dumps(tid))
        return self.cdp.json(self.ROW_RECT_JS)

    @_ui_locked
    def open_thread(self, needle: str, settle: float = 0.6, wait: float = 20.0,
                    attempts: int = 3) -> Dict[str, Any]:
        row = self.find_thread_strict(needle)
        want = self._tid_key(row.get("id"))
        st = self.state()
        if self._tid_key(st.get("tid")) == want:
            st["opened"] = row["title"]
            st["id"] = row["id"]
            st["titleMatches"] = True
            st["tidMatches"] = True
            st["alreadyOpen"] = True
            return st
        last = None
        for attempt in range(max(1, attempts)):
            # re-resolve every time: the list may have re-ordered since the last try
            try:
                row = self.find_thread_strict(row["id"])
            except RuntimeError:
                time.sleep(.2)
                continue
            pt = self._row_point(row["id"])
            if pt is None:
                time.sleep(0.4)
                continue
            self.cdp.click(pt["x"], pt["y"])
            time.sleep(settle)
            deadline = time.time() + wait / max(1, attempts)
            while time.time() < deadline:
                st = self.state()
                if self._tid_key(st.get("tid")) == want:
                    break
                time.sleep(0.4)
            st = self.state()
            if self._tid_key(st.get("tid")) == want:
                st["opened"] = row["title"]
                st["id"] = row["id"]
                st["titleMatches"] = (st.get("title") or "").strip()[:24] == row["title"].strip()[:24]
                st["tidMatches"] = True
                st["attempts"] = attempt + 1
                return st
            last = st
        last = last or st
        raise RuntimeError(
            "打开会话失败（试了 %d 次）：期望 %s [%s]，实际停在 %s [%s]"
            % (attempts, row["title"][:30], row["id"],
               (last.get("title") or "")[:30], last.get("tid")))

    def _js_click(self, finder: str) -> Optional[str]:
        """Run a full pointer sequence on the element returned by `finder`.

        Codex (Radix) buttons ignore CDP mouse events, so the events are
        synthesised inside the page instead. Returns a short label or None.
        """
        return self.cdp.js(
            "(() => { const el = (" + finder + ");"
            " if (!el) return null;"
            " const r = el.getBoundingClientRect();"
            " const o = {bubbles: true, cancelable: true, clientX: r.left + r.width/2,"
            "            clientY: r.top + r.height/2, button: 0, pointerId: 1, isPrimary: true};"
            " el.dispatchEvent(new PointerEvent('pointerdown', Object.assign({pointerType: 'mouse'}, o)));"
            " el.dispatchEvent(new MouseEvent('mousedown', o));"
            " el.dispatchEvent(new PointerEvent('pointerup', Object.assign({pointerType: 'mouse'}, o)));"
            " el.dispatchEvent(new MouseEvent('mouseup', o));"
            " el.dispatchEvent(new MouseEvent('click', o));"
            " return ((el.getAttribute('aria-label') || el.innerText || 'element') + '')"
            "   .replace(/\\s+/g, ' ').trim().slice(0, 60); })()")

    @_ui_locked
    def new_chat(self, project: Optional[str] = None, wait: float = 10.0,
                 project_id: Optional[str] = None) -> Dict[str, Any]:
        """Start a fresh draft chat (optionally inside `project`) and verify it."""
        before = self.state()
        label = None
        if project or project_id:
            data = self.sections()
            hits = [p for p in data["projects"] if p.get("id")
                    and (not project_id or p["id"] == project_id)
                    and (not project or p["label"].casefold() == project.casefold())
                    and p.get("destination") in (None, "", "local")]
            if len(hits) != 1:
                raise RuntimeError("未能唯一确认目标项目，已停止新建。")
            proj, = hits
            finder = project_button(proj["id"], proj["label"])
            label = self._js_click(finder)
            if not label:
                raise RuntimeError("无法确认该工作区的新聊天按钮，未投递。")
        else:
            label = self._js_click(JS_NEW_CHAT)
            if not label:
                raise RuntimeError("could not uniquely identify New chat / 新聊天")

        # Require an observable change: a page that was already a blank draft
        # (tid == '' and turns == 0) must not satisfy "fresh" without evidence
        # that the click actually switched into the requested new chat.
        def signature(state):
            return (state.get("tid"), state.get("turnKey"), state.get("turns"))

        def fresh(state):
            return bool(state.get("draftChat") and not state.get("stop") and not state.get("turns")
                        and not state.get("draft") and state.get("ready", True)
                        and signature(state) != signature(before))

        deadline = time.time() + wait
        st = self.state()
        while time.time() < deadline:
            if fresh(st):
                break
            time.sleep(0.4)
            st = self.state()
        st["clicked"] = label
        st["previousId"] = before.get("tid")
        st["fresh"] = fresh(st)
        return st

    VISIBLE_COMPOSER = JS_COMPOSER

    def draft(self) -> Dict[str, Any]:
        """Real (user-typed) composer text, plus any auto-generated ghost suggestion."""
        d = self.cdp.json(JS_DRAFT)
        d["ghost"] = self._clean_ghost(d.get("ghost"))
        return d

    @staticmethod
    def _text_key(text):
        return text.replace("\r\n", "\n").replace("\r", "\n").replace("\xa0", " ").strip("\n")

    def _check_composer(self, text):
        d = self.draft()
        if d.get("missing") or not d.get("focused") or self._text_key(d["real"]) != self._text_key(text):
            raise RuntimeError("输入框焦点或完整内容已变化，已停止操作。")

    @_ui_locked
    def set_composer(self, text: str, *, force=False, expected_tid=None) -> None:
        """Type into the composer that is actually on screen.

        A new-chat screen keeps the thread composer mounted but collapsed, so the
        first match is not always the visible one.  Typing goes through
        Input.insertText, which only lands in whatever holds focus, so focus is
        asserted first and the whole attempt is retried: right after a thread
        switch the very first click is sometimes swallowed.
        """
        for attempt in range(4):
            box = self.cdp.json(f"""(() => {{
                const e = {self.VISIBLE_COMPOSER};
                if (!e) return 'null';
                e.focus();
                const r = e.getBoundingClientRect();
                return JSON.stringify({{x: Math.round(r.left + r.width/2), y: Math.round(r.top + r.height/2)}});
            }})()""")
            if not box or box == "null":
                if attempt >= 3:
                    raise RuntimeError("composer not found")
                time.sleep(0.4)
                continue
            self.cdp.click(box["x"], box["y"])
            time.sleep(0.2)
            state = self.state()
            if (expected_tid is not None and state.get("tid") != expected_tid) or state.get("stop"):
                raise RuntimeError("输入时会话或生成状态变化，已停止操作。")
            current = self.draft()
            if not current.get("focused"):
                continue
            if current["real"].strip() and force is not True:
                raise RuntimeError("输入框出现新草稿，已停止操作。")
            self.cdp.key("a", "KeyA", 65, modifiers=2)
            self.cdp.key("Backspace", "Backspace", 8)
            if text:
                self.cdp.type_text(text)
            # Wait for rendering without ever replacing a concurrent edit.
            for _ in range(4):
                time.sleep(0.2)
                d = self.draft()
                if d.get("focused") and self._text_key(d["real"]) == self._text_key(text):
                    return
            raise RuntimeError("完整输入内容回读不匹配，已保留现场，未发送。")
        raise RuntimeError("composer not focused")

    @staticmethod
    def _clean_ghost(text: Optional[str]) -> str:
        """Drop the "按 Tab 键接受" affordance the composer appends to its hint."""
        if not text:
            return ""
        t = str(text).strip()
        for marker in ("按 Tab", "Press Tab", "按Tab", "press tab"):
            i = t.find(marker)
            if i != -1:
                t = t[:i]
                break
        return t.strip().strip("\n").rstrip("-— ").strip()

    def hint(self, thread: Optional[str] = None, wait: float = 0.0) -> Dict[str, Any]:
        """Peek at the auto-generated next-step suggestion (grey ghost text).

        Read-only: it never presses Tab and never touches the composer.  The
        suggestion only exists while the composer is empty, so a non-empty
        draft means there is nothing to report.
        """
        if thread:
            cur = self.state()
            want = self._tid_key(self.find_thread_strict(thread)["id"])
            if self._tid_key(cur.get("tid")) != want:
                self.open_thread(thread)
        deadline = time.time() + max(0.0, float(wait or 0))
        while True:
            st = self.state()
            d = self.draft()
            hint = (d.get("ghost") or "").strip()
            out = {"tid": st.get("tid"), "title": st.get("title"),
                   "hint": hint, "hasHint": bool(hint),
                   "draft": d.get("real") or "", "generating": bool(st.get("stop"))}
            if hint or time.time() >= deadline:
                return out
            time.sleep(0.5)

    @_ui_locked
    def accept_hint(self, thread: Optional[str] = None, timeout: float = 900.0,
                    wait: bool = True, force: bool = False,
                    hint_wait: float = 8.0, cancelled: Optional[Any] = None) -> Dict[str, Any]:
        """Press Tab to turn the ghost suggestion into text, then send it.

        This is the deliberate "accept the suggestion" path.  It refuses to fire
        into a composer that holds a real unsent draft (unless force) and it
        verifies the text actually landed before pressing Enter.
        """
        if cancelled is None:
            # A reentrant WindowQueue does not recheck its owner mid-operation.
            cancelled = getattr(UI_LOCK, "cancelled", None)

        def check_cancelled():
            if cancelled and cancelled():
                raise RuntimeError("已取消接受建议，未发送。请核对输入框里保留的草稿。")

        check_cancelled()
        target = None
        if thread:
            target = self.find_thread_strict(thread)
            self.open_thread(target["id"])
        st = self.state()
        if st.get("stop"):
            raise RuntimeError("目标会话仍在生成，等待完成后再接受建议。")
        h = self.hint(wait=hint_wait)
        check_cancelled()
        if not h["hasHint"]:
            return {"accepted": False, "sent": False, "reason": "no_hint",
                    "tid": h.get("tid"), "title": h.get("title"),
                    "hint": "输入框里没有灰字建议；什么都没做。"}
        if (h.get("draft") or "").strip() and not force:
            raise RuntimeError(
                "composer 里有未发送的草稿，接受灰字会覆盖它：%r；确认可丢弃请带 force=true。"
                % h["draft"][:60])
        self.set_composer("", force=force, expected_tid=st.get("tid"))
        time.sleep(0.2)
        h2 = self.hint(wait=2.0)
        if not h2["hasHint"]:
            return {"accepted": False, "sent": False, "reason": "no_hint",
                    "tid": h2.get("tid"), "title": h2.get("title"),
                    "hint": "清空输入框后灰字消失；什么都没发。"}
        if h2["tid"] != st.get("tid") or h2["hint"] != h["hint"]:
            raise RuntimeError("会话或建议已变化，未接受。")
        self._check_composer("")
        check_cancelled()
        self.cdp.key("Tab", "Tab", 9)
        time.sleep(0.3)
        check_cancelled()
        typed = (self.draft().get("real") or "").strip()
        if not typed or self._text_key(typed) != self._text_key(h2["hint"]):
            raise RuntimeError("接受建议后完整文本不匹配，未发送。")
        self.scroll_bottom()
        before = self.state()
        if before.get("tid") != st.get("tid") or before.get("stop"):
            raise RuntimeError("接受建议期间会话状态已变化，未按发送键。")
        self._check_composer(typed)
        check_cancelled()
        self.cdp.key("Enter", "Enter", 13)
        self.scroll_bottom()
        started = self._await_start(before, timeout=20.0)
        if not started.get("_started") or started.get("tid") != before.get("tid"):
            raise RuntimeError("建议发送结果未确认，请核对原会话，勿重发。")
        out = {"accepted": True, "sent": True, "text": typed,
               "tid": started.get("tid"), "title": started.get("title"),
               "target": target.get("id") if target else None,
               "usedCurrent": target is None,
               "model": started.get("model"), "effort": started.get("effort"),
               "ghostNow": bool(self.draft().get("hasGhost"))}
        if not wait:
            return out
        res = self.wait_reply(before, timeout=timeout)
        out.update(res)
        out["ghostNow"] = bool(self.draft().get("hasGhost"))
        return out

    def iterate(self, thread: Optional[str] = None, rounds: int = 3,
                timeout: float = 900.0, stop_phrases: Optional[List[str]] = None,
                hint_wait: float = 8.0, repeat_limit: int = 2,
                cancelled: Optional[Any] = None) -> Dict[str, Any]:
        """Keep a long task moving: accept the ghost suggestion round after round.

        Each round waits for the previous reply, reads the new hint, accepts it
        with Tab and sends it verbatim.  Stops on max rounds, no hint, the same
        hint twice in a row, a stop phrase in the reply, or an error.
        """
        rounds = max(1, min(int(rounds or 1), 20))
        stop_phrases = [str(p).strip() for p in (stop_phrases or []) if str(p).strip()]
        tid = None
        if thread:
            tid = self.find_thread_strict(thread)["id"]
            self.open_thread(tid)
        log: List[Dict[str, Any]] = []
        stopped = "max_rounds"
        last_hint: Optional[str] = None
        repeats = 0
        for i in range(1, rounds + 1):
            if cancelled and cancelled():
                stopped = "cancelled"
                break
            with UI_LOCK:
                st = self.open_thread(tid) if tid else self.state()
            if st.get("stop"):
                pending = self.wait_thread(tid, timeout=timeout)
                if pending.get("needsAttention"):
                    return dict(pending, stopped=pending["status"], rounds=log, count=len(log))
            with UI_LOCK:
                h = self.hint(tid, wait=hint_wait)
            hint = h.get("hint") or ""
            if not hint:
                stopped = "no_hint"
                break
            if hint == last_hint:
                repeats += 1
                if repeats >= max(1, int(repeat_limit or 1)):
                    stopped = "repeated_hint"
                    break
            else:
                repeats = 0
            last_hint = hint
            try:
                res = self.accept_hint(tid, timeout=timeout, wait=True, force=False,
                                       hint_wait=hint_wait, cancelled=cancelled)
            except Exception as e:
                if cancelled and cancelled():
                    stopped = "cancelled"
                    break
                log.append({"round": i, "hint": hint, "error": "%s: %s" % (type(e).__name__, e)})
                stopped = "error"
                break
            if not res.get("accepted"):
                stopped = res.get("reason") or "no_hint"
                break
            if res.get("needsAttention"):
                return dict(res, stopped=res["status"], rounds=log, count=len(log))
            tid = res.get("tid") or tid
            reply = res.get("reply") or ""
            log.append({"round": i, "hint": hint, "text": res.get("text"),
                        "reply": reply[:3000], "tid": tid,
                        "elapsed": res.get("elapsed")})
            if stop_phrases and any(p in reply for p in stop_phrases):
                stopped = "stop_phrase"
                break
        return {"rounds": log, "count": len(log), "stopped": stopped,
                "tid": tid, "lastHint": last_hint}

    # -- model / reasoning effort -------------------------------------------
    def _popover_open(self) -> bool:
        return bool(self.cdp.js("[...document.querySelectorAll('[data-effort-header]')].some(e => e.getBoundingClientRect().width > 0)"))

    def _model_button(self) -> Optional[Dict[str, Any]]:
        """The visible composer chip that shows the current model + effort."""
        return self.cdp.json(r"""(() => {
            const b = """ + JS_REASONING_CHIP + r""";
            if (!b) return 'null';
            const r = b.getBoundingClientRect();
            return JSON.stringify({x: Math.round(r.left + r.width/2), y: Math.round(r.top + r.height/2),
                                   text: (b.innerText||'').replace(/\s+/g,' ').trim().slice(0,60)});
        })()""")

    def _chip_model(self) -> Optional[str]:
        t = (self._model_button() or {}).get("text") or ""
        parts = t.split()
        return " ".join(parts[:2]) if len(parts) >= 2 else (parts[0] if parts else None)

    def _open_model_popover(self, wait: float = 6.0) -> bool:
        # a stale popover hides the composer chip, so normalise first
        self._close_popover()
        for _ in range(3):
            chip = None
            deadline = time.time() + 4.0
            while time.time() < deadline:
                chip = self._model_button()
                if chip and chip != "null":
                    break
                time.sleep(0.3)
            if not chip or chip == "null":
                time.sleep(0.5)
                continue
            self.cdp.click(chip["x"], chip["y"])
            deadline = time.time() + wait
            while time.time() < deadline:
                time.sleep(0.2)
                if self._popover_open():
                    return True
            time.sleep(0.4)
        return False

    def _close_popover(self) -> None:
        for _ in range(2):
            if not self._popover_open():
                return
            self.cdp.key("Escape", "Escape", 27)
            time.sleep(0.35)
        if self._popover_open():
            # Escape does not always dismiss the model popover; a click on the
            # composer does, and it is harmless (it only focuses the input).
            box = self.cdp.json("""(() => {
                const b = """ + JS_COMPOSER + """;
                if (!b) return 'null';
                const r = b.getBoundingClientRect();
                return JSON.stringify({x: Math.round(r.left + 40), y: Math.round(r.top + 10)});
            })()""")
            if box and box != "null":
                self.cdp.click(box["x"], box["y"])
                time.sleep(0.4)

    POPOVER_SCOPE = """
        const h = [...document.querySelectorAll('[data-effort-header]')].find(e => e.getBoundingClientRect().width > 0);
        let scope = h;
        while (scope && scope !== document.body &&
               !['menu', 'dialog'].includes(scope.getAttribute('role') || '')) scope = scope.parentElement;
        const vis = e => { const r = e.getBoundingClientRect(); return r.width > 40 && r.height > 8; };
        const radios = [...((scope || document).querySelectorAll('[role="menuitemradio"]'))].filter(vis);
    """

    def models(self) -> List[str]:
        """Model names offered by the picker (opens and closes the popover)."""
        if not self._open_model_popover():
            return []
        try:
            expr = "(() => {" + self.POPOVER_SCOPE + """
                return JSON.stringify([...new Set(radios.map(e => (e.innerText||'').replace(/\\s+/g,' ').trim()))]);
            })()"""
            return self.cdp.json(expr) or []
        finally:
            self._close_popover()

    @_ui_locked
    def set_model(self, name: str) -> Dict[str, Any]:
        """Pick a model by name (e.g. 'GPT-6.1 Terra') in the open thread."""
        if not self._open_model_popover():
            raise RuntimeError("could not open the model popover")
        want = model_key(name)
        expr_cur = "(() => {" + self.POPOVER_SCOPE + """
            const el = radios.find(e => e.getAttribute('aria-checked') === 'true');
            return el ? (el.innerText||'').replace(/\\s+/g,' ').trim() : null;
        })()"""
        try:
            cur = self.cdp.js(expr_cur)
            if cur and model_key(cur) == want:
                return {"model": cur, "changed": False}
            # Radix menu radios only react to a full pointer sequence, so dispatch the
            # events directly instead of using CDP mouse input.
            expr_click = "(() => {" + self.POPOVER_SCOPE + f"""
                const el = radios.find(e => (e.innerText||'').trim().toLowerCase().replace(/[\\s_-]+/g,'-') === {want!r});
                if (!el) return JSON.stringify({{error: 'not found', have: radios.map(x => (x.innerText||'').trim())}});
                const r = el.getBoundingClientRect();
                const o = {{bubbles: true, cancelable: true, clientX: r.left + r.width/2,
                            clientY: r.top + r.height/2, button: 0, pointerId: 1, isPrimary: true}};
                el.dispatchEvent(new PointerEvent('pointerdown', Object.assign({{pointerType: 'mouse'}}, o)));
                el.dispatchEvent(new MouseEvent('mousedown', o));
                el.dispatchEvent(new PointerEvent('pointerup', Object.assign({{pointerType: 'mouse'}}, o)));
                el.dispatchEvent(new MouseEvent('mouseup', o));
                el.dispatchEvent(new MouseEvent('click', o));
                return null;
            }})()"""
            err = self.cdp.js(expr_click)
            if isinstance(err, str) and "error" in err:
                raise RuntimeError(f"model {name!r} not offered: {err}")
            time.sleep(0.6)
            got = self.cdp.js(expr_cur) if self._popover_open() else None
            if not got:
                self._close_popover()
                got = self._chip_model() or self.state().get("model")
            if model_key(got) != want:
                raise RuntimeError(f"模型切换未确认，目标 {name!r}，实际 {got!r}")
            return {"model": got, "was": cur, "changed": True}
        finally:
            self._close_popover()

    def effort(self) -> Optional[str]:
        return self.cdp.js(f"({JS_REASONING_CHIP})?.getAttribute('data-selected-reasoning-effort')")

    def _effort_control(self, action="read"):
        # Persistent is a separate toggle. When selected, the numeric thumb
        # disappears, so focusing the first slider in the window is unsafe.
        return self.cdp.js("(() => {" + self.POPOVER_SCOPE + r"""
            if (!h || !scope) return null;
            const bar = scope.querySelector('[data-model-picker-power-slider]') || scope;
            const thumb = bar.querySelector('[role="slider"]');
            const control = bar.querySelector('[data-reasoning-slider][role="menuitem"]') || thumb;
            const toggle = bar.querySelector('[data-variant="orbit"] [role="menuitemcheckbox"]');
            const ticks = control ? [...control.querySelectorAll('[data-selected][data-locked]')] : [];
            const action = ACTION;
            const element = action === 'toggle' ? toggle : control;
            if (action !== 'read') {
                if (!element || element.getAttribute('aria-disabled') === 'true' ||
                    element.hasAttribute('data-disabled') || !element.getBoundingClientRect().width) return null;
                if (action === 'focus') {
                    element.focus({preventScroll:true});
                    if (document.activeElement !== element) return null;
                }
            }
            const rect = toggle?.getBoundingClientRect();
            return {persistent: !!toggle, checked: toggle?.getAttribute('aria-checked') === 'true',
                    position: thumb ? Number(thumb.getAttribute('aria-valuenow')) : null,
                    count: ticks.length || (thumb ? Number(thumb.getAttribute('aria-valuemax')) + 1 - Number(!!toggle) : 0),
                    locked: ticks.map(t => t.getAttribute('data-locked') === 'true'),
                    point: rect ? [rect.x + rect.width/2, rect.y + rect.height/2] : null};
        })()""".replace("ACTION", json.dumps(action)))

    def _move_effort(self, target, levels, original):
        normal = [v for v in levels if v != "persistent"]
        for _ in range(len(levels) + 1):
            st = self.state()
            if st["tid"] != original["tid"] or st["model"] != original["model"]:
                raise RuntimeError("调整强度时会话或模型发生变化，已中止。")
            current = st["effort"]
            if current == target:
                return
            if not self._popover_open() and not self._open_model_popover():
                raise RuntimeError("无法打开推理强度菜单。")
            toggle = "persistent" in (current, target)
            info = self._effort_control("toggle" if toggle else "focus")
            if not info or info["checked"] != (current == "persistent"):
                raise RuntimeError(f"推理控件不可用或与当前档位 {current!r} 不一致。")
            if toggle:
                self.cdp.click(*info["point"])
            else:
                if (current not in normal or info["count"] != len(normal)
                        or info["position"] != normal.index(current)):
                    raise RuntimeError(f"界面档位与模型列表不一致，当前 {current!r}，菜单 {info['count']} 档。")
                dest = normal.index(target)
                if info["locked"] and info["locked"][dest]:
                    raise RuntimeError(f"推理档位 {target} 当前已锁定。")
                key, code = ("ArrowRight", 39) if dest > info["position"] else ("ArrowLeft", 37)
                self.cdp.key(key, key, code)
            deadline = time.monotonic() + 1.5
            while time.monotonic() < deadline:
                time.sleep(0.08)
                got = self.effort()
                if got and got != current:
                    break
            else:
                raise RuntimeError(f"推理档位仍为 {current}，无法切到 {target}。")
        raise RuntimeError(f"未能确认推理档位 {target}。")

    @_ui_locked
    def set_effort(self, target: str) -> Dict[str, Any]:
        original = self.state()
        target = validate_effort(original["model"], target)
        current = original["effort"]
        levels = original["supportedEfforts"]
        if not current:
            raise RuntimeError("无法读取当前推理档位。")
        if current == target:
            return {"effort": current, "changed": False, "ladder": levels}
        if not self._open_model_popover():
            raise RuntimeError("无法打开模型菜单。")
        try:
            info = self._effort_control()
            if not info:
                raise RuntimeError("找不到当前模型的推理控件。")
            if not levels:
                if info["count"] not in (5, 6):
                    raise RuntimeError("无法确认当前模型支持的推理档位。")
                levels = list(EFFORT_LABELS)[:info["count"]]
                if info["persistent"]:
                    levels.append("persistent")
            if target not in levels or (target == "persistent" and not info["persistent"]):
                raise ValueError(f"当前模型不提供 {target}，可用档位 {levels}")
            self._move_effort(target, levels, original)
        except Exception as error:
            if self.effort() != current and current in levels:
                try:
                    self._move_effort(current, levels, original)
                except Exception as recovery:
                    raise RuntimeError(f"{error} 恢复原档位失败：{recovery}") from error
            raise
        finally:
            self._close_popover()
        final = self.state()
        if final["tid"] != original["tid"] or final["model"] != original["model"] or final["effort"] != target:
            raise RuntimeError(f"档位回读不匹配，请求 {target}，实际 {final['effort']}。")
        return {"effort": target, "effortLabel": final["effortLabel"], "was": current,
                "changed": True, "ladder": levels}

    # -- approvals ----------------------------------------------------------
    APPROVE_RE = (r"(?:仅|僅|本次)?(?:允许|允許|批准|同意|确认|確認|继续|繼續)(?:一次|本次|这一次|這一次)?"
                  r"|(?:allow|approve|confirm|continue|yes|yes,? proceed)(?: once| this time| just once)?")
    DECLINE_RE = (r"拒绝|拒絕|取消|不(?:允许|允許|批准|同意|继续|繼續|确认|確認)"
                  r"|deny|decline|reject|cancel|no|(?:do not|don't) (?:allow|approve|continue|confirm|proceed)")

    # Read and optionally click in the same renderer task. An old card ID can
    # never select another card that has appeared in its place.
    APPROVAL_JS = r"""(action => {
      const selected = [...document.querySelectorAll('[data-app-action-sidebar-thread-selected="true"]')];
      const ids = new Set(selected.map(e => (e.getAttribute('data-app-action-sidebar-thread-id') || '')
                          .replace(/^local:/, '')).filter(Boolean));
      const tid = ids.size === 1 ? [...ids][0] : null;
      const visible = e => {
        const r = e.getBoundingClientRect();
        return r.width > 4 && r.height > 4 && r.bottom > 0 && r.top < window.innerHeight &&
          !e.closest('[data-app-shell-active-page="false"],[hidden],[inert],[aria-hidden="true"]');
      };
      const cards = [...document.querySelectorAll('[data-codex-approval-surface]')].filter(visible);
      const card = cards.sort((a,b) => a.getBoundingClientRect().top - b.getBoundingClientRect().top).pop();
      if (!tid || !card) return {tid, prompt: null};
      const elements = [...card.querySelectorAll('button,[role=button]')].filter(visible);
      const buttons = elements.map(b => ({
        label: (b.getAttribute('aria-label') || '').trim(),
        text: (b.innerText || '').replace(/\s+/g, ' ').trim(),
        disabled: b.disabled || b.getAttribute('aria-disabled') === 'true' || b.hasAttribute('aria-haspopup')
      }));
      const text = (card.innerText || '').trim();
      const signature = JSON.stringify([tid, text, buttons.map(b => [b.label, b.text])]);
      const registry = window.__dshApprovalCards ||= new WeakMap();
      let entry = registry.get(card);
      if (!entry || entry.signature !== signature) {
        entry = {signature, id: crypto.randomUUID(), acted: false};
        registry.set(card, entry);
      }
      const prompt = {tid, promptId: entry.id, text: text.slice(0, 12000),
                      truncated: text.length > 12000, buttons, acted: entry.acted};
      if (!action) return {tid, prompt};
      const button = elements[action.index];
      if (action.tid !== tid || action.promptId !== entry.id || !button ||
          buttons[action.index].disabled || entry.acted || prompt.truncated || !text)
        return {tid, prompt, clicked: false};
      entry.acted = true;
      button.click();
      return {tid, prompt, clicked: true};
    })(ACTION)"""

    @classmethod
    def _classify_button(cls, label: str, text: str) -> Optional[str]:
        # An accessible name and visible caption must agree. Only known
        # single-use actions qualify, never a substring of an unknown label.
        kinds = set()
        for part in (label, text):
            s = " ".join((part or "").split()).replace("’", "'")
            s = re.sub(r"\s*(?:⏎|↵|\b(?:esc|enter|return)\b)$", "", s, flags=re.I).strip()
            if not s:
                continue
            if re.fullmatch(cls.DECLINE_RE, s, re.I):
                kinds.add("decline")
            elif re.fullmatch(cls.APPROVE_RE, s, re.I):
                kinds.add("approve")
            else:
                return None
        return kinds.pop() if len(kinds) == 1 else None

    def approval_snapshot(self, action=None):
        snapshot = self.cdp.js(self.APPROVAL_JS.replace("ACTION", json.dumps(action)))
        prompt = snapshot.get("prompt")
        if prompt:
            for b in prompt["buttons"]:
                b["kind"] = None if b["disabled"] else self._classify_button(b["label"], b["text"])
        return snapshot

    def approval_prompt(self) -> Optional[Dict[str, Any]]:
        return self.approval_snapshot()["prompt"]

    def click_point(self, x: int, y: int, *, tid: str, turn_key: str) -> Optional[str]:
        """Click the innermost button under a point with a full pointer sequence.

        Radix/Codex buttons ignore CDP mouse input, so the events are dispatched
        inside the page (same trick as _js_click).
        """
        return self.cdp.js("(() => {" + JS_UI + fr"""
            const hit = document.elementFromPoint({x}, {y});
            if (!hit) return null;
            const el = hit.closest('button,[role=button]');
            if (!el || !moreButton(el) || selectedId() !== {json.dumps(tid)} ||
                el.closest('[data-turn-key]')?.getAttribute('data-turn-key') !== {json.dumps(turn_key)})
              return null;
            const r = el.getBoundingClientRect();
            const o = {{bubbles: true, cancelable: true, clientX: r.left + r.width / 2,
                       clientY: r.top + r.height / 2, button: 0, pointerId: 1, isPrimary: true}};
            el.dispatchEvent(new PointerEvent('pointerdown', Object.assign({{pointerType: 'mouse'}}, o)));
            el.dispatchEvent(new MouseEvent('mousedown', o));
            el.dispatchEvent(new PointerEvent('pointerup', Object.assign({{pointerType: 'mouse'}}, o)));
            el.dispatchEvent(new MouseEvent('mouseup', o));
            el.dispatchEvent(new MouseEvent('click', o));
            return ((el.getAttribute('aria-label') || el.innerText || 'element') + '')
                .replace(/\s+/g, ' ').trim().slice(0, 60);
        }})()""")

    def approval_act(self, decision: str = "status", wait: float = 0.0,
                     poll: float = 0.15, clear_timeout: float = 1.5,
                     tid=None, prompt_id=None, cancelled=None) -> Dict[str, Any]:
        """Wait without occupying the window, then act on exactly one card."""
        decision = (decision or "status").strip().lower()
        aliases = {"approve": "approve", "allow": "approve", "yes": "approve", "允许": "approve",
                   "批准": "approve", "decline": "decline", "deny": "decline", "reject": "decline",
                   "no": "decline", "拒绝": "decline", "cancel": "decline"}
        want = aliases.get(decision)
        if not want and decision not in ("status", "probe"):
            raise ValueError("decision must be approve, decline or status")
        if want and (not tid or not prompt_id):
            raise ValueError("approve/decline 需要先读取并传入 thread 和 promptId")
        start = time.monotonic()
        deadline = start + max(0, wait)
        while True:
            if cancelled and cancelled():
                raise RuntimeError("已取消审批等待")
            snap = self.approval_snapshot()
            tid = tid or snap["tid"]
            if not tid or snap["tid"] != tid:
                raise RuntimeError("审批会话已切换，请核对目标会话。")
            prompt = snap["prompt"]
            if prompt or time.monotonic() >= deadline:
                break
            time.sleep(min(poll, max(0, deadline - time.monotonic())))
        result = {"tid": tid, "found": bool(prompt), "acted": False, "prompt": prompt,
                  "waited": round(time.monotonic() - start, 3)}
        if not prompt or not want:
            return result
        if prompt_id and prompt["promptId"] != prompt_id:
            return dict(result, reason="card_changed")
        if prompt.get("truncated") or not (prompt.get("text") or "").strip():
            return dict(result, reason="incomplete_prompt")
        choices = [i for i, b in enumerate(prompt["buttons"]) if b["kind"] == want]
        if len(choices) != 1 or prompt["acted"]:
            return dict(result, reason="already_acted" if prompt["acted"] else "ambiguous_button")
        action = {"tid": tid, "promptId": prompt["promptId"], "index": choices[0]}
        with UI_LOCK:
            if cancelled and cancelled():
                raise RuntimeError("已取消审批操作")
            clicked = self.approval_snapshot(action)
        if not clicked.get("clicked"):
            return dict(result, reason="card_changed")
        result.update(acted=True, decision=want, how="click", clicked=True, cleared=False)
        deadline = time.monotonic() + clear_timeout
        while True:
            snap = self.approval_snapshot()
            if snap["tid"] != tid:
                return dict(result, cleared=None, reason="view_changed")
            other = snap["prompt"]
            if not other or other["promptId"] != prompt["promptId"]:
                return dict(result, cleared=True, nextPrompt=other)
            if time.monotonic() >= deadline or (cancelled and cancelled()):
                return result
            time.sleep(0.075)

    @_ui_locked
    def send_to(self, needle: Optional[str], text: str, model: Optional[str] = None,
                effort: Optional[str] = None, timeout: float = 900.0, wait: bool = True,
                force: bool = False, progress: Optional[Any] = None,
                cancelled: Optional[Any] = None, expected_draft=None) -> Dict[str, Any]:
        """Open the target thread, type and submit as ONE atomic UI step.

        Several DSH sessions share this single window, so "open thread, release,
        then type" is precisely how a message gets posted into whatever thread
        another agent opened in between.  Resolving, switching, the draft check,
        typing and Enter all happen under UI_LOCK, and the landing thread is
        verified afterwards.

        needle=None means "whatever is open right now" - allowed, but reported
        back as usedCurrent so the caller can see how fragile that is.
        """
        if not (text or "").strip():
            raise RuntimeError("要发送的文本是空的；空内容 + Enter 可能把灰字建议当成消息发出去。")
        if cancelled and cancelled():
            raise RuntimeError("发送已取消（尚未操作界面）。")
        if model and effort:
            validate_effort(model, effort)
        target = None
        if needle:
            target = self.find_thread_strict(needle)
            self.open_thread(target["id"])
        st = self.state()
        if expected_draft is not None and (not st.get("draftChat") or
                any(st.get(k) != expected_draft.get(k) for k in ("tid", "model", "effort", "turnKey"))):
            raise RuntimeError("目标草稿已改变，未发送。")
        if target:
            got = self._tid_key(st.get("tid"))
            want = self._tid_key(target.get("id"))
            if got != want:
                raise RuntimeError(
                    "切换会话失败：期望 %s [%s]，实际停在 %s [%s]；没有发送任何东西。"
                    % ((target.get("title") or "")[:30], target.get("id"),
                       (st.get("title") or "")[:30], st.get("tid")))
        if st.get("stop"):
            raise RuntimeError(
                "会话 %r 仍在生成中；先停止（stop）或等它结束再发新消息。"
                % (st.get("title") or st.get("tid")))
        # st["draft"] is real typed text only; the auto-generated ghost suggestion
        # ("灰字草稿", Tab accepts it) is reported separately as st["ghost"].
        draft = (st.get("draft") or "").strip()
        if draft and not force:
            raise RuntimeError(
                "composer 里已有未发送的草稿，为避免覆盖已中止：%r\n"
                "确认可以丢弃就带 force=true 重试。" % draft[:80])
        if cancelled and cancelled():
            raise RuntimeError("发送已取消（尚未修改模型或推理档位）。")
        if model:
            self.set_model(model)
        if effort:
            self.set_effort(effort)
        if cancelled and cancelled():
            raise RuntimeError("发送已取消（模型或推理档位可能已改变，但尚未输入/发送）。")
        self.scroll_bottom()
        before = self.state()
        if before.get("tid") != st.get("tid") or before.get("stop"):
            raise RuntimeError("输入前会话或生成状态已变化，已中止投递。")
        if effort and before.get("effort") != normalize_effort(effort):
            raise RuntimeError("推理档位回读未通过，已中止投递。")
        if model and model_key(before.get("model")) != model_key(model):
            raise RuntimeError("模型回读未通过，已中止投递。")
        self.set_composer(text, force=force, expected_tid=before.get("tid"))
        typed = self.state()
        if typed.get("stop") or any(typed.get(k) != before.get(k) for k in ("tid", "model", "effort")):
            raise RuntimeError("输入期间会话、模型或推理档位有变化，未按发送键。")
        self._check_composer(text)
        if cancelled and cancelled():
            raise RuntimeError("发送已取消，保留未发送的输入，请核对草稿。")
        self.cdp.key("Enter", "Enter", 13)
        self.scroll_bottom()
        accepted = self._await_start(before, timeout=20.0)
        if not accepted.get("_started"):
            raise RuntimeError("未确认新一轮已开始，请核对投递结果，避免重发。")
        landed = accepted.get("tid") or before.get("tid")
        if target and self._tid_key(landed) != self._tid_key(target.get("id")):
            raise RuntimeError(
                "消息可能落到了别的会话：期望 %s [%s]，Enter 之后实际在 %s [%s]。"
                "历史里请核对，必要时用 stop / transcript 收尾。"
                % ((target.get("title") or "")[:30], target.get("id"),
                   (accepted.get("title") or "")[:30], landed))
        after = self.draft()
        out = {"sent": True, "waited": False,
               "tid": landed,
               "ghostBefore": bool(st.get("hasGhost")),
               "ghostNow": bool(after.get("hasGhost")),
               "turnKey": accepted.get("turnKey"),
               "generating": bool(accepted.get("stop")),
               "model": accepted.get("model"), "effort": accepted.get("effort"),
               "title": accepted.get("title"),
               "target": (target.get("id") if target else None),
               "usedCurrent": target is None}
        if not wait:
            return out
        if accepted.get("_started"):
            res = self.wait_thread(target["id"] if target else None,
                                   timeout=timeout, progress=progress)
        else:
            res = self.wait_reply(before, timeout=timeout, progress=progress)
        res.update({"sent": True, "waited": True, "target": out["target"],
                    "usedCurrent": out["usedCurrent"],
                    "ghostBefore": out["ghostBefore"],
                    "ghostNow": bool(self.draft().get("hasGhost"))})
        return res

    def send(self, text: str, timeout: float = 900.0, settle: float = 1.0,
             progress: Optional[Any] = None, wait: bool = True,
             cancelled: Optional[Any] = None, expected_draft=None) -> Dict[str, Any]:
        """Back-compat shim: send into whatever thread is currently open."""
        return self.send_to(None, text, timeout=timeout, wait=wait, progress=progress,
                            cancelled=cancelled, expected_draft=expected_draft)

    def _await_start(self, before: Dict[str, Any], timeout: float = 20.0,
                     poll: float = 0.3) -> Dict[str, Any]:
        """Return the state once the submitted turn visibly started."""
        deadline = time.monotonic() + timeout
        while True:
            st = self.state()
            same_target = (st.get("tid") and not st.get("draftChat") and
                           (before.get("draftChat") or st["tid"] == before.get("tid")))
            new_key = st.get("turnKey") and st["turnKey"] != before.get("turnKey")
            # Fast replies may skip the stop indicator and have no turn key.
            # A disappearing answer or an uncleared composer is not evidence.
            reply = (st.get("reply") or "").strip()
            fast_reply = (st.get("draft") == "" and reply and
                          (reply != (before.get("reply") or "").strip() or
                           st.get("turns", 0) > before.get("turns", 0)))
            if same_target and (st.get("stop") or new_key or fast_reply):
                return dict(st, _started=True)
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return dict(st, _started=False)
            time.sleep(min(poll, remaining))

    # -- multi-thread driving ------------------------------------------------
    def indicators(self) -> Dict[str, Any]:
        """Sidebar badges and native question cards in one renderer snapshot."""
        raw = self.cdp.js(JS_INDICATORS)
        try:
            return json.loads(raw) if raw else {}
        except Exception:
            return {}

    def answer_step(self, action):
        return self.cdp.json(_INDICATOR_SCRIPT.replace("QUESTION_ACTION", json.dumps(action)))

    def working(self) -> List[Dict[str, Any]]:
        """Threads that are generating right now, including background ones."""
        return [{"id": tid, "title": v.get("title")}
                for tid, v in self.indicators().items()
                if v.get("indicator") == "working"]

    def wait_thread(self, thread: Optional[str] = None, timeout: float = 900.0,
                    poll: float = 0.8,
                    progress: Optional[Any] = None) -> Dict[str, Any]:
        """Wait for the running turn of the given thread (default: the open one)."""
        start = time.time()
        if thread:
            self.open_thread(thread)
        st = self.state()
        tid = st.get("tid")
        if not st.get("stop"):
            return {"reply": st.get("reply") or "", "tid": tid, "title": st.get("title"),
                    "done": True, "alreadyDone": True,
                    "elapsed": round(time.time() - start, 1)}
        deadline = time.time() + timeout
        drift = 0
        while time.time() < deadline:
            ind = self.indicators().get(tid or "", {})
            if progress:
                progress(time.time() - start, self.state())
            if ind.get("indicator") != "working":
                break
            if self.state().get("tid") != tid and drift < 3:
                self.open_thread(tid)      # the view drifted elsewhere; come back
                drift += 1
                continue
            time.sleep(poll)
        return self.wait_reply(None, timeout=max(5.0, deadline - time.time()),
                               poll=poll, progress=progress)

    def stop_thread(self, thread: Optional[str] = None, timeout: float = 30.0,
                    poll: float = 0.5) -> Dict[str, Any]:
        """Press the composer stop button (never touches anything else)."""
        start = time.time()
        opened = None
        if thread:
            opened = self.open_thread(thread)
        st = self.state()
        if not st.get("stop"):
            return {"stopped": False, "wasGenerating": False, "tid": st.get("tid"),
                    "title": st.get("title"), "reply": st.get("reply") or "",
                    "hint": "该会话当前没有在生成；没有点击任何东西。"}
        tid = st.get("tid")
        if not tid or (opened and opened.get("tid") != tid):
            raise RuntimeError("停止目标已变化，已中止。")
        with UI_LOCK:
            hit = self.cdp.js(JS_CLICK_STOP.replace("EXPECTED_THREAD", json.dumps(tid)))
        if hit != "clicked":
            raise RuntimeError("无法确认目标会话的停止按钮。")
        deadline = time.time() + timeout
        still = True
        while time.time() < deadline:
            time.sleep(poll)
            st = self.state()
            if st.get("tid") != tid:
                raise RuntimeError("停止后会话切换，请核对原任务状态。")
            if not st.get("stop"):
                still = False
                break
        out = {"stopped": not still, "wasGenerating": True, "clicked": hit,
               "tid": st.get("tid"), "title": st.get("title"),
               "reply": st.get("reply") or "",
               "elapsed": round(time.time() - start, 1)}
        if still:
            out["hint"] = "点了停止但界面仍在生成（可能刚好结束，或点击没命中）。"
        if opened:
            out["opened"] = {"tid": opened.get("tid"), "title": opened.get("title")}
        return out

    def branch(self, thread: Optional[str] = None, turn: Optional[int] = None,
               timeout: float = 30.0, poll: float = 0.8) -> Dict[str, Any]:
        """Branch the conversation at an assistant message into a new thread.

        turn is 1-based; None/0 means the newest turn. The app's own
        branch-to-new-chat action is used, so the app copies the history.
        """
        start = time.time()
        if thread:
            self.open_thread(thread)
        src = self.state()
        src_tid = src.get("tid")
        if src.get("stop"):
            raise RuntimeError("会话仍在生成；等这轮结束（或先 stop）再分支。")
        idx = -1 if not turn else (turn - 1 if turn > 0 else turn)
        js = JS_BRANCH_HOVER.replace("TURN_INDEX", str(idx))
        with UI_LOCK:
            for _ in range(6):
                info = json.loads(self.cdp.js(js) or "{}")
                if info.get("error") != "no more-actions button":
                    break
                time.sleep(.12)
            if info.get("error"):
                raise RuntimeError("分支失败：%s（会话轮数 %s）"
                                   % (info.get("error"), info.get("turns")))
            if not src_tid or info.get("tid") != src_tid or self.state().get("tid") != src_tid:
                raise RuntimeError("分支会话已变化，已停止。")
            if not info.get("key") or not self.click_point(info["x"], info["y"], tid=src_tid, turn_key=info["key"]):
                raise RuntimeError("更多操作按钮或目标轮次已变化，未分支。")
            time.sleep(0.9)
            if self.state().get("tid") != src_tid:
                raise RuntimeError("分支菜单所属会话已变化，已停止。")
            clicked = json.loads(self.cdp.js(JS_BRANCH_CLICK.replace("EXPECTED_THREAD", json.dumps(src_tid))) or "{}")
            if clicked.get("error"):
                self.cdp.key("Escape", "Escape", 27)
                raise RuntimeError("分支菜单里没找到“分支到新聊天”：%s"
                                   % (clicked.get("items"),))
        deadline = time.time() + timeout
        st = src
        while time.time() < deadline:
            time.sleep(poll)
            st = self.state()
            if st.get("tid") and not st.get("draftChat") and st.get("tid") != src_tid:
                return {"branched": True, "from": src_tid, "thread": st.get("tid"),
                        "title": st.get("title"), "model": st.get("model"),
                        "effort": st.get("effort"),
                        "turn": None if idx < 0 else idx + 1,
                        "fromTurn": info.get("turns"),
                        "elapsed": round(time.time() - start, 1)}
        raise TimeoutError("点了分支，但界面没有切到新会话（源会话 %s）" % src_tid)

    def wait_reply(self, before: Optional[Dict[str, Any]] = None, timeout: float = 900.0,
                   poll: float = 0.8, idle_ticks: int = 3,
                   progress: Optional[Any] = None) -> Dict[str, Any]:
        before = before or {}
        base_key = before.get("turnKey")
        base_reply = before.get("reply") or ""
        start = time.time()
        last_len = -1
        same = 0
        reply = ""
        best = ""
        self.scroll_bottom()
        ticks = 0
        while time.time() - start < timeout:
            if ticks % 4 == 0:
                self.scroll_bottom()     # virtualised list: stay on the newest turn
            ticks += 1
            st = self.state()
            generating = st.get("stop")
            reply = st.get("reply") or ""
            if len(reply) > len(best):
                best = reply
            if progress:
                progress(time.time() - start, st)
            if st.get("mounted") and not st.get("turns") and not reply:
                # the transcript is re-rendering (all turns briefly collapse to
                # zero height); skip this poll instead of treating it as no reply
                time.sleep(poll)
                continue
            changed = st.get("turnKey") != base_key or reply != base_reply
            if not generating and changed and reply.strip():
                if len(reply) == last_len:
                    same += 1
                else:
                    same = 0
                if same >= idle_ticks - 1:
                    # Code blocks / markdown render a beat after the text: give
                    # them one settle window and keep polling if it grew.
                    time.sleep(0.7)
                    self.scroll_bottom()
                    st2 = self.state()
                    r2 = st2.get("reply") or ""
                    if len(r2) > len(reply) or st2.get("turnKey") != st.get("turnKey"):
                        reply, same, last_len = r2, 0, len(r2)
                        continue
                    return self._attach_artifacts(
                        {"reply": reply, "elapsed": round(time.time() - start, 1),
                         "tid": st.get("tid"), "turnKey": st.get("turnKey"),
                         "model": st.get("model"),
                         "effort": st.get("effort"), "title": st.get("title")})
                last_len = len(reply)
            else:
                same = 0
                last_len = len(reply)
            time.sleep(poll)
        if best.strip() and not self.state().get("stop"):
            return self._attach_artifacts(
                {"reply": best, "elapsed": round(time.time() - start, 1), "late": True,
                 "tid": self.state().get("tid")})
        raise TimeoutError(f"no reply after {timeout:.0f}s (last reply {len(reply)} chars)")

    def progress_lines(self) -> Dict[str, Any]:
        return self.cdp.json(JS_PROGRESS)

    def close(self) -> None:
        self.cdp.close()


# ------------------------------------------------------------------------- CLI
def _print_json(o: Any) -> None:
    print(json.dumps(o, ensure_ascii=False, indent=2))


def main(argv: Optional[List[str]] = None) -> int:
    ap = argparse.ArgumentParser(description="Drive the ChatGPT desktop app over CDP")
    ap.add_argument("--port", type=int, default=DEFAULT_PORT)
    ap.add_argument("--restart", action="store_true",
                    help="relaunch the app with the debug port if CDP is down")
    sub = ap.add_subparsers(dest="cmd", required=True)

    sub.add_parser("app", help="CDP/app health")
    sub.add_parser("list", help="projects + threads")
    sub.add_parser("state", help="current thread model/effort/reply length")
    p_open = sub.add_parser("open", help="open a thread by title substring or id")
    p_open.add_argument("thread")
    p_new = sub.add_parser("new", help="start a new chat")
    p_new.add_argument("--project", default=None)
    p_new.add_argument("--model", default=None)
    p_new.add_argument("--effort", default=None)
    p_new.add_argument("--text", default=None, help="prompt to send straight after creating the chat")
    p_new.add_argument("--json", action="store_true")
    p_set = sub.add_parser("set", help="change model / reasoning effort of the open thread")
    p_set.add_argument("--model", default=None)
    p_set.add_argument("--effort", default=None)
    p_send = sub.add_parser("send", help="send a prompt (optionally after opening a thread)")
    p_send.add_argument("text")
    p_send.add_argument("--thread", default=None)
    p_send.add_argument("--timeout", type=float, default=900.0)
    p_send.add_argument("--json", action="store_true")
    p_send.add_argument("--progress", action="store_true")
    p_send.add_argument("--model", default=None)
    p_send.add_argument("--effort", default=None)
    p_watch = sub.add_parser("watch", help="watch the running turn until it settles")
    p_watch.add_argument("--timeout", type=float, default=1800.0)
    p_ap = sub.add_parser("approve", help="approve / decline the pending approval card")
    p_ap.add_argument("--thread", help="full ID of the selected thread")
    p_ap.add_argument("--prompt-id", help="card ID returned by status")
    p_ap.add_argument("--decision", default="status",
                      choices=["status", "approve", "decline"],
                      help="status just reports; approve/decline act on the card")
    p_ap.add_argument("--wait", type=float, default=0.0,
                      help="seconds to wait for a card to show up")
    p_tr = sub.add_parser("transcript", help="dump the visible transcript")
    p_tr.add_argument("--limit", type=int, default=6)
    p_tr.add_argument("--json", action="store_true")

    args = ap.parse_args(argv)

    if args.cmd == "app":
        alive = cdp_alive(args.port)
        print(json.dumps({"cdp": alive, "port": args.port, "running": app_running()}))
        if not alive and args.restart:
            print(relaunch_with_debug(args.port))
            c = CDP(args.port)
            wait_ready(c)
            print("ready")
        return 0

    g = ChatGUI(args.port, args.restart)
    try:
        if args.cmd == "list":
            data = g.sections()
            running_threads = g.threads()
            _print_json({"projects": [p["label"] for p in data["projects"]],
                         "sections": data["sections"],
                         "threads": [{"id": t["id"], "title": t["title"],
                                      "section": t.get("section"),
                                      "inProject": t.get("inProject"),
                                      "selected": t["selected"]}
                                     for t in running_threads]})
        elif args.cmd == "state":
            _print_json(g.state())
        elif args.cmd == "open":
            _print_json(g.open_thread(args.thread))
        elif args.cmd == "new":
            st = g.new_chat(args.project)
            if not st.get("fresh"):
                raise RuntimeError("未确认新会话，已停止。")
            out: Dict[str, Any] = {"thread": st.get("tid"), "title": st.get("title")}
            if args.model:
                out["model"] = g.set_model(args.model)
            if args.effort:
                out["effort"] = g.set_effort(args.effort)
            if args.text:
                t0 = time.time()
                res = g.send(args.text, timeout=900.0)
                res["wall"] = round(time.time() - t0, 1)
                out.update(res)
                out["thread"] = res.get("tid") or out.get("thread")
            _print_json(out)
        elif args.cmd == "set":
            out: Dict[str, Any] = {}
            if args.model:
                out["model"] = g.set_model(args.model)
            if args.effort:
                out["effort"] = g.set_effort(args.effort)
            _print_json(out or g.state())
        elif args.cmd == "send":
            if args.thread:
                g.open_thread(args.thread)
            if args.model:
                print(json.dumps({"model": g.set_model(args.model)}, ensure_ascii=False), file=sys.stderr)
            if args.effort:
                print(json.dumps({"effort": g.set_effort(args.effort)}, ensure_ascii=False), file=sys.stderr)
            t0 = time.time()
            reporter = None
            if args.progress:
                last = [0.0]

                def reporter(elapsed: float, st: Dict[str, Any]) -> None:
                    if elapsed - last[0] < 1.5:
                        return
                    last[0] = elapsed
                    p = g.progress_lines()
                    status = (p.get("disclosure") or "")
                    if not status:
                        line = [x["t"] for x in p.get("lines", []) if x["t"]]
                        status = line[-1] if line else ""
                    print(f"  [{elapsed:5.1f}s] gen={st.get('stop')} chars={st.get('replyLen')} "
                          f"turn={str(st.get('turnKey'))[-12:]} {status[:60]}", file=sys.stderr)
            res = g.send(args.text, timeout=args.timeout, progress=reporter)
            res["wall"] = round(time.time() - t0, 1)
            if args.json:
                _print_json(res)
            else:
                print(res["reply"])
        elif args.cmd == "approve":
            if args.decision == "status":
                p = g.approval_prompt()
                _print_json({"found": bool(p), "prompt": p})
            else:
                _print_json(g.approval_act(args.decision, wait=args.wait,
                                           tid=(args.thread or "").removeprefix("local:"), prompt_id=args.prompt_id))
        elif args.cmd == "watch":
            res = g.wait_reply(timeout=args.timeout,
                               progress=lambda e, s: print(
                                   f"  [{e:5.1f}s] gen={s.get('stop')} chars={s.get('replyLen')}",
                                   file=sys.stderr))
            _print_json(res)
        elif args.cmd == "transcript":
            turns = [t for t in g.transcript() if t["user"] or t["assistant"]]
            if args.json:
                _print_json(turns[-args.limit:])
            else:
                for t in turns[-args.limit:]:
                    print("=" * 70)
                    print("USER:", t["user"][:600])
                    print("-" * 70)
                    print("ASSISTANT:", t["assistant"][:1200])
                    if t.get("duration"):
                        print("(", t["duration"], ")")
    finally:
        g.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
