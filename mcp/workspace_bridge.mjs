// Each agent gets its own view of the two routing tools. The bound function
// consults the *calling* session on every execution, including inherited tools.
import { writeFileSync } from 'node:fs';
import { randomUUID } from 'node:crypto';

export const name = 'chatgpt-workspace-bridge';
export const inject = ['workingDirectory', 'agents', 'tools', 'userQuestions'];
const names = ['mcp__chatgpt__workspace', 'mcp__chatgpt__new_chat'];

async function askDestination(value, questions, exec) {
  if (!questions || !exec.agent || exec.signal?.aborted ||
      value?.content?.length !== 1 || value.content[0].type !== 'text') return value;
  let data;
  try { data = JSON.parse(value.content[0].text); } catch { return value; }
  if (data?.needsWorkspace !== true || data.sent !== false || data.matched !== false ||
      !Array.isArray(data.choices)) return value;
  // Only a completed response to this exact question can authorize a retry.
  delete data.selectedProject;
  delete data.workspaceReply;
  const options = data.choices.filter(c => c?.id && c.label && Array.isArray(c.roots))
    .map(c => ({id:c.id, label:c.label + ' [' + c.id + ']', description:c.roots.join('、') || '未取得根目录'}));
  const id = 'workspace_' + randomUUID().replaceAll('-','');
  const question = {
    id, header:'ChatGPT 工作区',
    question:[data.workspacePath, data.message, '这次要在哪个 ChatGPT 工作区创建会话？'].filter(Boolean).join('\n'),
    options:[...options.map(({label,description}) => ({label,description})), {label:'暂不创建'}]
  };
  try {
    const answer = await questions.ask({agent:exec.agent,signal:exec.signal,questions:[question]});
    exec.signal?.throwIfAborted?.();
    const item = !answer?.pending && Array.isArray(answer?.answers) && answer.answers.length === 1
      ? answer.answers[0] : null;
    const valid = item?.id === id && !item.pending &&
      (item.selected == null || Array.isArray(item.selected)) &&
      (item.custom == null || typeof item.custom === 'string');
    const selected = valid && item.selected?.length === 1
      ? options.filter(o => o.label === item.selected[0]) : [];
    if (answer?.pending || (item?.id === id && item.pending)) {
      data.nextAction = 'pending';
    } else if (selected.length === 1 && !item.custom) {
      data.selectedProject = selected[0].id;
      data.nextAction = 'retry_new_chat_with_selected_project';
    } else if (valid && !item.selected?.length && item.custom?.trim()) {
      data.workspaceReply = item.custom;
      data.nextAction = 'check_user_reply';
    } else {
      data.nextAction = 'skipped';
    }
  } catch (error) {
    if (exec.signal?.aborted) throw error;
    data.nextAction = /SKIP|CANCEL|ABORT/.test(error?.code ?? '') ? 'skipped' : 'ask_user_question';
  }
  return {...value,content:[{type:'text',text:JSON.stringify(data)}]};
}

export function withWorkspace(definition, directories, questions) {
  return {
    ...definition,
    async execute(args, exec) {
      const agent = exec.agent, session = agent?.session;
      const checkCaller = () => {
        if (exec.agent !== agent || agent?.session !== session)
          throw new Error('调用方会话已更换，已停止工作区操作。请核实原会话，勿重复投递。');
      };
      exec.signal?.throwIfAborted?.();
      let params = args;
      if (!(typeof args?.project === 'string' && args.project.trim())) {
        let host = session && directories.host?.(session);
        if (host?.then) host = await host;
        // Never reuse a path guessed by the model or one belonging to a remote host.
        let workspacePath = session && !host && directories.get(session);
        if (workspacePath?.then) workspacePath = await workspacePath;
        checkCaller();
        params = {...args, workspacePath:typeof workspacePath === 'string' ? workspacePath : ''};
      }
      exec.signal?.throwIfAborted?.();
      const value = await definition.execute(params, exec);
      checkCaller();
      if (definition.name !== 'mcp__chatgpt__new_chat') return value;
      const result = await askDestination(value,questions,exec);
      checkCaller();
      return result;
    }
  };
}

export function install(ctx, report = () => {}) {
  const agents = new Map();
  const failures = new Map();
  let stopped = false, queued = false;
  const lookup = (name, agent) => typeof ctx.tools.registered === 'function'
    ? ctx.tools.registered(name,agent) : ctx.tools.get(name,agent);

  function release(agent) {
    failures.delete(agent);
    const entries = agents.get(agent);
    if (!entries) return;
    agents.delete(agent);
    for (const binding of entries.values()) binding.dispose();
  }

  function attach(agent) {
    if (stopped || !agent?.ctx?.tools) return;
    let entries = agents.get(agent);
    if (!entries) agents.set(agent, entries = new Map());
    for (const name of names) {
      const original = lookup(name);
      const previous = entries.get(name);
      if (previous && original === previous.original) continue;
      if (previous) {
        previous.dispose();
        entries.delete(name);
      }
      // Respect restricted tools, other plugins' replacements, and older MCP servers.
      if (!original?.parameters?.properties?.workspacePath || lookup(name,agent) !== original) continue;
      const wrapped = withWorkspace(original, ctx.workingDirectory, ctx.userQuestions);
      const dispose = agent.ctx.tools.register(wrapped);
      entries.set(name,{original,dispose});
    }
  }

  function refresh(agent) {
    try {
      attach(agent);
      failures.delete(agent);
    }
    catch (error) {
      // The raw MCP still refuses to guess a directory. A failed extension must
      // not prevent a user from starting an unrelated DSH session.
      failures.set(agent,error?.name || 'registration_error');
    }
  }

  function status() {
    const active = [...agents.values()];
    const counts = names.map(name => active.filter(entries => entries.has(name)).length);
    // Restricted agents with no access to these tools are normal. At least one
    // agent must actually have both wrappers before advertising a healthy bridge.
    const ready = active.some(entries => names.every(name => entries.has(name)));
    const state = stopped ? 'stopped' : failures.size ? 'degraded' : ready ? 'ready' : 'unavailable';
    report(state, {agents:agents.size,workspace:counts[0],new_chat:counts[1],
      registrationErrors:failures.size, failure:failures.values().next().value});
  }

  function sync() {
    if (stopped) return;
    for (const agent of ctx.agents.list()) refresh(agent);
    status();
  }

  ctx.on('agent/created', ({agent}) => { refresh(agent); status(); });
  ctx.on('agent/pre-step', ({agent},next) => { refresh(agent); status(); return next(); });
  ctx.on('agent/disposed', ({agent}) => { release(agent); status(); });
  ctx.on('tools/change', () => {
    if (queued || stopped) return;
    queued = true;
    queueMicrotask(() => {
      try { sync(); } finally { queued = false; }
    });
  });
  ctx.effect(() => () => {
    stopped = true;
    for (const agent of agents.keys()) release(agent);
    status();
  });
  sync();
}

export function apply(ctx) {
  let last = '';
  install(ctx,(state,detail) => {
    const info = JSON.stringify({pid:process.pid,state,detail});
    if (info === last) return;
    try {
      writeFileSync(new URL('./.workspace-bridge.json',import.meta.url),info);
      last = info;
    } catch { /* Routing does not require a writable installation directory. */ }
  });
}
