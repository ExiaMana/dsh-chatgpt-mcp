"""Isolated race checks and read-only stdio checks against the desktop."""
import json
import sys
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "mcp"))
import os
import subprocess
import sys
import tempfile
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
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
        def wait_thread(self, thread, timeout):
            return s._collect(self,thread,timeout)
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
    if "--live" in sys.argv and "--offline" not in sys.argv:
        live(Path(__file__).resolve().parents[1] / "mcp" / "server.py")
