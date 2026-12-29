import assert from 'node:assert/strict';
import {readFileSync} from 'node:fs';
import {register} from '../mcp/question_bridge.mjs';

const source = JSON.parse(readFileSync(0,'utf8'));
const parse = r => JSON.parse(r.content[0].text);
const [a,b] = parse(source).threads;
const agent = {};
const exec = {agent, name:'mcp__chatgpt__follow',signal:new AbortController().signal};
let hook, count=0, release;
const service={ask:async request=>{
  count++;
  assert.equal(request.agent,agent);
  assert.equal(request.signal,exec.signal);
  const [first,second]=request.questions;
  assert.equal(first.question,'选哪几个？');
  assert.equal(first.options[0].description,'快');
  assert.equal(first.multiSelect,true);
  assert.equal(second.question,'请写具体要求');
  assert.equal(second.options,undefined);
  await new Promise(resolve=>release=resolve);
  return {answers:[{id:second.id,selected:[],custom:'文字原样'},{id:first.id,selected:['二']}]};
}};
register({on(event,fn){assert.equal(event,'tools/post-execute');hook=fn},userQuestions:service});
const accept={kind:'accept'};
const run=(opts={},input=source)=>hook({...exec,...opts},input,async()=>accept);
for(const opts of [{name:'mcp__other__follow'},{name:'mcp__chatgpt__status'},{signal:AbortSignal.abort()}])
  assert.equal(await run(opts),accept);
assert.equal(await run({},{...source,isError:true}),accept);
const spoof={content:[{type:'text',text:JSON.stringify({status:'done',reply:a})}]};
assert.equal(await run({name:'mcp__chatgpt__wait'},spoof),accept);
assert.equal(count,0);
const job=run();
const pending=parse(await run());
assert.equal(count,1);
assert.equal(pending.threads[0].relayState,'pending');
release();
const answered=parse(await job);
assert.equal(answered.threads[0].relayState,'answered');
assert.deepEqual(answered.threads[1].userAnswer,{thread:b.tid,questionId:b.questionId,selected:[],custom:'文字原样'});
const message = value => ({content:[{type:'text',text:JSON.stringify(value)}]});
const ack = (fields={},opts={}) => run({name:'mcp__chatgpt__answer',...opts},
  message({tid:a.tid,questionId:a.questionId,acted:true,cleared:true,...fields}));
const state = async () => parse(await run()).threads[0];
assert.equal((await state()).relayState,'awaiting_confirmation');
assert.equal((await state()).userAnswer,undefined);
await ack({tid:b.tid});
await ack({questionId:b.questionId});
await ack({},{agent:{}});
await ack({},{name:'mcp__other__answer'});
assert.equal((await state()).relayState,'awaiting_confirmation');
await ack({acted:false,cleared:false,reason:'disabled'});
assert.equal((await state()).relayState,'retry_answer');
assert.equal((await state()).nextAction,'verify_original_card');
await ack({cleared:null});
assert.equal((await state()).relayState,'unconfirmed');
await ack({cleared:false});
assert.equal((await state()).relayState,'unconfirmed');
await ack();
await ack({acted:false,reason:'stale'});
assert.equal((await state()).relayState,'already_delivered');
assert.equal(parse(await run()).threads[1].relayState,'awaiting_confirmation');
assert.equal(count,1);
// PTC run_code executes these tools with a parent. The wrapped MCP tool still
// has the actual agent and must participate in both relay and acknowledgement.
const ptc={token:'fixture',host:undefined};
for (const parent of ['child',ptc]) {
  const opts={agent:{},parent};
  let calls=0;
  service.ask=async()=>{calls++; return {answers:[{id:a.questionId,selected:['二']}]}};
  const follow=async()=>parse(await run(opts,message({threads:[a]}))).threads[0];
  const question=async()=>parse(await run({...opts,name:'mcp__chatgpt__question'},message(a)));
  assert.equal((await follow()).relayState,'answered');
  assert.equal((await question()).relayState,'awaiting_confirmation');
  await ack({},opts);
  assert.equal((await follow()).relayState,'already_delivered');
  assert.equal(calls,1);
}
// DSH answers refer only to question ID. A repeated ID must stay attached to
// its first thread across snapshots, even when a later batch is reordered.
{
  const opts={agent:{}};
  const conflict={...a,tid:b.tid};
  let calls=0, resolve;
  const block=new Promise(done=>resolve=done);
  service.ask=async()=>{
    calls++;
    if (calls===1) await block;
    return {answers:[{id:a.questionId,selected:['二']}]};
  };
  const snapshot=async (...threads)=>parse(await run(opts,message({threads}))).threads;
  const states=async (...threads)=>(await snapshot(...threads)).map(r=>r.relayState);
  const first=snapshot(a,conflict);
  await ack({tid:b.tid},opts);
  assert.deepEqual(await states(conflict,a),['check_answer','pending']);
  assert.deepEqual(await states(conflict),['check_answer']);
  resolve();
  const initial=await first;
  assert.equal(initial[0].userAnswer.thread,a.tid);
  assert.equal(initial[1].userAnswer,undefined);
  assert.deepEqual(await states(a,conflict),['awaiting_confirmation','check_answer']);
  await ack({tid:b.tid},opts);
  assert.deepEqual(await states(conflict,a),['check_answer','awaiting_confirmation']);
  await ack({},opts);
  assert.deepEqual(await states(conflict,a),['check_answer','already_delivered']);
  assert.deepEqual(await states(conflict),['check_answer']);
  assert.equal(calls,1);
}
const single={content:[{type:'text',text:JSON.stringify(a)}]};
const once=()=>run({agent:{},name:'mcp__chatgpt__question'},single);
service.ask=async()=>({answers:[{id:a.questionId,selected:[]}]});
const skip=parse(await once());
assert.equal(skip.relayState,'skipped');
assert.equal(skip.nextAction,'chatgpt_question_still_open');
assert.equal(skip.userAnswer,undefined);
for (const code of ['SKIP','CANCEL','ABORT']) {
  const opts={agent:{},name:'mcp__chatgpt__question'};
  let calls=0;
  service.ask=async()=>{calls++; throw Object.assign(new Error(),{code})};
  for (let i=0;i<2;i++) {
    const row=parse(await run(opts,single));
    assert.equal(row.relayState,'skipped');
    assert.equal(row.nextAction,'chatgpt_question_still_open');
    assert.equal(row.userAnswer,undefined);
  }
  assert.equal(calls,1);
}
// A reused agent must never forward an old answer, including after a provider
// failure. Restore the original session to verify its state was not overwritten.
for (const fail of [false,true]) {
  const session={}, agent={session}, opts={agent,name:'mcp__chatgpt__question',parent:ptc};
  let calls=0;
  service.ask=async()=>{
    calls++;
    agent.session={};
    if (fail) throw Object.assign(new Error(),{code:'NO_PROVIDER'});
    return {answers:[{id:a.questionId,selected:['二']}]};
  };
  await assert.rejects(run(opts,single),/会话已更换/);
  await assert.rejects(run(opts,single),/会话已更换/);
  await ack({},{agent});
  agent.session=session;
  const original=parse(await run(opts,single));
  assert.equal(original.relayState,'check_answer');
  assert.equal(original.userAnswer,undefined);
  assert.equal(calls,1);
}
{
  const agent={session:{}};
  let calls=0;
  service.ask=async()=>{calls++};
  await assert.rejects(hook({...exec,agent},source,async()=>{
    agent.session={};
    return accept;
  }),/会话已更换/);
  assert.equal(calls,0);
}
service.ask=async()=>({answers:[{id:a.questionId,selected:['错误选项']}]});
assert.equal(parse(await once()).relayState,'check_answer');
for (const result of [
  {answers:[]},
  {answers:[{id:a.questionId,selected:['二']},{id:a.questionId,selected:['一']}]},
  {answers:[{id:a.questionId,selected:['一','一']}]},
  {pending:true,answers:[{id:a.questionId,selected:['二']}]},
  {answers:[{id:a.questionId,selected:['二'],pending:true}]}
]) {
  service.ask=async()=>result;
  const row=parse(await once());
  assert.equal(row.relayState,'check_answer');
  assert.equal(row.userAnswer,undefined);
}
// If an overlapping MCP call completes while the prompt is displayed, the
// late DSH response must not produce a second submission.
const overlapping={};
service.ask=async()=>{
  await ack({},{agent:overlapping});
  return {answers:[{id:a.questionId,selected:['二']}]};
};
const late=parse(await run({agent:overlapping,name:'mcp__chatgpt__question'},single));
assert.equal(late.relayState,'already_delivered');
assert.equal(late.userAnswer,undefined);
// A cancelled native question may be asked again on the same agent.
const controller=new AbortController();
const retryAgent={};
const retry=signal=>run({agent:retryAgent,name:'mcp__chatgpt__question',signal},single);
service.ask=async()=>{controller.abort(); return {answers:[]}};
assert.equal(await retry(controller.signal),accept);
service.ask=async()=>({answers:[{id:a.questionId,selected:['二']}]});
assert.equal(parse(await retry()).relayState,'answered');
let manualRequests=0;
service.ask=async()=>{manualRequests++; throw Object.assign(new Error(),{code:'NO_PROVIDER'})};
const manualAgent={};
const manual=async()=>parse(await run({agent:manualAgent,name:'mcp__chatgpt__question'},single));
const fallback=await manual();
assert.equal(fallback.nextAction,'ask_in_source_conversation');
assert.equal(fallback.relayState,undefined);
assert.deepEqual(fallback.askUserQuestion,a.askUserQuestion);
const duplicate=await manual();
assert.equal(duplicate.relayState,'manual_pending');
assert.equal(duplicate.nextAction,'verify_original_card');
assert.deepEqual(duplicate.askUserQuestion,a.askUserQuestion);
await ack({acted:false,reason:'disabled'},{agent:manualAgent});
assert.equal((await manual()).relayState,'retry_answer');
await ack({},{agent:manualAgent});
assert.equal((await manual()).relayState,'already_delivered');
assert.equal(manualRequests,1);
service.ask=async()=>{throw new Error('unsupported')};
assert.equal(parse(await once()).nextAction,'ask_user_question');
// DSH strips a recommended suffix from a submitted option label before it
// returns the answer. The bridge must map it back to the original option label.
{
  const rec=JSON.parse(JSON.stringify(a));
  rec.questionId='q_'+'c'.repeat(32);
  rec.askUserQuestion.questions[0].id=rec.questionId;
  rec.askUserQuestion.questions[0].options=[{label:'一（推荐）',description:'快'},{label:'二'}];
  service.ask=async()=>({answers:[{id:rec.questionId,selected:['一']}]});
  const out=parse(await run({agent:{},name:'mcp__chatgpt__question'},{content:[{type:'text',text:JSON.stringify(rec)}]}));
  assert.equal(out.relayState,'answered');
  assert.deepEqual(out.userAnswer,{thread:rec.tid,questionId:rec.questionId,selected:['一（推荐）']});
  const options=rec.askUserQuestion.questions[0].options;
  options[0].label='One (recommended)';
  options[1].label='One（推荐）';
  service.ask=async()=>({answers:[{id:rec.questionId,selected:['One']}]});
  assert.equal(parse(await run({agent:{},name:'mcp__chatgpt__question'},message(rec))).relayState,'check_answer');
  options[1].label='One';
  assert.deepEqual(parse(await run({agent:{},name:'mcp__chatgpt__question'},message(rec))).userAnswer.selected,['One']);
  options[1].label='Two';
  assert.deepEqual(parse(await run({agent:{},name:'mcp__chatgpt__question'},message(rec))).userAnswer.selected,['One (recommended)']);
}
process.stdout.write(JSON.stringify(answered.threads[0].userAnswer));
