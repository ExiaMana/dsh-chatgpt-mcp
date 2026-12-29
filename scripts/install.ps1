<#
.SYNOPSIS
  Install / update the dsh-chatgpt-mcp files and the chatgpt-codex skill in a DSH profile.
.DESCRIPTION
  Copies the listed MCP files to <DSH_HOME>\extensions\chatgpt-mcp and Skill files to
  <DSH_HOME>\skills\chatgpt-codex, then points the DSH desktop profile at them.
  Existing files are backed up under <DSH_HOME>\backups\chatgpt-mcp-<timestamp>.
  -Preview runs the local tools self-check without installing files or writing the profile.
  -Hotfix requires existing registrations. It never writes or reloads the profile.
#>
[CmdletBinding()]
param(
    [string]$DshHome = $env:DSH_HOME,
    [string]$Extension,
    [string]$Skill,
    [string]$PythonExe,
    [string]$ProfileFile,
    [switch]$Preview,
    [switch]$Hotfix
)
if ($PSVersionTable.PSVersion.Major -lt 7) {
    throw 'PowerShell 7 required. Install with winget install --id Microsoft.PowerShell -e or https://aka.ms/powershell-release then run pwsh -NoProfile -File scripts/install.ps1 -Preview'
}
$ErrorActionPreference = 'Stop'
$repoRoot = Split-Path -Parent $PSScriptRoot
$mcpSource = Join-Path $repoRoot 'mcp'
$skillSource = Join-Path $repoRoot 'skill/chatgpt-codex'
if (-not $DshHome) { $DshHome = Join-Path $HOME '.dsh' }
if (-not (Test-Path -LiteralPath $DshHome -PathType Container)) { throw "找不到 DSH_HOME：$DshHome" }
$DshHome = (Resolve-Path -LiteralPath $DshHome).ProviderPath
if (-not $Extension) { $Extension = Join-Path $DshHome 'extensions/chatgpt-mcp' }
if (-not $Skill) { $Skill = Join-Path $DshHome 'skills/chatgpt-codex' }
# PowerShell's current location may differ from the process working directory.
$Extension = $ExecutionContext.SessionState.Path.GetUnresolvedProviderPathFromPSPath($Extension)
$Skill = $ExecutionContext.SessionState.Path.GetUnresolvedProviderPathFromPSPath($Skill)
if (-not $ProfileFile) { $ProfileFile = Join-Path $DshHome 'profiles/desktop/cordis.patch.yml' }
if (-not (Test-Path -LiteralPath $ProfileFile -PathType Leaf)) { throw "找不到 DSH profile 配置：$ProfileFile" }
$ProfileFile = (Resolve-Path -LiteralPath $ProfileFile).ProviderPath
if (-not $PythonExe) { $PythonExe = Join-Path $DshHome 'dsh-runtimes/dsh-primary-runtime/dependencies/python/python.exe' }
if (-not (Test-Path -LiteralPath $PythonExe -PathType Leaf)) { throw "找不到 Python：$PythonExe（可用 -PythonExe 指定）" }
$PythonExe = (Resolve-Path -LiteralPath $PythonExe).ProviderPath

$mcpFiles = @('server.py','chatgui.py','chat_follow.py','chat_workspace.py',
              'question_bridge.mjs','workspace_bridge.mjs','question_card.js','project_setup.js',
              'bind.py','pwsh7.py','start-chatgpt-debug.ps1','launch-chatgpt.vbs','README.md')
$skillFiles = @('SKILL.md','scripts/appchat.ps1','scripts/chat.ps1','scripts/appchat.cjs')
$targets = [ordered]@{}
foreach ($file in $mcpFiles) { $targets[(Join-Path $Extension $file)] = Join-Path $mcpSource $file }
foreach ($file in $skillFiles) { $targets[(Join-Path $Skill $file)] = Join-Path $skillSource $file }
foreach ($item in $targets.Values) { if (-not (Test-Path -LiteralPath $item -PathType Leaf)) { throw "缺少安装源文件 $item" } }
foreach ($file in $targets.Keys) {
    if ($file -in @($ProfileFile, $PythonExe) -or $file -in $targets.Values) {
        throw "安装目标与配置、解释器或源码冲突：$file"
    }
    if (Test-Path -LiteralPath $file -PathType Container) { throw "目标文件位置为目录：$file" }
    if ($file -match '[\r\n]') { throw '安装路径不能含换行符。' }
}

function ConvertTo-YamlSingleQuoted([string]$Value) {
    return "'" + $Value.Replace("'", "''") + "'"
}

function Test-McpTools([string]$Directory) {
    $override = $env:CHATGUI_PATH
    try {
        $env:CHATGUI_PATH = $null
        $defs = & $PythonExe -B -X utf8 (Join-Path $Directory 'server.py') tools
        if ($LASTEXITCODE -ne 0 -or ($defs | ConvertFrom-Json).name -notcontains 'workspace') {
            throw 'MCP 工具自检失败，请检查 Python 和 websocket-client。'
        }
    } finally {
        $env:CHATGUI_PATH = $override
    }
}

# The editor replaces one physical line per path. Never leave a continuation
# behind or remove a YAML anchor, tag, mapping or alias along with that line.
function Assert-SimplePathValue([int]$Index, [string]$Prefix) {
    $line = $lines[$Index]
    if (-not $line.StartsWith($Prefix, [StringComparison]::Ordinal)) {
        throw 'DSH path key has a custom layout. No changes made.'
    }
    $value = $line.Substring($Prefix.Length).Trim()
    if ($value -cnotmatch '^(?:''(?:[^'']|'''')+''|"(?:[^"\\]|\\.)+"|[^\s''"#&*!|>{}\[\],%@\x60?][^#\r\n]*)$') {
        throw 'Expected a single-line YAML path. No changes made.'
    }
    $indent = $line.Length - $line.TrimStart().Length
    for ($j = $Index + 1; $j -lt $lines.Count; $j++) {
        $next = $lines[$j].TrimStart()
        if (-not $next -or $next.StartsWith('#')) { continue }
        if ($lines[$j].Length - $next.Length -gt $indent) {
            throw 'Multi-line YAML path not supported. No changes made.'
        }
        break
    }
}

$oldText = [IO.File]::ReadAllText($ProfileFile, [Text.UTF8Encoding]::new($false, $true))
$nl = if ($oldText.Contains("`r`n")) { "`r`n" } else { "`n" }
$lines = [Collections.Generic.List[string]]::new([string[]]$oldText.Split([string[]]@($nl), [StringSplitOptions]::None))
# Prefer actual mapping values. Only return the managed IDs, not unrelated profile data.
$yamlModule = Join-Path $DshHome 'profiles/desktop/node_modules/js-yaml'
$useYaml = (Test-Path -LiteralPath $yamlModule) -and (Get-Command node -ErrorAction SilentlyContinue)
if ($useYaml) {
    $inspect = @'
const yaml = require(process.argv[1]), assert = require('node:assert/strict');
const patch = yaml.load(require('node:fs').readFileSync(process.argv[2], 'utf8')) ?? [];
assert.ok(Array.isArray(patch), 'Expected a YAML patch list');
const ids = new Set();
for (const entry of patch.flatMap(x => x.insert ?? [])) {
  if (entry.config?.serverName === 'chatgpt' && entry.id !== 'mcp-chatgpt')
    throw Error('Another client already uses serverName chatgpt');
  if (!['mcp-chatgpt', 'chatgpt-question-bridge', 'chatgpt-workspace-bridge'].includes(entry.id)) continue;
  assert.ok(!ids.has(entry.id), 'Duplicate plugin ' + entry.id);
  ids.add(entry.id);
}
console.log(JSON.stringify({ ids: [...ids] }));
'@
    $json = node -e $inspect $yamlModule $ProfileFile
    if ($LASTEXITCODE -ne 0) { throw 'DSH 配置解析失败或已有冲突注册。' }
    $parsedIds = ($json | ConvertFrom-Json).ids
}
# Keep line positions for comment-preserving edits. Hide comments, quoted text
# and block scalar bodies even when they contain a literal copy of the plugin.
$yamlTokens = [regex]@'
(?:^|(?<=\s))#.*$|(?:^|(?<=[\s,:\[\{]))(?:"(?:[^"\\]|\\.)*(?:"|(?<open>\\?$))|'(?:[^']|'')*(?:'|(?<open>$)))
'@
$quote = ''
$scalarIndent = -1
$present = @{}
$first = $true
$inInsert = $false
$emptyList = -1
for ($i = 0; $i -lt $lines.Count; $i++) {
    $line = $lines[$i]
    if (-not $line.Trim()) { continue }
    $indent = $line.Length - $line.TrimStart().Length
    if ($indent -gt $scalarIndent -and $scalarIndent -ge 0) { continue }
    $scalarIndent = -1
    $continued = $quote
    $code = $quote + $line
    $quote = ''
    $tokens = $yamlTokens.Matches($code)
    for ($j = $tokens.Count - 1; $j -ge 0; $j--) {
        $token = $tokens[$j]
        $value = $token.Value
        if ($value.StartsWith('#')) { $value = '' }
        elseif ($token.Groups['open'].Success) { $quote = $value.Substring(0,1); $value = '~' }
        elseif ($value -cmatch '^[''"]([\w-]+)[''"]$') { $value = $Matches[1] }
        else { $value = '~' }
        $code = $code.Remove($token.Index, $token.Length).Insert($token.Index, $value)
    }
    if ($continued -or -not $code.Trim()) { continue }
    if ($code -match '(?:^ *- +|:\s+)[|>][1-9+-]{0,2}\s*$') {
        $scalarIndent = if ($code -match '^( *- +)\S.*:') { $Matches[1].Length } else { $indent }
    }
    if ($line -match '^---\s*(?:#.*)?$' -and $first) { continue }
    if ($emptyList -ge 0 -or $line -match '^(?:---|\.\.\.)(?:\s|$)') { throw 'DSH 配置包含多个文档或列表已结束，不能安全追加。' }
    if ($first) {
        if ($line -match '^\[\s*\]\s*(?:#.*)?$') { $emptyList = $i }
        elseif ($line -notmatch '^-\s') { throw 'DSH patch 应为顶层 YAML 列表。' }
        $first = $false
    }
    if ($code -match '^(?:\S|  \S)') { $inInsert = $code -cmatch '^(?:- |  )insert:\s*$' }
    if ($code -cmatch '(?:^\s*(?:-\s+)?|[,{]\s*)id\s*:\s*(mcp-chatgpt|chatgpt-question-bridge|chatgpt-workspace-bridge)\s*(?:[,}]|$)') {
        $id = $Matches[1]
        if ($useYaml -and $id -cnotin $parsedIds) { continue }
        if (-not $inInsert -or $present.ContainsKey($id) -or $line -cne "    - id: $id") { throw "DSH 配置中的 $id 重复或结构自定义，未修改。" }
        $present[$id] = $i
    }
    if (-not $useYaml -and $code -cmatch '(?:^\s*(?:-\s+)?|[,{]\s*)serverName\s*:\s*chatgpt\s*(?:[,}]|$)' -and
        (-not $present.ContainsKey('mcp-chatgpt') -or $i -ne $present['mcp-chatgpt'] + 3)) { throw '已有其他配置使用 serverName chatgpt，未修改。' }
}
if ($quote) { throw 'DSH 配置中的字符串未闭合。' }
if ($useYaml -and $present.Count -ne $parsedIds.Count) { throw 'DSH 插件使用自定义布局，未修改。' }
if ($emptyList -ge 0) { $lines[$emptyList] = $lines[$emptyList] -replace '^\[\s*\]\s*', '' }
if (-not $present.ContainsKey('mcp-chatgpt')) {
    # First install: append a complete insert block to the profile patch (top-level YAML sequence).
    if ($lines.Count -gt 0 -and $lines[$lines.Count-1] -ne '') { $lines.Add('') }
    $lines.Add('- insert:')
    $idx = $lines.Count
    $lines.Add('    - id: mcp-chatgpt')
    $lines.Add('      name: "@deepseek-ai/dsh-mcp-client"')
    $lines.Add('      config:')
    $lines.Add('        serverName: chatgpt')
    $lines.Add('        transport: stdio')
    $lines.Add('        command: ' + (ConvertTo-YamlSingleQuoted $PythonExe))
    $lines.Add('        args:')
    $lines.Add('          - ' + (ConvertTo-YamlSingleQuoted (Join-Path $Extension 'server.py')))
    $lines.Add('        cwd: ' + (ConvertTo-YamlSingleQuoted $Extension))
    $lines.Add('        toolCallTimeoutMs: 1200000')
    $lines.Add('        failOnStartupError: false')
} else {
    $idx = $present['mcp-chatgpt']
    if ($idx+8 -ge $lines.Count -or
        $lines[$idx+1] -cnotmatch '^      name: (["''])@deepseek-ai/dsh-mcp-client\1\s*$' -or
        $lines[$idx+2] -cne '      config:' -or
        $lines[$idx+3] -cne '        serverName: chatgpt' -or
        $lines[$idx+4] -cne '        transport: stdio' -or
        $lines[$idx+5] -notmatch '^        command:' -or
        $lines[$idx+6] -cne '        args:' -or
        $lines[$idx+7] -notmatch '^          - .*server\.py[''"]?$' -or
        $lines[$idx+8] -notmatch '^        cwd:') {
        throw 'ChatGPT MCP 配置采用了自定义结构，已停止以保留原配置（请手动核对 mcp-chatgpt 块）。'
    }
    Assert-SimplePathValue ($idx+5) '        command: '
    Assert-SimplePathValue ($idx+7) '          - '
    Assert-SimplePathValue ($idx+8) '        cwd: '
    $lines[$idx+5] = '        command: ' + (ConvertTo-YamlSingleQuoted $PythonExe)
    $lines[$idx+7] = '          - ' + (ConvertTo-YamlSingleQuoted (Join-Path $Extension 'server.py'))
    $lines[$idx+8] = '        cwd: ' + (ConvertTo-YamlSingleQuoted $Extension)
    if ($idx+9 -lt $lines.Count -and $lines[$idx+9] -match '^        toolCallTimeoutMs:\s+(\d+)' -and [long]$Matches[1] -le 900000) {
        Write-Warning '保留已有 toolCallTimeoutMs。同步等待可能超出客户端时限，长任务请用 wait=false 和 follow。'
    }
}
$missing = [Collections.Generic.List[string]]::new()
foreach ($kind in @('question','workspace')) {
    $plugin = "chatgpt-$kind-bridge"
    $url = [Uri]::new((Join-Path $Extension "$($kind)_bridge.mjs"), [UriKind]::Absolute).AbsoluteUri
    $ref = '      name: ' + (ConvertTo-YamlSingleQuoted $url)
    if (-not $present.ContainsKey($plugin)) {
        $missing.Add("    - id: $plugin")
        $missing.Add($ref)
    } else {
        $i = $present[$plugin]
        if ($i+1 -ge $lines.Count -or $lines[$i+1] -notmatch '^      name: ') { throw 'DSH 回调配置有冲突。' }
        Assert-SimplePathValue ($i+1) '      name: '
        $lines[$i+1] = $ref
    }
}
$lines.InsertRange($idx, $missing)
$updated = $lines -join $nl
if ($oldText.EndsWith($nl) -and -not $updated.EndsWith($nl)) { $updated += $nl }
if ($Hotfix) {
    # With a parser, validate the ORIGINAL paths below, even when quoting differs.
    # With no parser only accept byte-for-byte unchanged scalar lines.
    if ($present.Count -ne 3 -or (-not $useYaml -and -not $oldText.Equals($updated)) -or
        -not [IO.File]::Exists((Join-Path $Extension 'server.py')) -or
        -not [IO.File]::Exists((Join-Path $Skill 'SKILL.md'))) {
        throw 'Hotfix requires an existing installation with matching registration. No profile edits allowed.'
    }
    $updated = $oldText
    Write-Output 'Hotfix: files only. Profile and running services will not be reloaded.'
}

$workspaceUrl = [Uri]::new((Join-Path $Extension 'workspace_bridge.mjs'), [UriKind]::Absolute).AbsoluteUri
$questionUrl = [Uri]::new((Join-Path $Extension 'question_bridge.mjs'), [UriKind]::Absolute).AbsoluteUri
if ($useYaml) {
$check = @'
const fs = require('node:fs'), yaml = require(process.argv[1]), assert = require('node:assert/strict');
const config = yaml.load(fs.readFileSync(0, 'utf8'));
const entries = config.flatMap(x => x.insert ?? []);
assert.equal(entries.filter(e => e.config?.serverName === 'chatgpt').length, 1);
for (const id of ['mcp-chatgpt','chatgpt-workspace-bridge','chatgpt-question-bridge']) {
  assert.equal(entries.filter(e => e.id === id).length, 1, id + ' must exist exactly once');
}
const client = entries.find(e => e.id === 'mcp-chatgpt');
assert.equal(client.name, '@deepseek-ai/dsh-mcp-client');
const c = client.config;
assert.equal(c.serverName, 'chatgpt');
assert.equal(c.transport, 'stdio');
assert.equal(c.cwd, process.argv[2]);
assert.deepEqual(c.args, [process.argv[3]]);
assert.equal(c.command, process.argv[4]);
assert.equal(entries.find(e => e.id === 'chatgpt-workspace-bridge').name, process.argv[5]);
assert.equal(entries.find(e => e.id === 'chatgpt-question-bridge').name, process.argv[6]);
assert.equal(yaml.load(fs.readFileSync(process.argv[7], 'utf8').split('---')[1]).name, 'chatgpt-codex');
'@
$updated | node -e $check $yamlModule $Extension (Join-Path $Extension 'server.py') $PythonExe $workspaceUrl $questionUrl (Join-Path $skillSource 'SKILL.md')
if ($LASTEXITCODE -ne 0) { throw 'DSH 配置或 Skill 校验失败。' }
} else {
    Write-Warning '找不到 DSH profile 的 js-yaml 或 node，改用结构检查；若 DSH 加载配置报错，请先修复 YAML。'
    $front = [IO.File]::ReadAllText((Join-Path $skillSource 'SKILL.md')) -split '(?m)^---\s*$', 3
    if ($front.Count -ne 3 -or $front[0].Trim() -or $front[1] -cnotmatch '(?m)^name:\s+chatgpt-codex\s*$') {
        throw 'SKILL.md 的 name 校验失败。'
    }
}
Test-McpTools $mcpSource
Write-Output "MCP $Extension"
Write-Output "Skill $Skill"
Write-Output "DSH $ProfileFile"
if ($Preview) { Write-Output '预览通过，未写入文件。'; return }

$stamp = (Get-Date -Format 'yyyyMMdd-HHmmss-fff') + '-' + [IO.Path]::GetRandomFileName()
$backup = Join-Path $DshHome "backups/chatgpt-mcp-$stamp"
New-Item -ItemType Directory -Path $backup | Out-Null
Copy-Item -LiteralPath $ProfileFile -Destination (Join-Path $backup 'cordis.patch.yml')
$backupPaths = @{}
$bi = 0
foreach ($file in $targets.Keys) {
    $rel = [IO.Path]::GetRelativePath($DshHome, $file)
    if ([IO.Path]::IsPathRooted($rel) -or $rel.StartsWith('..')) {
        # -Extension / -Skill can live outside DSH_HOME; never let that escape the backup dir.
        $backupPaths[$file] = Join-Path $backup ("external/$bi-" + [IO.Path]::GetFileName($file))
    } else {
        $backupPaths[$file] = Join-Path $backup $rel
    }
    $bi++
}
foreach ($file in $targets.Keys) {
    if (Test-Path -LiteralPath $file -PathType Leaf) {
        $dest = $backupPaths[$file]
        $dir = Split-Path -Parent $dest
        if (-not (Test-Path -LiteralPath $dir)) { New-Item -ItemType Directory -Force -Path $dir | Out-Null }
        Copy-Item -LiteralPath $file -Destination $dest
    }
}
Write-Output "backup=$backup"
$changed = @{}
$temp = $null
try {
    foreach ($file in $targets.Keys) {
        $source = $targets[$file]
        $hash = (Get-FileHash -LiteralPath $source).Hash
        $saved = $backupPaths[$file]
        $existed = [IO.File]::Exists($saved)
        if ($existed) {
            $oldHash = (Get-FileHash -LiteralPath $saved).Hash
            if ((Get-FileHash -LiteralPath $file).Hash -ne $oldHash) {
                throw "安装期间目标文件已变化：$file"
            }
            if ($oldHash -eq $hash) { continue }
        }
        $parent = Split-Path -Parent $file
        if (-not (Test-Path -LiteralPath $parent)) { New-Item -ItemType Directory -Force -Path $parent | Out-Null }
        $temp = "$file.$stamp.tmp"
        Copy-Item -LiteralPath $source -Destination $temp
        if ((Get-FileHash -LiteralPath $temp).Hash -ne $hash) { throw "文件校验失败 $file" }
        if ($existed -and (Get-FileHash -LiteralPath $file).Hash -ne $oldHash) {
            throw "替换前发现目标文件已变化：$file"
        }
        [IO.File]::Move($temp, $file, $existed)
        $temp = $null
        $changed[$file] = $hash
    }
    Test-McpTools $Extension
    if (-not $oldText.Equals([IO.File]::ReadAllText($ProfileFile))) { throw '安装期间 DSH 配置已变化，请重新运行。' }
    if (-not $Hotfix -and -not $updated.Equals($oldText)) {
        $temp = "$ProfileFile.$stamp.tmp"
        [IO.File]::WriteAllText($temp, $updated, [Text.UTF8Encoding]::new($false))
        [IO.File]::Move($temp, $ProfileFile, $true)
        $temp = $null
    }
} catch {
    foreach ($file in $changed.Keys) {
        try {
            if ((Get-FileHash -LiteralPath $file).Hash -ne $changed[$file]) {
                Write-Warning "回滚时发现外部修改，已保留 $file。备份：$backup"
                continue
            }
            $saved = $backupPaths[$file]
            if ([IO.File]::Exists($saved)) { Copy-Item -LiteralPath $saved -Destination $file -Force }
            else { Remove-Item -LiteralPath $file -Force }
        } catch { Write-Warning "无法回滚 $file，请检查备份 $backup。$_" }
    }
    throw
} finally {
    if ($temp -and [IO.File]::Exists($temp)) { Remove-Item -LiteralPath $temp -Force }
}
Write-Output "更新完成：$($changed.Count) 个文件，备份在 $backup"
Write-Output '已加载的 MCP 和插件仍可能使用旧代码。现有任务可继续运行，待宿主自然重载后用 mcp__chatgpt__status 核对调度器版本和桥接状态。'
