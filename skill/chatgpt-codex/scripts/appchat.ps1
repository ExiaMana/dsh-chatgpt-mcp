<#
.SYNOPSIS
  Talk to the local ChatGPT desktop app through its own codex app-server,
  with project matching. GUI visibility depends on the desktop version.

.EXAMPLE
  ./appchat.ps1 -Text "只回复两个字：可用"
.EXAMPLE
  ./appchat.ps1 -Text "继续" -Thread '<thread-id>'
.EXAMPLE
  ./appchat.ps1 -Text "新话题" -New -Cwd (Get-Location).ProviderPath
#>
param(
  [Parameter(Mandatory = $true)][string]$Text,
  [string]$Thread,
  [switch]$New,
  [string]$Model = 'gpt-6.2-sol',
  [string]$Effort = 'low',
  [string]$Cwd = (Get-Location).ProviderPath,
  [string]$Project = 'auto',
  [string]$State,
  [ValidateRange(1,2147483)][int]$TimeoutSec = 900
)

if ($PSVersionTable.PSVersion.Major -lt 7) {
  throw 'PowerShell 7 required. Install with winget install --id Microsoft.PowerShell -e or https://aka.ms/powershell-release then use pwsh -NoProfile -File appchat.ps1'
}
$ErrorActionPreference = 'Stop'
if (-not $Text.Trim()) { throw 'The message cannot be blank.' }
if ($PSBoundParameters.ContainsKey('Thread') -and -not $Thread.Trim()) { throw 'Empty thread. Use a complete thread ID.' }
if ($New -and $Thread) { throw 'Choose either -New or -Thread.' }
$folder = Get-Item -LiteralPath $Cwd
if (-not $folder.PSIsContainer -or $folder.PSProvider.Name -ne 'FileSystem') { throw 'Cwd must be an existing folder' }
$Cwd = $folder.FullName
if (-not $State) { $State = Join-Path $Cwd '.codex-chat-app' }
$script = Join-Path $PSScriptRoot 'appchat.cjs'
if (-not (Test-Path $script)) { throw "appchat.cjs not found next to this script" }

$node = (Get-Command node -ErrorAction SilentlyContinue).Source
if (-not $node) { throw "node.exe not found on PATH" }

New-Item -ItemType Directory -Path $State -Force | Out-Null
$guard = [IO.File]::Open((Join-Path (Get-Item -LiteralPath $State).FullName 'session.lock'), 'OpenOrCreate', 'Write', 'None')
try {
if (-not $New -and -not $Thread) {
  $stateFile = Join-Path $State 'thread.txt'
  if (Test-Path -LiteralPath $stateFile) { $Thread = (Get-Content -LiteralPath $stateFile -Raw).Trim() }
}

$cliArgs = @($script, '--text', $Text, '--model', $Model, '--effort', $Effort, '--cwd', $Cwd, '--project', $Project, '--timeout', ($TimeoutSec * 1000))
if ($Thread) { $cliArgs += @('--thread', $Thread) }

$errFile = [System.IO.Path]::GetTempFileName()
try {
  $reply = & $node @cliArgs 2>$errFile
  $code = $LASTEXITCODE
  $meta = ([string](Get-Content -LiteralPath $errFile -Raw)).Trim()
} finally {
  Remove-Item $errFile -ErrorAction SilentlyContinue
}

if ($meta) { Write-Host $meta -ForegroundColor DarkGray }
$threadId = $null
if ($meta -match '"threadId":"([^"]+)"') { $threadId = $Matches[1] }
if ($code -eq 2) { throw 'Invalid app-server arguments. Nothing was sent.' }
if ($code -ne 0 -or -not $threadId -or -not ($reply -join "").Trim()) { throw 'app-server did not confirm completion. Check the original thread before retrying.' }
Set-Content -LiteralPath (Join-Path $State 'thread.txt') -Value $threadId -NoNewline

$reply
} finally { $guard.Dispose() }
