"""Offline installer regression tests. All profile and source fixtures are local."""
import os
import shutil
import subprocess
import sys
from pathlib import Path
from tempfile import TemporaryDirectory

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'mcp'))
from pwsh7 import find_pwsh


def verify():
    shell = find_pwsh()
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
            "assert not os.environ.get('CHATGUI_PATH')\n"
            "if Path(__file__).parent.name != 'mcp' and os.getenv('TEST_CHANGE'):\n"
            "    Path(os.environ['TEST_CHANGE']).write_text('# changed', encoding='utf8')\n"
            "print('[{\"name\":\"workspace\"}]')\n", encoding="utf8")
        ext = base / "测试 ' folder"
        skill = home / "skills/chatgpt-codex"
        backups = home / "backups"

        def install(*args, success=True, race=False):
            result = subprocess.run(
                [shell, "-NoLogo", "-NoProfile", "-NonInteractive", "-File", str(installer),
                 "-DshHome", str(home), "-PythonExe", sys.executable, "-Extension", ext.name, *args],
                cwd=base, capture_output=True, encoding="utf8", errors="replace", timeout=40,
                env=dict(os.environ, DSH_HOME=str(home), TEST_CHANGE=str(profile) if race else "",
                         CHATGUI_PATH=str(base / 'foreign.py'),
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
        install("-Hotfix", success=False)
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
        # Hotfix updates a pre-existing install without even touching the profile.
        stamp = profile.stat().st_mtime_ns
        entry = ext / "server.py"
        entry.write_bytes(b"# mock older version")
        install("-Hotfix", "-Preview")
        assert entry.read_bytes() == b"# mock older version"
        install("-Hotfix")
        assert entry.read_bytes() == (src / "mcp/server.py").read_bytes()
        assert (ext / 'pwsh7.py').is_file()
        assert profile.stat().st_mtime_ns == stamp and profile.read_bytes() == written
        print("hotfix requires matching registration, updates files and never touches profile: PASS")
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
        for header in ('>-', '|-', '"wrapped', 'plain'):
            tail = 'path"' if header == '"wrapped' else 'file:///sample/question_bridge.mjs'
            source = "- insert:\n    - id: chatgpt-question-bridge\n      name: " + header + "\n        " + tail + "\n"
            profile.write_text(source, encoding='utf8')
            install(success=False)
            assert profile.read_text(encoding='utf8') == source
        for key in ('cwd', 'command'):
            bad = '\n'.join('        ' + key + ': |-\n          old' if line.startswith('        ' + key + ':') else line
                            for line in replaced.splitlines())
            profile.write_text(bad, encoding='utf8')
            install('-Preview', success=False)
            assert profile.read_text(encoding='utf8') == bad
        print("installer rejects folded, literal, quoted and plain multiline paths before writing: PASS")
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

        # Opt-in local parser. Only the temporary test profile is edited.
        if os.environ.get('DSH_TEST_JS_YAML'):
            module = profile.parent / 'node_modules/js-yaml'
            module.mkdir(parents=True)
            (module / 'index.js').write_text("module.exports = require(process.env.DSH_TEST_JS_YAML);\n", encoding='utf8')
            profile.write_text(unrelated, encoding='utf8')
            install()
            snapshot = profile.read_bytes()
            install('-Hotfix')
            assert profile.read_bytes() == snapshot
            import json
            # read_text normalizes CRLF before write_text applies Windows newlines.
            original = profile.read_text(encoding='utf8')
            command = next(line for line in original.splitlines() if line.startswith("        command: "))
            quoted = original.replace(command, '        command: ' + json.dumps(str(Path(sys.executable).resolve())))
            profile.write_text(quoted, encoding='utf8')
            install('-Hotfix','-Preview')
            assert profile.read_text(encoding='utf8') == quoted
            profile.write_text(original.replace('question_bridge.mjs', 'other.mjs'), encoding='utf8')
            install('-Hotfix', success=False)
            assert 'other.mjs' in profile.read_text(encoding='utf8')
            profile.write_text(source, encoding='utf8')
            install(success=False)
            assert profile.read_text(encoding='utf8') == source
            print("js-yaml parsed install, idempotent hotfix and unsafe continuation rejection: PASS")


if __name__ == "__main__":
    verify()
