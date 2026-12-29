"""Offline by default. --live also checks a detached fixture using the CDP browser engine.
"""
from concurrent.futures import ThreadPoolExecutor
import json
from pathlib import Path
import subprocess
import sys
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "mcp"))
import time
from unittest.mock import patch
from uuid import UUID

import chat_follow as f
import server as s

A, B = str(UUID(int=1, version=4)), str(UUID(int=2, version=4))
QA, QB = "q_" + "a"*32, "q_" + "b"*32


def renderer():
    js = r"""
    ((document,window)=>{
      const ok=(cond,msg)=>{if(!cond)throw Error(msg)};
      const read=()=>JSON.parse(READ_SCRIPT);
      const answer=(tid,questionId,selected,custom='',steps=[])=>{
        const action={tid,questionId,selected,custom,steps};
        return JSON.parse(ACTION_SCRIPT);
      };
      document.body.innerHTML = '<div data-app-action-sidebar-thread-id="local:A" data-app-action-sidebar-thread-selected="true" data-sidebar-indicator="working"></div>'+
        '<div data-app-action-sidebar-thread-id="local:B" data-sidebar-indicator="working"></div>'+
        '<div data-request-input-activity-root><i data-response-update-thread="A"></i><p class="select-text">普通消息？</p>'+
        '<textarea id="normal">untouched</textarea></div>';
      const root=document.querySelector('[data-request-input-activity-root]');
      ok(read().A.indicator==='working','ordinary text mistaken for input');
      const rect=()=>({width:240,height:55});
      const create=(html,holder=root)=>{
        const panel=document.createElement('div');
        panel.setAttribute('data-composer-request-card','');
        panel.setAttribute('data-codex-composer-request-navigation','true');
        panel.innerHTML=html;
        holder.append(panel);
        for(const el of [panel,...panel.querySelectorAll('*')])el.getBoundingClientRect=rect;
        return panel;
      };
      const single='<span class="text-center text-xs">1/2</span><div class="px-4"><div class="text-sm font-medium">'+
          '<div class="select-text">要哪一种？</div></div><div class="text-codex-description">保留原文。</div></div>'+
          '<button role="radio" aria-label="一（推荐）" aria-description="较快" aria-checked="true"></button>'+
          '<button role="radio" aria-label="二" aria-checked="false"></button><button data-request-input-submit>提交</button>';
      let panel=create(single);
      let card=read().A.inputCard;
      const q=card.askUserQuestion.questions[0];
      ok(read().A.indicator==='input' && q.question==='要哪一种？\n\n保留原文。','original + detail');
      ok(q.options[0].label==='一（推荐）' && q.options[0].description==='较快' && q.header==='1/2','metadata');
      ok(q.id===read().A.inputCard.questionId,'stable id');
      const holder=document.createElement('div');
      document.body.append(holder);
      holder.innerHTML='<section data-app-shell-active-page="false" inert><div data-request-input-activity-root><i data-response-update-thread="B"></i></div></section>';
      const background=create(single,holder.querySelector('div'));
      const b=read().B.inputCard;
      ok(b.questionId!==q.id && !answer('B',b.questionId,['二']).acted,'background owner');
      ok(!answer('A',b.questionId,['二']).acted && !answer('A',q.id,[]).acted,'no default/foreign');
      ok(!answer('A',q.id,['一']).acted && !answer('A',q.id,['二','一（推荐）']).acted,'exact labels');
      const clicks=[];
      panel.onclick=e=>clicks.push(e.target.getAttribute('aria-label') || 'submit');
      panel.querySelector('span').textContent='2/2';
      const id=read().A.inputCard.questionId;
      ok(id!==q.id && !answer('A',q.id,['二']).acted,'stale page');
      panel.querySelectorAll('button')[1].disabled=true;
      ok(!answer('A',id,['二']).acted,'disabled');
      panel.querySelectorAll('button')[1].disabled=false;
      ok(answer('A',id,['二']).acted && !answer('A',id,['二']).acted,'once');
      ok(clicks.join(',')==='二','never double submit');
      panel.remove();
      panel=create(single.replaceAll('"radio"','"checkbox"'));
      const multi=read().A.inputCard;
      ok(multi.askUserQuestion.questions[0].multi_select,'multi');
      panel.onclick=e=>{
        const el=e.target;
        if(el.hasAttribute('data-request-input-submit')){clicks.push('multi');return}
        el.setAttribute('aria-checked',String(el.getAttribute('aria-checked')!=='true'));
      };
      const m=steps=>answer('A',multi.questionId,['二'],'',steps);
      ok(m([]).step===0 && m([0]).step===1 && m([0,1]).acted,'multi diff');
      ok(clicks.join(',')==='二,multi','submit once');
      panel.remove();
      panel=create('<div class="select-text">补充内容？</div><textarea></textarea><button data-request-input-dismiss>跳过</button><button>提交</button>');
      const editor=panel.querySelector('textarea');
      editor.focus=()=>Object.defineProperty(document,'activeElement',{value:editor,configurable:true});
      const free=read().A.inputCard.questionId;
      panel.onclick=e=>clicks.push(e.target.textContent);
      editor.value='existing';
      ok(answer('A',free,[],'新回复').reason==='existing_draft' && editor.value==='existing','draft');
      editor.value='';
      ok(answer('A',free,[],'新回复').step==='text' && editor.value==='新回复','custom');
      ok(answer('A',free,[],'新回复',['text']).acted && clicks.at(-1)==='提交','scoped button');
      ok(document.querySelector('#normal').value==='untouched','did not touch normal composer');
      panel.remove();
      panel=create('<div class="select-text">私密内容</div><input type="password">');
      ok(!read().A.inputCard && read().A.inputIssue==='private','password');
      panel.setAttribute('data-codex-approval-surface','');
      ok(read().A.indicator==='approval' && !read().A.inputCard,'approval isolation');
      panel.remove();
      const first=create(single), second=create(single);
      ok(read().A.inputIssue==='ambiguous' && !read().A.inputCard,'ambiguous cards');
      second.remove();
      const old=read().A.inputCard.questionId;
      first.remove();
      create(single);
      ok(!answer('A',old,['二']).acted,'replaced node');
      root.querySelector('i').setAttribute('data-response-update-thread','B');
      ok(!read().A.inputCard,'thread changed');
      return 'DOM: working badge, original labels, background, no default, stale, multi, draft, custom, password, approval, ambiguous: PASS';
    })(new DOMParser().parseFromString('<!doctype html><body></body>', 'text/html'),{})
    """
    js = js.replace('READ_SCRIPT',s.cg.JS_INDICATORS).replace('ACTION_SCRIPT',s.cg._INDICATOR_SCRIPT.replace('QUESTION_ACTION','action'))
    gui=s._gui()
    try:
        start=gui.state()['tid']
        print(gui.cdp.js(js))
        assert gui.state()['tid']==start
    finally:
        gui.close()


def badge(tid, active, mounted):
    qid=QA if tid==A else QB
    item=dict(id=qid,question='选哪几个？' if tid==A else '请写具体要求')
    if tid==A:
        item.update(options=[dict(label='一',description='快'),dict(label='二')],multi_select=True)
    result=dict(indicator="input",selected=tid==active,title=tid[-2:])
    if mounted:
        result.update(inputCard=dict(questionId=qid,askUserQuestion=dict(questions=[item])))
    return result


class Mock:
    wait_thread=s.ScheduledGUI.wait_thread
    active=B
    opened=False
    ready=False
    clicks=0
    def indicators(self):
        return {tid:badge(tid,self.active,self.opened or tid==B)
                if self.ready and not self.clicks else dict(indicator='working',selected=tid==self.active)
                for tid in [A,B]}
    def open_thread(self,tid,**kwargs):
        assert tid==A
        self.active=A
        self.opened=True
    def answer_step(self,action):
        assert action['tid']==self.active==A and action['questionId']==QA
        assert action['selected']==['二']
        self.clicks+=1
        return dict(acted=True)
    def close(self):
        pass


def mock_flow():
    gui=Mock()
    with patch.object(s,'_gui',return_value=gui),patch.object(s,'monitor',f.Monitor()), \
         patch.object(f,'latest',return_value=dict(type='task_started',turn_id='one')),ThreadPoolExecutor(4) as pool:
        follow=pool.submit(s.tool_follow,dict(threads=[A,B],timeout=3))
        wait=pool.submit(s.tool_wait,dict(thread=B,timeout=3))
        time.sleep(.075)
        assert not follow.done() and not wait.done()
        gui.ready=True
        start=time.perf_counter()
        rows=follow.result(timeout=1)['threads']
        assert wait.result(timeout=1)['questionId']==QB
        assert rows[0]['requiresOpen'] and rows[1]['questionId']==QB and not gui.opened
        print('follow and wait woke in %.0f ms, ordinary polls stayed in background' % (1000*(time.perf_counter()-start)))
        assert s.tool_question(dict(thread=A))['requiresOpen'] and not gui.opened
        call=dict(id=1,method="tools/call",params=dict(name='follow',arguments=dict(threads=[A,B],inspectInput=True)))
        result=s.handle(call)['result']
        data=json.loads(result['content'][0]['text'])
        assert data['threads'][0]['questionId']==QA and gui.opened and gui.clicks==0
        assert not s.tool_answer(dict(thread=A,questionId=QB,selected=['二']))['acted']
        args=json.loads(subprocess.check_output(['node',str(Path(__file__).with_name('verify_bridge.mjs'))],input=json.dumps(result).encode()))
        assert args==dict(thread=A,questionId=QA,selected=['二'])
        jobs=[pool.submit(s.tool_answer,args) for _ in range(2)]
        outcomes=[job.result() for job in jobs]
        assert sum(row['acted'] for row in outcomes)==1 and gui.clicks==1
        assert next(row for row in outcomes if row['acted'])['cleared'] is True
        assert s.tool_follow(dict(threads=[A]))['threads'][0]['status']=='working'
        assert not s.tool_question(dict(thread=B,inspect=True))['found']
        assert s.handle(dict(id=1,method='initialize'))['result']['instructions']
        print('MCP → DSH native service mock → answer, two IDs, concurrent duplicates, skip, fallback, resume: PASS')


def unconfirmed_click():
    class Waiting(Mock):
        ready=True
        opened=True
        active=A
        def indicators(self):
            return {A:badge(A,A,True)}

    gui=Waiting()
    with patch.object(s,'_gui',return_value=gui), patch.object(s,'monitor',f.Monitor()), \
            patch.object(s,'time') as clock:
        clock.monotonic.side_effect=iter(range(30))
        result=s.tool_answer(dict(thread=A,questionId=QA,selected=['二']))
        assert gui.clicks==1 and result['acted'] is True and result['cleared'] is False, result
    print('Unchanged card after a click remains unconfirmed: PASS')


if __name__=='__main__':
    if '--live' in sys.argv and '--offline' not in sys.argv:
        renderer()
    subprocess.run(['node',str(Path(__file__).with_name('verify_question_card.mjs'))],check=True)
    mock_flow()
    unconfirmed_click()
