"""Second review. No network, Desktop processes or OS clicks."""
from pathlib import Path
from unittest.mock import Mock, patch
import json
import os
import subprocess
import sys
import unittest
import tempfile
from uuid import UUID

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'mcp'))
import server as s
import bind

cg = s.cg
TID = str(UUID(int=3))


class Safety(unittest.TestCase):
    def test_cancel_while_acquiring(self):
        mutex = object.__new__(s.follow.DesktopMutex)
        mutex.handle = 1
        mutex.api = Mock()
        mutex.api.WaitForSingleObject.return_value = 0
        cancelled = Mock(side_effect=[False, True])
        with self.assertRaises(RuntimeError):
            mutex.acquire(cancelled)
        mutex.api.ReleaseMutex.assert_called_once_with(mutex.handle)

    def test_delayed_shell(self):
        url = 'app://-/index.html'
        page = dict(id='mock', url=url)
        loading = dict(url=url, app=False)
        ready = dict(url=url, app=True)
        with patch.object(cg, '_discover', return_value=page), \
             patch.object(cg.websocket, 'create_connection') as ws, \
             patch.object(cg.CDP, 'call'), patch.object(cg.CDP, 'js') as read, \
             patch.object(cg.time, 'sleep') as sleep:
            read.side_effect = [loading, loading, ready]
            client = cg.CDP()
            self.assertEqual(read.call_count, 3)
            self.assertEqual(sleep.call_count, 2)
            client.close()
            ws.return_value.close.assert_called_once()
            read.side_effect = None
            read.return_value = dict(url='https://example.invalid', app=True)
            sleep.reset_mock()
            with self.assertRaises(RuntimeError):
                cg.CDP()
            sleep.assert_not_called()
            read.return_value = loading
            read.reset_mock()
            with patch.object(cg.time, 'monotonic', side_effect=range(0,100,2)):
                with self.assertRaises(RuntimeError):
                    cg.CDP(timeout=5)
            self.assertGreaterEqual(read.call_count, 1)
            self.assertLessEqual(read.call_count, 4)
            self.assertEqual(ws.return_value.close.call_count, 3)

    def test_fast_reply_without_key(self):
        gui = object.__new__(cg.ChatGUI)
        before = dict(tid=TID, reply='old', draft='', turns=1, turnKey=None, stop=False)
        def poll(**fields):
            gui.state = Mock(return_value=dict(before, **fields))
            with patch.object(cg.time,'sleep'), patch.object(cg.time,'monotonic',side_effect=range(20)):
                return gui._await_start(before, timeout=.01, poll=.001)['_started']
        self.assertTrue(poll(reply='new'))
        self.assertTrue(poll(reply='old', turns=2))
        self.assertFalse(poll(reply=''))
        self.assertFalse(poll(reply='new',draft='still here'))
        self.assertFalse(poll(reply='new',tid='other',stop=True))
        self.assertFalse(poll(turns=0))

    @unittest.skipUnless(os.name == 'nt', 'Windows only')
    def test_windows_mutex(self):
        # Non-numeric test key can never collide with a real CDP port.
        key = f'offline-test-{os.getpid()}'
        mutex = s.follow.DesktopMutex(key)
        mutex.acquire(lambda: False)
        try:
            child = """import chat_follow, sys
m = chat_follow.DesktopMutex(sys.argv[1])
assert m.api.WaitForSingleObject(m.handle, 40) == 0x102
"""
            subprocess.run([sys.executable, '-B', '-c', child, key],
                           cwd=Path(s.__file__).parent, check=True, timeout=10)
        finally:
            mutex.release()

    def test_binding_collision(self):
        with tempfile.TemporaryDirectory(dir=Path(__file__).parent) as folder, patch.object(bind, 'BIND_DIR', folder):
            bind._write('a/b', TID, 'mock', None, None, create=True)
            with self.assertRaises(FileExistsError):
                bind._write('a/b', 'other', 'other', None, None, create=True)
            with self.assertRaises(SystemExit):
                bind._read('a-b')
            self.assertEqual(bind._read('a/b')[1]['thread_id'], TID)
            self.assertEqual(len(list(Path(folder).iterdir())), 1)

    def test_shared_lock(self):
        queue = s.follow.WindowQueue()
        queue.mutex = Mock()
        with queue, queue:
            queue.mutex.acquire.assert_called_once()
            queue.mutex.release.assert_not_called()
        queue.mutex.release.assert_called_once()
        queue.mutex.acquire.side_effect = RuntimeError("cancel")
        with self.assertRaises(RuntimeError), queue:
            self.fail("must not run")
        self.assertFalse(queue.stats()["busy"])
        queue.mutex.release.assert_called_once()

    def test_target(self):
        page = dict(type='page', url='app://-/index.html?mode=desktop', id='mock',
                    webSocketDebuggerUrl='ws://localhost:9222/devtools/page/mock')
        other = dict(page, url='https://example.invalid/index.html')
        self.assertEqual(cg._desktop_target([other, page], 9222), page)
        for changes in [dict(type='worker'), dict(url='file:///other/index.html'),
                        dict(url='app://-/popup.html?index.html'),
                        dict(url='app://other/index.html'), dict(url='about:blank'),
                        *(dict(webSocketDebuggerUrl=f'ws://{host}/devtools/page/mock') for host in
                          ['localhost:9000', 'localhost:9222@example.invalid', 'example.invalid:9222']),
                        dict(id='other')]:
            with self.assertRaises(RuntimeError):
                cg._desktop_target([other, dict(page, **changes)], 9222)
        with self.assertRaises(RuntimeError):
            cg._desktop_target([page, page], 9222)
        with patch.object(cg, '_discover', return_value=page), \
             patch.object(cg.websocket, 'create_connection') as ws, \
             patch.object(cg.CDP, 'call'), patch.object(cg.CDP, 'js', return_value={'app':False}):
            with self.assertRaises(RuntimeError):
                cg.CDP()
            ws.return_value.close.assert_called_once()
        with patch.object(cg, '_discover', side_effect=RuntimeError), patch.object(cg, 'relaunch_with_debug') as restart:
            with self.assertRaises(RuntimeError):
                cg.connect(auto_restart=True)
            restart.assert_not_called()

    def test_approval(self):
        classify = cg.ChatGUI._classify_button
        for name in ["Don't allow", "Don’t approve", "Do not allow", "不允许", "不同意", "取消", "拒绝 Esc"]:
            self.assertEqual(classify("", name), "decline")
        for name in ["Not allowed", "Never allow", "Allow for session", "Yes, and don't ask again",
                     "不再询问并允许", "以后总是允许", "Allow all", "Approve options", "approval"]:
            self.assertIsNone(classify("", name))
        for name in ["允许一次 ⏎", "允许", "批准", "Allow once", "Approve", "Yes, proceed", "Confirm"]:
            self.assertEqual(classify(name, name), "approve")
        self.assertIsNone(classify("Allow", "Don't allow"))
        gui = object.__new__(cg.ChatGUI)
        gui.approval_snapshot = Mock(return_value={'tid': TID, 'prompt': dict(
            promptId='p', truncated=True, text='partial', buttons=[{'kind':'approve'}])})
        self.assertFalse(gui.approval_act('approve', tid=TID, prompt_id='p')['acted'])
        gui.approval_snapshot.assert_called_once_with()

    def test_invalid_input(self):
        s._validate('send', {'text':'mock'})
        for blank in ['', '   ', None]:
            with self.assertRaisesRegex(ValueError, 'thread'):
                s._validate('send', {'text':'mock', 'thread':blank})
        with patch.object(s, '_gui') as gui, patch.object(s, 'log'):
            for tool, args in [('send', dict(force='false', text='x')), ('send', dict(thread='', text='x')),
                               ('new_chat', {'autoAdd':1}), ('approve', {'inspect':'false'}),
                               ('wait', dict(timeout=float('inf'))), ('branch', dict(turn=1.5)),
                               ('answer', dict(thread=TID, questionId='q_'+'b'*32, selected=['a','a'])),
                               ('answer', dict(thread=TID, questionId='q_x', selected=['a']))]:
                response = s.handle(dict(id=1, method='tools/call', params=dict(name=tool, arguments=args)))
                self.assertTrue(response['result']['isError'], tool)
            gui.assert_not_called()
        s._validate('workspace', {'workspacePath':''})
        self.assertEqual(set(s.DISPATCH), {t['name'] for t in s.TOOLS})

    def test_draft(self):
        text = 'same prefix ' * 20 + '\n  end'
        gui = object.__new__(cg.ChatGUI)
        gui.cdp = Mock()
        gui.cdp.json.return_value = {'x':1,'y':2}
        gui.state = Mock(return_value=dict(tid=TID, draft='', stop=False))
        gui.scroll_bottom = Mock()
        gui._await_start = Mock(return_value={'tid':TID, '_started':True})
        def run(*values):
            gui.cdp.reset_mock()
            gui.draft = Mock(side_effect=[dict(real=t,focused=True) for t in values])
            return gui.send_to(None, text, wait=False)
        with patch.object(cg.time, 'sleep'):
            for values in [('other draft',), ('', *([text[:-1]]*4)), ('', text, text+'!'),
                           ('', text, text.replace('  end',' end'))]:
                with self.assertRaises(RuntimeError):
                    run(*values)
                self.assertFalse(any(call.args[0]=='Enter' for call in gui.cdp.key.call_args_list))
                self.assertLessEqual(gui.cdp.type_text.call_count, 1)
            self.assertTrue(run('', text.replace('\n','\r\n'), text, '')['sent'])
            self.assertEqual(gui.cdp.key.call_args_list[-1].args[0], 'Enter')

    def test_no_id_fallback(self):
        gui = object.__new__(cg.ChatGUI)
        gui.sections = lambda: {'threads':[dict(visible=True, id='remote:'+TID, title=TID)]}
        with self.assertRaises(RuntimeError):
            gui.find_thread_strict(TID)

    def test_workspace_before_send(self):
        gui = Mock()
        gui.state.return_value = gui.new_chat.return_value = dict(tid='draft', draftChat=True, fresh=True)
        route = dict(matched=True, project='mock', projectId='p', roots=['first'], match='explicit')
        with patch.object(s, '_gui', return_value=gui), patch.object(
                s.workspace, 'route', side_effect=[route,dict(route, roots=['second'])]):
            with self.assertRaises(RuntimeError):
                s.tool_new_chat(dict(text='test', project='p'))
            gui.send.assert_not_called()

    def test_renderer(self):
        gui = object.__new__(cg.ChatGUI)
        gui.cdp = Mock()
        gui.click_point(30, 30, tid='mock', turn_key='turn')
        scripts = dict(new=cg.JS_NEW_CHAT, state=cg.JS_STATE, draft=cg.JS_DRAFT,
                       more=gui.cdp.js.call_args.args[0],
                       hover=cg.JS_BRANCH_HOVER.replace('TURN_INDEX','-1'), branch=cg.JS_BRANCH_CLICK,
                       stop=cg.JS_CLICK_STOP, project=cg.project_button('p','mock'))
        subprocess.run(['node', str(Path(__file__).with_name('verify_desktop.mjs'))],
                       input=json.dumps(scripts).encode(), check=True)


if __name__ == '__main__':
    unittest.main(argv=[sys.argv[0]], verbosity=2)
