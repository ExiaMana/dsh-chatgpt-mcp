<#
  Start the ChatGPT desktop app (MSIX, AUMID below) with the Chrome DevTools port open,
  so the chatgpt MCP server can attach over CDP.

  Usage:
    .\start-chatgpt-debug.ps1                 # no-op if CDP is already up; otherwise start
    .\start-chatgpt-debug.ps1 -Restart        # close the app first, then start with the port
    .\start-chatgpt-debug.ps1 -Port 9223

  Exit codes: 0 ready/already-up, 2 running without the port (needs -Restart), 1 failure.

  Nothing here touches ~/.codex, auth, or session data: it only closes the GUI process
  and re-activates the same package.  Chats live in %USERPROFILE%\.codex and survive.
#>
[CmdletBinding()]
param(
  [ValidateRange(1,65535)][int]$Port = 9222,
  [switch]$Restart,
  [int]$WaitSeconds = 90
)

if ($PSVersionTable.PSVersion.Major -lt 7) {
  throw 'PowerShell 7 required. Install with winget install --id Microsoft.PowerShell -e or https://aka.ms/powershell-release then use pwsh -NoProfile -File start-chatgpt-debug.ps1'
}
$ErrorActionPreference = 'Stop'
$Aumid = 'OpenAI.Codex_2p2nqsd0c76g0!App'
$ProcName = 'ChatGPT'

function Test-DesktopTargets {
  param([string]$Json, [int]$P)
  if (-not $Json.TrimStart().StartsWith('[')) { return $false }
  $targets = ConvertFrom-Json -InputObject $Json -NoEnumerate
  $pages = @($targets | Where-Object {
      $_.type -eq 'page' -and $_.id -match '^[a-zA-Z0-9_-]+$' -and
      ($_.url -match '^(?:app|codex|chatgpt)://(?:-|localhost|codex|chatgpt)/(?:webview/)?index\.html(?:[?#]|$)' -or
       $_.url -match '^file:///.*?/resources/app\.asar/(?:webview/)?index\.html(?:[?#]|$)') -and
      $_.webSocketDebuggerUrl -cin @("ws://127.0.0.1:$P/devtools/page/$($_.id)", "ws://localhost:$P/devtools/page/$($_.id)")
  })
  return ($pages.Count -eq 1)
}

function Test-Cdp {
  param([int]$P)
  $response = $null
  try {
    $request = [Net.WebRequest]::Create("http://127.0.0.1:$P/json/list")
    $request.Proxy = $null
    $request.AllowAutoRedirect = $false
    $request.Timeout = 2000
    $response = $request.GetResponse()
    if ([int]$response.StatusCode -ne 200) { return $false }
    $reader = [IO.StreamReader]::new($response.GetResponseStream())
    try { return Test-DesktopTargets -Json $reader.ReadToEnd() -P $P }
    finally { $reader.Dispose() }
  } catch { return $false }
  finally { if ($response) { $response.Dispose() } }
}

function Invoke-Activate {
  param([string]$AumidArg, [string]$ArgLine)
  $src = @'
using System;
using System.Runtime.InteropServices;

[ComImport, Guid("2e941141-7f97-4756-ba1d-9decde894a3d"), InterfaceType(ComInterfaceType.InterfaceIsIUnknown)]
public interface IApplicationActivationManager {
    int ActivateApplication([MarshalAs(UnmanagedType.LPWStr)] string appUserModelId,
                            [MarshalAs(UnmanagedType.LPWStr)] string arguments,
                            int options, out uint processId);
    int ActivateForFile([MarshalAs(UnmanagedType.LPWStr)] string appUserModelId, IntPtr itemArray,
                        [MarshalAs(UnmanagedType.LPWStr)] string verb, out uint processId);
    int ActivateForProtocol([MarshalAs(UnmanagedType.LPWStr)] string appUserModelId, IntPtr itemArray,
                            out uint processId);
}

[ComImport, Guid("45BA127D-10A8-46EA-8AB7-56EA9078943C")]
public class ApplicationActivationManager { }

public static class ChatGptLauncher {
    // Cast happens inside C#: PowerShell's COM interop cannot convert the
    // coclass to the interface and throws "Cannot convert ... to type" on PS 5.1.
    public static uint Activate(string aumid, string args) {
        var mgr = (IApplicationActivationManager)new ApplicationActivationManager();
        uint pid;
        int hr = mgr.ActivateApplication(aumid, args, 0, out pid);
        if (hr != 0) throw new COMException("ActivateApplication failed 0x" + hr.ToString("X8"), hr);
        return pid;
    }
}
'@
  if (-not ('ChatGptLauncher' -as [type])) {
    Add-Type -TypeDefinition $src | Out-Null
  }
  return [int][ChatGptLauncher]::Activate($AumidArg, $ArgLine)
}

if (Test-Cdp -P $Port) {
  Write-Output "already-up: CDP on port $Port is already listening; nothing to do."
  exit 0
}

$probe = [Net.Sockets.TcpClient]::new()
try {
  $probe.Connect([Net.IPAddress]::Loopback, $Port)
  throw "Port $Port is occupied without a unique desktop target. No restart attempted."
} catch [Net.Sockets.SocketException] {
  if ($_.Exception.SocketErrorCode -ne [Net.Sockets.SocketError]::ConnectionRefused) { throw }
} finally { $probe.Dispose() }
$session = (Get-Process -Id $PID).SessionId
$running = @(Get-Process -Name $ProcName -ErrorAction SilentlyContinue | Where-Object SessionId -eq $session)
if ($running.Count -gt 0) {
  if (-not $Restart) {
    Write-Output "running-without-port: $($running.Count) $ProcName process(es), no CDP on $Port."
    Write-Output "re-run with -Restart to close and reopen it with the debug port."
    exit 2
  }
  foreach ($process in $running) {
    if (-not $process.Path -or $process.Path -notmatch '\\OpenAI\.Codex_[^\\]+\\(?:app\\)?ChatGPT\.exe$') {
      throw 'Unrecognized app path. Close the desktop app manually before starting with CDP.'
    }
  }
  Write-Output "closing $($running.Count) $ProcName process(es)..."
  $running | Stop-Process -Force -ErrorAction SilentlyContinue
  $deadline = (Get-Date).AddSeconds(20)
  while ((Get-Date) -lt $deadline) {
    if (-not ($running | Where-Object { -not $_.HasExited })) { break }
    Start-Sleep -Milliseconds 300
  }
  if ($running | Where-Object { -not $_.HasExited }) { throw 'Desktop app did not exit.' }
}

$argLine = "--remote-debugging-port=$Port"
try {
  $appPid = Invoke-Activate -AumidArg $Aumid -ArgLine $argLine
  Write-Output "activated: aumid=$Aumid pid=$appPid args=$argLine"
} catch {
  # never leave the user without an app: fall back to a normal (port-less) start
  Write-Output "activation-failed: $_"
  Write-Output "falling back to a normal start (ChatGPT opens, but without the debug port)"
  Start-Process "explorer.exe" "shell:AppsFolder\$Aumid" -WindowStyle Hidden | Out-Null
  exit 1
}

$deadline = (Get-Date).AddSeconds($WaitSeconds)
while ((Get-Date) -lt $deadline) {
  if (Test-Cdp -P $Port) {
    Write-Output "ready: CDP on http://127.0.0.1:$Port"
    exit 0
  }
  Start-Sleep -Milliseconds 500
}
Write-Output "timeout: CDP port $Port never opened after $WaitSeconds s"
exit 1
