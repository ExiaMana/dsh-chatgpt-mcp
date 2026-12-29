"""Path resolution, dispatch and registration tests with isolated mock project records."""
from contextlib import closing
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch
import sys
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "mcp"))
import json, sqlite3, threading
import chat_workspace as w
import chat_follow as f
import server as s


def main():
    with TemporaryDirectory(dir=Path(__file__).resolve().parent) as tmp, patch.object(f, "ROOT", Path(tmp)):
        base=Path(tmp)
        a=base/'one'/'同名 folder'
        b=base/'two'/'同名 folder'
        extra=base/'three'/'同名 folder'
        for path in (a,b,extra):
            path.mkdir(parents=True)
        nested=a/'sub'
        nested.mkdir()
        file=a/'input.txt'
        file.touch()
        records={k:dict(name=a.name,rootPaths=[str(p)]) for k,p in [('A',a),('B',b)]}
        db=base/'.codex-global-state.sqlite'
        def save():
            with closing(sqlite3.connect(base/'state_5.sqlite')) as c:
                c.execute("create table if not exists threads(id text primary key,cwd text,archived int)")
                c.executemany("insert or replace into threads values(?,?,0)",[(k,v["rootPaths"][0]) for k,v in records.items()])
                c.commit()
            with closing(sqlite3.connect(db)) as c:
                c.execute("create table if not exists settings (scope text,key text primary key,value text)")
                c.execute("insert or replace into settings values ('global','local-projects',?)",(json.dumps(records),))
                c.execute("insert or replace into settings values ('global','thread-project-assignments',?)",
                           (json.dumps({k:dict(projectKind='local',projectId=k) for k in records}),))
                c.commit()
        save()
        (base/'.codex-global-state.json').write_text(json.dumps({'local-projects':{'A':dict(rootPaths=[str(b)])}}))
        class Gui:
            def __init__(self):
                self.created=[]
                self.local=threading.local()
            def sections(self):
                return dict(projects=[dict(label=rec['name'],id=k,destination='local')
                                      for k,rec in list(records.items())]+[dict(id='remote',label='cloud',destination='remote')])
            def new_chat(self,label,project_id):
                self.local.pid=project_id
                self.created.append(project_id)
                return self.state()
            def state(self):
                return dict(tid='client-new-thread:'+self.local.pid,draftChat=True,fresh=True)
            def close(self):pass
            def send(self,text,wait,**kwargs):
                assert text==self.local.pid and wait is False
                return dict(sent=True,tid=self.local.pid)
        gui=Gui()
        projects=w.catalog(gui.sections()['projects'])
        assert len(projects)==2
        assert w.resolve(projects,workspace=str(a))['projectId']=='A'
        assert w.resolve(projects,workspace=b.as_posix()+'/')['projectId']=='B'
        import os
        if os.name=='nt':
            assert w.resolve(projects,workspace='\\\\?\\'+str(a).upper())['projectId']=='A'
        assert w.resolve(projects,workspace=str(nested))['reason']=='no_match'
        assert w.resolve(projects,workspace=str(file))['reason']=='invalid_workspace'
        assert w.resolve(projects,workspace='.')['reason']=='invalid_workspace'
        assert w.resolve(projects,workspace=str(b),project='A')['projectId']=='A'
        assert w.resolve(projects,project=a.name)['reason']=='ambiguous'
        assert w.resolve(projects,project=str(a))['projectId']=='A'
        explicit = w.resolve(projects, project=str(a), workspace=str(b))
        assert explicit['pathSpecified'] and explicit['workspacePath']==str(a)
        assert w.landing('A', explicit)=='confirmed'
        assert w.landing('A', dict(explicit, workspacePath=str(b)))=='mismatch'
        assert w.resolve(projects, project=42, workspace=str(a))['reason']=='invalid_project'
        assert w.resolve(projects,project='cloud')['reason']=='project_not_found'
        assert w.resolve(projects,workspace=str(base/'absent'))['reason']=='invalid_workspace'
        assert w.resolve(projects+[dict(projects[0],id='C')],workspace=str(a))['reason']=='ambiguous'
        assert w.resolve([dict(projects[0],roots=[str(a),str(b)])],workspace=str(a))['reason']=='multiple_roots'
        assert w.resolve([dict(projects[0],roots=[str(a),str(b)])],project=str(b))['reason']=='multiple_roots'
        # A malformed second root must not silently turn into a single-root match.
        records['A']['rootPaths'].append('relative')
        save()
        assert w.route(gui, {'workspacePath':str(a)})['reason']=='multiple_roots'
        assert w.route(gui, {'project':'A'})['projectId']=='A'
        records['A']['rootPaths'].pop()
        save()
        assert w.landing('A',{'projectId':'B'})=='mismatch'
        assert w.landing('A',dict(projectId='A',match='same_folder',workspacePath=str(b)))=='mismatch'
        records['B']['rootPaths'].insert(0,'relative')
        save()
        hidden=gui.sections()['projects'][:1]
        with patch.object(gui,'sections',return_value={'projects':hidden}),patch.object(w,'_setup') as add:
            result = w.route(gui,{'workspacePath':str(b)},create=True)
            assert result['reason']=='add_failed' and '同目录项目已登记' in result['message'],result
            assert not add.called
        records['B']['rootPaths'].pop(0)
        records['legacy']=dict(name='legacy',rootPaths=['relative'])
        save()
        with patch.object(s,'_gui',return_value=gui),patch.object(s,'monitor',f.Monitor()), \
             patch.object(s,'INFLIGHT',{}),ThreadPoolExecutor(6) as pool:
            assert not s.tool_new_chat({'text':'x'})['sent']
            assert s.tool_workspace({'workspacePath':str(extra)})['wouldAdd']
            assert not s.tool_new_chat({'workspacePath':str(extra),'autoAdd':False,'text':'x'})['sent']
            with patch.object(w,'_setup',side_effect=RuntimeError('blocked')):
                assert s.tool_new_chat({'workspacePath':str(extra),'text':'x'})['reason']=='add_failed'
            # A timeout with a newly visible row still needs explicit user
            # confirmation. A stale dialog may be waiting for trust/permissions.
            def late_row(*args, **kwargs):
                records['late']=dict(name='late',rootPaths=[str(extra)])
                save()
                raise RuntimeError('dialog blocked')
            with patch.object(w,'_setup',side_effect=late_row):
                stopped = s.tool_new_chat({'workspacePath':str(extra),'text':'x'})
                assert not stopped['sent'] and stopped['reason']=='add_failed'
                assert [p['id'] for p in stopped['choices']]==['late']
            del records['late']
            save()
            assert gui.created==[]
            def submit(folder,expect,**more):
                return s.tool_new_chat(dict(text=expect,workspacePath=str(folder),wait=False,**more))
            assert submit(a,'B',project='B')['workspace']['match']=='explicit'
            jobs=[pool.submit(submit,*( (a,'A') if i%2 else (b,'B') )) for i in range(20)]
            for i,job in enumerate(jobs):
                row=job.result()
                assert row['projectId']==('A' if i%2 else 'B') and row['workspace']['verification']=='confirmed'
            def add(g,path,name,cancelled,commit):
                assert commit and Path(path).samefile(extra) and name!=a.name, (path,extra,name)
                records['C']=dict(name=name,rootPaths=[path])
                save()
            with patch.object(w,'_setup',side_effect=add) as setup:
                jobs=[pool.submit(submit,extra,'C') for _ in range(4)]
                assert sum(j.result()['workspace'].get('added',False) for j in jobs)==1
                assert setup.call_count==1
        print('Desktop matching: strict folder, same name, remote, partial, hidden, explicit, concurrent creation, failure and readback: PASS')


def live():
    g=s._gui()
    try:
        tid=g.state()['tid']
        projects=w.catalog(g.sections()['projects'])
        for p in projects:
            if len(p['roots'])!=1 or p.get('incompleteRoots'):
                continue
            route=s.tool_workspace({'workspacePath':p['roots'][0]})
            assert route['projectId']==p['id']
            assert g.cdp.js("Boolean("+s.cg.project_button(p['id'],p['label'])+")")
        assert g.state()['tid']==tid
        print('Live read-only mapping and GUI buttons:',len(projects),'projects, unchanged thread: PASS')
    finally:
        g.close()


if __name__=='__main__':
    main()
    if '--live' in sys.argv and '--offline' not in sys.argv:
        live()
