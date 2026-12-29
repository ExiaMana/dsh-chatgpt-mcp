// Run inside the ChatGPT renderer. Only inspect native user-input panels.
// The sidebar can be a frame behind, or still say "working" for async requests.
((rows, action) => {
  const selector = '[data-codex-composer-request-navigation]';
  const inactive = '[data-app-shell-active-page="false"],[hidden],[inert],[aria-hidden="true"]';
  const sensitive = 'input[type="password"],[autocomplete~="one-time-code" i],[data-secret="true"],[data-is-secret="true"]';
  const text = el => (el?.innerText || el?.textContent || '').trim();
  const attr = (el, key) => (el.getAttribute(key) || '').trim();
  const visible = el => {
    if (!el || el.closest(inactive) ||
        (el.ownerDocument?.defaultView && el.checkVisibility?.({visibilityProperty:true,opacityProperty:true}) === false)) return false;
    const r = el.getBoundingClientRect();
    return r.width > 4 && r.height > 4;
  };
  const disabled = el => !visible(el) || el.disabled || attr(el, 'aria-disabled') === 'true';
  const selected = Object.keys(rows).filter(tid => rows[tid].selected);
  const foreground = selected.length === 1 ? selected[0] : null;
  const panels = new Map();
  const fail = reason => ({acted: false, reason});

  for (const panel of document.querySelectorAll(selector)) {
    if (!panel.matches?.(selector) || panel.closest('[data-codex-approval-surface]') ||
        panel.querySelector('[data-codex-approval-surface]') ||
        panel.matches('[inert],[aria-busy="true"]')) continue;
    const root = panel.closest('[data-request-input-activity-root]');
    const owners = new Set([...(root?.querySelectorAll('[data-response-update-thread]') || [])]
      .map(el => attr(el, 'data-response-update-thread').replace(/^local:/, '')).filter(Boolean));
    const active = visible(panel);
    // Never infer ownership from which thread a caller asked about.
    if (owners.size > 1 || (!active && (!owners.size || !panel.closest('[data-app-shell-active-page="false"]')))) continue;
    const tid = owners.values().next().value || foreground;
    if (!tid || (!Object.hasOwn(rows,tid) && !/^[\da-f]{8}(?:-[\da-f]{4}){3}-[\da-f]{12}$/i.test(tid)) ||
        (active && foreground && foreground !== tid) || rows[tid]?.indicator === 'approval') continue;
    if (!active && rows[tid]?.indicator === 'unread') continue;
    const row = rows[tid] ||= {title:null, selected:false};
    row.indicator = 'input';
    if (panels.has(tid)) panels.set(tid, null);
    else panels.set(tid, panel);
  }

  if (!panels.size) return action ? fail('no_matching_card') : rows;
  const cards = window.__dshQuestionCards ||= new WeakMap();
  for (const [tid, panel] of panels) {
    if (action && tid !== action.tid) continue;
    const row = rows[tid];
    if (!panel || panel.closest(sensitive) || panel.querySelector(sensitive)) {
      row.inputIssue = panel ? 'private' : 'ambiguous';
      continue;
    }
    const title = [...panel.querySelectorAll('[data-question-title],.select-text,div.px-4 > div.text-sm.font-medium,[role="heading"],h1,h2,h3')]
      .find(el => !el.closest('button,[role="radio"],[role="checkbox"],[contenteditable="true"],[data-request-input-other-row]') && text(el));
    const description = panel.querySelector('div.px-4 > div.text-codex-description,[data-question-description]');
    const parts = [text(title), text(description)].filter(Boolean);
    const question = [...new Set(parts)].join('\n\n');
    const buttons = [...panel.querySelectorAll('button[role="radio"],button[role="checkbox"]')];
    const multi = buttons.some(b => attr(b,'role') === 'checkbox');
    const options = buttons.map(b => {
      const description = attr(b,'aria-description') || text(b.querySelector('.text-codex-description'));
      const label = attr(b,'aria-label') || text(b.querySelector('.font-medium')) || (!description && text(b));
      return description ? {label,description} : {label};
    });
    const page = text(panel.querySelector('span.text-center.text-xs,[data-question-page]'));
    const labels = options.map(o => o.label);
    if (!question || labels.some(l => !l) || new Set(labels).size !== labels.length ||
        (multi && buttons.some(b => attr(b,'role') !== 'checkbox'))) {
      row.inputIssue = 'unreadable';
      continue;
    }
    const signature = JSON.stringify([tid,page,question,options,multi]);
    let card = cards.get(panel);
    if (card?.signature !== signature || card.title !== title) {
      card = {signature, title, id: 'q_' + crypto.randomUUID().replaceAll('-',''), acted: false};
      cards.set(panel,card);
    }
    const item = {id:card.id,question};
    if (options.length) item.options = options;
    if (multi) item.multi_select = true;
    if (page) item.header = page;
    if (!action) {
      if (card.acted) row.inputIssue = 'submitted';
      else row.inputCard = {questionId:card.id,askUserQuestion:{questions:[item]}};
      continue;
    }

    if (card.id !== action.questionId || card.acted) return fail('stale');
    if (foreground !== tid || !visible(panel)) return fail('not_active');
    const chosen = action.selected;
    const custom = action.custom;
    if (!Array.isArray(chosen) || !Array.isArray(action.steps) || typeof custom !== 'string' ||
        (custom && !custom.trim()) || chosen.some(l => !labels.includes(l)) || new Set(chosen).size !== chosen.length ||
        (!multi && chosen.length + Number(Boolean(custom)) !== 1) ||
        (!chosen.length && !custom)) return fail('invalid_answer');
    if (buttons.some(disabled)) return fail('disabled');
    const editors = [...panel.querySelectorAll('textarea,input[type="text"],input:not([type]),[contenteditable="true"]')].filter(visible);
    const value = el => 'value' in el ? el.value : (el.innerText || '').replace(/\n$/, '');
    if (editors.some(el => value(el) && value(el) !== custom)) return fail('existing_draft');
    if (custom && (editors.length !== 1 || disabled(editors[0]) || editors[0].readOnly)) return fail('manual_text');
    // Reserve the card before dispatch to block reentry. A dispatched click
    // still needs a separate UI acknowledgement from the MCP.
    const clickOnce = button => {
      card.acted = true;
      try { button.click(); }
      catch {
        card.acted = false;
        return fail('click_failed');
      }
      return {acted:true};
    };
    // The application advances on radio click, even for the highlighted default.
    if (!multi && chosen.length) {
      return clickOnce(buttons[labels.indexOf(chosen[0])]);
    }
    const submitLabel = /^(?:提交(?:答案|回答)?|下一步|下一题|下一个|继续|发送|回复|回覆|下一題|下一個|繼續|傳送|Submit(?: answers?| response)?|Continue|Next(?: question)?|Send(?: reply)?|Reply)(?:\s*[↵⏎])?$/i;
    const dismissLabel = /取消|跳过|跳過|暂不|暫不|不要|不提交|\b(?:cancel|skip|dismiss|not|don['’]t)\b/i;
    const submit = [...panel.querySelectorAll('button')].filter(b => {
      if (!visible(b) || b.matches('[data-request-input-dismiss],[role="radio"],[role="checkbox"]')) return false;
      const names = [text(b), attr(b,'aria-label'), attr(b,'title')];
      if (names.some(s => dismissLabel.test(s))) return false;
      return b.hasAttribute('data-request-input-submit') ? attr(b,'data-request-input-submit') !== 'false' :
        names.some(s => submitLabel.test(s));
    });
    if (submit.length !== 1) return fail('manual_submit');
    // Validate the same panel after each React update, before submitting.
    if (multi) {
      if (buttons.some(b => !['true','false'].includes(attr(b,'aria-checked')))) return fail('unreadable');
      const i = buttons.findIndex((b,i) => (attr(b,'aria-checked') === 'true') !== chosen.includes(labels[i]));
      if (i !== -1) {
        if (action.steps.includes(i)) return fail('selection_unconfirmed');
        buttons[i].click();
        return {acted:false,step:i};
      }
    }
    if (custom && value(editors[0]) !== custom) {
      if (action.steps.includes('text')) return fail('text_unconfirmed');
      const editor = editors[0];
      editor.focus();
      if (document.activeElement !== editor || !panel.contains(editor)) return fail('manual_text');
      if ('value' in editor) {
        Object.getOwnPropertyDescriptor(Object.getPrototypeOf(editor), 'value').set.call(editor,custom);
        editor.dispatchEvent(new Event('input',{bubbles:true}));
      } else if (!document.execCommand('insertText',false,custom)) return fail('manual_text');
      return {acted:false,step:'text'};
    }
    if (disabled(submit[0])) return fail('disabled');
    return clickOnce(submit[0]);
  }
  return action ? fail('no_matching_card') : rows;
})
