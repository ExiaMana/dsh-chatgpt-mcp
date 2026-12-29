"""Locate a verified pwsh for the installer, CLI and hidden desktop shortcut."""
import os
from pathlib import Path
import subprocess
import sys


HELP = ("PowerShell 7 (pwsh) required. Install with "
        "winget install --id Microsoft.PowerShell -e or https://aka.ms/powershell-release . "
        "Open a new terminal or set CHATGPT_PWSH to the full path of pwsh.exe.")


def candidates():
    # Never resolve an executable relative to a project or the current folder.
    if os.environ.get("CHATGPT_PWSH"):
        yield Path(os.environ["CHATGPT_PWSH"])
        return
    roots = [Path(os.environ[key]) for key in ("ProgramW6432", "ProgramFiles") if os.environ.get(key)]
    for root in roots:
        yield root / "PowerShell/7/pwsh.exe"
    for directory in os.get_exec_path():
        yield Path(directory.strip('"')) / ("pwsh.exe" if os.name == "nt" else "pwsh")
    # A desktop runtime may be the only installation, and shortcuts lack its PATH.
    for root in roots:
        if not root.is_absolute():
            continue
        try:
            matches = (root / "WindowsApps").glob(
                "OpenAI.CodexPrimaryRuntime*_3k8sg7r9htsxt/dependencies/native/powershell/pwsh.exe")
            yield from sorted(matches, key=lambda p: p.stat().st_mtime, reverse=True)
        except OSError:
            continue


def find_pwsh():
    seen = set()
    for path in candidates():
        if not path.is_absolute() or path.name.lower() not in ("pwsh.exe", "pwsh") or path in seen:
            continue
        seen.add(path)
        try:
            if not path.is_file():
                continue
            probe = subprocess.run([str(path), "-NoLogo", "-NoProfile", "-NonInteractive",
                                    "-Command", "$PSVersionTable.PSVersion.Major"],
                                   capture_output=True, timeout=10)
            if probe.returncode == 0 and int(probe.stdout.strip()) >= 7:
                return str(path)
        except (OSError, ValueError, subprocess.TimeoutExpired):
            continue
    raise RuntimeError(HELP)


def main(argv):
    folder = Path(__file__).resolve().parent
    shell = find_pwsh()
    if argv == ["--check"]:
        print(shell)
        return 0
    if argv == ["--launch"]:
        script = folder / "start-chatgpt-debug.ps1"
        params = []
    elif argv[:1] == ["--install"]:
        script = folder.parent / "scripts/install.ps1"
        params = argv[1:]
    else:
        raise RuntimeError("Use --check, --launch or --install [-Preview] [-Hotfix].")
    return subprocess.run([shell, "-NoProfile", "-NonInteractive", "-File", str(script), *params]).returncode


if __name__ == "__main__":
    try:
        sys.exit(main(sys.argv[1:]))
    except (OSError, RuntimeError) as exc:
        print(exc, file=sys.stderr)
        sys.exit(7)
