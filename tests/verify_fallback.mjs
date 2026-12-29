// Fake the entire child transport. Never invoke an installed CLI.
import { readFileSync } from 'node:fs';
import assert from 'node:assert/strict';
import { runInNewContext } from 'node:vm';
import { EventEmitter } from 'node:events';
import { PassThrough } from 'node:stream';

const source = readFileSync(new URL('../skill/chatgpt-codex/scripts/appchat.cjs',import.meta.url),'utf8');
// Invalid effort settings must be rejected before any child process starts.
for (const [model,effort] of [['gpt-6.2-sol','none'],['gpt-6.1-terra','minimal'],['other','']]) {
  let error='';
  const process={argv:['node','appchat','--text','hello','--model',model,'--effort',effort],
    cwd:()=>'.',exit:code=>{throw new Error('exit '+code)}};
  assert.throws(()=>runInNewContext(source,{
    process, require:()=>({}), console:{error:s=>{error+=s}}
  }),/exit 2/);
  assert.match(error,/未投递.*受支持的推理档位/);
}

const missing=['progress-only','empty-final','no-answer','foreign-final','mixed-no-final'];
const legacy=['legacy','legacy-null'];
for (const scenario of ['ordered', 'early-item', 'early-both', 'early-chunks', 'early-terminal',
                        'late-answer', 'delayed-end', 'terminal-first', 'progress-then-final',
                        'legacy-then-final', ...legacy, ...missing, 'failed-turn', 'missing-status',
                        'deadline', 'locked', 'failed-start']) {
  const locked=scenario==='locked';
  let out='',err='',code;
  const sent=[];
  const timers=[];
  const timeout=scenario==='deadline'?3200:900000;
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
      assert.equal(params.effort,scenario==='legacy'?'none':'low');
      const item={type:'agentMessage',phase:'final_answer',text:'回答'};
      results=[
        {id,result:{turn:{id:'turn'}}},
        {method:'item/completed',params:{threadId:'fake',turnId:'turn',item}},
        {method:'item/completed',params:{threadId:'other',turnId:'turn',item:{...item,text:'wrong'}}},
        {method:'turn/completed',params:{threadId:'fake',turn:{id:'other',status:'failed'}}},
        {method:'turn/completed',params:{threadId:'fake',turn:{id:'turn',status:'completed'}}}
      ];
      const [start,answer,foreign,old,finish]=results;
      const message=fields=>({...answer,params:{...answer.params,item:{type:'agentMessage',...fields}}});
      const progress=message({phase:'commentary',text:'partial'});
      const unphased=message({text:'partial'});
      const wrongTurn={...answer,params:{...answer.params,turnId:'previous',item:{...item,text:'wrong'}}};
      const conflict={method:'turn/completed',params:{...old.params,turnId:'turn'}};
      if (scenario==='early-item') results=[answer,wrongTurn,start,foreign,old,finish];
      if (scenario==='early-both'||scenario==='early-chunks') results=[answer,wrongTurn,foreign,old,conflict,finish,start];
      if (scenario==='early-terminal') results=[finish,answer,start];
      if (scenario==='delayed-end') results=[answer,start,foreign,old,finish];
      if (scenario==='terminal-first') results=[start,finish,answer];
      if (scenario==='progress-then-final') results=[progress,finish,start,answer];
      if (scenario==='legacy-then-final') results=[start,unphased,finish,answer];
      if (scenario==='legacy') results=[start,unphased,message({text:'回答'}),finish];
      if (scenario==='legacy-null') results=[start,message({phase:null,text:'回答'}),finish];
      if (scenario==='progress-only') results=[start,progress,finish];
      if (scenario==='mixed-no-final') results=[start,unphased,progress,finish];
      if (scenario==='empty-final') results=[start,unphased,message({phase:'final_answer',text:' \n '}),finish];
      if (scenario==='no-answer') results=[start,finish];
      if (scenario==='foreign-final') results=[start,foreign,wrongTurn,finish];
      if (scenario==='failed-turn' || scenario==='missing-status') {
        finish.params.turn.status=scenario==='failed-turn'?'failed':undefined;
        results=[start,answer,finish];
      }
      if (scenario==='deadline') results=[start,answer];
      if (scenario==='failed-start') results=[answer,finish,{id,error:{message:'turn rejected'}}];
    }
    queueMicrotask(()=>{
      if (scenario==='early-chunks') {
        for (const msg of results) child.stdout.write(JSON.stringify(msg)+'\n');
        return;
      }
      if (method==='turn/start' && ['late-answer','delayed-end','terminal-first',
                                    'progress-then-final','legacy-then-final'].includes(scenario)) {
        const split=scenario==='late-answer'?1:scenario==='delayed-end'?2:results.length-1;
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
  if (scenario==='deadline') process.argv.push('--timeout',String(timeout));
  if (scenario==='legacy') process.argv.push('--model','gpt-6.1-terra','--effort','none');
  await runInNewContext(source,{process,require:name=>modules[name],setTimeout:(fn,n)=>{
    if (n===100) queueMicrotask(fn); // post-exit reporting
    else timers.push({fn,n});
  }});
  await new Promise(resolve=>setImmediate(resolve));
  // Advance only the relevant deadline. No wall-clock sleeps or real subprocesses.
  assert.ok(timers.some(t=>t.n===timeout),scenario);
  if (missing.includes(scenario) || legacy.includes(scenario) || scenario==='deadline') {
    assert.equal(code,undefined,scenario+' closed too early');
    assert.equal(out,'',scenario);
    const trigger=timers.filter(t=>t.n===(scenario==='deadline'?timeout:1000));
    if (scenario!=='deadline') assert.equal(trigger.length,1,scenario);
    for (const t of trigger) t.fn();
    await new Promise(resolve=>setImmediate(resolve));
  }
  const failed=missing.includes(scenario) ||
    ['locked','failed-start','failed-turn','missing-status','deadline'].includes(scenario);
  assert.equal(code,failed?1:0,scenario+' '+err);
  assert.equal(out,failed?'':'回答\n',scenario);
  assert.deepEqual(sent,locked?['initialize','thread/resume']:['initialize','thread/resume','turn/start']);
  if (locked) assert.match(err,/active writer/);
  if (scenario==='failed-start') assert.match(err,/turn rejected/);
  if (missing.includes(scenario)) assert.match(err,/Final answer unconfirmed/);
  if (scenario==='deadline') assert.match(err,/Turn completion unconfirmed/);
}
console.log('Fallback: ordered and split events, final and legacy replies, deadlines, failures, efforts and writer lock: PASS');
