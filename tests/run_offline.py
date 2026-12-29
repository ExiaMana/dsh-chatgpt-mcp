"""Run the offline regression suite (no ChatGPT window needed)."""
import os
import subprocess
import sys
from pathlib import Path

here = Path(__file__).resolve().parent
env = dict(os.environ, PYTHONUTF8="1", PYTHONIOENCODING="utf-8", PYTHONDONTWRITEBYTECODE="1",
           CODEX_HOME=str(here / ".no-desktop"), TEMP=str(here), TMP=str(here), TMPDIR=str(here))
env.pop("CHATGUI_PATH", None)
py_files = ["verify_distribution.py", "verify_pwsh.py", "verify_approvals.py", "verify_scheduler.py", "verify_questions.py",
            "verify_workspaces.py", "verify_review_fixes.py", "verify_desktop.py", "verify_install.py"]
for name in py_files:
    print("RUN", name, flush=True)
    subprocess.run([sys.executable, "-X", "utf8", str(here / name), "--offline"], check=True, env=env)
for name in ("verify_workspace_bridge.mjs", "verify_fallback.mjs"):
    print("RUN", name, flush=True)
    subprocess.run(["node", str(here / name)], check=True, env=env)
print("ALL OFFLINE TESTS PASSED")
