// DSH Cordis plugin. Never inspect assistant prose or operate on approval cards.
import { writeFileSync } from 'node:fs';

export const name = 'chatgpt-question-bridge';
export const inject = ['userQuestions'];

const tools = /^mcp__chatgpt__(?:follow|question|wait|send|new_chat|reply|iterate)$/;
const threadId = /^[\da-f]{8}(?:-[\da-f]{4}){3}-[\da-f]{12}$/i;
const questionId = /^q_[\da-f]{32}$/;
const nonempty = s => typeof s === 'string' && s.trim().length > 0;
const validIds = row => typeof row?.tid === 'string' && threadId.test(row.tid) &&
  typeof row.questionId === 'string' && questionId.test(row.questionId);

function toQuestion(row) {
  if (row?.relay !== 'chatgpt.input.v1' || row.status !== 'input' ||
      row.needsAttention !== true || !validIds(row) || row.inputIssue) return;
  const list = row.askUserQuestion?.questions;
  if (!Array.isArray(list) || list.length !== 1) return;
  const q = list[0];
  if (q?.id !== row.questionId || !nonempty(q.question)) return;
  const header = [row.title || row.tid.slice(0,8), q.header].filter(nonempty).join(' · ');
  const item = {id:q.id, question:q.question, header};
  if (q.options !== undefined) {
    if (!Array.isArray(q.options) || q.options.some(o => !nonempty(o?.label)) ||
        new Set(q.options.map(o => o.label)).size !== q.options.length) return;
    item.options = q.options.map(({label,description}) =>
      nonempty(description) ? {label,description} : {label});
  }
  if (q.multi_select === true) item.multiSelect = true;
  return item;
}

// DSH's QuestionComposer strips "（推荐）"/"(recommended)" from a submitted
// option label (see parseRecommendedLabel there) unless that would collide with
// another option's literal label. Map the returned value back to our original
// label exactly the way DSH's recordedOptionLabel does.
const recommendedSuffix = /\s*(?:\((?:recommended|推荐)\)|（(?:recommended|推荐)）)\s*$/i;

function optionLabelFor(item, value) {
  const options = item.options ?? [];
  const exact = options.find(o => o.label === value);
  if (exact) return exact.label;
  const stripped = options.filter(o => o.label.replace(recommendedSuffix, '') === value);
  return stripped.length === 1 ? stripped[0].label : null;
}

function acceptAnswer(row, item, answer) {
  const selected = answer?.selected ?? [];
  const custom = answer?.custom;
  if (!answer || answer.pending || !Array.isArray(selected) || selected.some(s => !nonempty(s)) ||
      (custom != null && typeof custom !== 'string')) {
    row.relayState = 'check_answer';
    return;
  }
  const mapped = selected.map(s => optionLabelFor(item, s));
  if (mapped.some(s => s === null) || new Set(mapped).size !== mapped.length ||
      (!item.multiSelect && mapped.length + Number(nonempty(custom)) > 1)) {
    row.relayState = 'check_answer';
    return;
  }
  if (!mapped.length && !nonempty(custom)) {
    row.relayState = 'skipped';
    row.nextAction = 'chatgpt_question_still_open';
    return;
  }
  row.relayState = 'answered';
  row.userAnswer = {thread:row.tid, questionId:item.id, selected:mapped};
  if (nonempty(custom)) row.userAnswer.custom = custom;
  row.nextAction = 'mcp__chatgpt__answer';
}

// An answer from DSH only supplies arguments for the separate MCP call.
// A click can still be in flight or blocked by a changed card. Never replay it
// automatically, and never let a late failed duplicate undo a confirmed reply.
function acknowledge(seen, result, owner) {
  if (!seen || !validIds(result)) return;
  const entry = seen.get(result.questionId);
  if (!entry || entry.owner !== owner || entry.tid !== result.tid || entry.state === 'already_delivered') return;
  if (result.acted === true) {
    entry.state = result.cleared === true ? 'already_delivered' : 'unconfirmed';
  } else if (result.acted === false && ['awaiting_confirmation','manual_pending','retry_answer'].includes(entry.state)) {
    entry.state = result.reason === 'stale' ? 'unconfirmed' : 'retry_answer';
  }
}

export function register(ctx) {
  // Keep only identifiers and delivery states, never question text or answers.
  const deliveries = new WeakMap();
  const sessionIds = new WeakMap();
  function ownerOf(session) {
    if (!session || typeof session !== 'object') return session;
    if (!sessionIds.has(session)) sessionIds.set(session, Symbol());
    return sessionIds.get(session);
  }
  ctx.on('tools/post-execute', async (exec, result, next) => {
    const agent = exec.agent, session = agent?.session;
    const decision = await next();
    const acknowledging = exec.name === 'mcp__chatgpt__answer';
    // run_code supplies a parent even for a legitimate MCP invocation.
    // Scope by exact tool name, calling agent and validated payload instead.
    if (decision.kind !== 'accept' || result.isError || (!acknowledging && !tools.test(exec.name)) ||
        !agent || exec.signal?.aborted ||
        Object.hasOwn(decision,'value')) return decision;
    const changedCaller = () => exec.agent !== agent || agent.session !== session;
    const sessionError = () => new Error('调用方会话已更换，已停止提问回传。请核实原会话，勿重复提交。');
    if (changedCaller()) throw sessionError();
    const owner = ownerOf(session);
    const content = decision.content ?? result.content;
    if (content?.length !== 1 || content[0].type !== 'text' || typeof content[0].text !== 'string' ||
        (!acknowledging && !content[0].text.includes('"chatgpt.input.v1"'))) return decision;
    let data;
    try { data = JSON.parse(content[0].text); } catch { return decision; }
    if (acknowledging) {
      acknowledge(deliveries.get(agent), data, owner);
      return decision;
    }
    const rows = exec.name === 'mcp__chatgpt__follow' ? data?.threads : [data];
    if (!Array.isArray(rows)) return decision;
    let seen = deliveries.get(agent);
    if (!seen) deliveries.set(agent, seen = new Map());
    // A reused agent must not expose a previous session's card or accept a
    // response for it. Check the whole batch before reserving any new IDs.
    if (rows.some(row => seen.has(row?.questionId) && seen.get(row.questionId).owner !== owner))
      throw sessionError();
    const batch = [];
    let changed = false;
    for (const row of rows) {
      const q = toQuestion(row);
      if (!q) continue;
      changed = true;
      // DSH answers identify only a question ID. Bind it to the first thread
      // before awaiting ask(), including concurrent or reordered snapshots.
      const previous = seen.get(q.id);
      if (previous) {
        row.relayState = previous.tid === row.tid ? previous.state : 'check_answer';
        if (['retry_answer','unconfirmed','awaiting_confirmation','manual_pending'].includes(row.relayState)) {
          row.nextAction = 'verify_original_card';
        } else if (row.relayState === 'skipped') {
          row.nextAction = 'chatgpt_question_still_open';
        }
        continue;
      }
      const entry = {tid:row.tid,state:'pending',owner};
      seen.set(q.id,entry);
      batch.push([row,q,entry]);
    }
    if (!changed) return decision;
    if (batch.length) {
      try {
        const result = await ctx.userQuestions.ask({
          questions:batch.map(([,q]) => q), agent, signal:exec.signal
        });
        if (changedCaller()) throw sessionError();
        if (exec.signal?.aborted) throw new Error('cancelled');
        for (const [row,q,entry] of batch) {
          if (entry.state !== 'pending') {
            row.relayState = entry.state;
            continue;
          }
          const matches = Array.isArray(result?.answers) ? result.answers.filter(a => a?.id === q.id) : [];
          acceptAnswer(row,q,!result?.pending && matches.length === 1 ? matches[0] : undefined);
          entry.state = row.relayState === 'answered' ? 'awaiting_confirmation' : row.relayState;
        }
      } catch (error) {
        if (changedCaller()) {
          for (const [,,entry] of batch) {
            if (entry.state === 'pending') entry.state = 'check_answer';
          }
          throw sessionError();
        }
        for (const [row,q,entry] of batch) {
          if (entry.state !== 'pending') {
            row.relayState = entry.state;
            continue;
          }
          if (exec.signal?.aborted) {
            seen.delete(q.id);
            continue;
          }
          if (/SKIP|CANCEL|ABORT/.test(error?.code ?? '')) {
            row.relayState = 'skipped';
            row.nextAction = 'chatgpt_question_still_open';
            entry.state = 'skipped';
          } else {
            row.nextAction = error?.code === 'NO_PROVIDER' ? 'ask_in_source_conversation' : 'ask_user_question';
            // Hand off exactly once, but leave the original question in
            // subsequent snapshots for recovery by the same DSH session.
            entry.state = 'manual_pending';
          }
        }
        if (exec.signal?.aborted) return decision;
      }
      if (seen.size > 512) {
        // Only evict delivered answers: skipped / check_answer cards are still
        // live in ChatGPT and must not be asked again after eviction.
        for (const [key,{state}] of seen) {
          if (state === 'already_delivered') seen.delete(key);
          if (seen.size <= 384) break;
        }
      }
    }
    return {...decision, content:[{type:'text', text:JSON.stringify(data)}]};
  });
}

export function apply(ctx) {
  register(ctx);
  // PID only. The MCP status probe compares this to its own parent process.
  try { writeFileSync(new URL('./.question-bridge.pid',import.meta.url), String(process.pid)); }
  catch { /* reporting is optional */ }
}
