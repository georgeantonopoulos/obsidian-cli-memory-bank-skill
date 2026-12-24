import importlib.util
import json
import re
import os
import sys
import tempfile
import unittest
from pathlib import Path
import unittest.mock
from unittest.mock import patch

HOOKS_DIR = Path(__file__).resolve().parents[2] / "claude-code" / "hooks"
# Keep the tester's own ignore list and dedup state out of the tests.
os.environ["OBMEM_QUERY_IGNORE_FILE"] = os.devnull
os.environ["OBMEM_STOP_STATE"] = tempfile.mkdtemp(prefix="obmem-stop-test-")
sys.path.insert(0, str(HOOKS_DIR))


def _load(name):
    spec = importlib.util.spec_from_file_location(name, HOOKS_DIR / f"{name}.py")
    module = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(module)
    return module


HOOK = _load("obsidian_preprompt_hook")
COMMON = _load("obsidian_hook_common")
STOP = _load("obsidian_poststop_hook")
SYNC = _load("obsidian_memory_sync_hook")
START = _load("obsidian_sessionstart_hook")
PRE = _load("obsidian_precompact_hook")

FAKE_KEY = "apikey_" + "0123456789abcdef" * 2 + "_" + "fedcba9876543210" * 4



_WRAPPER_ENV = None


def setUpModule() -> None:
    # Keep the user's own ~/.config/obmem/wrapper-prompts.txt out of the tests.
    global _WRAPPER_ENV
    tmp = tempfile.mkdtemp()
    _WRAPPER_ENV = unittest.mock.patch.dict(os.environ, {"OBMEM_WRAPPER_PROMPTS_FILE": os.path.join(tmp, "none.txt"),
                                                      "OBMEM_ANSWER_PROMPTS_FILE": os.path.join(tmp, "none.txt")})
    _WRAPPER_ENV.start()


def tearDownModule() -> None:
    _WRAPPER_ENV.stop()

class ClaudeSessionStartHookTests(unittest.TestCase):
    def _run(self, doctor_returncode: int) -> str:
        doctor = unittest.mock.Mock(returncode=doctor_returncode, stdout="", stderr="vault offline")
        with patch.object(START, "read_payload", return_value={"cwd": "/tmp/demo"}), \
             patch.object(START, "active_context", return_value=("/tmp/demo", "demo")), \
             patch.object(START.subprocess, "run", return_value=doctor), \
             patch("sys.stdin"), patch("sys.stdout", new_callable=__import__("io").StringIO) as out:
            self.assertEqual(START.main(), 0)
        return out.getvalue()

    def test_requires_loading_the_skill_when_vault_is_healthy(self) -> None:
        output = self._run(0)
        self.assertIn("Vault healthy for demo", output)
        self.assertIn("Load the obsidian-cli-memory-bank skill", output)
        self.assertNotIn("MANDATORY", output)
        self.assertIn('obmem record-run --project "demo"', output)
        self.assertIn("including work done only in a browser", output)

    def test_requires_loading_the_skill_when_health_check_fails(self) -> None:
        output = self._run(1)
        self.assertIn("health check failed", output)
        self.assertNotIn("WARNING", output)
        self.assertIn("Load the obsidian-cli-memory-bank skill", output)

    SUMMARY = (
        "This session is being continued from a previous conversation that ran out of context. "
        "The summary below covers the earlier portion of the conversation.\n\n"
        "<system-reminder>tools</system-reminder>\nSummary:\n"
        "1. **Primary Request and Intent:**\n   - **Earlier, all done:**\n   - Fix the export hook so progress is right.\n"
        "2. Key Technical Concepts:\n   - jargon\n"
        "4. Errors and fixes:\n   - Frame count was off by one; now measured.\n"
        "6. All user messages:\n   - private words\n"
        "8. Current Work:\n   I was re-running the export tests after the fix. Then more.\n\n"
        "If you need specific details from before compaction, read the transcript."
    )

    def _transcript(self, entries):
        handle = tempfile.NamedTemporaryFile("w", suffix=".jsonl", delete=False)
        for entry in entries:
            handle.write(json.dumps(entry) + "\n")
        handle.close()
        self.addCleanup(os.unlink, handle.name)
        return handle.name

    def setUp(self) -> None:
        state = tempfile.TemporaryDirectory()
        self.addCleanup(state.cleanup)
        env = patch.dict(os.environ, {"OBMEM_STOP_STATE": state.name})
        env.start()
        self.addCleanup(env.stop)
        COMMON.mark_compacted("s1")  # what PreCompact leaves behind

    def _compact(self, entries, path=None):
        payload = {"cwd": "/tmp/demo", "source": "compact", "session_id": "s1",
                   "transcript_path": path or self._transcript(entries)}
        doctor = unittest.mock.Mock(returncode=0, stdout="", stderr="")
        ok = __import__("subprocess").CompletedProcess([], 0, "", "")
        with patch.object(START, "read_payload", return_value=payload), \
             patch.object(START, "active_context", return_value=("/tmp/demo", "demo")), \
             patch.object(START.subprocess, "run", return_value=doctor), \
             patch.object(START, "record_run", return_value=ok) as record_run, \
             patch.object(START, "_SUMMARY_WAIT_S", 0), \
             patch.object(START, "start_background_save", START.save_compaction_note), \
             patch("sys.stdin"), patch("sys.stdout", new_callable=__import__("io").StringIO):
            self.assertEqual(START.main(), 0)
        return record_run

    def test_compaction_saves_the_summary_digest(self) -> None:
        record_run = self._compact([
            {"type": "user", "isCompactSummary": True, "message": {"content": "old summary"}},
            {"type": "system", "subtype": "compact_boundary"},
            {"type": "user", "isCompactSummary": True, "message": {"content": self.SUMMARY}},
        ])
        kwargs = record_run.call_args.kwargs
        self.assertEqual(kwargs["title"], "Compaction: I was re-running the export tests after the fix.")
        self.assertIn("Fix the export hook", kwargs["summary"])
        self.assertIn("Errors and fixes: - Frame count was off by one", kwargs["summary"])
        self.assertIn("Current work:", kwargs["summary"])
        for left_out in ("private words", "jargon", "system-reminder", "If you need specific"):
            self.assertNotIn(left_out, kwargs["summary"])
        self.assertEqual(kwargs["session"], "s1")

    def test_summary_from_an_earlier_compaction_is_not_saved_again(self) -> None:
        record_run = self._compact([
            {"type": "user", "isCompactSummary": True, "message": {"content": self.SUMMARY}},
            {"type": "system", "subtype": "compact_boundary"},
            {"type": "user", "origin": {"kind": "human"}, "message": {"content": "check the export"}},
        ])
        # No new summary on disk: the thin list of recent prompts is the fallback.
        self.assertEqual(record_run.call_args.kwargs["title"], "Compaction summary: demo")
        self.assertIn("check the export", record_run.call_args.kwargs["summary"])

    def test_previous_summary_is_not_saved_while_the_new_one_is_not_written(self) -> None:
        # PreCompact runs while the last summary on disk is the previous compaction's;
        # SessionStart may start before the new boundary and summary are written.
        path = self._transcript([
            {"type": "system", "subtype": "compact_boundary"},
            {"type": "user", "isCompactSummary": True, "message": {"content": self.SUMMARY}},
            {"type": "user", "origin": {"kind": "human"}, "message": {"content": "check the export"}},
        ])
        with patch.object(PRE, "read_payload", return_value={"session_id": "s1", "transcript_path": path}), \
             patch("sys.stdin"):
            PRE.main()
        record_run = self._compact(None, path=path)
        self.assertEqual(record_run.call_args.kwargs["title"], "Compaction summary: demo")
        self.assertNotIn("Frame count", record_run.call_args.kwargs["summary"])

    def test_two_compact_starts_save_one_note(self) -> None:
        path = self._transcript([
            {"type": "system", "subtype": "compact_boundary"},
            {"type": "user", "isCompactSummary": True, "message": {"content": self.SUMMARY}},
        ])
        first, second = self._compact(None, path=path), self._compact(None, path=path)
        self.assertEqual(first.call_count + second.call_count, 1)

    def test_compaction_note_is_saved_by_a_detached_process(self) -> None:
        payload = {"cwd": "/tmp/demo", "source": "compact", "session_id": "s1", "transcript_path": "/x.jsonl"}
        doctor = unittest.mock.Mock(returncode=0, stdout="", stderr="")
        with patch.object(START, "read_payload", return_value=payload), \
             patch.object(START, "active_context", return_value=("/tmp/demo", "demo")), \
             patch.object(START.subprocess, "run", return_value=doctor), \
             patch.object(START.subprocess, "Popen") as popen, \
             patch.object(START, "record_run") as record_run, \
             patch("sys.stdin"), patch("sys.stdout", new_callable=__import__("io").StringIO):
            START.main()
        record_run.assert_not_called()
        self.assertEqual(popen.call_args.args[0][-1], "--save-compaction")
        self.assertTrue(popen.call_args.kwargs["start_new_session"])
        sent = json.loads(popen.return_value.stdin.write.call_args.args[0])
        self.assertEqual(sent["project"], "demo")

    def test_numbered_items_inside_a_section_are_not_headers(self) -> None:
        text = ("Summary:\n1. Primary Request and Intent: Fix the export hook properly.\n"
                "   1. Errors in the build: first item\n   2. Current Work: nested item\n"
                "4. **Errors and fixes:**\n   - none\n8. Current Work:\n   Re-running the export tests now.\n")
        topic, digest = COMMON.digest_compact_summary(text)
        self.assertEqual(topic, "Re-running the export tests now.")
        self.assertIn("Primary request and intent: Fix the export hook properly.", digest)
        self.assertIn("1. Errors in the build: first item", digest)
        self.assertIn("Errors and fixes: - none", digest)

    def test_section_headers_without_a_colon_are_read(self) -> None:
        for head in ("{n}. **{name}**", "## {n}. {name}", "**{n}. {name}**", "{n}. {name}"):
            with self.subTest(head=head):
                text = "Summary:\n" + "\n".join(
                    head.format(n=n, name=name) + "\n" + body for n, name, body in (
                        (1, "Primary Request and Intent", "Fix the export hook properly."),
                        (3, "Files and Code Sections", "2. Files moved to the new folder"),
                        (4, "Errors and Fixes", "- Frame count was off by one."),
                        (8, "Current Work", "Re-running the export tests now."))) + "\n"
                topic, digest = COMMON.digest_compact_summary(text)
                self.assertEqual(topic, "Re-running the export tests now.")
                self.assertIn("Primary request and intent: Fix the export hook properly.", digest)
                self.assertIn("Frame count was off by one.", digest)
                self.assertNotIn("Files moved", digest)

    def test_section_header_with_a_note_after_the_name_is_read(self) -> None:
        topic, digest = COMMON.digest_compact_summary(
            "Summary:\n1. **Primary Request and Intent** (typed today)\nFix the export hook.\n"
            "2. **Current Work**\nRe-running the export tests now.\n")
        self.assertEqual(topic, "Re-running the export tests now.")
        self.assertIn("Primary request and intent: (typed today) Fix the export hook.", digest)

    def test_plain_session_start_saves_nothing(self) -> None:
        doctor = unittest.mock.Mock(returncode=0, stdout="", stderr="")
        with patch.object(START, "read_payload", return_value={"cwd": "/tmp/demo", "source": "startup"}), \
             patch.object(START, "active_context", return_value=("/tmp/demo", "demo")), \
             patch.object(START.subprocess, "run", return_value=doctor), \
             patch.object(START, "record_run") as record_run, \
             patch("sys.stdin"), patch("sys.stdout", new_callable=__import__("io").StringIO):
            START.main()
        record_run.assert_not_called()

    def test_precompact_only_marks_the_session(self) -> None:
        with patch.object(PRE, "read_payload", return_value={"session_id": "s1"}), \
             patch.object(PRE, "mark_compacted") as mark, patch("sys.stdin"), \
             patch.object(COMMON.subprocess, "run") as run:
            self.assertEqual(PRE.main(), 0)
        mark.assert_called_once_with("s1")
        run.assert_not_called()

    def test_summary_without_sections_is_kept_whole_but_short(self) -> None:
        topic, digest = COMMON.digest_compact_summary("Summary: just prose about the work. " * 200)
        self.assertEqual(topic, "")
        self.assertLessEqual(len(digest), 3000)


class ClaudePrePromptHookTests(unittest.TestCase):
    def test_task_notice_ids_are_not_keywords(self) -> None:
        prompt = (
            "<task-notification>\n<task-id>bkke3cqsg</task-id>\n"
            "<tool-use-id>toolu_01BodeKnmAoTCFAHV9QPYiWs</tool-use-id>\n"
            "<output-file>/private/tmp/x/tasks/bkke3cqsg.output</output-file>\n"
            "<status>completed</status>\n<summary>Background command \"Count unresolved links\" "
            "completed</summary>\n</task-notification>"
        )
        query = HOOK._sanitize_query(prompt)
        self.assertNotIn("bkke3cqsg", query)
        self.assertNotIn("toolu", query)
        self.assertIn("unresolved", query)

    def test_select_search_hits_caps_ranked_output(self) -> None:
        output = """Found 5 hits.
  Project Memory/demo/Current Memory.md (score 9)
  Project Memory/demo/Topics/Rendering.md (score 8)
  Project Memory/demo/Decisions.md (score 7)
  Project Memory/demo/Runs/old-run.md (score 6)
  Project Memory/demo/Run Log.md (score 5)
"""

        selected = HOOK._select_search_hits(output)

        self.assertIn("Showing top 3 relevant note(s):", selected)
        self.assertIn("Current Memory.md", selected)
        self.assertIn("Topics/Rendering.md", selected)
        self.assertIn("Decisions.md", selected)
        self.assertNotIn("old-run.md", selected)
        self.assertNotIn("Run Log.md", selected)

    def test_select_search_hits_handles_no_matches(self) -> None:
        self.assertEqual(HOOK._select_search_hits("No matches found."), "")

    def test_ranker_order_kept_and_run_notes_not_buried(self) -> None:
        output = """Found 12 hits; showing 4. Ranked by Jev.
  Project Memory/demo/Runs/2026-06-18-0900-fix-export.md (score 160; Jev 0.91; best)
  Project Memory/demo/Topics/Search.md (score 120; Jev 0.70)
  Project Memory/demo/Current Memory.md (score 110; Jev 0.80)
  Project Memory/demo/Runs/2026-06-19-0900-memory-sync-notes-md-demo.md (score 100; Jev 0.95)
"""
        lines = HOOK._select_search_hits(output).splitlines()[1:]
        self.assertIn("fix-export", lines[0])
        self.assertIn("Topics/Search.md", lines[1])
        self.assertIn("Current Memory.md", lines[2])
        self.assertFalse(any("memory-sync" in line for line in lines))

    def test_moc_and_run_log_go_behind_the_run_they_list(self) -> None:
        # The MOC line listing the "$0 sale" run used to be injected instead of the run.
        output = """Found 4 hits; showing 4. Ranked by Jev.
  Project Memory/shop/MOC.md (score 300; Jev 0.90)
  Project Memory/shop/Run Log.md (score 290; Jev 0.88)
  Project Memory/shop/Runs/2026-01-05-0900-beta-0-sale-scheduled.md (score 272; Jev 0.95; best)
  Project Memory/shop/Decisions.md (score 250; Jev 0.60)
"""
        lines = HOOK._select_search_hits(output).splitlines()[1:]
        self.assertIn("0-sale-scheduled", lines[0])
        self.assertIn("Decisions.md", lines[1])
        self.assertIn("MOC.md", lines[2])
        self.assertFalse(any("Run Log.md" in line for line in lines))

    def test_local_order_demotes_compactions(self) -> None:
        output = """Found 3 hits; showing 3.
  Project Memory/demo/Compactions/2026-06-18-compact.md (score 160)
  Project Memory/demo/Topics/Search.md (score 120)
  Project Memory/demo/Current Memory.md (score 110)
"""
        lines = HOOK._select_search_hits(output).splitlines()[1:]
        self.assertIn("Topics/Search.md", lines[0])
        self.assertIn("Compactions/2026-06-18", lines[2])

    def test_recency_questions_are_recognised(self) -> None:
        for prompt in ("What projects did we recently work on?", "what have we done lately",
                       "anything from yesterday?", "what did we work on last week"):
            self.assertTrue(HOOK._is_recency_question(prompt), prompt)
        for prompt in ("Why does Export progress jump around?", "fix the tracker search box",
                       "fix the recent regression in Foo", "the bug I worked on in the viewer",
                       "the last time the cache invalidated, why?", "yesterday's build failed",
                       "what did we work on lately? " + "word " * 40):
            self.assertFalse(HOOK._is_recency_question(prompt), prompt)

    def test_recency_lists_newest_sessions_across_projects(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            vault = Path(tmp)
            notes = {
                "alpha/Runs/2026-06-01-0900-old-thing.md": "# Old thing\n",
                "alpha/Runs/2026-06-03-1015-new-thing.md": "---\ntitle: x\n---\n# New thing\n",
                "beta/Runs/2026-06-02-1200-middle.md": "# Middle\n",
                "beta/Runs/2026-06-04-0800-memory-sync-notes-md-beta.md": "# Memory sync\n",
                "beta/Topics/Search.md": "# Not a session\n",
                "alpha/Runs/2026-06-02-1300-new-thing.md": "# New thing\n",
                "beta/Runs/2026-06-02-1100-turn-a.md": "# beta Turn 01a0ad40-268d-7e62-8a80-365ee8cb6bbb Middle\n",
            }
            for rel, body in notes.items():
                path = vault / "Project Memory" / rel
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text(body, encoding="utf-8")
            bad = vault / "Project Memory" / "beta" / "Runs" / "2026-06-01-0800-latin1.md"
            bad.write_bytes(b"# caf\xe9 \xff\n")
            secret = vault / "Project Memory" / "beta" / "Runs" / "2026-06-01-0700-key.md"
            secret.write_text(f"# use {FAKE_KEY} here\n", encoding="utf-8")
            listed = HOOK._recent_sessions(vault, limit=10)
            self.assertTrue(any(title.startswith("caf") for _when, _proj, title in listed))
            self.assertFalse(any(FAKE_KEY[:20] in title for _when, _proj, title in listed))
            sessions = HOOK._recent_sessions(vault, limit=2)
            self.assertEqual(sessions, [("2026-06-03 10:15", "alpha", "New thing"),
                                        ("2026-06-02 12:00", "beta", "Middle")])

            payload = json.dumps({"prompt": "what did we work on lately?", "cwd": tmp})
            with patch("sys.stdin") as stdin, patch.object(HOOK, "active_context", return_value=("/w", "demo")), \
                    patch.object(HOOK, "_vault_path", return_value=vault), \
                    patch.object(HOOK.subprocess, "run") as run, \
                    patch("sys.stdout", new_callable=__import__("io").StringIO) as stdout:
                stdin.read.return_value = payload
                self.assertEqual(HOOK.main(), 0)
            run.assert_not_called()
            result = json.loads(stdout.getvalue())
            self.assertEqual(result["systemMessage"], "Memory: listed recent work across 2 projects")
            context = result["hookSpecificOutput"]["additionalContext"]
            self.assertIn("Projects by latest session: alpha (2026-06-03), beta (2026-06-02)", context)
            self.assertLess(context.index("New thing"), context.index("Old thing"))
            self.assertEqual(context.count("New thing"), 1)
            self.assertEqual(context.count("Middle"), 1)

    def test_a_rewritten_compaction_note_counts_from_its_last_rewrite(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            vault = Path(tmp)
            memory = vault / "Project Memory"

            def note(rel: str, created: str, title: str) -> None:
                path = memory / rel
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text(f'---\ntitle: "{title}"\ncreated: "{created}"\n---\n# {title}\n', encoding="utf-8")

            note("alpha/Runs/2026-06-03-0900-first.md", "2026-06-03T18:00:00+02:00", "Evening work")
            note("alpha/Runs/2026-06-03-1200-noon.md", "2026-06-03T12:00:00+02:00", "Noon work")
            note("beta/Runs/2026-06-03-1500-tea.md", "2026-06-03T15:00:00+02:00", "Tea work")
            # A date from another day, or none that reads, leaves the file name in charge.
            note("beta/Runs/2026-06-02-1000-old.md", "2026-06-05T10:00:00+02:00", "Copied note")
            note("beta/Runs/2026-06-02-0900-odd.md", "soon", "Odd note")
            (memory / "alpha" / "Current Memory.md").write_text("# Current Memory\n\n- A fact.\n", encoding="utf-8")

            self.assertEqual(HOOK._recent_sessions(vault), [
                ("2026-06-03 18:00", "alpha", "Evening work"), ("2026-06-03 15:00", "beta", "Tea work"),
                ("2026-06-03 12:00", "alpha", "Noon work"), ("2026-06-02 10:00", "beta", "Copied note"),
                ("2026-06-02 09:00", "beta", "Odd note")])
            self.assertEqual(HOOK._recent_projects(vault), [("2026-06-03", "alpha"), ("2026-06-03", "beta")])
            with patch.object(HOOK, "_OVERVIEW_RUNS", 1):
                overview = HOOK._project_overview(vault, "alpha")
            self.assertIn("Evening work", overview)
            self.assertNotIn("Noon work", overview)

    def test_review_questions_are_recognised(self) -> None:
        for prompt in ("What should I work on next?", "what's left?", "Review this app",
                       "what are the priorities", "where are we with the project?",
                       "what do we tackle today", "can you review the state of the project"):
            self.assertTrue(HOOK._is_review_question(prompt), prompt)
        for prompt in ("fix the export progress bar", "Why does Export progress jump around?",
                       "review the PR comments on 58 and fix them " + "word " * 20,
                       "the left panel is cut off", "what is the left margin of the viewer",
                       "what happens next when export fails"):
            self.assertFalse(HOOK._is_review_question(prompt), prompt)

    def test_review_question_shows_the_project_summary_not_keyword_hits(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            vault = Path(tmp)
            folder = vault / "Project Memory" / "demo"
            (folder / "Runs").mkdir(parents=True)
            (folder / "Current Memory.md").write_text(
                '---\ntype: "current-memory"\n---\n# Current Memory\n\nParent note: [[x]]\n'
                "## High-Signal Memory\n- Export uses measured frame counts.\n", encoding="utf-8")
            (folder / "Open Questions.md").write_text(
                "# Open Questions\n\n## Open Questions\n- Track unknowns.\n"
                + "".join(f"- [[Runs/r{i}|r{i}]]: question {i}\n" for i in range(12)), encoding="utf-8")
            (folder / "Runs" / "2026-06-03-1015-ship.md").write_text("# Ship 0.3.3\n", encoding="utf-8")
            (folder / "Runs" / "2026-06-01-0900-old.md").write_text("# Old work\n", encoding="utf-8")

            payload = json.dumps({"prompt": "what should I work on next?", "cwd": tmp})
            with patch("sys.stdin") as stdin, patch.object(HOOK, "active_context", return_value=("/w", "Demo")), \
                    patch.object(HOOK, "_vault_path", return_value=vault), \
                    patch.object(HOOK.subprocess, "run") as run, \
                    patch("sys.stdout", new_callable=__import__("io").StringIO) as stdout:
                stdin.read.return_value = payload
                self.assertEqual(HOOK.main(), 0)
            run.assert_not_called()
            result = json.loads(stdout.getvalue())
            self.assertEqual(result["systemMessage"], "Memory: Demo summary and open questions")
            context = result["hookSpecificOutput"]["additionalContext"]
            self.assertIn("Export uses measured frame counts.", context)
            self.assertNotIn("Parent note", context)
            self.assertIn("question 11", context)
            self.assertNotIn("question 3:", context)
            self.assertNotIn("Track unknowns", context)
            self.assertLess(context.index("Ship 0.3.3"), context.index("Old work"))

    def test_review_question_without_project_memory_falls_back_to_search(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            self.assertEqual(HOOK._project_overview(Path(tmp), "demo"), "")

    def test_jev_gate_keeps_the_hook_quiet(self) -> None:
        gated = "Found 9 hits; none cleared the Jev threshold 0.30 (best 0.04)."
        payload = json.dumps({"prompt": "What is a good moussaka recipe with aubergine?", "cwd": tempfile.gettempdir()})
        completed = HOOK.subprocess.CompletedProcess([], 0, gated, "")
        with patch("sys.stdin") as stdin, patch.object(HOOK, "active_context", return_value=("/w", "demo")), \
                patch.object(HOOK.subprocess, "run", return_value=completed) as run, \
                patch("sys.stdout", new_callable=__import__("io").StringIO) as stdout:
            stdin.read.return_value = payload
            self.assertEqual(HOOK.main(), 0)
        self.assertEqual(stdout.getvalue(), "")
        argv = run.call_args.args[0]
        self.assertEqual(argv[argv.index("--min-jev") + 1], "0.50")

    def test_search_output_carries_the_end_of_turn_recording_rule(self) -> None:
        payload = json.dumps({"prompt": "Why does the compositor viewer flicker on resize?", "cwd": tempfile.gettempdir()})
        completed = HOOK.subprocess.CompletedProcess([], 0, "No matches found.", "")
        with patch("sys.stdin") as stdin, patch.object(HOOK, "active_context", return_value=("/w", "demo")), \
                patch.object(HOOK.subprocess, "run", return_value=completed), \
                patch("sys.stdout", new_callable=__import__("io").StringIO) as stdout:
            stdin.read.return_value = payload
            self.assertEqual(HOOK.main(), 0)
        # Nothing fits: no search header, no advice, only the recording rule.
        self.assertNotIn("Searched", stdout.getvalue())
        self.assertIn('obmem record-run --project "demo"', stdout.getvalue())

    def test_filler_years_percentages_and_project_name_are_not_keywords(self) -> None:
        query = HOOK._sanitize_query(
            "Demo audit: 46% of hits in 2026 echo; approve the next PR and report progress "
            "on the Kafka consumer lag fix before v2.3 ships", project="Demo")
        words = query.split()
        for noise in ("46%", "2026", "approve", "pr", "demo"):
            self.assertNotIn(noise, words)
        self.assertIn("kafka", words)
        self.assertIn("v2", " ".join(words))

    def test_words_inside_the_project_name_are_kept(self) -> None:
        self.assertIn("nuke", HOOK._sanitize_query("Why does the gizmo break on Nuke 17 loading", project="oklch-nuke").split())

    def test_topic_nouns_that_look_like_workflow_are_kept(self) -> None:
        for prompt, word in (("Next.js hydration error on the dashboard", "next"),
                             ("fix background removal in the keyer", "background"),
                             ("progress bar flickers on export", "progress")):
            self.assertIn(word, HOOK._sanitize_query(prompt, project="x").split())

    def test_after_compaction_older_own_notes_come_back(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            vault = Path(tmp)
            runs = vault / "Project Memory" / "demo" / "Runs"
            runs.mkdir(parents=True)
            (runs / "before.md").write_text('---\nsession: "s-1"\ncreated: "2026-11-10T10:00:00+00:00"\n---\n')
            (runs / "after.md").write_text('---\nsession: "s-1"\ncreated: "2026-11-10T12:00:00+00:00"\n---\n')
            output = ("  Project Memory/demo/Runs/before.md (score 9)\n"
                      "  Project Memory/demo/Runs/after.md (score 8)")
            from datetime import datetime
            since = datetime.fromisoformat("2026-11-10T11:00:00+00:00").timestamp()
            kept = HOOK._drop_own_session(output, vault, "s-1", since)
            self.assertIn("before.md", kept)
            self.assertNotIn("after.md", kept)

    def test_compaction_marker_round_trip(self) -> None:
        COMMON.mark_compacted("s-compact")
        self.assertGreater(COMMON.compacted_at("s-compact"), 0)
        self.assertEqual(COMMON.compacted_at("s-never"), 0.0)

    def test_hook_notes_are_not_auto_related(self) -> None:
        with patch.object(COMMON.subprocess, "run") as run:
            COMMON.record_run("/w", "demo", title="t", prompt="p", summary="s", actions="a", tags="x")
        self.assertIn("--no-auto-relate", run.call_args.args[0])

    def test_session_goes_by_environment_not_flag(self) -> None:
        with patch.object(COMMON.subprocess, "run") as run:
            COMMON.record_run("/w", "demo", title="t", prompt="p", summary="s", actions="a",
                              tags="x", session="s-9")
        self.assertNotIn("--session", run.call_args.args[0])
        self.assertEqual(run.call_args.kwargs["env"]["OBMEM_SESSION_ID"], "s-9")

    def test_at_most_two_numbers(self) -> None:
        query = HOOK._sanitize_query("Figures 1.43 2.71 3.14 9.99 for the kafka consumer", project="x")
        self.assertEqual(sum(1 for w in query.split() if w[0].isdigit()), 2)

    def test_notes_from_the_asking_session_are_dropped(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            vault = Path(tmp)
            runs = vault / "Project Memory" / "demo" / "Runs"
            runs.mkdir(parents=True)
            (runs / "own.md").write_text('---\ntype: "run"\nsession: "s-1"\n---\n# own\n')
            (runs / "other.md").write_text('---\ntype: "run"\nsession: "s-2"\n---\n# other\n')
            (runs / "old.md").write_text('---\ntype: "run"\n---\n# old\n')
            output = "\n".join([
                "Found 3 hits; showing 3.",
                "  Project Memory/demo/Runs/own.md (score 9)",
                "  Project Memory/demo/Runs/other.md (score 8)",
                "  Project Memory/demo/Runs/old.md (score 7)",
            ])
            kept = HOOK._drop_own_session(output, vault, "s-1")
            self.assertNotIn("own.md", kept)
            self.assertIn("other.md", kept)
            self.assertIn("old.md", kept)
            self.assertEqual(HOOK._drop_own_session(output, vault, ""), output)

    def test_clean_excerpt_drops_frontmatter_nav_and_related(self) -> None:
        note = """---
type: "run"
---

# Fix export

Parent note: [[Home]]
MOC: [[MOC]]

## Summary
Progress uses measured counts.



## Related
- [[Other]]

[Excerpt: characters 0:300 of 900. use --offset 300 to continue.]
"""
        excerpt = HOOK._clean_excerpt(note)
        self.assertTrue(excerpt.startswith("# Fix export"))
        self.assertIn("Progress uses measured counts.", excerpt)
        for gone in ("type:", "Parent note", "MOC:", "Related", "[Excerpt", "\n\n\n"):
            self.assertNotIn(gone, excerpt)
        self.assertEqual(len(HOOK._clean_excerpt("x" * 5000, 100)), 100)

    def test_long_note_excerpt_shows_the_matching_line(self) -> None:
        # A decision register: the decision a search matched sits far below the opening.
        filler = "".join(f"- Older decision {i} about something unrelated.\n" for i in range(80))
        note = ("# Decisions\n\n## Decision Register\n" + filler
                + "- Keep the read cache half float; data layers stay half.\n"
                + "".join(f"- Later decision {i}.\n" for i in range(5))
                + "\n## Related\n- [[Cache notes]] about half float cache\n")
        old = HOOK._clean_excerpt(note, 500)
        self.assertNotIn("half float", old)
        new = HOOK._clean_excerpt(note, 500, query="cache half float")
        self.assertIn("Keep the read cache half float", new)
        self.assertTrue(new.startswith("# Decisions\n..."))
        self.assertLessEqual(len(new), 500)
        # The Related list is still dropped, even though it matches too.
        self.assertNotIn("Cache notes", new)

    def test_excerpt_keeps_a_section_after_the_link_lists(self) -> None:
        # Decisions restored below the Related list must still be shown.
        note = ("# Decisions\n\n## Decision Register\n- Keep the queue serial.\n\n"
                "## Related Topics\n- [[UI]]\n\n## Source Runs\n- [[run-1]]: old run\n\n"
                "## Related\n- [[Other]]\n\n## Restored entries\n"
                "- Weekly email App Units include free/promo units.\n")
        excerpt = HOOK._clean_excerpt(note)
        self.assertIn("Keep the queue serial.", excerpt)
        self.assertIn("free/promo units", excerpt)
        for gone in ("Related", "Source Runs", "[[UI]]", "run-1", "[[Other]]"):
            self.assertNotIn(gone, excerpt)

    def test_excerpt_window_matches_other_forms_of_a_keyword(self) -> None:
        # Every line names Alex; only the answer also holds "question", in
        # the singular, while the keyword is "questions".
        filler = "".join(f"- Alex picked option {i} for an unrelated thing.\n" for i in range(80))
        note = ("# Decisions\n\n## Decision Register\n" + filler
                + "- Every question to Alex goes through the review form.\n" + filler)
        excerpt = HOOK._clean_excerpt(note, 600, query="questions alex")
        self.assertIn("Every question to Alex goes through the review form", excerpt)
        # A stem that would be a common word keeps its last letter.
        self.assertEqual(HOOK._term_stem("theme"), "theme")
        for short in ("uses", "news", "rule", "status", "process", "need"):
            self.assertEqual(HOOK._term_stem(short), short)

    def test_excerpt_stems_cover_every_form_search_matches(self) -> None:
        # The search (obmem) and the excerpt (this hook) must agree on what
        # counts as the same word, or the hook shows a line the search did not
        # rank on. The hook cannot import obmem, so this guards the two copies.
        from scripts.obsidian_memory import _word_forms_regex
        families = (
            "question questions questioned questioning", "source sources sourced sourcing",
            "rule rules ruled ruling", "fix fixes fixed fixing", "test tests tested testing testers",
            "stop stops stopped stopping", "query queries queried querying", "build builds building",
            "merge merges merged merging", "class classes", "release releases released releasing",
            "decide decides decided deciding", "apply applies applied applying", "link links linked",
        )
        for family in families:
            words = family.split()
            for keyword in words:
                forms = _word_forms_regex(keyword)
                if not forms:
                    continue
                same = re.compile(rf"\b{forms}\b", re.IGNORECASE)
                patterns = HOOK._query_terms(keyword)
                for word in words:
                    if same.search(word):
                        with self.subTest(keyword=keyword, word=word):
                            self.assertTrue(any(p.search(word) for p in patterns))
        for keyword, other in (("display", "displays"), ("display", "displayed"), ("deploy", "deploys"),
                               ("stuffed", "stuff"), ("staffed", "staffs"), ("deployed", "deploy"),
                               ("cat", "cat"), ("quizzed", "quiz"), ("buzzed", "buzz"), ("buzzing", "buzzes")):
            with self.subTest(keyword=keyword, other=other):
                self.assertTrue(any(p.search(other) for p in HOOK._query_terms(keyword)))
        # A short stem must not reach other words that merely start with it.
        for keyword, other in (("added", "address"), ("series", "server"), ("string", "strategy"),
                               ("saved", "savvy"), ("coding", "codex"), ("applies", "application"),
                               ("story", "storage"), ("based", "basic"), ("cat", "cater"),
                               ("pin", "pine"), ("car", "care")):
            with self.subTest(keyword=keyword, other=other):
                self.assertFalse(any(p.search(other) for p in HOOK._query_terms(keyword)))

    def test_excerpt_keeps_opening_when_match_is_already_there_or_absent(self) -> None:
        note = "# Fix export\n- Progress uses measured counts.\n" + "- filler line\n" * 100
        opening = HOOK._clean_excerpt(note, 300)
        self.assertEqual(HOOK._clean_excerpt(note, 300, query="measured counts"), opening)
        self.assertEqual(HOOK._clean_excerpt(note, 300, query="nowhere zebra"), opening)
        short = "# Short\nThe whole note fits."
        self.assertEqual(HOOK._clean_excerpt(short, 300, query="fits"), short)

    def test_excerpt_window_edge_cases(self) -> None:
        filler = "- filler line\n" * 100
        # A title holding the search words must not win the match.
        note = "# Decision register: billing\n" + filler + "- Billing register moves to the new ledger.\n"
        excerpt = HOOK._clean_excerpt(note, 400, query="billing register")
        self.assertIn("moves to the new ledger", excerpt)
        self.assertTrue(excerpt.startswith("# Decision register: billing\n..."))
        # No H1: the first line still leads, so the notice names the note.
        bare = "Plain first line\n" + filler + "- The ledger decision.\n"
        excerpt = HOOK._clean_excerpt(bare, 400, query="ledger decision")
        self.assertTrue(excerpt.startswith("Plain first line\n..."))
        self.assertIn("The ledger decision.", excerpt)
        # A pasted prompt as title is cut; the excerpt stays within the limit.
        long_title = "# " + "word " * 600 + "\n" + filler + "- The ledger decision.\n"
        excerpt = HOOK._clean_excerpt(long_title, 400, query="ledger decision")
        self.assertLessEqual(len(excerpt), 400)
        self.assertIn("The ledger decision.", excerpt)
        # One huge line: the window centres on the keyword.
        huge = "# Data\n" + filler + "x" * 3000 + " ledger decision " + "y" * 3000 + "\n"
        excerpt = HOOK._clean_excerpt(huge, 400, query="ledger decision")
        self.assertLessEqual(len(excerpt), 400)
        self.assertIn("ledger decision", excerpt)

    def test_top_notes_are_injected_as_excerpts(self) -> None:
        search = """Found 3 hits; showing 3. Ranked by Jev.
  Project Memory/demo/Topics/Export.md (score 9; Jev 0.9; best)
  Project Memory/demo/Topics/Render.md (score 8; Jev 0.8)
  Project Memory/demo/Topics/Other.md (score 7; Jev 0.7)
"""
        def fake_run(argv, **_kwargs):
            if argv[1] == "search":
                return HOOK.subprocess.CompletedProcess(argv, 0, search, "")
            path = argv[argv.index("--path") + 1]
            return HOOK.subprocess.CompletedProcess(argv, 0, f"# {path}\nbody of {path}\n", "")

        payload = json.dumps({"prompt": "Why does Export progress jump around?", "cwd": tempfile.gettempdir()})
        with patch("sys.stdin") as stdin, patch.object(HOOK, "active_context", return_value=("/w", "demo")), \
                patch.object(HOOK.subprocess, "run", side_effect=fake_run) as run, \
                patch("sys.stdout", new_callable=__import__("io").StringIO) as stdout:
            stdin.read.return_value = payload
            self.assertEqual(HOOK.main(), 0)
        result = json.loads(stdout.getvalue())
        self.assertEqual(result["systemMessage"], "Memory: read 2 of 3 matching notes: Project Memory/demo/Topics/Export.md; Project Memory/demo/Topics/Render.md")
        self.assertEqual(result["hookSpecificOutput"]["hookEventName"], "UserPromptSubmit")
        out = result["hookSpecificOutput"]["additionalContext"]
        self.assertIn("body of Project Memory/demo/Topics/Export.md", out)
        self.assertIn("body of Project Memory/demo/Topics/Render.md", out)
        self.assertNotIn("body of Project Memory/demo/Topics/Other.md", out)
        # One search in this project, one across all projects, two notes read.
        self.assertEqual(run.call_count, 4)
        scopes = [c.args[0] for c in run.call_args_list if c.args[0][1] == "search"]
        self.assertTrue(any("--all-projects" in argv for argv in scopes))
        self.assertTrue(any("--project" in argv for argv in scopes))
        self.assertNotIn("another project", out)

    def test_other_project_note_is_added_when_it_ranks_first(self) -> None:
        own = """Found 2 hits; showing 2. Ranked by keyword.
  Project Memory/demo/Topics/Export.md (score 9; best)
  Project Memory/demo/Topics/Render.md (score 8)
"""
        everywhere = """Found 3 hits; showing 3. Ranked by keyword.
  Project Memory/other-app/Topics/Login.md (score 12; best)
  Project Memory/demo/Topics/Export.md (score 9)
  Project Memory/demo/Topics/Render.md (score 8)
"""
        reads = {}

        def fake_run(argv, **_kwargs):
            if argv[1] == "search":
                out = everywhere if "--all-projects" in argv else own
                return HOOK.subprocess.CompletedProcess(argv, 0, out, "")
            path = argv[argv.index("--path") + 1]
            reads[path] = argv
            return HOOK.subprocess.CompletedProcess(argv, 0, f"# {path}\nbody of {path}\n", "")

        payload = json.dumps({"prompt": "How does the login token refresh?", "cwd": tempfile.gettempdir()})
        with patch("sys.stdin") as stdin, patch.object(HOOK, "active_context", return_value=("/w", "demo")), \
                patch.object(HOOK.subprocess, "run", side_effect=fake_run), \
                patch("sys.stdout", new_callable=__import__("io").StringIO) as stdout:
            stdin.read.return_value = payload
            self.assertEqual(HOOK.main(), 0)
        out = json.loads(stdout.getvalue())["hookSpecificOutput"]["additionalContext"]
        for name in ("other-app/Topics/Login", "demo/Topics/Export", "demo/Topics/Render"):
            self.assertIn(f"body of Project Memory/{name}.md", out)
        self.assertIn("from another project", out)
        self.assertEqual(set(reads), {
            "Project Memory/other-app/Topics/Login.md",
            "Project Memory/demo/Topics/Export.md",
            "Project Memory/demo/Topics/Render.md",
        })

    def _searches_for(self, prompt):
        """The obmem search commands the hook runs for ``prompt``."""
        calls = []

        def fake_run(argv, **_kwargs):
            calls.append(argv)
            return HOOK.subprocess.CompletedProcess(argv, 0, "", "")

        payload = json.dumps({"prompt": prompt, "cwd": tempfile.gettempdir()})
        with patch("sys.stdin") as stdin, patch.object(HOOK, "active_context", return_value=("/w", "demo")), \
                patch.object(HOOK.subprocess, "run", side_effect=fake_run), \
                patch("sys.stdout", new_callable=__import__("io").StringIO):
            stdin.read.return_value = payload
            self.assertEqual(HOOK.main(), 0)
        return [argv for argv in calls if argv[1] == "search"]

    def test_messages_from_tools_and_sessions_are_not_searched(self) -> None:
        for prompt in (
            "<task-notification>\n<task-id>b1</task-id>\nBackground export render finished with errors",
            '<cross-session-message from="uds:/tmp/x.sock">Check the export render settings</cross-session-message>',
            "Another Claude session sent a message:\nCheck the export render settings",
            "This session is being continued from a previous conversation. Export render settings work",
            "[Subagent hand-back] The text below is the final report of a subagent.\n"
            "  Export render settings checked at render.py:1038",
            '<agent-message from="reviewer">\n[Subagent hand-back] The text below is the final report.\n'
            "  Export render settings checked at render.py:1038\n</agent-message>",
        ):
            with self.subTest(prompt=prompt[:30]):
                self.assertEqual(self._searches_for(prompt), [])
        self.assertEqual(len(self._searches_for("Why do the export render settings reset?")), 2)

    def test_a_prompt_starting_with_a_dash_still_searches(self) -> None:
        searches = self._searches_for("--limit=abc why do the export render settings reset?")
        self.assertEqual(len(searches), 2)
        for search in searches:
            self.assertTrue(any(part.startswith("--intent=--limit=abc") for part in search), search)
            self.assertFalse(search[search.index("--query") + 1].startswith("-"))

    def test_a_dropped_name_is_kept_when_one_topic_word_is_left(self) -> None:
        # The project ("demo") and a listed name are dropped while other words
        # remain, but put back when only one topic word would be searched.
        with self._ignore(["Alice"]):
            searches = self._searches_for("should we merge demo PR 1?")
            self.assertEqual(len(searches), 2)
            self.assertEqual(searches[0][searches[0].index("--query") + 1].split(), ["merge", "demo"])
            searches = self._searches_for("how should questions for Alice be asked?")
            self.assertEqual(searches[0][searches[0].index("--query") + 1].split(), ["questions", "alice"])
            searches = self._searches_for("Why does the demo export render reset for Alice?")
            query = searches[0][searches[0].index("--query") + 1].split()
            self.assertNotIn("demo", query)
            self.assertNotIn("alice", query)
            # Names alone are not a topic: still no search.
            self.assertEqual(self._searches_for("thanks Alice, demo is good now"), [])

    def test_ignore_file_skip_entries_stop_the_search(self) -> None:
        with self._ignore([r"skip:^\[Robot\b", "skip:reply (quiet", "skip:", "skip:   ", "Alice"]):
            self.assertEqual(self._searches_for("[Robot: nightly] export render settings changed"), [])
            # Broken or empty patterns are ignored, and skip lines add no ignored words.
            searches = self._searches_for("Why do the export render settings reset for skip?")
        self.assertEqual(len(searches), 2)
        self.assertIn("skip", searches[0][searches[0].index("--query") + 1])

    def test_other_project_hit_only_when_it_outranks_this_project(self) -> None:
        other = "  Project Memory/other-app/Topics/Login.md (score 12)"
        own = "  Project Memory/demo/Topics/Export.md (score 9)"
        self.assertEqual(HOOK._other_project_hit(f"{other}\n{own}", "Demo"), other)
        self.assertEqual(HOOK._other_project_hit(f"{own}\n{other}", "Demo"), "")
        self.assertEqual(HOOK._other_project_hit("", "Demo"), "")
        # Indexes, run logs and synced memory copies are never the extra note.
        skipped = "\n".join([
            "  Project Memory/other-app/Run Log.md (score 20)",
            "  Project Memory/other-app/MOC.md (score 19)",
            "  Project Memory/other-app/Topics/memory-sync-abc.md (score 18)",
        ])
        self.assertEqual(HOOK._other_project_hit(f"{skipped}\n{own}\n{other}", "Demo"), "")
        self.assertEqual(HOOK._other_project_hit(f"{skipped}\n{other}", "Demo"), other)
        # Project names compare the way obmem names their folders.
        self.assertEqual(HOOK._other_project_hit("  Project Memory/my-app/Topics/A.md (score 3)", "My App"), "")

    def test_other_project_hit_has_to_be_as_relevant_as_this_projects_notes(self) -> None:
        def pick(theirs: str, *ours: str) -> bool:
            own = "\n".join(f"  Project Memory/demo/Topics/N{i}.md (score 9; Jev {jev})" for i, jev in enumerate(ours))
            other = f"  Project Memory/other-app/Topics/Login.md (score 442; Jev {theirs}; best)"
            return bool(HOOK._other_project_hit(f"{other}\n{own}", "Demo", own))

        self.assertTrue(pick("0.98"))
        self.assertTrue(pick("0.98", "0.60", "0.98"))
        self.assertTrue(pick("0.90", "0.95"))  # about as relevant
        self.assertFalse(pick("0.80", "0.60", "0.97"))
        self.assertFalse(pick("0.56"))  # shared words, loosely related
        self.assertTrue(pick("0.83", "0.93"))  # exactly the allowed distance

        weak = "  Project Memory/a/Topics/Weak.md (score 900; Jev 0.56; best)"
        good = "  Project Memory/b/Topics/Good.md (score 300; Jev 0.98)"
        self.assertEqual(HOOK._other_project_hit(f"{weak}\n{good}", "Demo"), good)
        # This project's copies of memory files are not shown, so they set no bar.
        copy = "  Project Memory/demo/Topics/memory-sync-x.md (score 9; Jev 0.99)"
        self.assertEqual(HOOK._other_project_hit("  Project Memory/b/N.md (score 3; Jev 0.85)", "Demo", copy)[:20],
                         "  Project Memory/b/N")
        # Jev ranked this project's notes but did not answer for all projects.
        ours = "  Project Memory/demo/Topics/N.md (score 9; Jev 0.60)"
        for own in (ours, "3 notes matched; none cleared the Jev threshold"):
            self.assertEqual(HOOK._other_project_hit("  Project Memory/b/N.md (score 300)", "Demo", own), "")

    def test_jev_min_env_override_is_clamped(self) -> None:
        with patch.dict(os.environ, {"OBMEM_JEV_MIN": "0.5"}):
            self.assertEqual(HOOK._jev_min(), 0.5)
        with patch.dict(os.environ, {"OBMEM_JEV_MIN": "7"}):
            self.assertEqual(HOOK._jev_min(), 1.0)
        with patch.dict(os.environ, {"OBMEM_JEV_MIN": "nope"}):
            self.assertEqual(HOOK._jev_min(), 0.50)

    def test_sanitize_query_never_searches_secrets(self) -> None:
        query = HOOK._sanitize_query(f"Use this key {FAKE_KEY} for Jev ranking")
        self.assertNotIn("0123456789abcdef", query)
        self.assertNotIn("apikey", query)
        self.assertIn("jev", query.split())

    def test_sanitize_query_prefers_named_things_over_filler(self) -> None:
        query = HOOK._sanitize_query("Ok anything obvious to improve with this obmem skill or `set-search-ranker` and Jev?")
        words = query.split()
        self.assertIn("jev", words)
        self.assertIn("ranker", words)
        for filler in ("anything", "obvious", "improve"):
            self.assertNotIn(filler, words)

    def test_sanitize_query_ignores_capitalised_sentence_starts(self) -> None:
        query = HOOK._sanitize_query("Please check the Nuke gizmo. Colour pipeline broke in OKLCH")
        self.assertEqual(set(query.split()[:2]), {"nuke", "oklch"})


    def _ignore(self, lines):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        path = Path(tmp.name) / "query-ignore.txt"
        path.write_text("\n".join(lines))
        return patch.dict(os.environ, {"OBMEM_QUERY_IGNORE_FILE": str(path)})

    def test_session_message_searches_the_topic_not_the_people(self) -> None:
        prompt = ('Another Claude session sent a message:\n<cross-session-message from="uds:/tmp/x.sock" '
                  'from-name="Lead" from-mode="prompting">\nAlice: Bob wants testers on Acme Pay for '
                  'free, set up the free tester sale. SendMessage me when done.</cross-session-message>')
        with self._ignore(["# people", "Alice", "Bob"]):
            words = HOOK._sanitize_query(prompt).split()
        self.assertIn("sale", words)
        for noise in ("alice", "bob", "lead", "sendmessage", "cross", "session", "message", "uds"):
            self.assertNotIn(noise, words)

    def test_listed_names_dropped_only_when_written_as_names(self) -> None:
        with self._ignore(["Rose Smith", "standup", r"re:\(sent from [^)]*\)"]):
            words = HOOK._sanitize_query("Ask Rose about the rose gold shader before standup (sent from phone)").split()
        self.assertIn("rose", words)
        self.assertIn("shader", words)
        for noise in ("smith", "standup", "phone"):
            self.assertNotIn(noise, words)
        with self._ignore(["Rose"]):
            self.assertNotIn("rose", HOOK._sanitize_query("Rose: fix the shader loader now").split())

    def test_money_and_version_tokens_survive(self) -> None:
        with self._ignore([]):
            words = HOOK._sanitize_query("Create a $0 sale on Acme Pay so testers get it free").split()
            self.assertIn("$0", words)
            self.assertIn("sale", words)
            words = HOOK._sanitize_query("[Reminder: Widget 1.5 store review] check mail").split()
            self.assertIn("1.5", words)
            self.assertNotIn("reminder", words)
            self.assertNotIn("2", HOOK._sanitize_query("fix 2 bugs in the export queue").split())

    def test_typed_prompt_keeps_messaging_words_as_topic(self) -> None:
        # Without a relayed-message wrapper these words are the subject, not delivery noise.
        words = HOOK._sanitize_query("Fix the agent message session timeout").split()
        for topic in ("message", "session", "agent"):
            self.assertIn(topic, words)

    def test_typed_prompt_keeps_versions_but_not_bare_numbers(self) -> None:
        words = HOOK._sanitize_query("Why does the 2.4.1 build return 404 when exporting thumbnails?").split()
        self.assertEqual(words[0], "2.4.1")
        self.assertNotIn("404", words)
        self.assertIn("thumbnails", words)

    def test_counts_ids_and_measures_are_not_keywords(self) -> None:
        words = HOOK._sanitize_query(
            "PR 32 has 300 tests; run kwdovhnz0m8aaaac8sw0zg on the 16gb box at 30fps for h264 export",
            project="x").split()
        for noise in ("32", "300", "kwdovhnz0m8aaaac8sw0zg", "16gb", "30fps"):
            self.assertNotIn(noise, words)
        self.assertIn("h264", words)
        self.assertIn("export", words)

    def test_notice_words_are_dropped_only_inside_a_notice(self) -> None:
        notice = HOOK._sanitize_query(
            "Background command \"release build\" completed (exit code 0) for the subagent shader cache",
            project="x").split()
        for noise in ("background", "completed", "subagent"):
            self.assertNotIn(noise, notice)
        self.assertIn("shader", notice)
        typed = HOOK._sanitize_query("fix background removal once the render completed", project="x").split()
        self.assertIn("background", typed)

    def test_missing_ignore_file_fails_open(self) -> None:
        with patch.dict(os.environ, {"OBMEM_QUERY_IGNORE_FILE": "/nonexistent/obmem-ignore.txt"}):
            self.assertIn("nuke", HOOK._sanitize_query("Bob: the Nuke gizmo colour pipeline broke").split())


class HookCommonTests(unittest.TestCase):
    def test_redact_secrets_covers_common_shapes(self) -> None:
        text = (
            f"key {FAKE_KEY} and sk-ant-{'a1' * 20} and Authorization: Bearer {'x9' * 12} "
            "TYPESAFE_API_KEY=supersecretvalue1"
        )
        redacted = COMMON.redact_secrets(text)
        for secret in (FAKE_KEY, "a1a1a1a1", "x9x9x9x9", "supersecretvalue1"):
            self.assertNotIn(secret, redacted)
        self.assertIn("TYPESAFE_API_KEY=", redacted)

    def test_redact_secrets_keeps_note_slugs_and_uuids(self) -> None:
        text = "Runs/2026-01-02-0304-retry-queue-fix-for-export-worker.md 123e4567-e89b-12d3-a456-426614174000"
        self.assertEqual(COMMON.redact_secrets(text), text)

    def test_project_root_prefers_launch_dir_over_cwd(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            sub = Path(tmp) / "vault" / "Project Memory"
            sub.mkdir(parents=True)
            with patch.dict(os.environ, {"CLAUDE_PROJECT_DIR": tmp}):
                self.assertEqual(COMMON.project_root({"cwd": str(sub)}), str(Path(tmp).resolve()))
            with patch.dict(os.environ, {"CLAUDE_PROJECT_DIR": ""}):
                self.assertEqual(COMMON.project_root({"cwd": str(sub)}), str(sub.resolve()))

    def test_hooks_disabled_by_env_or_marker_file(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            with patch.dict(os.environ, {"OBMEM_HOOKS": ""}):
                self.assertFalse(COMMON.hooks_disabled(tmp))
                (Path(tmp) / ".obmem-off").touch()
                self.assertTrue(COMMON.hooks_disabled(tmp))
            with patch.dict(os.environ, {"OBMEM_HOOKS": "off"}):
                self.assertTrue(COMMON.hooks_disabled(tempfile.gettempdir()))

    def _transcript(self, entries):
        handle = tempfile.NamedTemporaryFile("w", suffix=".jsonl", delete=False)
        for entry in entries:
            handle.write(json.dumps(entry) + "\n")
        handle.close()
        self.addCleanup(os.unlink, handle.name)
        return handle.name

    def test_last_turn_reads_prompt_reply_and_edits(self) -> None:
        path = self._transcript([
            {"type": "user", "message": {"content": "old prompt"}},
            {"type": "assistant", "message": {"content": [{"type": "text", "text": "old reply"}]}},
            {"type": "user", "message": {"content": "fix the export hook"}},
            {"type": "assistant", "message": {"content": [
                {"type": "tool_use", "name": "Read", "input": {"file_path": "/a.py"}},
                {"type": "tool_use", "name": "Edit", "input": {"file_path": "/b.py"}},
            ]}},
            {"type": "user", "message": {"content": [{"type": "tool_result", "content": "ok"}]}},
            {"type": "assistant", "message": {"content": [{"type": "text", "text": "Fixed it."}]}},
        ])
        turn = COMMON.last_turn(path)
        self.assertEqual(turn["prompt"], "fix the export hook")
        self.assertEqual(turn["assistant"], "Fixed it.")
        self.assertEqual(turn["edited_files"], ["/b.py"])

    def test_recent_prompts_skip_tool_results_and_meta(self) -> None:
        path = self._transcript([
            {"type": "user", "message": {"content": "first"}},
            {"type": "user", "isMeta": True, "message": {"content": "meta"}},
            {"type": "user", "message": {"content": [{"type": "tool_result", "content": "x"}]}},
            {"type": "user", "message": {"content": "<command-name>/clear</command-name>"}},
            {"type": "user", "message": {"content": "second"}},
        ])
        self.assertEqual(COMMON.recent_prompts(path), ["first", "second"])

    def test_session_message_starts_its_own_turn(self) -> None:
        # The auto note used to pair the typed question with the reply to a later message.
        path = self._transcript([
            {"type": "user", "uuid": "u1", "origin": {"kind": "human"}, "message": {"content": "Is the worker stuck?"}},
            {"type": "assistant", "message": {"content": [
                {"type": "tool_use", "name": "Edit", "input": {"file_path": "/notes.md"}},
                {"type": "text", "text": "Asked the worker."}]}},
            {"type": "user", "uuid": "u2", "isMeta": True,
             "origin": {"kind": "peer", "name": "Worker", "body": "Build final"},
             "message": {"content": 'Another Claude session sent a message:\n<cross-session-message from="x">'
                                    "Build final</cross-session-message>"}},
            {"type": "assistant", "message": {"content": [{"type": "text", "text": "Build 1.0.0 is finished."}]}},
        ])
        turn = COMMON.last_turn(path)
        self.assertEqual(turn["prompt"], "Message from Worker: Build final")
        self.assertEqual(turn["assistant"], "Build 1.0.0 is finished.")
        self.assertEqual(turn["edited_files"], [])
        self.assertEqual(turn["start_id"], "u2")

    def test_task_notice_and_labelled_prompts_start_turns(self) -> None:
        notice = ("<task-notification>\n<task-id>b1</task-id>\n<status>completed</status>\n"
                  "<summary>Background command \"make test\" completed (exit code 0)</summary>\n</task-notification>")
        path = self._transcript([
            {"type": "user", "origin": {"kind": "human"}, "message": {"content": "[Reminder: Daily brief] read mail"}},
            {"type": "user", "origin": {"kind": "task-notification"}, "message": {"content": notice}},
        ])
        self.assertEqual(COMMON.last_turn(path)["prompt"],
                         'Background task: Background command "make test" completed (exit code 0)')

    def test_skill_and_reminder_meta_entries_do_not_start_turns(self) -> None:
        path = self._transcript([
            {"type": "user", "origin": {"kind": "human"}, "message": {"content": "fix export"}},
            {"type": "user", "isMeta": True, "message": {"content": "Base directory for this skill: x"}},
            {"type": "user", "isMeta": True, "message": {"content": "<system-reminder>x</system-reminder>"}},
        ])
        self.assertEqual(COMMON.last_turn(path)["prompt"], "fix export")

    def test_message_arriving_mid_turn_stays_part_of_that_turn(self) -> None:
        notice = "<task-notification><summary>Background command done</summary></task-notification>"
        path = self._transcript([
            {"type": "user", "uuid": "u1", "origin": {"kind": "human"}, "message": {"content": "fix export"}},
            {"type": "assistant", "message": {"content": [{"type": "tool_use", "name": "Edit", "input": {"file_path": "/a.py"}}]}},
            {"type": "user", "message": {"content": [{"type": "tool_result", "content": "ok"}]}},
            {"type": "user", "origin": {"kind": "task-notification"}, "message": {"content": notice}},
            {"type": "assistant", "message": {"content": [{"type": "tool_use", "name": "Edit", "input": {"file_path": "/b.py"}}]}},
            {"type": "user", "message": {"content": [{"type": "tool_result", "content": "ok"}]}},
            {"type": "assistant", "message": {"content": [{"type": "text", "text": "Done."}]}},
        ])
        turn = COMMON.last_turn(path)
        self.assertEqual(turn["prompt"], "fix export")
        self.assertEqual(turn["edited_files"], ["/a.py", "/b.py"])

    def test_interrupt_and_meta_entries_never_start_turns(self) -> None:
        path = self._transcript([
            {"type": "user", "origin": {"kind": "human"}, "message": {"content": "fix export"}},
            {"type": "user", "origin": {"kind": "human"}, "message": {"content": "[Request interrupted by user]"}},
            {"type": "user", "origin": {"kind": "human"}, "isMeta": True, "message": {"content": "<local-command-caveat>x"}},
        ])
        self.assertEqual(COMMON.last_turn(path)["prompt"], "fix export")

    def test_odd_transcript_shapes_do_not_crash(self) -> None:
        path = self._transcript([
            {"type": "user", "message": "not a dict"},
            {"type": "user", "message": {"content": "go"}},
            {"type": "assistant", "message": {"content": [
                {"type": "tool_use", "name": "Edit", "input": ["x"]}, {"type": "text", "text": None}, "junk"]}},
        ])
        self.assertEqual(COMMON.last_turn(path)["prompt"], "go")

    def _record_run_turn(self, is_error, output="Recorded run note: Project Memory/x/Runs/a.md"):
        return self._transcript([
            {"type": "user", "message": {"content": "ship it"}},
            {"type": "assistant", "message": {"content": [
                {"type": "tool_use", "id": "t1", "name": "Bash", "input": {"command": 'obmem record-run --project "X" --title t'}}]}},
            {"type": "user", "message": {"content": [{"type": "tool_result", "tool_use_id": "t1", "is_error": is_error, "content": output}]}},
        ])

    def test_last_turn_notices_a_manual_record_run(self) -> None:
        self.assertTrue(COMMON.last_turn(self._record_run_turn(False))["recorded"])

    def test_record_run_with_output_cut_from_the_top_still_counts(self) -> None:
        output = "  linked: Project Memory/x/Runs/b.md\nAuto-audit: skipped (2/5 runs)."
        self.assertTrue(COMMON.last_turn(self._record_run_turn(False, output=output))["recorded"])

    def test_record_run_usage_error_does_not_count(self) -> None:
        output = "obmem record-run: error: the following arguments are required: --prompt"
        self.assertFalse(COMMON.last_turn(self._record_run_turn(False, output=output))["recorded"])

    def test_command_merely_mentioning_record_run_does_not_count(self) -> None:
        self.assertFalse(COMMON.last_turn(self._record_run_turn(False, output="SKILL.md:12: obmem record-run"))["recorded"])

    def test_idle_notice_mid_turn_stays_in_that_turn(self) -> None:
        path = self._transcript([
            {"type": "user", "origin": {"kind": "human"}, "message": {"content": "fix export"}},
            {"type": "assistant", "message": {"content": [{"type": "tool_use", "name": "Edit", "input": {"file_path": "/a.py"}}]}},
            {"type": "user", "message": {"content": [{"type": "tool_result", "content": "ok"}]}},
            {"type": "user", "isMeta": True, "message": {"content": "[Cross-session idle notice] worker is idle"}},
            {"type": "assistant", "message": {"content": [{"type": "text", "text": "Done."}]}},
        ])
        turn = COMMON.last_turn(path)
        self.assertEqual(turn["prompt"], "fix export")
        self.assertEqual(turn["edited_files"], ["/a.py"])

    def test_failed_record_run_does_not_count(self) -> None:
        self.assertFalse(COMMON.last_turn(self._record_run_turn(True))["recorded"])

    def test_concurrent_sessions_keep_their_own_dedup_state(self) -> None:
        with tempfile.TemporaryDirectory() as tmp, patch.dict(os.environ, {"OBMEM_STOP_STATE": tmp}):
            COMMON.mark_turn_logged("s1", "u1")
            COMMON.mark_turn_logged("s2", "u9")
            self.assertTrue(COMMON.turn_already_logged("s1", "u1"))
            self.assertTrue(COMMON.turn_already_logged("s2", "u9"))
            self.assertFalse(COMMON.turn_already_logged("s1", "u2"))


class StopHookTests(unittest.TestCase):
    def test_question_only_turns_are_not_logged_by_default(self) -> None:
        with tempfile.NamedTemporaryFile("w", suffix=".jsonl", delete=False) as handle:
            handle.write(json.dumps({"type": "user", "message": {"content": "what is obmem?"}}) + "\n")
        self.addCleanup(os.unlink, handle.name)
        payload = json.dumps({"transcript_path": handle.name, "cwd": tempfile.gettempdir()})
        with patch.dict(os.environ, {"OBMEM_STOP_LOG": ""}), patch("sys.stdin") as stdin, \
                patch.object(STOP, "record_run") as record_run:
            stdin.read.return_value = payload
            self.assertEqual(STOP.main(), 0)
            record_run.assert_not_called()

    def _run_stop(self, entries, session="s1"):
        handle = tempfile.NamedTemporaryFile("w", suffix=".jsonl", delete=False)
        for entry in entries:
            handle.write(json.dumps(entry) + "\n")
        handle.close()
        self.addCleanup(os.unlink, handle.name)
        payload = json.dumps({"transcript_path": handle.name, "session_id": session, "cwd": tempfile.gettempdir()})
        ok = __import__("subprocess").CompletedProcess([], 0, "", "")
        with patch("sys.stdin") as stdin, patch.object(STOP, "record_run", return_value=ok) as record_run, \
                patch.object(STOP, "active_context", return_value=("/w", "Demo")):
            stdin.read.return_value = payload
            STOP.main()
        return record_run

    def _state(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        wrappers = Path(tmp.name) / "wrapper-prompts.txt"
        wrappers.write_text("\\[Build\\b[^\\]]{0,60}\\]\n", encoding="utf-8")
        return patch.dict(os.environ, {"OBMEM_STOP_LOG": "", "OBMEM_STOP_STATE": str(Path(tmp.name) / "seen"),
                                       "OBMEM_WRAPPER_PROMPTS_FILE": str(wrappers)})

    EDIT_TURN = [
        {"type": "user", "uuid": "u1", "origin": {"kind": "human"}, "message": {"content": "fix the export hook"}},
        {"type": "assistant", "message": {"content": [
            {"type": "tool_use", "name": "Edit", "input": {"file_path": "/b.py"}},
            {"type": "text", "text": "Fixed."}]}},
    ]

    def test_same_turn_is_logged_once_even_if_stop_fires_again(self) -> None:
        with self._state():
            self.assertEqual(self._run_stop(self.EDIT_TURN).call_count, 1)
            # An unrecognised wake (e.g. a relay) adds no new turn start: no second note.
            later = self.EDIT_TURN + [
                {"type": "user", "isMeta": True, "message": {"content": "<relay from=\"c\">ping</relay>"}},
                {"type": "assistant", "message": {"content": [{"type": "text", "text": "ok"}]}},
            ]
            self.assertEqual(self._run_stop(later).call_count, 0)
            # Another session's turn with the same start id is still logged.
            self.assertEqual(self._run_stop(self.EDIT_TURN, session="s2").call_count, 1)

    def test_session_message_after_edit_turn_is_not_relogged(self) -> None:
        with self._state():
            self._run_stop(self.EDIT_TURN)
            later = self.EDIT_TURN + [
                {"type": "user", "uuid": "u2", "isMeta": True, "origin": {"kind": "peer", "name": "Lead", "body": "status?"},
                 "message": {"content": "Another Claude session sent a message: status?"}},
                {"type": "assistant", "message": {"content": [{"type": "text", "text": "All done."}]}},
            ]
            self.assertEqual(self._run_stop(later).call_count, 0)

    def test_turn_that_ran_record_run_is_not_auto_logged(self) -> None:
        turn = self.EDIT_TURN + [{"type": "assistant", "message": {"content": [
            {"type": "tool_use", "id": "r1", "name": "Bash", "input": {"command": "obmem record-run --project Demo --title x"}}]}},
            {"type": "user", "message": {"content": [{"type": "tool_result", "tool_use_id": "r1", "content": "Recorded run note: Project Memory/demo/Runs/x.md"}]}}]
        with self._state():
            self.assertEqual(self._run_stop(turn).call_count, 0)

    def _titled(self, start, reply):
        turn = [start, {"type": "assistant", "message": {"content": [
            {"type": "tool_use", "name": "Edit", "input": {"file_path": "/b.py"}},
            {"type": "text", "text": reply}]}}]
        with self._state():
            return self._run_stop(turn).call_args.kwargs

    def test_typed_prompt_still_names_the_note(self) -> None:
        kwargs = self._titled(self.EDIT_TURN[0], "I fixed the export hook and the tests pass.")
        self.assertEqual(kwargs["title"], "fix the export hook")

    def test_wrapper_started_turns_take_the_replys_opening_sentence(self) -> None:
        reply = "**The export hook is fixed** and live.\n\n- Tests: 12 pass."
        starts = [
            {"type": "user", "uuid": "u1", "isMeta": True, "origin": {"kind": "peer", "name": "Reviewer", "body": "fix export"},
             "message": {"content": "Another Claude session sent a message: fix export"}},
            {"type": "user", "uuid": "u1", "isMeta": True, "origin": {"kind": "task-notification"},
             "message": {"content": "<task-notification><summary>Background command \"cd x\" completed</summary></task-notification>"}},
            {"type": "user", "uuid": "u1", "origin": {"kind": "human"}, "message": {"content":
                "This session is being continued from a previous conversation. <system-reminder>tools</system-reminder> Summary: ..."}},
            {"type": "user", "uuid": "u1", "origin": {"kind": "human"},
             "message": {"content": "[Build: nightly] The goal for this project is lean memory."}},
            {"type": "user", "uuid": "u1", "origin": {"kind": "human"}, "message": {"content":
                '<pasted_content id="fd82">\n[Build: nightly] The goal for this project is lean memory.\n'
                '</pasted_content id="fd82">'}},
        ]
        for start in starts:
            with self.subTest(start=start["message"]["content"][:30]):
                kwargs = self._titled(start, reply)
                self.assertEqual(kwargs["title"], "The export hook is fixed and live.")
                self.assertNotIn("system-reminder", kwargs["prompt"])
                self.assertNotIn("pasted_content", kwargs["prompt"])

    def test_pasted_prompt_is_named_by_its_words_not_its_tag(self) -> None:
        start = {"type": "user", "uuid": "u1", "origin": {"kind": "human"}, "message": {"content":
                 '<pasted_content id="ab12">fix the export hook</pasted_content id="ab12">'}}
        kwargs = self._titled(start, "I fixed the export hook and the tests pass.")
        self.assertEqual(kwargs["title"], "fix the export hook")
        self.assertEqual(kwargs["prompt"], "fix the export hook")

    def test_answer_prompts_take_the_replys_opening_sentence(self) -> None:
        reply = "Main is now level with origin and the hotfix is merged.\n\nDetails follow."
        for answer in ("yes", "go ahead", "Sounds good, do it",
                       "1. bring main up to speed with origin 2. yes sounds good"):
            with self.subTest(answer=answer):
                start = {"type": "user", "uuid": "u1", "origin": {"kind": "human"}, "message": {"content": answer}}
                self.assertEqual(self._titled(start, reply)["title"],
                                 "Main is now level with origin and the hotfix is merged.")

    def test_is_answer_prompt_shapes(self) -> None:
        for prompt in ("yes", "No, keep it", "ok do that", "both", "1. yes 2. no",
                       "a) go ahead b) skip the docs", "2", "b)", "Yes, sounds good."):
            self.assertTrue(COMMON.is_answer_prompt(prompt), prompt)
        for prompt in ("fix the export hook", "1. fix the export hook 2. add a test for it",
                       "Review the shader cache and report", "now ship the 0.3.3 release",
                       "fix the bug", "run the tests", "Right now login is broken, fix it",
                       "correct the typo in README", "fine tune the model on X",
                       "no tests run in CI, add them", "all tests failing in CI, please fix"):
            self.assertFalse(COMMON.is_answer_prompt(prompt), prompt)

    def test_long_wrapper_prompts_are_cut(self) -> None:
        body = "please check the export " * 200
        start = {"type": "user", "uuid": "u1", "isMeta": True, "origin": {"kind": "peer", "name": "Lead", "body": body},
                 "message": {"content": "Another Claude session sent a message: " + body}}
        kwargs = self._titled(start, "The export now keeps every frame.")
        self.assertTrue(kwargs["prompt"].startswith("Message from Lead: please check"))
        self.assertLessEqual(len(kwargs["prompt"]), 520)

    def test_a_key_across_the_cut_is_redacted_first(self) -> None:
        key = "sk-" + "a1B2c3D4" * 5
        for lead in range(470, 500):
            with self.subTest(lead=lead):
                stored = STOP._stored_prompt("x " * (lead // 2) + key, None)
                self.assertNotIn("sk-a", stored)

    def test_a_key_across_the_reply_cut_is_redacted_first(self) -> None:
        start = {"type": "user", "uuid": "u1", "origin": {"kind": "human"}, "message": {"content": "fix the export"}}
        for lead in range(1440, 1500, 7):
            with self.subTest(lead=lead):
                kwargs = self._titled(start, "word " * (lead // 5) + "0a1b2c3d" * 8)
                self.assertNotIn("0a1b2c", kwargs["summary"])

    def test_a_key_across_a_section_cut_is_redacted_first(self) -> None:
        for lead in range(640, 700, 7):
            with self.subTest(lead=lead):
                _, digest = COMMON.digest_compact_summary(
                    "Summary:\n1. Primary Request and Intent:\n" + "word " * (lead // 5) + "0a1b2c3d" * 8
                    + "\n2. Current Work:\nFixing the export hook.")
                self.assertNotIn("0a1b2c", digest)
                self.assertIn("Fixing the export hook.", digest)

    def test_redacting_twice_changes_nothing(self) -> None:
        once = COMMON.redact_secrets("password: hunter22222 then run tests")
        self.assertEqual(once, "password: [redacted secret] then run tests")
        self.assertEqual(COMMON.redact_secrets(once), once)
        quoted = COMMON.redact_secrets('api_key="sk-ant-' + "a1B2c3D4" * 4 + '" next')
        self.assertEqual(quoted, 'api_key="[redacted secret]" next')

    def test_json_secrets_are_redacted(self) -> None:
        for text in ('{"password": "hunter22222"}', "{'db_password':'hunter22222'}",
                     r'"{\"password\": \"hunter22222\"}"', 'password="hunter22222"'):
            with self.subTest(text=text):
                self.assertNotIn("hunter", COMMON.redact_secrets(text))
        for text in ('"token": 12', '{"title": "password reset page"}', "the token: it expires"):
            self.assertEqual(COMMON.redact_secrets(text), text)

    def test_text_starting_with_a_dash_is_not_read_as_an_option(self) -> None:
        with patch.object(COMMON.subprocess, "run") as run:
            COMMON.record_run("/w", "demo", title="--t", prompt="--force", summary="- s", actions="-a",
                              tags="x", decisions="--force")
        cmd = run.call_args.args[0]
        for part in ("--title=--t", "--prompt=--force", "--summary=- s", "--actions=-a", "--decisions=--force"):
            self.assertIn(part, cmd)

    def test_typed_prompts_are_not_cut(self) -> None:
        body = "please check the export " * 60
        start = {"type": "user", "uuid": "u1", "origin": {"kind": "human"}, "message": {"content": body}}
        self.assertGreater(len(self._titled(start, "The export now keeps every frame.")["prompt"]), 1200)

    def test_continued_session_note_stores_the_last_request_not_the_summary(self) -> None:
        entries = [
            {"type": "user", "uuid": "u0", "origin": {"kind": "human"}, "message": {"content": "fix the export hook"}},
            {"type": "user", "uuid": "u1", "origin": {"kind": "human"}, "message": {"content": "yes"}},
            {"type": "user", "uuid": "p1", "origin": {"kind": "peer", "name": "Lead"}, "message": {"content": "hello there"}},
            {"type": "user", "uuid": "p2", "message": {"content": "Another Claude session sent a message: status?"}},
            {"type": "user", "uuid": "i1", "message": {"content": "[Request interrupted by user]"}},
            {"type": "system", "subtype": "compact_boundary"},
            {"type": "user", "uuid": "u2", "isCompactSummary": True, "message": {
                "content": "This session is being continued from a previous conversation that ran out of context. "
                           + "Long summary. " * 300}},
            {"type": "assistant", "message": {"content": [
                {"type": "tool_use", "name": "Edit", "input": {"file_path": "/b.py"}},
                {"type": "text", "text": "The export now keeps every frame."}]}},
        ]
        with self._state():
            kwargs = self._run_stop(entries).call_args.kwargs
        self.assertEqual(kwargs["prompt"], "Continued after a compaction. Last request: fix the export hook")
        self.assertEqual(kwargs["title"], "The export now keeps every frame.")

    def test_clicked_answer_is_stored_as_a_decision(self) -> None:
        path = Path(tempfile.mkdtemp()) / "answers.txt"
        path.write_text('Approval bot: "(?P<answer>.+?)" to "(?P<question>.+?)"\n(unclosed\n.*\n', encoding="utf-8")
        start = {"type": "user", "uuid": "u1", "origin": {"kind": "human"}, "message": {
            "content": 'Approval bot: "Keep both" to "Which export format?" (sent from the web page; other options: x)'}}
        with patch.dict(os.environ, {"OBMEM_ANSWER_PROMPTS_FILE": str(path)}):
            kwargs = self._titled(start, "The export now writes both formats.")
            self.assertEqual(kwargs["decisions"], "Which export format? Answer: Keep both")
            self.assertEqual(kwargs["prompt"], "Which export format? Answer: Keep both")
            self.assertEqual(kwargs["title"], "The export now writes both formats.")
            self.assertEqual(COMMON.answered_question("fix the export hook"), "")
        self.assertEqual(self._titled(start, "The export now writes both formats.")["decisions"], "")

    def test_title_skips_an_opening_status_sentence(self) -> None:
        for reply in ("The full test suite is running. The export now keeps every frame.",
                      "Waiting on CI. The export now keeps every frame.",
                      "Both reviews are still running. I'll report when they finish. The export now keeps every frame.",
                      "The build is running:\n\n- The export now keeps every frame."):
            with self.subTest(reply=reply[:30]):
                self.assertEqual(COMMON.reply_title(reply), "The export now keeps every frame.")
        for reply in ("The old hook is still running twice per turn. Fix is in.",
                      "The tests are running faster now that the cache is shared.",
                      "The fix is in and the full test suite is running. Nothing else changed today.",
                      "The full suite is running. Once it's green I'll commit and push."):
            with self.subTest(reply=reply[:30]):
                self.assertEqual(COMMON.reply_title(reply).split(".")[0], reply.split(".")[0])
        self.assertEqual(COMMON.reply_title("The full test suite is running."), "The full test suite is running.")

    def test_too_short_reply_keeps_the_wrapper_title(self) -> None:
        start = {"type": "user", "uuid": "u1", "isMeta": True, "origin": {"kind": "peer", "name": "Reviewer", "body": "status?"},
                 "message": {"content": "Another Claude session sent a message: status?"}}
        self.assertEqual(self._titled(start, "Hm, yes.")["title"], "Message from Reviewer: status?")

    def test_waiting_and_empty_replies_are_not_logged(self) -> None:
        start = {"type": "user", "uuid": "u1", "origin": {"kind": "human"}, "message": {"content": "fix the export hook"}}
        for reply in ("(quiet)", "OK", "The suite is still running. I'll finish once it reports back.",
                      "Waiting on the independent review before the final report.",
                      "Waiting for the app build and the test suite.",
                      "The full test suite is still running. I'll pick this up when it reports back.",
                      "I’m waiting on CI.", "Build is still going; I'll run the headless check once it lands.",
                      "The review is still running. I'll merge and ship once it reports back."):
            with self.subTest(reply=reply):
                turn = [start, {"type": "assistant", "message": {"content": [
                    {"type": "tool_use", "name": "Edit", "input": {"file_path": "/b.py"}},
                    {"type": "text", "text": reply}]}}]
                with self._state():
                    self.assertFalse(self._run_stop(turn).called)

    def test_replies_with_an_outcome_are_still_logged(self) -> None:
        start = {"type": "user", "uuid": "u1", "origin": {"kind": "human"}, "message": {"content": "fix the export hook"}}
        for reply in ("I fixed the export hook and the tests pass.", "Done.",
                      "Fixed the deadlock: the two threads were waiting on each other.",
                      "Fixed the race where the worker kept waiting for the lock.",
                      "Renamed the config key in all three files. I'll check the docs next.",
                      "Patched the path bug; the hook is running correctly now.",
                      "Merged the PR. Waiting on CI.", "Done. Waiting on the review.",
                      "Shipped the fix: waiting on CI.",
                      "Fixed the crash, though the old worker is still running.",
                      "Both fixes landed and CI is still going.",
                      "Fixed the systemd unit; the service is now running and survives reboot.",
                      "Fixed the deadlock: the worker no longer waits for itself.",
                      "Still waiting on CI, but the migration is done and applied.",
                      "Waiting on CI, I fixed the deadlock and merged the PR.",
                      "Tests still running, but I fixed the bug and pushed.",
                      "The suite is still running; fix is merged.",
                      "Waiting for review: PR merged and deployed to prod.",
                      "Once it finishes I'll merge the fix, already patched the crash.",
                      "Waiting on CI\n- merged the PR",
                      "Shipped it so CI is still running.",
                      "Merged it while CI is still running.",
                      "Confirmed the old cron is still running.",
                      "Verified the server is still running after the restart.",
                      "The old hook is still running twice per turn.",
                      "The daemon is still running as root.",
                      "Waiting on CI and the fix is merged.", "Waiting on CI after merging the fix.",
                      "Waiting for CI now that the crash fix is pushed.",
                      "Waiting on the lock was the root cause of the hang.",
                      "Waiting for the DB connection caused the timeout.",
                      "I'll pick it up tomorrow since the root cause is the stale cache",
                      "Now watching the deploy that fixed the login bug.",
                      "Still waiting on CI since the build passed locally",
                      "Once it lands the export bug is fixed for every project.",
                      "Waiting on CI and the deploy broke staging.", "Waiting on CI and the leak went away.",
                      "Waiting on the reviewer who wrote the broken migration.",
                      "Waiting on 3 tests that fail on Linux only.", "I'll note it broke the importer.",
                      "The time now comes first and is never cut off; common names fit whole. "
                      "Waiting for Codex's review of PR #3 before merging it into main."):
            with self.subTest(reply=reply[:30]):
                self.assertEqual(self._titled(start, reply)["title"], "fix the export hook")

    def test_reply_title_shapes(self) -> None:
        self.assertEqual(COMMON.reply_title("Done. The cache is cleared for every project."),
                         "Done. The cache is cleared for every project.")
        self.assertEqual(COMMON.reply_title("\n## Result:\n- `obmem` now matches forms. More text."),
                         "obmem now matches forms.")
        self.assertEqual(COMMON.reply_title("- `obmem` search now matches word forms. More."),
                         "obmem search now matches word forms.")
        self.assertEqual(COMMON.reply_title(""), "")
        self.assertFalse(COMMON.is_wrapper_prompt("Message from the CEO needs a reply draft"))
        self.assertFalse(COMMON.is_wrapper_prompt("[Bug: login fails on Safari] please fix"))
        self.assertEqual(COMMON.reply_title("```python\nprint('a long line of code here')\n```\nThe parser now keeps decimals."),
                         "The parser now keeps decimals.")
        self.assertEqual(COMMON.reply_title("| File | Change |\n|---|---|\nThe table above lists every change."),
                         "The table above lists every change.")
        self.assertEqual(COMMON.reply_title("--no-verify skips the hook entirely now."), "no-verify skips the hook entirely now.")
        self.assertEqual(COMMON.reply_title("*Done* and pushed to the branch."), "Done and pushed to the branch.")


class WrapperPromptFileTests(unittest.TestCase):
    def _with(self, text):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        path = Path(tmp.name) / "wrapper-prompts.txt"
        if text is not None:
            path.write_text(text, encoding="utf-8")
        return patch.dict(os.environ, {"OBMEM_WRAPPER_PROMPTS_FILE": str(path)})

    def test_listed_patterns_match_at_prompt_start(self) -> None:
        with self._with("# a nightly job\n\\[Nightly\\b[^\\]]{0,60}\\]\n(unclosed\n.*\n\\s*\n\n"):
            self.assertEqual(len(COMMON.user_wrapper_patterns()), 1)
            self.assertTrue(COMMON.is_wrapper_prompt("  [Nightly: tidy] read the log"))
            self.assertFalse(COMMON.is_wrapper_prompt("why does [Nightly: tidy] fail?"))
            self.assertFalse(COMMON.is_wrapper_prompt("(unclosed paren in the prompt"))

    def test_no_file_means_only_built_in_wrappers(self) -> None:
        with self._with(None):
            self.assertEqual(COMMON.user_wrapper_patterns(), ())
            self.assertFalse(COMMON.is_wrapper_prompt("[Nightly: tidy] read the log"))
            self.assertTrue(COMMON.is_wrapper_prompt("Background task: export finished"))


class CaptureIgnoreTests(StopHookTests.__base__):
    def _turn(self, *paths):
        return [
            {"type": "user", "uuid": "u1", "origin": {"kind": "human"}, "message": {"content": "note the room report"}},
            {"type": "assistant", "message": {"content": [
                *({"type": "tool_use", "name": "Edit", "input": {"file_path": p}} for p in paths),
                {"type": "text", "text": "Noted."}]}},
        ]

    def _run(self, entries, ignore_lines):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        ignore = Path(tmp.name) / "capture-ignore.txt"
        ignore.write_text("\n".join(ignore_lines))
        env = {"OBMEM_STOP_LOG": "", "OBMEM_STOP_STATE": str(Path(tmp.name) / "seen"),
               "OBMEM_CAPTURE_IGNORE_FILE": str(ignore)}
        with patch.dict(os.environ, env):
            return StopHookTests._run_stop(self, entries)

    def test_turn_editing_only_listed_files_is_not_logged(self) -> None:
        rec = self._run(self._turn("/home/u/.mgr/notebook.md"), ["# own records", "/home/u/.mgr/notebook.md"])
        self.assertEqual(rec.call_count, 0)

    def test_any_unlisted_edit_still_logs_the_turn(self) -> None:
        rec = self._run(self._turn("/home/u/.mgr/notebook.md", "/repo/src/a.py"), ["/home/u/.mgr/*.md"])
        self.assertEqual(rec.call_count, 1)

    def test_unreadable_list_does_not_stop_capture(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        bad = Path(tmp.name) / "capture-ignore.txt"
        bad.write_bytes(b"/repo/caf\xe9.md\n/home/u/notebook.md\n")  # Latin-1, not UTF-8
        with patch.dict(os.environ, {"OBMEM_CAPTURE_IGNORE_FILE": str(bad)}):
            self.assertIn("/home/u/notebook.md", COMMON.capture_ignore_patterns())
        with patch.dict(os.environ, {"OBMEM_CAPTURE_IGNORE_FILE": tmp.name}):  # a directory
            self.assertEqual(COMMON.capture_ignore_patterns(), [])
        self.assertEqual(self._run(self._turn("/repo/a.py"), []).call_count, 1)

    def test_no_list_or_tilde_patterns(self) -> None:
        self.assertEqual(self._run(self._turn("/repo/a.py"), []).call_count, 1)
        home = os.path.expanduser("~")
        rec = self._run(self._turn(f"{home}/.mgr/jobs/x.md"), ["~/.mgr/jobs/*"])
        self.assertEqual(rec.call_count, 0)


class MemorySyncHookTests(unittest.TestCase):
    def test_only_claude_auto_memory_paths_sync(self) -> None:
        self.assertTrue(SYNC._is_memory_path("/Users/me/.claude/projects/-Users-me-Dev-X/memory/user-role.md"))
        self.assertTrue(SYNC._is_memory_path("/Users/me/.claude/projects/-Users-me-Dev-X/memory/MEMORY.md"))
        self.assertFalse(SYNC._is_memory_path("/Users/me/Dev/app/src/memory/cache.md"))
        self.assertFalse(SYNC._is_memory_path("/Users/me/Dev/app/GPU_MEMORY.md"))

    def _vault(self, tmp: str) -> Path:
        project = Path(tmp) / "Project Memory" / "demo"
        (project / "Runs").mkdir(parents=True)
        (project / "Archive" / "Runs").mkdir(parents=True)
        for rel in ("Archive/Runs/2026-10-01-1038-memory-sync-cli-parity-md-demo.md",
                    "Runs/2026-10-21-1607-memory-sync-cli-parity-md-demo.md",
                    "Runs/2026-10-22-0900-memory-sync-cli-parity-extra-md-demo.md",
                    "Runs/2026-10-22-0901-memory-sync-user-md-prefs-md-demo.md",
                    "Decisions.md"):
            (project / rel).write_text("x")
        return project

    def test_memory_links_point_at_mirrored_notes_or_become_text(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            project = self._vault(tmp)
            text = (
                "See [[cli-parity]], [[cli-parity|the parity rule]], [[cli-parity.md#Why]], "
                "[[not-written-yet]], [[user]], [[Decisions]] and [[Project Memory/demo/MOC|MOC]]."
            )
            self.assertEqual(
                SYNC.rewrite_memory_links(text, project, "demo"),
                "See [[2026-10-21-1607-memory-sync-cli-parity-md-demo|cli-parity]], "
                "[[2026-10-21-1607-memory-sync-cli-parity-md-demo|the parity rule]], "
                "[[2026-10-21-1607-memory-sync-cli-parity-md-demo#Why|cli-parity]], "
                "not-written-yet, user, [[Decisions]] and [[Project Memory/demo/MOC|MOC]].",
            )

    def test_embeds_and_code_are_left_alone(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            project = self._vault(tmp)
            text = "![[diagram.png]] `[[cli-parity]]`\n```\n[[cli-parity]]\n```\n"
            self.assertEqual(SYNC.rewrite_memory_links(text, project, "demo"), text)

    def test_truncated_titles_still_match(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            project = self._vault(tmp)
            name = "feedback_always_use_worktrees_for_parallel_branch_work"
            long_project = "obsidian-cli-memory-bank"
            stem = "2026-11-01-1200-" + SYNC._mirror_slug(f"{name}.md", long_project)
            self.assertFalse(stem.endswith("-md-obsidian-cli-memory-bank"))  # the title was cut
            (project / "Runs" / f"{stem}.md").write_text("x")
            self.assertEqual(SYNC.rewrite_memory_links(f"[[{name}]]", project, long_project),
                             f"[[{stem}|{name}]]")

    def test_note_link_with_md_extension_is_kept(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            project = self._vault(tmp)
            text = "[[Decisions.md#Choice|decision]]"
            self.assertEqual(SYNC.rewrite_memory_links(text, project, "demo"), text)

    def test_secret_at_the_cut_is_redacted_not_half_written(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            memory = Path(tmp) / ".claude" / "projects" / "-x" / "memory" / "rule.md"
            memory.parent.mkdir(parents=True)
            memory.write_text("x" * 2977 + " ghp_" + "A" * 36, encoding="utf-8")
            payload = {"tool_name": "Write", "tool_input": {"file_path": str(memory)}}
            done = unittest.mock.Mock(returncode=0, stderr="")
            with patch.object(SYNC, "read_payload", return_value=payload), \
                 patch.object(SYNC, "active_context", return_value=(tmp, "demo")), \
                 patch.object(SYNC, "_project_dir", return_value=None), \
                 patch.object(SYNC, "record_run", return_value=done) as record, \
                 patch("sys.stdin"), patch("sys.stderr"):
                self.assertEqual(SYNC.main(), 0)
            self.assertNotIn("ghp_", record.call_args.kwargs["summary"])

    def test_summary_cut_never_splits_a_link(self) -> None:
        text = "a" * 2990 + " [[2026-10-21-1607-memory-sync-cli-parity-md-demo|cli-parity]]"
        cut = SYNC.fit_summary(text)
        self.assertLessEqual(len(cut), 3000)
        self.assertEqual(cut.count("[["), cut.count("]]"))

    def test_memory_summary_drops_frontmatter_and_leads_with_description(self) -> None:
        text = '---\nname: rule\ndescription: "Always test twice"\nmetadata:\n  type: feedback\n---\nBody here.'
        self.assertEqual(SYNC.without_frontmatter(text), "Always test twice.\n\nBody here.")
        self.assertEqual(SYNC.without_frontmatter("No header."), "No header.")
        for marker in (">", "|", ">-"):
            folded = f"---\nname: rule\ndescription: {marker}\n  Always test\n  twice\ntype: feedback\n---\nBody."
            self.assertEqual(SYNC.without_frontmatter(folded), "Always test twice.\n\nBody.")

    def test_memory_links_become_text_without_a_vault(self) -> None:
        self.assertEqual(SYNC.rewrite_memory_links("a [[x-y]] b", None), "a x-y b")

    def test_synced_summary_has_no_bare_memory_links(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            memory = Path(tmp) / ".claude" / "projects" / "-x" / "memory" / "rule.md"
            memory.parent.mkdir(parents=True)
            memory.write_text("Rule. Extends [[other-rule]].", encoding="utf-8")
            payload = {"tool_name": "Write", "tool_input": {"file_path": str(memory)}}
            done = unittest.mock.Mock(returncode=0, stderr="")
            with patch.object(SYNC, "read_payload", return_value=payload), \
                 patch.object(SYNC, "active_context", return_value=(tmp, "demo")), \
                 patch.object(SYNC, "_project_dir", return_value=None), \
                 patch.object(SYNC, "record_run", return_value=done) as record, \
                 patch("sys.stdin"), patch("sys.stderr"):
                self.assertEqual(SYNC.main(), 0)
            self.assertEqual(record.call_args.kwargs["summary"], "Rule. Extends other-rule.")


class PromptHookTimeLimitTests(unittest.TestCase):
    """The prompt hook runs before every message reaches the model, so a stuck
    step (a Jev request, a slow disk) must give up quickly, not hold the prompt."""

    def test_searches_have_short_limits_and_pass_the_jev_budget(self) -> None:
        calls = []

        def fake_run(cmd, **kwargs):
            calls.append((cmd, kwargs))
            return __import__("subprocess").CompletedProcess(cmd, 0, "", "")

        payload = {"prompt": "why does the export progress bar show the wrong frame count",
                   "cwd": "/tmp/demo", "session_id": "s1"}
        with patch.object(HOOK, "read_payload", return_value=payload), \
             patch.object(HOOK, "active_context", return_value=("/tmp/demo", "demo")), \
             patch.object(HOOK.subprocess, "run", side_effect=fake_run), \
             patch("sys.stdin"), patch("sys.stdout", new_callable=__import__("io").StringIO):
            self.assertEqual(HOOK.main(), 0)
        searches = [kwargs for cmd, kwargs in calls if cmd[1] == "search"]
        self.assertEqual(len(searches), 2)
        for kwargs in searches:
            self.assertLessEqual(kwargs["timeout"], 5)
            self.assertEqual(float(kwargs["env"]["OBMEM_JEV_TIMEOUT"]), HOOK._JEV_TIMEOUT)
            self.assertEqual(kwargs["env"]["OBMEM_EXCLUDE_SESSION"], "s1")
        self.assertLess(HOOK._JEV_TIMEOUT, HOOK._SEARCH_TIMEOUT)
        self.assertLess(HOOK._SEARCH_TIMEOUT, HOOK._TOTAL_TIMEOUT)

    def test_a_stuck_obmem_cannot_hold_the_prompt_past_the_total_limit(self) -> None:
        import subprocess
        import time
        with tempfile.TemporaryDirectory() as tmp:
            # An obmem that never answers: without the overall limit the hook
            # would wait out each step's own timeout in turn.
            fake = Path(tmp, "obmem")
            fake.write_text("#!/bin/sh\nsleep 60\n", encoding="utf-8")
            fake.chmod(0o755)
            repo = Path(tmp, "repo")
            repo.mkdir()
            subprocess.run(["git", "init", "-q", str(repo)], check=True)
            env = {**os.environ, "PATH": f"{tmp}:{os.environ.get('PATH', '')}", "HOME": tmp}
            payload = json.dumps({"prompt": "why does the export progress bar show the wrong frame count",
                                  "cwd": str(repo), "session_id": "s1"})
            started = time.monotonic()
            result = subprocess.run([sys.executable, str(HOOKS_DIR / "obsidian_preprompt_hook.py")],
                                    input=payload, text=True, capture_output=True, env=env, timeout=30)
            elapsed = time.monotonic() - started
        self.assertEqual(result.returncode, 0)
        self.assertEqual(result.stdout, "")
        self.assertLess(elapsed, HOOK._TOTAL_TIMEOUT + 1.5)


if __name__ == "__main__":
    unittest.main()
