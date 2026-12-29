// Fake the entire child transport. Never invoke an installed CLI.
import { readFileSync } from 'node:fs';
import assert from 'node:assert/strict';
import { runInNewContext } from 'node:vm';
import { EventEmitter } from 'node:events';
import { PassThrough } from 'node:stream';

const source = readFileSync(new URL('../skill/chatgpt-codex/scripts/appchat.cjs',import.meta.url),'utf8');
for (const scenario of ['ordered', 'early-item', 'early-both', 'early-chunks', 'early-terminal',
                        'late-answer', 'delayed-end', 'locked', 'failed-start']) {
  const locked=scenario==='locked';
  let out='',err='',code;
  const sent=[];
  const child=new EventEmitter();
  child.stdout=new PassThrough();
  child.stderr=new PassThrough();
  child.stdin=new EventEmitter();
  child.stdin.end=()=>queueMicrotask(()=>child.emit('exit',0));
  child.stdin.write=line=>{
    const {id,method,params}=JSON.parse(line);
    sent.push(method);
    let results=[{id,result:{}}];
    if (method==='thread/resume' && locked) results=[{id,error:{message:'already has an active writer'}}];
    if (method==='turn/start') {
      assert.equal(params.input[0].text,'--codex');
      assert.equal(params.threadId,'fake');
      const item={type:'agentMessage',phase:'final_answer',text:'回答'};
      results=[
        {id,result:{turn:{id:'turn'}}},
        {method:'item/completed',params:{threadId:'fake',turnId:'turn',item}},
        {method:'item/completed',params:{threadId:'other',turnId:'turn',item:{...item,text:'wrong'}}},
        {method:'turn/completed',params:{threadId:'fake',turn:{id:'other',status:'failed'}}},
        {method:'turn/completed',params:{threadId:'fake',turn:{id:'turn',status:'completed'}}}
      ];
      const [start,answer,foreign,old,finish]=results;
      const wrongTurn={...answer,params:{...answer.params,turnId:'previous',item:{...item,text:'wrong'}}};
      const conflict={method:'turn/completed',params:{...old.params,turnId:'turn'}};
      if (scenario==='early-item') results=[answer,wrongTurn,start,foreign,old,finish];
      if (scenario==='early-both'||scenario==='early-chunks') results=[answer,wrongTurn,foreign,old,conflict,finish,start];
      if (scenario==='early-terminal') results=[finish,answer,start];
      if (scenario==='delayed-end') results=[answer,start,foreign,old,finish];
      if (scenario==='failed-start') results=[answer,finish,{id,error:{message:'turn rejected'}}];
    }
    queueMicrotask(()=>{
      if (scenario==='early-chunks') {
        for (const msg of results) child.stdout.write(JSON.stringify(msg)+'\n');
        return;
      }
      if (method==='turn/start' && ['late-answer','delayed-end'].includes(scenario)) {
        const split=scenario==='late-answer'?1:2;
        const emit=msgs=>child.stdout.write(msgs.map(m=>JSON.stringify(m)+'\n').join(''));
        emit(results.slice(0,split));
        queueMicrotask(()=>emit(results.slice(split)));
        return;
      }
      const payload=Buffer.from(results.map(x=>JSON.stringify(x)+'\n').join(''));
      const boundary=payload.indexOf('回')+1;
      child.stdout.write(payload.subarray(0,boundary));
      child.stdout.write(payload.subarray(boundary));
    });
  };
  const modules={child_process:{spawn:()=>child},fs:{existsSync:()=>true},os:{},path:{}};
  const process={argv:['node','appchat','--text','--codex','--thread','fake','--codex','stub'],
    env:{},cwd:()=>'.',exit:n=>{code=n},stdout:{write:s=>{out+=s}},stderr:{write:s=>{err+=s}}};
  await runInNewContext(source,{process,require:name=>modules[name],setTimeout:(fn,n)=>{if(n===100) queueMicrotask(fn)}});
  await new Promise(resolve=>setImmediate(resolve));
  const failed=locked||scenario==='failed-start';
  assert.equal(code,failed?1:0,scenario+' '+err);
  assert.equal(out,failed?'':'回答\n',scenario);
  assert.deepEqual(sent,locked?['initialize','thread/resume']:['initialize','thread/resume','turn/start']);
  if (locked) assert.match(err,/active writer/);
  if (scenario==='failed-start') assert.match(err,/turn rejected/);
}
console.log('Fallback: early/split/reordered notifications, failed start, foreign events, split Unicode and writer lock: PASS');
