// Exercise the production renderer against detached fixtures without CDP.
import assert from 'node:assert/strict';
import {readFileSync} from 'node:fs';
import {randomUUID} from 'node:crypto';
import {runInNewContext} from 'node:vm';

const source = readFileSync(new URL('../mcp/question_card.js',import.meta.url),'utf8');
const nav = '[data-codex-composer-request-navigation]';
const panels = [];
const document = {querySelectorAll:s=>s === nav ? panels : []};
const render = runInNewContext(source,{document,window:{},crypto:{randomUUID}});
const element = (innerText='',attrs={}) => ({
  innerText,attrs,
  getAttribute(key){return this.attrs[key] ?? null},
  hasAttribute(key){return Object.hasOwn(this.attrs,key)},
  getBoundingClientRect(){return {width:150,height:20}},
  matches(s){return s.includes('[role="'+this.attrs.role+'"]')},
  closest(){return null}, querySelector(){return null}, querySelectorAll(){return []},
  clicks:0, click(){this.clicks++}
});

function fixture() {
  const title = element('Choose an option');
  const owner = element('',{'data-response-update-thread':'A'});
  const root = {querySelectorAll:()=>[owner]};
  const submit = element('',{'aria-label':'Submit answer'});
  const editor = Object.assign(element(),{value:'Exact answer'});
  const buttons = [];
  const panel = {
    ...element(), matches:s=>s===nav,
    closest(s){
      if (s.includes('activity-root')) return root;
      if (this.private && s.includes('data-secret')) return this;
      return null;
    },
    querySelectorAll(s) {
      if (s.includes('data-question-title')) return [title];
      if (s.includes('button[role=')) return buttons;
      if (s.includes('textarea')) return [editor];
      if (s==='button') return [...buttons,submit];
      return [];
    }
  };
  panels.splice(0,panels.length,panel);
  return {title,owner,submit,editor,buttons,panel};
}

const read = action=>render({A:{selected:true},B:{selected:false}},action);
const current = ()=>read().A.inputCard.questionId;
const reply = (questionId,selected=[],custom='Exact answer',steps=[]) =>
  read({tid:'A',questionId,selected,custom,steps});
for (const label of ['Submit answer','Next question','Continue','Send reply','提交回答','下一题','繼續']) {
  const {submit}=fixture();
  submit.attrs['aria-label']=label;
  const id=current();
  assert.equal(reply(id).acted,true);
  assert.equal(read().A.inputIssue,'submitted');
  assert.equal(reply(id).reason,'stale');
  assert.equal(submit.clicks,1);
}
{
  const {submit,panel,owner,editor}=fixture();
  const id=current();
  submit.attrs['aria-label']='Do not submit';
  assert.equal(reply(id).reason,'manual_submit');
  submit.innerText='提交';
  assert.equal(reply(id).reason,'manual_submit');
  submit.attrs['aria-label']='';
  submit.disabled=true;
  assert.equal(reply(id).reason,'disabled');
  submit.disabled=false;
  assert.equal(reply(id,[],' ').reason,'invalid_answer');
  assert.equal(reply(id,[],'different').reason,'existing_draft');
  assert.equal(editor.value,'Exact answer');
  assert.equal(submit.clicks,0);
  panel.private=true;
  assert.equal(read().A.inputIssue,'private');
  assert.equal(reply(id).acted,false);
  panel.private=false;
  owner.attrs['data-response-update-thread']='B';
  assert.equal(read().A.inputCard,undefined);
  assert.equal(reply(id).acted,false);
  owner.attrs['data-response-update-thread']='A';
  panels.push({...panel});
  assert.equal(read().A.inputIssue,'ambiguous');
  assert.equal(reply(id).acted,false);
}
{
  const {buttons,editor,submit,title}=fixture();
  editor.value='';
  const radio=element('First',{role:'radio'});
  buttons.push(radio,element('Second',{role:'radio'}));
  const original=current();
  title.innerText='Choose again';
  const id=current();
  assert.notEqual(original,id);
  assert.equal(reply(original,['First'],'').reason,'stale');
  assert.equal(reply(id,['First','Second'],'').reason,'invalid_answer');
  assert.equal(reply(id,['First'],'more').reason,'invalid_answer');
  assert.equal(reply(id,['Unknown'],'').reason,'invalid_answer');
  const click=radio.click;
  radio.click=()=>{throw new Error('dispatch failed')};
  assert.equal(reply(id,['First'],'').reason,'click_failed');
  assert.equal(current(),id);
  radio.click=click;
  assert.equal(reply(id,['First'],'').acted,true);
  assert.equal(reply(id,['First'],'').reason,'stale');
  assert.equal(radio.clicks,1);
  assert.equal(submit.clicks,0);
}
{
  const {buttons,editor,submit}=fixture();
  editor.value='';
  const first=element('选项一',{role:'checkbox','aria-checked':'false'});
  buttons.push(first,element('选项二',{role:'checkbox','aria-checked':'true'}));
  const id=current();
  const choose=steps=>reply(id,['选项一','选项二'],'',steps);
  assert.equal(choose([]).step,0);
  assert.equal(choose([0]).reason,'selection_unconfirmed');
  assert.equal(first.clicks,1);
  assert.equal(submit.clicks,0);
  first.attrs['aria-checked']='true';
  assert.equal(choose([0]).acted,true);
  assert.equal(submit.clicks,1);
}
console.log('Offline question cards: bilingual, stale, ambiguous, private, draft, failed dispatch and click guard: PASS');
