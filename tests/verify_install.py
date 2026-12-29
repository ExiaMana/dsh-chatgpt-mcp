"""Offline installer regression tests. All profile and source fixtures are local."""
import os
import shutil
import subprocess
import sys
from pathlib import Path
from tempfile import TemporaryDirectory


def verify():
    root = Path(__file__).resolve().parents[1]
    with TemporaryDirectory(dir=root, prefix=".test-install-") as temp:
        base = Path(temp)
        src = base / "source"
        home = base / "profile"
        profile = home / "profiles/desktop/cordis.patch.yml"
        profile.parent.mkdir(parents=True)
        installer = src / "scripts/install.ps1"
        installer.parent.mkdir(parents=True)
        shutil.copyfile(root / "scripts/install.ps1", installer)
        # Stub the CLI, so failure after file replacement is deterministic. Never
        # load the real server, a user's profile or an installed bridge.
        for folder in ["mcp", "skill/chatgpt-codex"]:
            for file in (root / folder).rglob("*"):
                if file.is_file() and file.suffix in {".md", ".py", ".ps1", ".js", ".cjs", ".mjs", ".vbs"}:
                    target = src / file.relative_to(root)
                    target.parent.mkdir(parents=True, exist_ok=True)
                    shutil.copyfile(file, target)
        (src / "mcp/server.py").write_text(
            "from pathlib import Path\nimport os, sys\n"
            "assert sys.argv[1:] == ['tools']\n"
            "if Path(__file__).parent.name != 'mcp' and os.getenv('TEST_CHANGE'):\n"
            "    Path(os.environ['TEST_CHANGE']).write_text('# changed', encoding='utf8')\n"
            "print('[{\"name\":\"workspace\"}]')\n", encoding="utf8")
        ext = base / "测试 ' folder"
        skill = home / "skills/chatgpt-codex"
        backups = home / "backups"

        def install(*args, success=True, race=False):
            result = subprocess.run(
                ["pwsh", "-NoLogo", "-NoProfile", "-NonInteractive", "-File", str(installer),
                 "-DshHome", str(home), "-PythonExe", sys.executable, "-Extension", ext.name, *args],
                cwd=base, capture_output=True, encoding="utf8", errors="replace", timeout=40,
                env=dict(os.environ, DSH_HOME=str(home), TEST_CHANGE=str(profile) if race else "",
                         TEMP=str(base), TMP=str(base)))
            assert (result.returncode == 0) == success, result.stdout + result.stderr

        unrelated = r"""- insert:
    - id: other
      name: other
      config:
        note: "unrelated text mentions serverName: chatgpt"
        another: 'quoted ''id: mcp-chatgpt'' value'
        escaped: "quoted \"serverName: chatgpt\""
        plain: example # serverName: chatgpt
        description id: mcp-chatgpt
        # id: mcp-chatgpt
        list: ["id: chatgpt-question-bridge", "serverName: chatgpt"]
        body: >-
          id: chatgpt-workspace-bridge
          serverName: chatgpt
        wrapped: "This label continues
          serverName: chatgpt"
- note: |
    - id: mcp-chatgpt
    - id: chatgpt-question-bridge
      name: do-not-replace
"""
        profile.write_text(unrelated, encoding="utf8")
        install("-Preview")
        assert profile.read_text(encoding="utf8") == unrelated and not backups.exists()
        initial = b"# untouched\r\n[]\r\n"
        profile.write_bytes(initial)
        install("-Preview")
        assert profile.read_bytes() == initial and not any(f.exists() for f in (ext, skill, backups))
        install()
        written = profile.read_bytes()
        text = written.decode()
        assert b"\n" not in written.replace(b"\r\n", b"") and b"[]" not in written
        assert "toolCallTimeoutMs: 1200000" in text and "'' folder" in text
        assert "file:///" in text and "question_bridge.mjs" in text
        assert (ext / "server.py").exists() and (skill / "scripts/appchat.cjs").exists()
        assert next(backups.glob("*/cordis.patch.yml")).read_bytes() == initial
        # Literal copies of the managed IDs must not divert the patch to the
        # wrong line on update or alter comments and user-owned scalars.
        written = unrelated.replace("\n", "\r\n").encode() + written.replace(b"1200000", b"600000")
        profile.write_bytes(written)
        install()
        assert profile.read_bytes() == written
        print("installer ignores quoted text, comments and block scalars during preview and update: PASS")
        profile.write_text("- insert:\n    - id: chatgpt-question-bridge\n      name: 'old'\n", encoding="utf8")
        install()
        replaced = profile.read_text(encoding="utf8")
        for name in ("chatgpt-workspace-bridge", "chatgpt-question-bridge", "mcp-chatgpt"):
            assert replaced.count("id: " + name) == 1
        assert "name: 'old'" not in replaced
        print("installer preview, empty list, quoted paths, repeat install and partial profile: PASS")

        previous = set(backups.iterdir())
        for malformed in ("root: mapping", "- insert:\n    - id: 'mcp-chatgpt'",
                          "- insert:\n    - id: mcp-chatgpt\n    - id: mcp-chatgpt",
                          "- insert:\n    - id: other\n      config:\n        serverName: chatgpt # conflict",
                          "- insert:\n    - id: other\n      config: {'serverName': 'chatgpt'}",
                          replaced.replace("@deepseek-ai/dsh-mcp-client", "other")):
            profile.write_text(malformed, encoding="utf8")
            install(success=False)
            assert profile.read_text(encoding="utf8") == malformed
        assert previous == set(backups.iterdir())
        print("installer rejects invalid or conflicting profiles before copying: PASS")

        profile.write_bytes(written)
        old = ext / "server.py"
        old.write_bytes(b"# previous")
        missing = skill / "SKILL.md"
        missing.unlink()
        install(success=False, race=True)
        assert old.read_bytes() == b"# previous" and not missing.exists()
        assert profile.read_bytes() == b"# changed" and not list(base.rglob("*.tmp"))
        backup, = set(backups.iterdir()) - previous
        assert next(backup.glob("external/*-server.py")).read_bytes() == b"# previous"
        print("installer detects concurrent changes, restores external files and removes new files: PASS")


if __name__ == "__main__":
    verify()
