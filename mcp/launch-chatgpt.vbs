' Silent launcher: start ChatGPT with the CDP port, no console window.
Option Explicit
Dim sh, fso, base, home, python, result, env, quote
Set sh = CreateObject("WScript.Shell")
Set fso = CreateObject("Scripting.FileSystemObject")
base = fso.GetParentFolderName(WScript.ScriptFullName)
Set env = sh.Environment("PROCESS")
home = env("DSH_HOME")
If home = "" Then home = env("USERPROFILE") & "\.dsh"
python = env("CHATGPT_PYTHON")
If python = "" Then python = home & "\dsh-runtimes\dsh-primary-runtime\dependencies\python\python.exe"
If Mid(python, 2, 2) <> ":\" Or InStr(python, """") > 0 Or Not fso.FileExists(python) Then
  MsgBox "Set CHATGPT_PYTHON to your DSH Python executable. PowerShell 7 (pwsh) is required.", 48, "ChatGPT MCP"
  WScript.Quit 1
End If
quote = Chr(34)
result = sh.Run(quote & python & quote & " -I -B " & quote & base & "\pwsh7.py" & quote & " --launch", 0, True)
If result = 7 Then
  MsgBox "PowerShell 7 (pwsh) required. Install with winget install --id Microsoft.PowerShell -e or https://aka.ms/powershell-release and reopen. For portable installs set CHATGPT_PWSH.", 48, "ChatGPT MCP"
ElseIf result <> 0 Then
  MsgBox "CDP was not confirmed. Check the desktop and port before retrying. Do not restart active tasks.", 48, "ChatGPT MCP"
End If
WScript.Quit result
