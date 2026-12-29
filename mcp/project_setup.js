// The Add Project dialog is a normal desktop view. Refuse cloud, remote,
// trust and permission prompts. Every action after opening is bound to one node.
(({mode,token,folder,name}) => {
  const visible = e => e && e.getBoundingClientRect().width > 4 && e.getBoundingClientRect().height > 4 &&
    !e.closest('[inert],[hidden],[aria-hidden=true],[data-app-shell-active-page=false]');
  const shown = selector => [...document.querySelectorAll(selector)].filter(visible);
  const dialogs = shown('dialog,[role=dialog],[role=alertdialog]');
  const blocked = reason => ({error:reason});
  const wait = {wait:true};
  const text = el => (el.innerText || '').trim();
  const disabled = el => el.disabled || el.getAttribute('aria-disabled') === 'true';
  const label = el => (el.getAttribute('aria-label') || text(el)).trim();
  const key = '__dshLocalProjectSetup';
  if (mode === 'open') {
    const plus = shown('button[data-app-action-sidebar-project-create]');
    if (dialogs.length || plus.length !== 1 || disabled(plus[0]) ||
        shown('[data-codex-approval-surface],[data-codex-composer-request-navigation]').length)
      return blocked('界面有待处理的对话框或找不到唯一的添加项目按钮。');
    window[key] = {token};
    plus[0].click();
    return {ok:true};
  }
  const owned = window[key];
  if (owned?.token !== token) return blocked('创建窗口已改变。');
  if (mode === 'release') { delete window[key]; return {ok:true}; }
  if (dialogs.length !== 1) return wait;
  const d = dialogs[0];
  const buttons = [...d.querySelectorAll('button')].filter(visible);
  const get = re => {
    const hits = buttons.filter(b => re.test(label(b)) || re.test(text(b)));
    return hits.length === 1 ? hits[0] : null;
  };
  const create = get(/^(创建项目|新建项目|建立專案|創建專案|Create project)$/i);
  const cancel = get(/^(取消|Cancel)$/i);
  const input = [...d.querySelectorAll('input')].filter(e => visible(e) &&
    /^(项目名称|專案名稱|Project name)$/i.test((e.getAttribute('aria-label') || e.placeholder || '').trim()));
  if (!create || create.type !== 'submit' || !cancel || input.length !== 1 ||
      !/源文件夹|來源資料夾|Source folders?\b/i.test(text(d))) return wait;
  const field = input[0];
  const sources = buttons.filter(b => /^(移除|删除|移除資料夾|移除文件夹|Remove)(?:\s|[:：]|$)/i.test(label(b)));
  if (mode === 'target' && !owned.dialog && !field.value && !sources.length) {
    owned.dialog = d;
    owned.field = field;
  }
  if (owned.dialog !== d || owned.field !== field) return blocked('创建项目对话框已更换。');
  const oneSource = sources.length === 1 && label(sources[0]).endsWith(' ' + folder);
  if (mode === 'cancel') {
    if (!disabled(cancel) && !owned.committed && (!sources.length || oneSource) &&
        (!field.value || field.value === name)) cancel.click();
    return {ok:true};
  }
  if (disabled(field) || field.readOnly ||
      !/此电脑|这台电脑|這台電腦|此電腦|\b(?:this computer|this device|this PC)\b/i.test(text(d)))
    return blocked('无法确认目标设备为本机。');
  if (mode === 'target') {
    const add = get(/^(添加|新增|加入|添加文件夹|新增資料夾|Add|Add folder|Add source folder)$/i);
    if (!add || disabled(add) || sources.length || field.value) return blocked('项目表单已有内容，已保留。');
    const target = add.parentElement?.parentElement;
    if (!target || !d.contains(target)) return wait;
    const r = target.getBoundingClientRect();
    const x = r.x + r.width * .25, y = r.y + r.height * .5;
    return target.contains(document.elementFromPoint(x,y)) ? {x,y} : wait;
  }
  if (!sources.length) return wait;
  if (!oneSource)
    return blocked('未能确认唯一的本地源文件夹。');
  const row = sources[0].parentElement;
  const source = row?.querySelector('[data-state]');
  if (!visible(source)) return wait;
  if (mode === 'prepare') {
    if (field.value && field.value !== name) return blocked('项目名称已被修改。');
    if (!field.value) {
      Object.getOwnPropertyDescriptor(HTMLInputElement.prototype,'value').set.call(field,name);
      field.dispatchEvent(new Event('input',{bubbles:true}));
    }
    const r = source.getBoundingClientRect();
    const x = r.x + Math.min(36,r.width/2), y = r.y + r.height/2;
    return source.contains(document.elementFromPoint(x,y)) ? {x,y} : wait;
  }
  if (field.value !== name) return blocked('未能核对项目名称。');
  const tips = [...document.querySelectorAll('[role=tooltip]')];
  if (!source.getAttribute('data-state')?.includes('open') || tips.length !== 1) return wait;
  const path = tips[0].textContent.trim();
  if (mode === 'inspect') { owned.source = source; owned.path = path; return {path}; }
  if (mode !== 'commit' || owned.source !== source || owned.path !== path ||
      !path || disabled(create) || owned.committed) return blocked('提交前文件夹或界面发生变化。');
  owned.committed = true;
  create.click();
  return {ok:true};
})
