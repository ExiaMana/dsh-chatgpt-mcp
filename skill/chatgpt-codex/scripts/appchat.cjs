#!/usr/bin/env node
/**
 * appchat.cjs - drive the local ChatGPT desktop app's own codex app-server.
 *
 * Fallback only. App-server threads may not appear immediately in the GUI.
 *
 * Usage:
 *   node appchat.cjs --text "hi"                     # new thread, auto project by cwd
 *   node appchat.cjs --text "again" --thread <id>    # continue that thread
 *
 * stdout: the assistant's final message only.
 * stderr: one JSON line of metadata (threadId, turnId, projectId, durationMs).
 */
'use strict';
const { spawn } = require('child_process');
const fs = require('fs');
const os = require('os');
const path = require('path');

const options = new Map();
for (let i = 2; i < process.argv.length; ++i) {
  const key = process.argv[i];
  if (!/^--(?:text|thread|model|effort|cwd|project|timeout|codex|debug)$/.test(key) ||
      options.has(key) || (key !== '--debug' && i + 1 === process.argv.length)) {
    console.error('Invalid or duplicate option');
    process.exit(2);
  }
  options.set(key, key === '--debug' ? true : process.argv[++i]);
}
function arg(name, def) { return options.get('--' + name) ?? def; }

const OPT = {
  text: arg('text', ''),
  thread: arg('thread', ''),
  model: arg('model', 'gpt-6.2-sol'),
  effort: arg('effort', 'low'),
  cwd: arg('cwd', process.cwd()),
  project: arg('project', 'auto'),   // auto | none | <project id>
  timeoutMs: Number(arg('timeout', '900000')), // milliseconds per RPC and for the whole turn
  codex: arg('codex', ''),
  debug: options.has('--debug'),
};
if (!OPT.text.trim() || !Number.isSafeInteger(OPT.timeoutMs) || OPT.timeoutMs <= 0 || OPT.timeoutMs > 2147483647) {
  console.error('Invalid --text or --timeout'); process.exit(2);
}

// Never rewrite a requested effort. Reject known incompatible CLI values
// before creating or resuming a thread. The server checks other model pairs.
OPT.effort = OPT.effort.trim().toLowerCase();
if (!OPT.effort || OPT.effort === 'minimal' ||
    (OPT.effort === 'none' && /(^|[-.])sol$/i.test(OPT.model))) {
  console.error('未投递。请为 ' + OPT.model + ' 明确选择受支持的推理档位，当前值为 ' + JSON.stringify(OPT.effort));
  process.exit(2);
}

function findCodex() {
  if (OPT.codex && fs.existsSync(OPT.codex)) return OPT.codex;
  if (process.env.CODEX_CLI_PATH && fs.existsSync(process.env.CODEX_CLI_PATH)) return process.env.CODEX_CLI_PATH;
  const base = path.join(os.homedir(), 'AppData', 'Local', 'OpenAI', 'Codex', 'bin');
  if (!fs.existsSync(base)) return 'codex';
  const cands = fs.readdirSync(base)
    .map(d => path.join(base, d, 'codex.exe'))
    .filter(p => { try { return fs.statSync(p).size > 50 * 1024 * 1024; } catch (_) { return false; } })
    .map(p => ({ p, t: fs.statSync(p).mtimeMs }))
    .sort((a, b) => b.t - a.t);
  if (!cands.length) return 'codex';
  return cands[0].p; // newest version hash dir wins
}

const meta = { threadId: null, turnId: null, projectId: null, durationMs: null, error: null };
function report(code) { process.stderr.write(JSON.stringify(meta) + '\n'); process.exit(code); }

(async () => {
  let child, buf = '', finished = false;
  const pending = new Map();
  // Notifications can precede the turn/start response, even in another
  // chunk. Store only the relevant fields, never infer the new turn ID.
  const turns = new Map();
  let waitingForFinal = false;
  let seq = 0;

  function send(method, params) {
    const id = ++seq;
    return new Promise((res, rej) => {
      pending.set(id, { res, rej, method });
      setTimeout(() => { if (pending.delete(id)) rej(new Error('timeout: ' + method)); }, OPT.timeoutMs);
      child.stdin.write(JSON.stringify({ jsonrpc: '2.0', id, method, params }) + '\n');
    });
  }
  // Close stdin first and let the server shut down on its own: a hard kill leaves
  // the thread marked "already has an active writer" for the next app-server.
  function done(code) {
    if (finished) return;
    finished = true;
    let reported = false;
    const finish = () => { if (!reported) { reported = true; report(code); } };
    child.once('exit', () => setTimeout(finish, 100));
    try { child.stdin.end(); } catch (_) {}
    setTimeout(() => { try { child.kill(); } catch (_) {} }, 6000);
    setTimeout(finish, 9000);
  }

  function collectNotification({method, params: p}) {
    if (!meta.threadId || p?.threadId !== meta.threadId) return;
    const id = p.turnId ?? p.turn?.id;
    if (typeof id !== 'string' || !id || (meta.turnId && id !== meta.turnId) ||
        (p.turn?.id != null && p.turn.id !== id)) return;
    if (method === 'item/completed') {
      if (p.item?.type !== 'agentMessage') return;
    } else if (method !== 'turn/completed' || !p.turn) return;

    if (!turns.has(id)) {
      if (turns.size >= 64) {
        meta.error = 'Too many unconfirmed turns. Check the original thread.';
        done(1);
        return;
      }
      turns.set(id, {reply:'', legacy:'', phased:false, completion:null});
    }
    const state = turns.get(id);
    if (method === 'item/completed') {
      const {phase} = p.item;
      const text = typeof p.item.text === 'string' ? p.item.text : '';
      if (phase == null) state.legacy = text;
      else {
        state.phased = true;
        if (phase === 'final_answer') state.reply = text;
      }
    } else {
      const {status, durationMs, error} = p.turn;
      state.completion = {status, durationMs, error};
    }
  }

  function finishIfReady(graceExpired = false) {
    if (finished || !meta.turnId) return;
    const state = turns.get(meta.turnId);
    const t = state?.completion;
    if (!t) return;
    meta.durationMs = t.durationMs ?? null;
    if (t.status !== 'completed' || t.error) {
      meta.error = 'turn status: ' + t.status + ' ' + JSON.stringify(t.error || null);
      const bad = /Unsupported value: '([^']+)' is not supported with the '([^']+)' model/.exec(meta.error);
      if (bad) meta.error += ' | 请核对模型 ' + bad[2] + ' 的档位及该会话的历史参数。';
      return done(1);
    }
    // The final item can arrive in another chunk after turn/completed.
    // Wait briefly once, even for a phase-less candidate. Legacy servers
    // omit phase throughout the turn and may send several agent messages.
    if (!state.reply.trim() && !graceExpired) {
      if (!waitingForFinal) {
        waitingForFinal = true;
        setTimeout(() => finishIfReady(true), Math.min(1000, OPT.timeoutMs));
      }
      return;
    }
    const reply = state.phased ? state.reply : state.legacy;
    if (!reply.trim()) {
      meta.error = 'Final answer unconfirmed. Check the original thread before retrying.';
      return done(1);
    }
    process.stdout.write(reply + '\n');
    done(0);
  }

  // An existing writer owns the lock. Never delete it or submit a replacement turn.
  async function resumeThread(threadId) {
    try {
      return await send('thread/resume', { threadId });
    } catch (e) {
      if (!/already has an active writer/.test(e.message)) throw e;
      throw new Error('Thread already has an active writer. Check the original session before continuing.');
    }
  }

  const exe = findCodex();
  child = spawn(exe, ['app-server'], { stdio: ['pipe', 'pipe', 'pipe'], windowsHide: true });
  child.once('error', error => { meta.error = error.message; report(1); });
  if (OPT.debug) child.stderr.on('data', b => process.stderr.write('[stderr] ' + b));
  else child.stderr.resume();
  child.stdout.setEncoding('utf8');
  child.stdin.on('error', error => { if (!finished) { meta.error = error.message; done(1); } });

  child.on('exit', c => { if (!finished) { meta.error = meta.error || ('app-server exited: ' + c); done(1); } });
  child.stdout.on('data', chunk => {
    buf += chunk.toString('utf8');
    let nl;
    while ((nl = buf.indexOf('\n')) >= 0) {
      const line = buf.slice(0, nl).trim(); buf = buf.slice(nl + 1);
      if (!line) continue;
      let m; try { m = JSON.parse(line); } catch (_) { continue; }
      if (!m || typeof m !== 'object') continue;
      if (finished) return;
      if (!m.method && m.id !== undefined && pending.has(m.id)) {
        const p = pending.get(m.id); pending.delete(m.id);
        if (m.error) p.rej(new Error(p.method + ': ' + (m.error.message || JSON.stringify(m.error))));
        else p.res(m.result);
        continue;
      }
      collectNotification(m);
    }
    finishIfReady();
  });

  try {
    await send('initialize', {
      clientInfo: { name: 'codex_vscode', title: 'Codex VS Code Extension', version: '0.171.0-alpha.13.2' },
      capabilities: { experimentalApi: true },   // required for thread/start.projectId
    });

    // Projects live in the app-server store; look the target up rather than inventing an id.
    let projectId = null;
    if (!OPT.thread && OPT.project !== 'none') {
        const pl = await send('project/list', {});
        const projects = (pl && pl.data) || [];
        const norm = p => {
          if (!p || !path.isAbsolute(p)) return null;
          try {
            const real = fs.realpathSync.native(p);
            return process.platform === 'win32' ? real.toLowerCase() : real;
          } catch { return null; }
        };
        const cwd = norm(path.resolve(OPT.cwd));
        if (!cwd) throw new Error('Workspace inaccessible');
        const matches = projects.filter(p => (OPT.project === 'auto' || p.id === OPT.project) &&
          (p.roots || []).some(r => norm(r.path) === cwd));
        if (matches.length !== 1) throw new Error('No unique project for this folder. Use the ChatGPT MCP to resolve it.');
        projectId = matches[0].id;
    }
    meta.projectId = projectId;

    let threadId = OPT.thread;
    if (threadId) {
      await resumeThread(threadId);
    } else {
      const ts = await send('thread/start', {
        cwd: OPT.cwd,
        model: OPT.model,
        approvalPolicy: 'never',
        sandbox: 'read-only',
        threadSource: 'vscode',          // <-- makes it look like a desktop-app thread
        ...(projectId ? { projectId } : {}),
        config: { model_reasoning_effort: OPT.effort },
      });
      threadId = (ts.thread && (ts.thread.id || ts.thread.threadId)) || ts.threadId;
      if (!threadId) throw new Error('no thread id in thread/start response');
    }
    meta.threadId = threadId;

    setTimeout(() => {
      // The final-item grace period must never extend the caller's deadline.
      finishIfReady(true);
      if (!finished) { meta.error = 'Turn completion unconfirmed. Check the thread before retrying.'; done(1); }
    }, OPT.timeoutMs);
    const turn = await send('turn/start', {
      threadId,
      input: [{ type: 'text', text: OPT.text }],
      ...(!OPT.thread ? {cwd: OPT.cwd} : {}),
      model: OPT.model,
      effort: OPT.effort,
      approvalPolicy: 'never',
      sandboxPolicy: { type: 'readOnly' },
    });
    const id = turn?.turn?.id ?? turn?.turnId;
    if (typeof id !== 'string' || !id || (turn.turnId != null && turn.turnId !== id) ||
        (turn.threadId != null && turn.threadId !== threadId)) {
      throw new Error('Turn ID unconfirmed. Check the original session.');
    }
    meta.turnId = id;
    for (const key of turns.keys()) if (key !== id) turns.delete(key);
    finishIfReady();
  } catch (e) {
    if (finished) return;
    meta.error = e.message;
    process.stderr.write('[error] ' + e.message + '\n');
    done(1);
  }
})();
