"""Isolated race checks and read-only stdio checks against the desktop."""
import json
import sys
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "mcp"))
import os
import sqlite3
import subprocess
import tempfile
import threading
import time
from uuid import UUID
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from unittest.mock import patch
import server as s
import chat_follow as f

def until(condition):
    end = time.monotonic() + 4
    while not condition():
        assert time.monotonic() < end, "condition timed out"
        time.sleep(.01)

def stress():
    lock = f.WindowQueue()
    order = []
    def submit(i):
        with lock:
            with lock:
                order.append(i)
                if i == 3:
                    raise ValueError("mock failure")
    with ThreadPoolExecutor(12) as pool:
        with lock:
            futures = []
            for i in range(12):
                futures.append(pool.submit(submit, i))
                until(lambda: lock.stats()['queued'] == i+1)
        assert [i for i, item in enumerate(futures) if item.exception()] == [3]
    assert order == list(range(12)) and not lock.stats()['busy']
    print("FIFO, reentrancy, release on exception: PASS")

def completed(key, text):
    return dict(type="task_complete", turn_id=key, last_agent_message=text)

def simulated():
    running = {}
    sent = []
    class Fake:
        def state(self):
            return {"tid":None, "draftChat":True, "reply":"wrong"}
        def sections(self):
            return {"projects":[{"id":"mock-project","label":"Mock"}]}
        def indicators(self):
            return {}
        def find_thread_strict(self, tid):
            return {"id":tid}
        def send_to(self,tid,text,**kwargs):
            assert kwargs["wait"] is False
            with s.cg.UI_LOCK:
                sent.append(tid)
                running[tid] = dict(type="task_started",turn_id="turn"+tid)
                return dict(tid=tid, sent=True)
        def close(self):
            pass
        def wait_thread(self, thread, timeout, **kwargs):
            return s._collect(self,thread,timeout,**kwargs)
        def new_chat(self,project,project_id):
            assert project == "Mock" and project_id == "mock-project"
            return dict(fresh=True,draftChat=True)
        def send(self, text, wait, **kwargs):
            return self.send_to("N",text,wait=wait)
    with patch.object(s,'_gui',Fake), patch.object(f,'latest',running.get), patch.object(s,"monitor",f.Monitor()):
        with ThreadPoolExecutor(6) as pool:
            a = pool.submit(s.tool_send,dict(thread="A",text="a",timeout=4))
            until(lambda:s.monitor.waiting == 1)
            b = pool.submit(s.tool_send,dict(thread="B",text="b",wait=False))
            n = pool.submit(s.tool_new_chat,dict(text="n",wait=False,project="Mock"))
            assert b.result(timeout=1)["tid"] == "B"
            assert n.result(timeout=1)["thread"] == "N"
            assert not a.done()
            running["B"]=completed("turnB","b")
            assert s.tool_reply({"thread":"B"})["text"]=="b"
            rows=s.tool_follow(dict(threads=["A","B","A","N","C"]))["threads"]
            assert [r["status"] for r in rows]==["working","done","working","unavailable"]
            running["A"]=completed("turnA","a")
            assert a.result(timeout=2)["reply"]=="a"
            try:
                s.tool_wait(dict(thread="N",timeout=.02))
                assert False
            except TimeoutError:
                pass
            assert not s.cg.UI_LOCK.stats()['busy']
            waiting=pool.submit(s.monitor.collect,Fake(),['N'],3)
            until(lambda:s.monitor.waiting==1)
            time.sleep(.05)
            running["N"]=completed("other","newer")
            assert waiting.result(timeout=2)[0]["status"]=="superseded"
            s.monitor.submitted("B","turnB")
            assert s.tool_reply(dict(thread="B"))["status"]=="starting"
            running["B"]={"type":"turn_aborted","turn_id":"cancelled"}
            assert s.tool_follow(dict(threads=["B"]))["threads"][0]["status"]=="aborted"
            assert s.monitor.waiting==0
    print("parallel send/new, isolation, timeout, deduplication, stale and aborted turns: PASS")

def short_titles():
    """A raw sidebar preview can outlive creation and the saved thread name can change."""
    tid, other = (str(UUID(int=i)) for i in (101, 102))
    opening = "请完整检查这份文档，" * 60

    class Fake(s.ScheduledGUI):
        def __init__(self):
            pass
        def state(self):
            return dict(tid=None, draftChat=True)
        def new_chat(self, project, project_id):
            return dict(fresh=True, draftChat=True)
        def send(self, text, **kwargs):
            return dict(tid=tid, title=text, sent=True)
        def indicators(self):
            return {tid: dict(title=opening), other: dict(title="New chat", selected=True)}
        def close(self):
            pass

    route = dict(matched=True, project="Mock", projectId="mock")
    with tempfile.TemporaryDirectory(dir=Path(__file__).parent) as temp, \
            patch.object(f, "ROOT", Path(temp)), patch.object(s, "_gui", Fake), \
            patch.object(s, "monitor", f.Monitor()), patch.object(s, "INFLIGHT", {}), \
            patch.object(s.workspace, "route", return_value=route), \
            patch.object(s.workspace, "landing", return_value="verified"), \
            patch.object(f, "latest", side_effect=lambda t: completed(t, "text " + t)):
        r = s.tool_new_chat(dict(text=opening, wait=False))
        assert r["title"] == opening and r["displayTitle"] is None
        path = Path(temp) / "state_1.sqlite"
        with closing(sqlite3.connect(path, isolation_level=None)) as conn:
            conn.execute("CREATE TABLE threads(id TEXT, archived INTEGER, name TEXT, first_user_message TEXT)")
            conn.executemany("INSERT INTO threads VALUES (?,0,?,?)",
                             [(tid, opening[:59]+"…", opening), (other, "别的会话", "hello")])
            assert s.tool_reply(dict(thread=tid))["displayTitle"] is None
            conn.execute("UPDATE threads SET name=? WHERE id=?", ("文档复核", tid))
            args = dict(thread="local:"+tid)
            r = s.tool_wait(args)
            assert r["displayTitle"] == "文档复核" and r["reply"] == "text "+tid
            rows = s.tool_follow(dict(threads=[other, "local:"+tid]))["threads"]
            assert [x["displayTitle"] for x in rows] == ["别的会话", "文档复核"]
            conn.execute("UPDATE threads SET name=? WHERE id=?", ("修改后的标题", tid))
            r = s.tool_reply(args)
            assert r["displayTitle"] == "修改后的标题" and r["title"] == opening
            assert r["turnId"] == tid and r["text"] == "text "+tid
            conn.execute("UPDATE threads SET archived=1 WHERE id=?", (tid,))
            assert s.tool_reply(args)["displayTitle"] is None
            conn.execute("DROP TABLE threads")
            assert s.tool_reply(args)["displayTitle"] is None
        for preview in ("New chat", "新聊天", "首条消息", "首条消…", "首条\n消息", "字"*33):
            assert f._short_title(None, preview, "首条消息") is None
        assert f._short_title(None, "侧栏短标题", opening) == "侧栏短标题"
        assert f._short_title(opening[:20], None, opening) is None
        assert f._short_title("字"*33, None, opening) == "字"*31+"…"
        assert f._short_title(opening, None, opening[:256]) is None
    print("Title preview, saved name, rename, thread isolation and missing metadata: PASS")


def stale_and_replaced():
    """No logs, a late log, and attention cards without a turn ID."""
    class Fake:
        def state(self):
            return dict(tid="t", reply="old", stop=False, turnKey="old")
        def indicators(self):
            return {}

    m = f.Monitor()
    m.submitted("t", None)
    m.pending["t"] = (None, time.monotonic()-11)
    with patch.object(f, 'latest', return_value=None) as latest:
        assert m.snapshot(Fake(), "t", {})["status"] == "unavailable"
        latest.return_value = dict(type="task_started", turn_id="next")
        assert m.snapshot(Fake(), "t", {"t":{"indicator":"working"}})["status"] == "working"
        latest.return_value = None
        assert m.snapshot(Fake(), "t", {})["status"] == "unavailable"
        latest.return_value = completed("next", "correct")
        assert m.snapshot(Fake(), "t", {})["reply"] == "correct"

    for attention in ("approval","input",None):
        for started in (True, False):
            m = f.Monitor()
            original = m.submitted("t", "old")
            fired = False
            def frames(gui):
                nonlocal fired
                if not fired:
                    fired = True
                    return {"t":{"indicator":"working"}}
                m.submitted("t", "first")
                latest.return_value = completed("second", "not yours")
                return {"t":{"indicator":attention,"selected":True,"inputCard":{"questionId":"foreign"}}}
            first = dict(type="task_started", turn_id="first") if started else completed("old","stale")
            with patch.object(m, 'indicators', side_effect=frames), patch.object(time, 'sleep'), \
                    patch.object(f, 'latest', return_value=first) as latest:
                assert m.collect(Fake(), ["t"], 3) == [{"tid":"t","status":"superseded"}]
                assert m.collect(Fake(), ["t"], 0, markers=original) == [{"tid":"t","status":"superseded"}]
    print("Missing logs and later submissions cannot leak a reply, approval or question: PASS")


def concurrent_sessions():
    """One shared window, independent callers waiting on their own threads."""
    tids = [str(UUID(int=i+1)) for i in range(12)]
    batch = f.Monitor()
    events = {t:dict(type='task_started', turn_id=t) for t in tids}
    class Desktop(s.ScheduledGUI):
        def __init__(self):
            self.active = tids[-1]
            self.opened, self.clicks = [], []
            self.badges = dict.fromkeys(tids, "working")
        def close(self):
            pass
        def state(self):
            return dict(tid=self.active, stop=False)
        def indicators(self):
            return {t:dict(indicator=v, selected=t==self.active) for t,v in self.badges.items()}
        def open_thread(self, tid):
            self.opened.append(tid)
            self.active = tid
        def approval_snapshot(self, action=None):
            t = self.active
            prompt = None
            if self.badges[t] == 'approval':
                prompt = dict(tid=t, promptId='card-'+t, text='proposal '+t, acted=False,
                              buttons=[dict(kind='decline'),dict(kind='approve')])
            clicked = bool(action and prompt and action['tid']==t and action['promptId']==prompt['promptId'])
            if clicked:
                self.clicks.append((t, action['index']))
                self.badges[t] = None
            return dict(tid=t, prompt=prompt, clicked=clicked)

    gui = Desktop()
    def result(t):
        return completed(t, f"answer {t}\n[report](./{t}.pdf)\n![chart](./{t}.png)\n```txt\n{t}\n```")

    with patch.object(s,'monitor',batch), patch.object(s,'_gui',return_value=gui), \
            patch.object(f,'latest',side_effect=events.get), ThreadPoolExecutor(len(tids)) as pool:
        for tid in tids:
            batch.submitted(tid, "previous")
        tasks = {t:pool.submit(s.tool_follow,dict(threads=['local:'+t],timeout=8)) for t in tids}
        until(lambda:batch.waiting == len(tids))
        with batch.lock:
            for i,t in enumerate(tids):
                gui.badges[t] = 'approval' if i < 4 else None
                if i >= 4:
                    events[t] = result(t)
            batch.updated = 0
        for i,(t,future) in enumerate(tasks.items()):
            row, = future.result(timeout=4)['threads']
            assert row['tid'] == t and row['status'] == ('approval' if i<4 else 'done'), row
            if i < 4:
                assert row['requiresOpen'] and not row.get('prompt')
        assert not gui.opened and not gui.clicks
        replies = [pool.submit(s.tool_reply, dict(thread=t)) for t in tids[4:]]
        # Other callers may have moved the window after inspection. A stale
        # decision cannot be applied to the next thread's card.
        for i,t in enumerate(tids[:4]):
            status = s.tool_approve(dict(thread=t,decision='status',inspect=True))
            assert status['prompt']['promptId']=='card-'+t
            assert not s.tool_approve(dict(thread=t,decision='approve',promptId='card-'+tids[i+1]))['acted']
            decision = 'approve' if i%2 else 'decline'
            assert s.tool_approve(dict(thread=t,decision=decision,promptId='card-'+t))['cleared']
            events[t] = result(t)
        assert gui.clicks == [(t,i%2) for i,t in enumerate(tids[:4])]
        assert gui.opened == tids[:4]
        for t,future in zip(tids[4:], replies):
            reply = future.result(timeout=3)
            assert reply['tid']==t and reply['text']==result(t)['last_agent_message']
            assert {'link','image','code'} <= {a['kind'] for a in reply['artifacts']}
            assert all(t in json.dumps(artifact) for artifact in reply['artifacts'])
        assert [r['status'] for r in s.tool_follow(dict(threads=tids))['threads']] == ['done']*len(tids)
        assert gui.opened == tids[:4] and not batch.waiting
    print("12 callers, 4 targeted approvals, 8 concurrent reply/artifact reads, no stray navigation: PASS")


def records():
    with tempfile.TemporaryDirectory() as d:
        p=Path(d)/"test.jsonl"
        def msg(data):
            return json.dumps(dict(type="event_msg",payload=data)).encode()
        p.write_bytes(b'{}\n'+msg(completed("first","ok"))+b'\n'+msg(completed("second","x"*200000))+b'\n'+msg(completed("third","partial"))[:-2])
        assert f._latest(p,p.stat().st_size,1)["turn_id"]=="second"
        p.write_bytes(b'{}\n'+msg(completed("first","ok"))+b'\n'+msg(completed("third","partial"*30000))[:-2])
        assert f._latest(p,p.stat().st_size,2)["turn_id"]=="first"
    print("large and incomplete records: PASS")

def live(server_path):
    g=s._gui()
    before=g.state()["tid"]
    ids=list(g.indicators())
    results=s.tool_follow({"threads":ids})["threads"]
    done=[r["tid"] for r in results if r["status"]=="done"]
    assert len(done)>=2
    proc=subprocess.Popen([sys.executable,"-B","-X","utf8",str(server_path)],stdin=subprocess.PIPE,
                          stdout=subprocess.PIPE,encoding="utf8",env=dict(os.environ,PYTHONWARNINGS="ignore"))
    def send(message):
        proc.stdin.write(json.dumps(dict(jsonrpc="2.0",**message))+"\n")
        proc.stdin.flush()
    def read():
        msg=json.loads(proc.stdout.readline())
        res=msg["result"]
        assert not res.get("isError"),str(res)[:120]
        return msg["id"],json.loads(res["content"][0]["text"]) if "content" in res else res
    def call(i,name,**args):
        send(dict(id=i,method="tools/call",params=dict(name=name,arguments=args)))
    try:
        send(dict(id=0,method="initialize"))
        assert read()[1]["serverInfo"]["version"]==s.SERVER_VERSION
        send(dict(id=1,method="tools/list"))
        assert "follow" in [t["name"] for t in read()[1]["tools"]]
        busy=[r["tid"] for r in results if r["status"]=="working"]
        if busy:
            for i in range(10,20):
                call(i,"wait",thread=busy[0],timeout=15)
        call(2,"follow",threads=ids)
        call(3,"wait",thread="local:"+done[0],timeout=2)
        call(4,"reply",thread=done[1])
        call(5,"status")
        answers=dict(read() for _ in range(4))
        assert answers[3]["reply"]==f.latest(done[0])["last_agent_message"]
        assert answers[4]["text"]==f.latest(done[1])["last_agent_message"]
        assert len(answers[2]["threads"])==len(ids)
        assert answers[5]["thread"]["tid"]==before
        if busy:
            for i in range(10,20):
                send(dict(method="notifications/cancelled",params=dict(requestId=i)))
            time.sleep(.4)
            call(6,"status")
            assert read()[1]["scheduler"]["waiting"]==0
        assert g.state()["tid"]==before
        print("stdio initialize/list/follow/wait/reply/status: PASS",len(ids),"threads,",len(done),"done,",10 if busy else 0,"concurrent waits cancelled, same foreground")
    finally:
        proc.stdin.close()
        proc.wait(timeout=5)
        g.close()

if __name__=="__main__":
    stress()
    simulated()
    records()
    short_titles()
    stale_and_replaced()
    concurrent_sessions()
    if "--live" in sys.argv and "--offline" not in sys.argv:
        live(Path(__file__).resolve().parents[1] / "mcp" / "server.py")
