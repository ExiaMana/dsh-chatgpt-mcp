import { strict as assert } from 'node:assert';
import { readFileSync } from 'node:fs';
import { runInNewContext } from 'node:vm';
import { install, withWorkspace } from '../mcp/workspace_bridge.mjs';
const name = 'mcp__chatgpt__new_chat', preview='mcp__chatgpt__workspace';
const session = cwd => {
  const tools = new Map();
  return {session:{cwd}, tools, ctx:{tools:{
    register(tool) {
      assert(!tools.has(tool.name));
      tools.set(tool.name,tool);
      return () => tools.delete(tool.name);
    }
  }}};
};
const A=session('A'), B=session('B'), parent=session('P');
const dir={get:s=>s.cwd,host:s=>s.remote};
const source = new Map();
const seen=[];
function original(name) {
  return {name,parameters:{properties:{workspacePath:{type:'string'}}},execute:async (args,exec)=>{
    await new Promise(resolve=>setTimeout(resolve,args.workspacePath==='A'?12:3));
    seen.push([args,exec.agent]);
    return {content:[{type:'text',text:JSON.stringify(args)}]};
  }};
}
for(const n of [name,preview])source.set(n,original(n));
const events = {};
let dispose;
const ctx={
  workingDirectory:dir,agents:{list:()=>[A,B,parent]},
  tools:{registered:(n,agent)=>agent===parent?undefined:agent?.tools.get(n)??source.get(n)},
  on:(n,fn)=>events[n]=fn, effect:init=>dispose=init()
};
const reports=[];
install(ctx,(state, detail)=>reports.push({state,...detail}));
assert.equal(reports.at(-1).state,'ready');
const run = async (agent,args,tool=name) => {
  const result=await agent.tools.get(tool).execute(Object.freeze(args),{agent});
  return JSON.parse(result.content[0].text);
};
assert(!parent.tools.size);
const batch=Array.from({length:24},(_,i)=>run(i%2?A:B,{text:String(i),workspacePath:'wrong'}));
const data=await Promise.all(batch);
data.forEach(({workspacePath,text},i)=>assert.deepEqual([workspacePath,text],[i%2?'A':'B',String(i)]));
assert.deepEqual(await run(B,{project:'A',text:'x'}),{project:'A',text:'x'});
B.session.cwd='C';
assert.equal((await run(B,{},preview)).workspacePath,'C');
B.session.remote={cwd:'D'};
assert.equal((await run(B,{})).workspacePath,'');
assert.equal((await run(B,{project:'override'})).project,'override');
const asyncDir={get:async s=>s.cwd,host:async s=>s.remote};
const asyncRemote=await withWorkspace(original(name),asyncDir).execute({workspacePath:'wrong'},{agent:B});
assert.equal(JSON.parse(asyncRemote.content[0].text).workspacePath,'');
const moving=session('old');
const pending=withWorkspace(original(name),asyncDir).execute({}, {agent:moving});
moving.session={cwd:'new'};
await assert.rejects(()=>pending,/会话已更换/);
const controller=new AbortController();
controller.abort();
await assert.rejects(()=>withWorkspace(original(name),dir).execute({},{agent:A,signal:controller.signal}),
  {name:'AbortError'});
events['agent/disposed']({agent:B});
assert.equal(B.tools.size,0);
const first=A.tools.get(name);
source.set(name,original(name));
await events['agent/pre-step']({agent:A},()=>Promise.resolve());
assert.notEqual(first,A.tools.get(name));
const failure={sent:false,matched:false,needsWorkspace:true,choices:[{label:'工程',id:'x',roots:['A']},{label:'工程',id:'y',roots:['B']}]};
const raw={name,execute:async()=>({content:[{type:'text',text:JSON.stringify(failure)}]})};
let asked=0;
const ask=async ({agent,questions:[q]})=>{
  assert.equal(agent,A);
  asked++;
  return {answers:[{id:q.id,selected:[q.options[1].label]}]};
};
const resolved=await withWorkspace(raw,dir,{ask}).execute({}, {agent:A});
assert.equal(JSON.parse(resolved.content[0].text).selectedProject,'y');
assert.equal(asked,1);
const inspect=await withWorkspace({...raw,name:preview},dir,{ask}).execute({}, {agent:A});
assert.equal(asked,1);
const skip=await withWorkspace(raw,dir,{ask:async()=>({answers:[]})}).execute({}, {agent:A});
assert.equal(JSON.parse(skip.content[0].text).nextAction,'skipped');
assert.equal(asked,1);
const choose = async (respond,agent=A,args={}) => {
  const provider = {ask:async ({questions:[q]})=>respond(q,
    {id:q.id,selected:[q.options[0].label]}, {id:q.id,selected:[q.options[1].label]})};
  const result = await withWorkspace(raw,dir,provider).execute(args,{agent,parent:{token:'ptc',host:undefined}});
  return JSON.parse(result.content[0].text);
};
for (const respond of [(q,a)=>({pending:true,answers:[a]}), (q,a)=>({answers:[{...a,pending:true}]})]) {
  const reply=await choose(respond);
  assert.equal(reply.nextAction,'pending');
  assert.equal(reply.selectedProject,undefined);
  assert.equal(reply.workspaceReply,undefined);
}
for (const respond of [
  (q,a,b)=>({answers:[a,b]}),
  (q,a)=>({answers:[a,a]}),
  (q,a)=>({answers:[{...a,id:'other'}]}),
  (q,a)=>({answers:[{...a,custom:'conflict'}]}),
  q=>({answers:[{id:q.id,selected:[q.options.at(-1).label]}]}),
  ()=>{throw Object.assign(new Error(),{code:'SKIP'})}
]) {
  const reply=await choose(respond);
  assert.equal(reply.nextAction,'skipped');
  assert.equal(reply.selectedProject,undefined);
  assert.equal(reply.workspaceReply,undefined);
}
assert.equal((await choose((q,a)=>({answers:[a]}),{})).selectedProject,'x');
assert.equal((await choose(q=>({answers:[{id:q.id,custom:'which folder?'}]}))).workspaceReply,'which folder?');
for (const args of [{},{project:'explicit'}]) {
  const moved=session('old');
  await assert.rejects(choose((q,a)=>{
    moved.session={cwd:'new'};
    return {answers:[a]};
  },moved,args),/会话已更换/);
  let leaked=0;
  const changedDuringExecute={name,execute:async()=>{
    moved.session={cwd:'elsewhere'};
    return raw.execute();
  }};
  await assert.rejects(withWorkspace(changedDuringExecute,dir,{ask:async()=>{leaked++}})
    .execute(args,{agent:moved}),/会话已更换/);
  assert.equal(leaked,0);
}
const broken = session('E');
const register = broken.ctx.tools.register;
broken.ctx.tools.register=()=>{throw new Error('registration failed')};
events['agent/created']({agent:broken});
assert.equal(reports.at(-1).state,'degraded');
assert.equal(reports.at(-1).registrationErrors,1);
broken.ctx.tools.register=register;
await events['agent/pre-step']({agent:broken},()=>Promise.resolve());
assert.equal(reports.at(-1).state,'ready');
assert.equal(reports.at(-1).registrationErrors,0);
events['agent/disposed']({agent:broken});
events['agent/disposed']({agent:A});
assert.equal(reports.at(-1).state,'unavailable');
dispose();
assert.equal(reports.at(-1).state,'stopped');
assert(!A.tools.size);
let parentAsked=0;
await withWorkspace(raw,dir,{ask:async()=>{parentAsked++;return {answers:[]}}}).execute({}, {agent:A,parent:{token:'ptc'}});
assert.equal(parentAsked,1,'PTC nested tool calls must still be able to ask for a workspace');
console.log('DSH scoped tools: concurrency, moved session, remote, override, reconnect, restrictions, user choice and skip: PASS');

// Exercise the actual renderer function in an isolated mock DOM.
const setup = readFileSync(new URL('../mcp/project_setup.js',import.meta.url),'utf8');
function checkDialog([heading,projectName,addText,createText,cancelText,removeText]) {
  let opened=false, committed=0, dropped=false;
  const el=(innerText='',attrs={})=>({
    innerText, getAttribute:k=>attrs[k]??null, closest:()=>null,
    getBoundingClientRect:()=>({width:120,height:32,x:0,y:0}),
    contains:node=>node!=null
  });
  const plus={...el(),click:()=>{opened=true}};
  const create={...el('',{'aria-label':createText}),type:'submit',click:()=>committed++};
  const cancel=el(cancelText);
  const add={...el(addText),parentElement:{parentElement:el()}};
  const source=el('',{'data-state':'open'});
  const remove={...el('',{'aria-label':removeText+' folder'}),parentElement:{querySelector:()=>source}};
  class Field {
    get value() { return this.text || ''; }
    set value(v) { this.text=v; }
    dispatchEvent() {}
  }
  const field=Object.assign(new Field(),el('',{'aria-label':projectName}));
  const tip={textContent:'<ROOT>'};
  const dialog={...el(heading),querySelectorAll:q=>q==='input'?[field]:
      [add,create,cancel,...(dropped?[remove]:[])]};
  const document={
    querySelectorAll:q=>q.startsWith('dialog,')?(opened?[dialog]:[]):
      q.includes('sidebar-project-create')?[plus]:q==='[role=tooltip]'?[tip]:[],
    elementFromPoint:()=>source
  };
  const run=runInNewContext(setup,{document,window:{},HTMLInputElement:Field,Event});
  const step=mode=>run({mode,token:'ticket',folder:'folder',name:'folder'});
  assert(step('open').ok);
  assert.equal(step('target').x,30);
  dropped=true;
  assert.equal(step('prepare').x,36);
  assert.equal(step('inspect').path,'<ROOT>');
  tip.textContent='<CHANGED>';
  assert(step('commit').error);
  assert.equal(committed,0);
  tip.textContent='<ROOT>';
  assert(step('commit').ok);
  assert(step('commit').error);
  assert.equal(committed,1);
  assert(step('release').ok);
}
checkDialog(['This computer\nSource folders','Project name','Add folder','Create project','Cancel','Remove']);
checkDialog(['此电脑\n源文件夹','项目名称','添加','创建项目','取消','移除']);
console.log('Project dialog: Chinese and English, changed path and duplicate submission: PASS');
