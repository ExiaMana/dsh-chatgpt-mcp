// Exercise the actual expressions emitted by chatgui.py in a detached fake DOM.
import { readFileSync } from 'node:fs';
import assert from 'node:assert/strict';
import { runInNewContext } from 'node:vm';
const scripts = JSON.parse(readFileSync(0, 'utf8'));
const element = (name, attrs={}, children={}) => ({
  innerText:name, clicks:0, hidden:false,
  getAttribute(k) {return attrs[k] ?? (k==='aria-label' ? name : null)},
  hasAttribute(k) {return Object.hasOwn(attrs,k)},
  closest(q) {return this.hidden && q.includes('hidden') ? this : null},
  getBoundingClientRect() {return {width:200,height:60,top:10,left:20}},
  querySelector(k) {return this.querySelectorAll(k)[0]},
  querySelectorAll(k) {return children[k] || []},
  scrollIntoView() {},
  dispatchEvent(e) {if(e.kind==='click') this.clicks++}
});
class Event {constructor(kind) {this.kind=kind}}
for (const [create, scoped, permission, stop, more, branch] of [
  ['新聊天','在 mock 中新建聊天','更改权限','停止生成','更多操作','在新聊天中创建分支'],
  ['New Chat','New chat in mock','Change permissions','Stop generating','More actions','Branch in new chat'],
  ['New thread','Create a new thread in mock','Change permission mode','Stop','More options','Branch into a new thread']
]) {
  const fresh=element(create), target=element(scoped), hidden=element(create), cancel=element(stop);
  hidden.hidden=true;
  const menu=element(branch), perm=element(permission);
  perm.innerText='test';
  const row=element('',{'data-app-action-sidebar-thread-id':'local:mock'});
  const project=element('',{'data-app-action-sidebar-project-id':'p','data-app-action-sidebar-project-label':'mock'},
                        {'button,[role="button"]':[target,element('Delete mock')]});
  const turn=element('test',{'data-turn-key':'turn'}, {
    '[data-response-update-thread]':[element('',{'data-response-update-thread':'mock'})],
    'button,[role="button"]':[element(more)]
  });
  const composer=element('message\n  second line');
  const threadRow=element(create);
  threadRow.closest=q=>q.includes('[data-app-action-sidebar-thread-row]') ? threadRow : null;
  const nodes={
    button:[perm,cancel,element('Stop sharing')],
    'button,[role="button"]':[hidden,threadRow,fresh],
    '[data-app-action-sidebar-project-row]':[project],
    '[role="menuitem"]':[element('Delete'),menu],
    '[data-app-action-sidebar-thread-selected="true"]':[row],
    '[data-turn-key]':[turn],
    '[contenteditable="true"][role="textbox"]':[hidden,composer]
  };
  const document={activeElement:composer,querySelectorAll:q=>nodes[q]||[],querySelector:q=>nodes[q]?.[0]};
  const run=(name,tid='mock')=>runInNewContext(scripts[name].replace('EXPECTED_THREAD',JSON.stringify(tid)),
    {document,location:{},PointerEvent:Event,MouseEvent:Event});
  assert.equal(run('new'), fresh);
  assert.equal(run('project'), target);
  assert.equal(JSON.parse(run('state')).permission, 'test');
  assert.equal(JSON.parse(run('state')).stop, true);
  assert.equal(JSON.parse(run('draft')).real,composer.innerText);
  // Detached ProseMirror paragraphs have textContent but no layout. A
  // widget must only be removed from the clone, never the user's composer.
  const widget=element('灰字建议');
  const ghostSelector='[data-cumberbatch]';
  const paragraph=(value,ghost=false)=>({
    tagName:'P', innerText:value+(ghost?widget.innerText:''),
    querySelector:q=>q===ghostSelector&&ghost?widget:null,
    cloneNode(deep) {
      assert.equal(deep,true);
      let visible=ghost;
      return {
        get textContent(){return value+(visible?widget.innerText:'')},
        querySelectorAll:q=>q===ghostSelector&&visible?[{remove(){visible=false}}]:[]
      };
    }
  });
  composer.children=[paragraph('第一行'),paragraph('\n'),paragraph('  second line',true)];
  composer.innerText='第一行\n\n\n\n  second line灰字建议';
  composer.querySelectorAll=q=>q===ghostSelector?[widget]:[];
  composer.querySelector=q=>composer.querySelectorAll(q)[0];
  const draft=JSON.parse(run('draft'));
  assert.deepEqual(draft,{real:'第一行\n\n  second line',ghost:'灰字建议',hasGhost:true,focused:true});
  assert.equal(JSON.parse(run('state')).draft,'第一行 second line');
  assert.equal(composer.children.at(-1).querySelector(ghostSelector),widget);
  composer.children=[paragraph('',true)];
  assert.equal(JSON.parse(run('draft')).real,'');
  assert.equal(JSON.parse(run('state')).draft,'');
  assert.equal(JSON.parse(run('state')).hasGhost,true);
  assert.equal(JSON.parse(run('hover')).tid, 'mock');
  const action=element(more);
  action.closest=q=>q==='[data-turn-key]' ? turn : null;
  document.elementFromPoint=()=>({closest:()=>action});
  assert.equal(run('more'),more);
  document.elementFromPoint=()=>({closest:()=>element("Delete")});
  assert.equal(run('more'),null);
  assert.equal(run('stop','other'),null);
  assert.ok(JSON.parse(run('branch','other')).error);
  assert.equal(JSON.parse(run('branch')).clicked,branch);
  assert.equal(menu.clicks,1);
  assert.equal(run('stop'),'clicked');
  assert.equal(cancel.clicks,1);
  nodes['button,[role="button"]'].push(element(create));
  assert.equal(run('new'),null);
  nodes['[role="menuitem"]'].push(element(branch));
  assert.ok(JSON.parse(run('branch')).error);
  assert.equal(menu.clicks,1);
  nodes['[contenteditable="true"][role="textbox"]'].push(element('other'));
  assert.equal(JSON.parse(run('draft')).missing,true);
}
console.log('Bilingual controls, same-name sidebar thread, multi-paragraph draft and ghost isolation: PASS');
