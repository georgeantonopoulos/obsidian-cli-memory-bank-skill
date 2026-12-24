"""The command and the hooks as Claude Code starts them: separate processes that
talk through pipes, with the platform's own text encoding."""

import json
import os
import shutil
import stat
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
TEXT = "Café exports → “frames” are counted — 日本"


class EndToEndTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.vault = self.tmp / "vault"
        self.work = self.tmp / "demo"
        bindir = self.tmp / "bin"
        for folder in (self.vault, self.work, bindir):
            folder.mkdir()
        script = REPO / "scripts" / "obsidian_memory.py"
        if os.name == "nt":  # hooks start obmem.exe, which only an install makes
            if not shutil.which("obmem"):
                self.skipTest("needs obmem installed: pip install .")
        else:
            stub = bindir / "obmem"
            stub.write_text(f'#!/bin/sh\nexec "{sys.executable}" "{script}" "$@"\n')
            stub.chmod(stub.stat().st_mode | stat.S_IXUSR)
        drop = ("OBMEM_", "OBSIDIAN_", "PYTHONUTF8", "JEV_", "TYPESAFE_")
        self.env = {k: v for k, v in os.environ.items() if not k.startswith(drop)}
        self.env.update(HOME=str(self.tmp), USERPROFILE=str(self.tmp),
                        OBMEM_STATE_FILE=str(self.tmp / "state.json"), OBMEM_JEV="0",
                        PATH=f"{bindir}{os.pathsep}{self.env['PATH']}")
        if os.name != "nt":
            self.env["PYTHONIOENCODING"] = "cp1252"  # what a Windows pipe uses

    def _run(self, *command: str, stdin: str = "") -> str:
        done = subprocess.run(command, input=stdin.encode("utf-8"), capture_output=True, env=self.env,
                              cwd=self.work, timeout=60)
        self.assertEqual(done.returncode, 0, done.stderr.decode("utf-8", "replace"))
        return done.stdout.decode("utf-8")

    def _obmem(self, *args: str) -> str:
        return self._run(sys.executable, str(REPO / "scripts" / "obsidian_memory.py"), *args)

    def _hook(self, name: str, **payload: str) -> str:
        return self._run(sys.executable, str(REPO / "claude-code" / "hooks" / name), stdin=json.dumps(payload, ensure_ascii=False))

    def test_a_saved_note_is_found_by_the_command_and_by_the_prompt_hook(self) -> None:
        self._obmem("set-vault", "--vault-path", str(self.vault))
        self._obmem("init-project", "--project", "demo")
        self._obmem("record-run", "--project", "demo", "--title", "Export frame counts", "--prompt", "Fix the export",
                    "--summary", TEXT, "--actions", "Tested")
        [note] = (self.vault / "Project Memory" / "demo" / "Runs").glob("*.md")
        self.assertIn(TEXT, note.read_text(encoding="utf-8"))
        self.assertNotIn(b"\r", note.read_bytes())
        self.assertIn(TEXT, self._obmem("read-note", "--path", note.relative_to(self.vault).as_posix()))
        out = self._hook("obsidian_preprompt_hook.py", session_id="s1", cwd=str(self.work),
                         hook_event_name="UserPromptSubmit", prompt="Why are the café export frame counts wrong again?")
        self.assertIn(note.stem, out)
        self.assertIn(TEXT, json.loads(out)["hookSpecificOutput"]["additionalContext"])


if __name__ == "__main__":
    unittest.main()
