"""Exercise a fresh, isolated stdio handshake without a tools/call or CDP."""
import json
import os
from pathlib import Path
import subprocess
import sys


def verify(mcp, skill):
    messages = [dict(jsonrpc='2.0', id=i, method=name, params={})
                for i, name in enumerate(('initialize', 'ping', 'tools/list'), start=1)]
    env = dict(os.environ, CHATGPT_CDP_PORT='0', PYTHONDONTWRITEBYTECODE='1')
    env.pop('CHATGUI_PATH', None)
    result = subprocess.run([sys.executable, '-B', '-X', 'utf8', str(mcp / 'server.py')],
                            input=''.join(json.dumps(m)+'\n' for m in messages),
                            capture_output=True, encoding='utf8', env=env, check=True, timeout=20)
    init, ping, listing = [json.loads(line) for line in result.stdout.splitlines()]
    assert [x['id'] for x in (init, ping, listing)] == [1,2,3] and ping['result'] == {}
    info = init['result']['serverInfo']
    assert info['name'] == 'chatgpt' and info['version'] == '0.8.5'
    names = [t['name'] for t in listing['result']['tools']]
    assert len(names) == 20 and set(names) == set(
        'workspace question answer efforts follow status list new_chat send draft hint iterate '
        'wait stop branch approve reply transcript open set'.split())
    doc = (skill / 'SKILL.md').read_text(encoding='utf-8-sig')
    assert doc.startswith('---\nname: chatgpt-codex\n')
    for rule in (info['version'], '只剥离路由前缀', '不得代替 ChatGPT 执行任务', '每一轮都要汇报',
                 '禁止为清空输入框按 Tab', '只处理本次委派线程的提问', '必须用原文引用块',
                 '明确要求润色或代拟提示词时才可改写', 'DSH 只读摘要', '只转原文时省略摘要',
                 '必须在原文引用块外', '会话标题、模型和推理强度', '多会话或多轮回复逐条标注',
                 'displayTitle', '单行最多 32 个字符', '标题待生成', '禁止把首条消息或其截断片段当标题',
                 '该回复的 `turnModel` 和 `turnEffort`', '同时匹配 `tid` 和 `turnId`', '逐项标为“未确认”',
                 '默认一对一绑定', '--allow-shared', '非核心产物不外发', 'dsh_im_return_file',
                 '20,971,520', '注册成功不代表已送达',
                 '两个绑定指向同一个线程', 'retarget --why', '最高档', '持续跟进', 'PowerShell 7'):
        assert rule in doc, rule
    print('Isolated stdio initialize, ping, all 20 tools and Skill safeguards: PASS', info['version'])


if __name__ == '__main__':
    root = Path(__file__).resolve().parents[1]
    verify(root / 'mcp', root / 'skill/chatgpt-codex')
