"""Exercise the real PowerShell 7 host, but never a desktop or real CLI."""
import os
from pathlib import Path
import shutil
import subprocess
import sys
from tempfile import TemporaryDirectory
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
MCP = ROOT / 'mcp'
SKILL = ROOT / 'skill/chatgpt-codex'
sys.path.insert(0, str(MCP))
import pwsh7
import chatgui


def verify():
    shell = pwsh7.find_pwsh()
    assert Path(shell).is_absolute() and Path(shell).stem.lower() == 'pwsh'
    # An absent shell, a legacy executable or pwsh 6 must not reach any script.
    for candidates in [[], [Path(shell).with_name("powershell.exe")], [Path(shell)]]:
        with patch.object(pwsh7, 'candidates', return_value=candidates), \
                patch.object(subprocess, 'run', return_value=subprocess.CompletedProcess([], 0, b'6')) as run:
            try:
                pwsh7.main(['--launch'])
            except RuntimeError as e:
                assert 'PowerShell 7' in str(e) and 'winget install' in str(e)
            else:
                raise AssertionError('Legacy shell accepted')
            assert all('-Command' in call.args[0] and call.args[0][0] == shell for call in run.call_args_list)
    with patch.object(pwsh7, 'find_pwsh', return_value=shell), \
            patch.object(subprocess, 'run', return_value=subprocess.CompletedProcess([], 0, '', '')) as run, \
            patch.object(chatgui, 'cdp_alive', return_value=True):
        pwsh7.main(['--launch'])
        pwsh7.main(['--install', '-Preview'])
        chatgui.relaunch_with_debug()
        commands = [c.args[0] for c in run.call_args_list]
        assert all(cmd[0] == shell and '-File' in cmd for cmd in commands)
        assert '-Restart' not in commands[0] and '-Preview' in commands[1] and '-Restart' in commands[2]
    print('Verified pwsh discovery, version, missing-shell notice and launcher selection: PASS')

    def invoke(*args, env=None, success=True):
        result = subprocess.run([shell, '-NoProfile', '-NonInteractive', *args], env=env,
                                cwd=ROOT, text=True, encoding='utf8', errors='replace',
                                capture_output=True, timeout=30)
        assert (result.returncode == 0) == success, result.stdout + result.stderr
        return result.stdout + result.stderr

    # Parse all scripts. Evaluate only the guard and the pure JSON filter.
    invoke('-Command', r"""
$ErrorActionPreference = 'Stop'
if ($PSVersionTable.PSVersion.Major -lt 7) { throw 'Unexpected host' }
foreach ($file in Get-ChildItem mcp, scripts, skill -Recurse -File -Filter '*.ps1') {
    $errors = $null
    $ast = [System.Management.Automation.Language.Parser]::ParseFile($file.FullName, [ref]$null, [ref]$errors)
    if ($errors) { throw ($errors | Out-String) }
    $first = $ast.EndBlock.Statements[0].Extent.Text
    if (-not $first.StartsWith('if ($PSVersionTable.PSVersion.Major -lt 7)')) { throw $file.Name }
    try {
        & ([scriptblock]::Create($first.Replace('$PSVersionTable.PSVersion.Major','5')))
        throw 'Legacy guard missing'
    } catch { if ($_.Exception.Message -notmatch 'PowerShell 7.*winget.*pwsh') { throw } }
    if ($file.Name -eq 'start-chatgpt-debug.ps1') {
        $filter = $ast.EndBlock.Statements | Where-Object Name -eq 'Test-DesktopTargets'
        . ([scriptblock]::Create($filter.Extent.Text))
    }
}
$page = '{"type":"page","id":"mock","url":"app://-/index.html","webSocketDebuggerUrl":"ws://localhost:9222/devtools/page/mock"}'
$worker = '{"type":"worker","id":"other"}'
if (-not (Test-DesktopTargets "[$page,$worker]" 9222)) { throw 'multi target' }
if (-not (Test-DesktopTargets "[$page]" 9222)) { throw 'single target' }
foreach ($bad in @("[$page,$page]", "[$worker]", '[]', $page, "[$page]".Replace('9222','9223'))) {
    if (Test-DesktopTargets $bad 9222) { throw 'unsafe target' }
}
""")
    print('PowerShell parser, simulated pre-7 guard, mixed, ambiguous and foreign targets: PASS')

    with TemporaryDirectory(dir=ROOT/'tests') as work:
        folder = Path(work)
        shortcut = (MCP/'launch-chatgpt.vbs').read_text(encoding='ascii')
        assert 'powershell.exe' not in shortcut.lower() and 'pwsh7.py' in shortcut
        if os.name == 'nt' and shutil.which('cscript.exe'):
            # Copy to the fixture directory. The sibling helper is a harmless stub.
            stub = folder/'pwsh7.py'
            stub.write_text('import sys\nfrom pathlib import Path\nassert sys.argv[1:] == ["--launch"]\n'
                            'Path(__file__).with_suffix(".ok").touch()\n', encoding='utf8')
            vbs = folder/'shortcut.vbs'
            vbs.write_text(shortcut, encoding='ascii')
            subprocess.run(['cscript.exe', '//B', '//NoLogo', str(vbs)], check=True, timeout=15,
                           env=dict(os.environ, CHATGPT_PYTHON=sys.executable))
            assert stub.with_suffix('.ok').exists()
        scripts = SKILL/'scripts'
        cli = folder/'stub.ps1'
        cli.write_text("""$idx = [array]::IndexOf($args, '-o')
if ($idx -lt 0 -or $args[-2] -ne '--') { exit 1 }
Set-Content -LiteralPath $args[$idx+1] -Value $args[-1] -NoNewline
Write-Output '{"thread_id":"fake"}'
exit 0
""", encoding='utf8')
        env = dict(os.environ, CODEX_CLI_PATH=str(cli))
        def run_exec(*args, success=True):
            return invoke('-File', str(scripts/'chat.ps1'), '-Cwd', work, *args, env=env, success=success)
        run_exec('-Thread', '', 'test', success=False)
        run_exec('-Sol', '-Effort', 'none', 'test', success=False)
        run_exec('-Effort', 'minimal', 'test', success=False)
        assert not (folder/'.codex-chat').exists()
        run_exec('-New', '-Sol', '--', '-New')
        assert (folder/'.codex-chat/last.txt').read_text() == '-New'
        run_exec('--', '  text  ')
        assert (folder/'.codex-chat/last.txt').read_text() == '  text  '
        wrapper = folder/'appchat.ps1'
        shutil.copyfile(scripts/'appchat.ps1', wrapper)
        mock = folder/'appchat.cjs'
        mock.write_text("""const a = process.argv;
if (a[a.indexOf('--timeout')+1] !== '900000') process.exit(2);
console.error(JSON.stringify({threadId:'mock'}));
if (a[a.indexOf('--text')+1] === 'good') console.log('answer');
""", encoding='utf8')
        invoke('-File',str(wrapper),'-Cwd',work,'-Text','empty',success=False)
        assert not (folder/'.codex-chat-app/thread.txt').exists()
        assert 'answer' in invoke('-File',str(wrapper),'-Cwd',work,'-Text','good')
        assert (folder/'.codex-chat-app/thread.txt').read_text() == 'mock'
    print('Shortcut, exec and app-server wrappers with isolated fake programs: PASS')


if __name__ == '__main__':
    verify()
