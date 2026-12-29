"""Offline checks. No desktop access, real prompts or user actions."""
from concurrent.futures import ThreadPoolExecutor
from unittest.mock import patch
import json
import subprocess
import sys
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "mcp"))
import time
import server as s
import chat_follow as f
from uuid import UUID

A, B = (str(UUID(int=n)) for n in (1, 2))


class SimulatedGUI(s.ScheduledGUI):
    def __init__(self):
        self.active = A
        self.badge = "working"
        self.card = None
        self.after_click = None
        self.clicked = []
        self.opened = []

    def close(self):
        pass

    def state(self):
        return {"tid": self.active}

    def find_thread_strict(self, tid):
        return {"id": tid}

    def indicators(self):
        return {A: {"indicator": self.badge, "selected": self.active == A},
                B: {"indicator": "working", "selected": self.active == B}}

    def open_thread(self, tid):
        self.opened.append(tid)
        self.active = tid
        return self.state()

    def approval_snapshot(self, action=None):
        result = {"tid": self.active, "prompt": None}
        if self.card and self.active == A:
            result["prompt"] = {"tid": A, "promptId": self.card, "text": "mock " + self.card,
                                "buttons": [{"kind":"decline"}, {"kind":"approve"}], "acted": False}
            if action and action["promptId"] == self.card and action["tid"] == self.active:
                self.clicked.append(action)
                result["clicked"] = True
                self.card = self.after_click
        return result


def run():
    gui = SimulatedGUI()
    event = {"type":"task_started", "turn_id":"initial"}
    with patch.object(s, "_gui", return_value=gui), patch.object(s, "monitor", f.Monitor()), \
            patch.object(f, "latest", return_value=event), ThreadPoolExecutor(8) as pool:
        gui.active = B
        task = pool.submit(s.tool_follow, {"threads":[A,B],"timeout":4})
        wait = pool.submit(s.tool_wait, {"thread":A,"timeout":4})
        probe = pool.submit(s.tool_approve, {"thread":A,"decision":"status","wait":4})
        time.sleep(.065)
        assert not any(x.done() for x in [task,wait,probe])
        start = time.perf_counter()
        gui.card = "one"
        gui.badge = "approval"
        rows = task.result(timeout=1)["threads"]
        assert rows[0]["status"]=="approval" and rows[1]["status"]=="working"
        assert wait.result(timeout=1)["needsAttention"]
        assert probe.result(timeout=1)["requiresOpen"]
        assert gui.active == B and not gui.opened and not gui.clicked
        print("background follow/wait/status wakeup in %.0f ms, no navigation" % ((time.perf_counter()-start)*1000))
        try:
            s.tool_approve({"thread":A,"decision":"approve","promptId":"one"})
            raise AssertionError("wrong thread")
        except RuntimeError:
            pass
        inspect = s.tool_approve({"thread":A,"decision":"status","inspect":True})
        assert inspect["prompt"]["promptId"]=="one" and gui.opened==[A]
        assert not s.tool_approve({"thread":A,"decision":"approve","promptId":"old"})["acted"]
        gui.after_click = "two"
        first = s.tool_approve({"thread":A,"decision":"approve","promptId":"one"})
        assert first["cleared"] and first["nextPrompt"]["promptId"]=="two"
        assert len(gui.clicked)==1 and gui.clicked[0]["index"]==1
        gui.after_click = "two"
        second = pool.submit(s.tool_approve,{"thread":A,"decision":"decline","promptId":"two"})
        time.sleep(.1)
        assert not second.done() and not s.cg.UI_LOCK.stats()["busy"]
        gui.card = None
        assert second.result(timeout=.5)["cleared"] and gui.clicked[1]["index"]==0
        gui.badge = "input"
        time.sleep(.2)
        assert s.tool_wait({"thread":A,"timeout":1})["status"]=="input"
        gui.badge = None
        assert not s.tool_approve({"thread":A,"decision":"status","wait":.05})["found"]
        print("inspect, mismatched thread/card, next card, unlocked confirmation, input and timeout: PASS")


def renderer():
    # Run the production renderer expressions against a mock DOM in Node.
    program = r"""
    const assert = require('node:assert/strict');
    global.window = {innerHeight: 1000};
    const rect=()=>({width:300,height:70,top:100,bottom:170});
    let selected='A', clicks=0;
    const row=(tid,badge,sel)=>({getAttribute:k=>({
      'data-app-action-sidebar-thread-id':'local:'+tid,
      'data-sidebar-indicator':badge,
      'data-app-action-sidebar-thread-selected':String(sel)})[k]});
    const button={getBoundingClientRect:rect,innerText:'允许一次',closest:()=>null,
      getAttribute:()=>null,hasAttribute:()=>false,click:()=>clicks++};
    let card={getBoundingClientRect:rect,closest:()=>null,innerText:'mock A',querySelectorAll:()=>[button]};
    global.document={querySelectorAll:q=>q.includes('approval-surface')?[card]:
       q.includes('thread-selected')?[row(selected,'working',true)]:
       [row(selected,'working',true),row(selected,null,false),row('X','approval',false),row('X','working',false)]};
    const badges=JSON.parse(eval(INDICATORS));
    assert.equal(badges.A.indicator,'approval');
    assert.equal(badges.A.selected,true);
    assert.equal(badges.X.indicator,'approval');
    function probe(action=null){return eval(APPROVAL.replace("ACTION",JSON.stringify(action)))}
    const action={tid:'A',promptId:probe().prompt.promptId,index:0};
    assert.equal(probe().prompt.promptId,action.promptId);
    selected='B';
    assert.equal(probe(action).clicked,false);
    selected='A';
    action.promptId=probe().prompt.promptId;
    card.innerText='changed in place';
    assert.equal(probe(action).clicked,false);
    action.promptId=probe().prompt.promptId;
    card={...card};
    assert.equal(probe(action).clicked,false);
    action.promptId=probe().prompt.promptId;
    button.disabled=true;
    assert.equal(probe(action).clicked,false);
    button.disabled=false;
    assert.equal(probe(action).clicked,true);
    assert.equal(probe(action).clicked,false);
    assert.equal(clicks,1);
    console.log('renderer: duplicate rows, card identity, disabled target, exactly one mock click: PASS');
    """
    source = "const INDICATORS="+json.dumps(s.cg.JS_INDICATORS)+";\n"
    source += "const APPROVAL="+json.dumps(s.cg.ChatGUI.APPROVAL_JS)+";\n"
    subprocess.run(["node","-"],input=(source+program).encode("utf-8"),check=True)


if __name__=="__main__":
    run()
    renderer()

