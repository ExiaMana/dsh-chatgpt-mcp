<#
chat.ps1 - 用本机 ChatGPT 桌面版自带的 Codex CLI 开会话 + 连续多轮对话

  .\chat.ps1 "你好"                首次自动建会话，之后自动续聊
  .\chat.ps1 -New "你好"           强制新会话
  .\chat.ps1 -Sol "..."            换 gpt-6.1-sol（贵）
  .\chat.ps1 -Model <slug> -Effort none|low|medium|high|xhigh|max "..."
  .\chat.ps1 -Thread <id> "..."    指定会话
  .\chat.ps1 -State <dir> "..."    会话状态目录（默认 .\.codex-chat）
  .\chat.ps1 -Cwd <dir> "..."      指定本次工作目录，默认使用调用目录
  .\chat.ps1 -Raw "..."            额外打印 turn.completed / error 事件
  .\chat.ps1 -Sandbox workspace-write "..."   新会话允许它改文件（默认 read-only）

按当前环境的权限策略运行。
#>
$ErrorActionPreference = 'Stop'

function Resolve-Codex {
    if ($env:CODEX_CLI_PATH -and (Test-Path $env:CODEX_CLI_PATH)) { return $env:CODEX_CLI_PATH }
    $cmd = Get-Command codex -ErrorAction SilentlyContinue
    if ($cmd) { return $cmd.Source }
    $cands = @()
    try {
        # 桌面版升级时会先建一个残缺的 <hash> 目录（只有几 MB，没有 codex.exe），
        # 所以按"文件真实存在 + 体积最大"挑，而不是按目录名/时间挑。
        $cands += Get-ChildItem (Join-Path $env:LOCALAPPDATA 'OpenAI\Codex\bin') -Directory -ErrorAction Stop |
            ForEach-Object { Join-Path $_.FullName 'codex.exe' } |
            Where-Object { Test-Path $_ } |
            Sort-Object { (Get-Item $_).Length } -Descending
    } catch { }
    try {
        $cands += Get-ChildItem (Join-Path $env:ProgramFiles 'WindowsApps') -Directory -Filter 'OpenAI.Codex_*' -ErrorAction Stop |
            ForEach-Object { Join-Path $_.FullName 'app\resources\codex.exe' }
    } catch { }
    $hit = $cands | Where-Object { Test-Path $_ } | Select-Object -First 1
    if ($hit) { return $hit }
    throw 'codex.exe 未找到：请设置 $env:CODEX_CLI_PATH 指向 codex.exe'
}

$Model   = 'gpt-6.1-terra'
$Effort  = 'none'
$Sandbox = 'read-only'
$New     = $false
$Raw     = $false
$Thread  = $null
$State   = $null
$Cwd     = (Get-Location).ProviderPath
$parts   = @()

$i = 0
while ($i -lt $args.Count) {
    $a = [string]$args[$i]
    switch ($a) {
        '-New'     { $New = $true;                  $i += 1 }
        '-Raw'     { $Raw = $true;                  $i += 1 }
        '-Sol'     { $Model = 'gpt-6.1-sol';        $i += 1 }
        '-Model'   { $Model   = [string]$args[$i+1]; $i += 2 }
        '-Effort'  { $Effort  = [string]$args[$i+1]; $i += 2 }
        '-Sandbox' { $Sandbox = [string]$args[$i+1]; $i += 2 }
        '-Thread'  { $Thread  = [string]$args[$i+1]; $i += 2 }
        '-State'   { $State   = [string]$args[$i+1]; $i += 2 }
        '-Cwd'     { $Cwd     = [string]$args[$i+1]; $i += 2 }
        default    { $parts  += $a;                  $i += 1 }
    }
}

$msg = ($parts -join ' ').Trim()
if ([string]::IsNullOrWhiteSpace($msg)) {
    Write-Host 'usage: chat.ps1 [-New] [-Sol] [-Model m] [-Effort e] [-Sandbox s] [-Thread id] [-State dir] [-Cwd dir] [-Raw] "message"'
    exit 2
}

# 推理强度不是所有模型通用：sol 家族不认 none，任何模型都不认 minimal。
# 写错只会换来 400 unsupported_value，这里直接兜底改写并提示（与 appchat.cjs 同一套规则）。
if ($Effort -eq 'minimal') { $Effort = 'low' }
if ($Effort -eq 'none' -and $Model -match 'sol$') {
    Write-Host ("[chat] {0} 不支持 effort=none，已改用 low（省钱测试请用 -Model gpt-6.1-terra）" -f $Model)
    $Effort = 'low'
}

if ($New -and $Thread) { throw 'Choose either -New or -Thread.' }
$codex = Resolve-Codex
$folder = Get-Item -LiteralPath $Cwd
if (-not $folder.PSIsContainer -or $folder.PSProvider.Name -ne 'FileSystem') { throw 'Cwd must be an existing folder' }
$Cwd = $folder.FullName
$stateDir = if ($State) { $State } else { Join-Path $Cwd '.codex-chat' }
New-Item -ItemType Directory -Force -Path $stateDir | Out-Null
$stateDir = (Get-Item -LiteralPath $stateDir).FullName
$guard = [IO.File]::Open((Join-Path $stateDir 'session.lock'), 'OpenOrCreate', 'Write', 'None')
try {
$idFile  = Join-Path $stateDir 'thread.id'
$outFile = Join-Path $stateDir 'last.txt'

$tid = if ($New) { '' } elseif ($Thread) { $Thread } elseif (Test-Path -LiteralPath $idFile) { (Get-Content -LiteralPath $idFile -Raw).Trim() } else { '' }
$isResume = (-not $New) -and $tid

# 注意：exec resume 不接受 -C（会话自带 cwd），只有新会话才能指定工作区
$common    = @('-m', $Model, '-c', "model_reasoning_effort=$Effort", '--skip-git-repo-check', '--json', '-o', $outFile)
$newCommon = $(if ($Cwd) { @('-C', $Cwd) } else { @() }) + $common

function Invoke-Turn([string[]]$argv) {
    if (Test-Path -LiteralPath $outFile) { Remove-Item -LiteralPath $outFile -Force }
    $sw = [Diagnostics.Stopwatch]::StartNew()
    $log = & $codex @argv 2>&1 | ForEach-Object { $_.ToString() }
    $sw.Stop()
    return @{ Log = $log; Code = $LASTEXITCODE; Seconds = [math]::Round($sw.Elapsed.TotalSeconds, 1) }
}

if ($isResume) {
    $run = Invoke-Turn (@('exec', 'resume', $tid) + $common + $msg)
}
if (-not $isResume) {
    $run = Invoke-Turn (@('exec', '-s', $Sandbox) + $newCommon + $msg)
    $line = $run.Log | Where-Object { $_ -match '"thread_id"' } | Select-Object -First 1
    if ($line -and $line -match '"thread_id"\s*:\s*"([^"]+)"') {
        $tid = $Matches[1]
    }
}

if ($run.Code -ne 0 -or -not $tid -or -not (Test-Path -LiteralPath $outFile)) {
    Write-Host '[chat] codex 没有产出回复，原始输出：'
    $run.Log | Select-Object -Last 20 | ForEach-Object { Write-Host $_ }
    exit 1
}

$tid | Set-Content -LiteralPath $idFile -NoNewline
$kind = if ($isResume) { 'resume' } else { 'new' }
Write-Host ("=== reply ({0}  model={1}  effort={2}  {3}s) ===" -f $kind, $Model, $Effort, $run.Seconds)
Write-Host (Get-Content -LiteralPath $outFile -Raw)
Write-Host ("--- thread: {0}" -f $tid)

if ($Raw) {
    Write-Host '--- events ---'
    $run.Log | Where-Object { $_ -match '"type":"(turn.completed|error|turn.failed)"' } | ForEach-Object { Write-Host $_ }
}
} finally { $guard.Dispose() }
