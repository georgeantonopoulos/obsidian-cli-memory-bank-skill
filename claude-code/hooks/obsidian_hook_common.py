#!/usr/bin/env python3
"""Shared helpers for Obsidian memory lifecycle hooks (Claude Code and Antigravity).

Install this file next to the obsidian_*_hook.py scripts. Each hook imports it
from its own directory, so copies and symlinks both work.
"""

from __future__ import annotations

import fnmatch
import hashlib
import io
import json
import os
import shutil
import time
import re
import subprocess
import sys
from pathlib import Path
from typing import Any, Dict, Iterator, List, Optional, Tuple

# Claude, obmem and the notes all speak UTF-8; pipes on Windows do not by default.
for _stream in (sys.stdin, sys.stdout, sys.stderr):
    if isinstance(_stream, io.TextIOWrapper):
        _stream.reconfigure(encoding="utf-8", errors="replace")

EDIT_TOOLS = frozenset({"Write", "Edit", "MultiEdit", "NotebookEdit"})
ANTIGRAVITY_EDIT_TOOLS = frozenset({
    "write_file",
    "edit_file",
    "replace_file_content",
    "multi_replace_file_content",
    "write_to_file",
})
_ANTIGRAVITY_PAYLOAD_KEYS = frozenset({
    "conversationId",
    "workspacePaths",
    "transcriptPath",
    "artifactDirectoryPath",
    "hookEventName",
    "lastUserInput",
    "invocationNum",
    "terminationReason",
})
_DISABLED_VALUES = frozenset({"0", "off", "false", "no"})


def obmem_bin() -> str:
    """Return 'obmem' when on PATH, else check common pipx/Homebrew paths for GUI runtimes."""
    if shutil.which("obmem"):
        return "obmem"
    for candidate in (
        Path.home() / ".local" / "bin" / "obmem",
        Path.home() / ".local" / "bin" / "obmem.exe",
        Path("/opt/homebrew/bin/obmem"),
        Path("/usr/local/bin/obmem"),
    ):
        if candidate.is_file() and os.access(candidate, os.X_OK):
            return str(candidate)
    return "obmem"


def is_antigravity_payload(payload: Dict[str, Any]) -> bool:
    """True when the hook payload uses Antigravity's camelCase hooks.json schema."""
    return any(key in payload for key in _ANTIGRAVITY_PAYLOAD_KEYS)


def session_id_from(payload: Dict[str, Any]) -> str:
    """Session or conversation identifier from either Claude Code or Antigravity payloads."""
    return str(payload.get("session_id") or payload.get("conversationId") or "")


def transcript_path_from(payload: Dict[str, Any]) -> Optional[str]:
    """Transcript JSONL path from either Claude Code or Antigravity payloads."""
    path = payload.get("transcript_path") or payload.get("transcriptPath")
    return path if isinstance(path, str) and path.strip() else None


def antigravity_inject_output(system_message: str, user_markdown: str = "") -> Dict[str, Any]:
    """Build an Antigravity SessionStart or PreInvocation JSON response."""
    msg: Dict[str, Any] = {"systemMessage": system_message}
    if user_markdown:
        msg["metadata"] = {"user_markdown": user_markdown}
    return {"injectSteps": [{"systemMessage": msg}]}


def capture_directive(project: str) -> str:
    """The end-of-turn recording rule, stated wherever the hooks speak to Claude.

    The Stop hook only auto-captures turns that edited files, and its summary is thin,
    so milestones reached in a browser or another tool are lost unless Claude records them.
    """
    return (
        "[obsidian-memory] At the end of every turn that reaches a milestone (a decision, a cause or fix, a verified "
        "result, something shipped, published or scheduled), record it with "
        f"`obmem record-run --project \"{project}\"` before your final reply, including work done "
        "only in a browser or another tool. The Stop hook only captures turns that edited files, "
        "so those milestones are otherwise lost."
    )

# ---------------------------------------------------------------------------
# Secret redaction: nothing that looks like a credential may reach a search
# query, a Jev request, or a vault note.
# ---------------------------------------------------------------------------

_SECRET_PATTERNS = (
    # Known credential prefixes (Anthropic, OpenAI, GitHub, Slack, AWS, Google,
    # GitLab, Stripe, TypeSafe-style apikey_...)
    re.compile(
        r"\b(?:sk-(?:ant-)?[A-Za-z0-9_\-]{16,}|gh[pousr]_[A-Za-z0-9]{20,}|github_pat_[A-Za-z0-9_]{20,}"
        r"|xox[abposr]-[A-Za-z0-9\-]{10,}|AKIA[0-9A-Z]{16}|AIza[0-9A-Za-z_\-]{30,}"
        r"|glpat-[A-Za-z0-9_\-]{20,}|[rs]k_(?:live|test)_[A-Za-z0-9]{16,}|apikey_[A-Za-z0-9_\-]{16,})"
    ),
    # Authorization headers
    re.compile(r"(?i)\bbearer\s+[A-Za-z0-9._~+/\-]{16,}=*"),
    # key=value / key: value / "key": "value" (JSON, also escaped) where the key names a secret
    re.compile(
        r"(?i)\b([A-Za-z0-9_]*(?:api[_-]?key|token|secret|passw(?:or)?d|credential)[A-Za-z0-9_]*)"
        r"(\\?[\"']?\s*[=:]\s*)(?!\\?[\"']?\[redacted)\\?[\"']?[^\s\"']{8,}[\"']?"
    ),
    # Long opaque tokens: 32+ chars mixing letters and digits (hex digests, JWT parts,
    # keys). Hyphens are excluded so dated note slugs and UUIDs survive.
    re.compile(r"\b(?=[A-Za-z0-9_]*\d)(?=[A-Za-z0-9_]*[A-Za-z])[A-Za-z0-9_]{32,}\b"),
)
REDACTED = "[redacted secret]"


def redact_secrets(text: str) -> str:
    """Replace anything that looks like a credential with a placeholder."""
    if not text:
        return text
    text = _SECRET_PATTERNS[0].sub(REDACTED, text)
    text = _SECRET_PATTERNS[1].sub(REDACTED, text)
    text = _SECRET_PATTERNS[2].sub(lambda m: f"{m.group(1)}{m.group(2)}{REDACTED}", text)
    text = _SECRET_PATTERNS[3].sub(REDACTED, text)
    return text


def truncate(text: str, limit: int) -> str:
    text = " ".join(text.split())
    if len(text) <= limit:
        return text
    return text[: max(0, limit - 3)].rstrip() + "..."


# Turns started by something other than a typed prompt: a message from another
# session or a subagent, a background task notice, or the summary that continues
# a session after its context ran out. Their opening words are the same wrapper
# every time, so they make useless titles. Tools that send labelled prompts of
# their own add patterns in the user's wrapper-prompts file (see below).
_WRAPPER_PROMPT_RES = (
    re.compile(r"Message from [^:]{1,80}:"),
    re.compile(r"Background task:"),
    re.compile(r"This session is being continued from a previous conversation", re.IGNORECASE),
    re.compile(re.escape("[Cross-session idle notice]")),
)
_REMINDER_RE = re.compile(r"<system-reminder>.*?</system-reminder>", re.DOTALL)
# The client wraps pasted text in these tags.
# Only the tags go; the pasted words are the prompt.
_PASTE_TAG_RE = re.compile(r"</?pasted_content\b[^>]{0,80}>")
_MARKDOWN_RE = re.compile(r"^\s*(?:[-*+]|\d+[.)]|#+|>)\s+|\*+|__|`", re.MULTILINE)
_SENTENCE_END_RE = re.compile(r"(?<=[.!?])\s+")
_MIN_REPLY_TITLE = 15


def _wrapper_prompts_file() -> Path:
    override = os.environ.get("OBMEM_WRAPPER_PROMPTS_FILE", "").strip()
    return Path(override).expanduser() if override else Path.home() / ".config" / "obmem" / "wrapper-prompts.txt"


_user_pattern_cache: Dict[str, Tuple[float, Tuple[re.Pattern, ...]]] = {}


def _user_patterns(path: Path) -> Tuple[re.Pattern, ...]:
    """The regular expressions in a per-user file: one per line, ``#`` for
    comments. A line that is not a valid expression, or that matches an empty
    prompt (and so every prompt), is skipped."""
    try:
        modified = path.stat().st_mtime
    except (OSError, ValueError):
        return ()
    cached = _user_pattern_cache.get(str(path))
    if cached and cached[0] == modified:
        return cached[1]
    patterns = []
    try:
        lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
    except (OSError, ValueError):
        lines = []
    for line in lines:
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        try:
            pattern = re.compile(line)
        except re.error:
            continue
        if pattern.match(""):  # would match every prompt
            continue
        patterns.append(pattern)
    _user_pattern_cache[str(path)] = (modified, tuple(patterns))
    return tuple(patterns)


def user_wrapper_patterns() -> Tuple[re.Pattern, ...]:
    """Optional per-user expressions for prompts that are wrappers.

    For tools that start turns with a fixed label (a scheduler, a dispatcher)
    whose opening words would otherwise become every note's title. Matched at
    the start of the prompt.
    """
    return _user_patterns(_wrapper_prompts_file())


def _answer_prompts_file() -> Path:
    override = os.environ.get("OBMEM_ANSWER_PROMPTS_FILE", "").strip()
    return Path(override).expanduser() if override else Path.home() / ".config" / "obmem" / "answer-prompts.txt"


def answered_question(prompt: str) -> str:
    """The decision in a prompt that a tool sent for a clicked answer, else ''.

    Tools with approval buttons wrap the choice in fixed wording. Each line of
    the user's answer-prompts file is an expression with a named group
    ``answer`` and optionally ``question``, matched at the start of the prompt.
    """
    text = " ".join(prompt.split())
    for pattern in _user_patterns(_answer_prompts_file()):
        match = pattern.match(text)
        if not match:
            continue
        groups = match.groupdict()
        answer = (groups.get("answer") or "").strip()
        question = (groups.get("question") or "").strip()
        if answer:
            return f"{question} Answer: {answer}" if question else answer
    return ""


def is_wrapper_prompt(prompt: str) -> bool:
    start = prompt.lstrip()
    return any(pattern.match(start) for pattern in _WRAPPER_PROMPT_RES + user_wrapper_patterns())


# A prompt that only answers the agent ("yes", "go ahead", "1. bring main up to
# speed 2. yes sounds good") names no task, so the reply titles the note.
_ACK_WORDS = (r"(?:yes|yeah|yep|yup|no|nope|ok(?:ay)?|sure|fine|agreed|correct|right|exactly|"
              r"sounds good|go ahead|go for it|do it|do that|please do|all of them|both|neither|"
              r"option [a-d1-9]|all \w+|thanks|thank you)")
# The acknowledgement must stand alone: end the prompt or clause, or run into
# another one ("ok do that"). "no tests run in CI" or "correct the typo" are tasks.
_ACK_START_RE = re.compile(rf"^{_ACK_WORDS}(?:[\s,;:.!-]*{_ACK_WORDS})*\s*(?:[,;:.!?)-]|$)",
                           re.IGNORECASE)
_CHOICE_RE = re.compile(r"^(?:\d{1,2}|[a-d])[.)]?$", re.IGNORECASE)
_LIST_ITEM_RE = re.compile(r"(?:^|\s)(?:\d{1,2}|[a-dA-D])[.)]\s+(.*?)(?=\s+(?:\d{1,2}|[a-dA-D])[.)]\s|$)",
                           re.DOTALL)


def is_answer_prompt(prompt: str) -> bool:
    """A reply to the agent's question rather than a request of its own."""
    text = " ".join(prompt.split())
    if not text:
        return False
    if _CHOICE_RE.match(text) or _ACK_START_RE.match(text):
        return True
    # Numbered answers to numbered questions: one item at least is a yes/no.
    if re.match(r"(?:\d{1,2}|[a-dA-D])[.)]\s", text):
        items = [item.strip() for item in _LIST_ITEM_RE.findall(text)]
        return len(items) >= 2 and any(_ACK_START_RE.match(item) for item in items)
    return False


def strip_reminders(text: str) -> str:
    """Drop system reminders and the tags around pasted text."""
    return _PASTE_TAG_RE.sub(" ", _REMINDER_RE.sub(" ", text))


# A reply that only says the work is waiting ("The suite is still running.
# I'll finish once it reports back.") records nothing; the turn that picks the
# work up again records the outcome. Every clause must be, as a whole, one of
# the waiting shapes below, built only from the small vocabulary of pending
# work, so "Merged the PR. Waiting on CI." and "Waiting on CI and the deploy
# broke staging." keep their notes. A word outside the list means "log it".
_WORK_WORD = (r"(?:the|a|an|my|its|their|both|all|this|that|and|or|of|to|before|"
              r"full|whole|unit|app|test|tests|focused|headless|remaining|last|final|"
              r"independent|live|two|three|other|first|second|"
              r"run|runs|suite|build|builds|CI|review|reviews|reviewer|reviewers|"
              r"check|checks|fact-check|lint|job|jobs|agent|agents|agent's|investigators?|"
              r"survey|ranking|builders?|validator|Codex|CodeRabbit|PR|"
              r"report|reports|reporting|back|merging|starting|finish|click|"
              r"rewrite|status|page|deploy|answer|[#]?\d+)")
_OBJECT = rf"(?: {_WORK_WORD}){{1,10}}"
_SUBJECT = r"(?:it|they|both|each one|that|the (?:run|build|review|suite|tests?))"
_DONE_VERB = r"(?:reports?(?: back)?|finish(?:es)?|lands?|comes? back)"
_NEXT_STEP = r"(?:finish|merge|ship|run|rerun|check|re-check|report|commit|continue|start)"
_WAITING_SENTENCE_RE = re.compile(
    rf"(?:(?:I['’]m|I am|now|still) )?(?:still )?waiting (?:on|for){_OBJECT}"
    r"|(?:the |both |my )?(?:(?:full|whole|unit|app|test|focused|headless|remaining|last|independent) ){0,3}"
    r"(?:tests?|suite|(?:test )?run|build|CI|reviews?|reviewer|checks?|jobs?|agents?)"
    r"(?:(?:'s| is| are)? still (?:running|building|going)|(?: is| are) (?:now )?running(?: now| again)?)"
    rf"|(?:once|when) {_SUBJECT} {_DONE_VERB}"
    rf"|I['’]ll (?:wait|pick (?:this |it )?up|{_NEXT_STEP}(?: (?:and )?{_NEXT_STEP})?(?:{_OBJECT})?)"
    rf"(?: (?:once|when) {_SUBJECT} {_DONE_VERB})?"
    rf"|now watching{_OBJECT}",
    re.IGNORECASE)
_EMPTY_REPLIES = {"", "(quiet)", "quiet", "ok", "ok."}
_PROGRESS_REPLY_CHARS = 130
# Clauses are judged one by one, so "Still waiting on CI, but the migration is
# done." keeps its note: the clause after the comma reports an outcome.
_CLAUSE_SPLIT_RE = re.compile(r"(?<=[.!?;:,])\s+|\s+-\s+|\n+")


def is_progress_reply(reply: str) -> bool:
    """True for a reply with nothing to remember: empty, "(quiet)", "OK", or a
    short reply in which every clause says the work waits on something."""
    lines = strip_reminders(reply).strip().strip("*_` ")
    text = " ".join(lines.split())
    if text.lower() in _EMPTY_REPLIES:
        return True
    if len(text) > _PROGRESS_REPLY_CHARS:
        return False
    clauses = [" ".join(part.split()).strip("*_`-• ") for part in _CLAUSE_SPLIT_RE.split(lines)]
    clauses = [clause for clause in clauses if clause]
    return bool(clauses) and all(
        _WAITING_SENTENCE_RE.fullmatch(clause.rstrip(".;,:!")) for clause in clauses)


# "The full suite is running." opens many replies that go on to say what
# changed. It is out of date within minutes, so a later sentence titles the
# note. The whole sentence must be status: "The fix is in and the suite is
# running" names the work, so it stays.
_STATUS_SENTENCE_RE = re.compile(
    r"(?:(?:(?:I['’]m|I am|now|still) )*waiting (?:on|for)\b[^,;:]{0,80}"
    r"|(?:the|both|my|all)\b(?:(?! (?:is|are|and)\b)[^.;:,]){0,60}?\b(?:tests?|suite|builds?|CI|reviews?|reviewers?|"
    r"checks?|runs?|lint|proofs?|renders?|download|jobs?|agents?)\b(?:(?! (?:is|are)\b)[^.;:,]){0,30}?"
    r" (?:is|are) (?:still |now |both |all )*(?:running|building|going)"
    r"(?: (?:now|again|in the background|on [\w-]+(?: [\w-]+){0,2}))*)[.:]?",
    re.IGNORECASE)
# What happens next is no title either; if nothing else follows, the opening stays.
_PLAN_SENTENCE_RE = re.compile(
    r"(?:once|when|after that|next|then|I['’]ll|I will|each one|nothing (?:needs|is needed))\b", re.IGNORECASE)


def reply_title(reply: str) -> str:
    """The sentence that names what the reply did, as a note title ('' if none).

    Replies lead with the outcome, so that is the opening sentence, unless it
    only says that work is still running and a later one says more.
    """
    titles = _title_sentences(reply)
    first = next(titles, "")
    if not _STATUS_SENTENCE_RE.fullmatch(first):
        return first
    for title in titles:
        if not any(r.fullmatch(title) for r in (_STATUS_SENTENCE_RE, _WAITING_SENTENCE_RE)) \
                and not _PLAN_SENTENCE_RE.match(title):
            return title
    return first


def _title_sentences(reply: str) -> Iterator[str]:
    """The reply's sentences that are long enough to be a title. A very short
    one ("Done.") takes the next sentence of its line along."""
    in_code = False
    for line in strip_reminders(reply).splitlines():
        bare = line.strip()
        if bare.startswith(("```", "~~~")):
            in_code = not in_code
            continue
        if in_code or bare.startswith("|"):  # code and table rows are not sentences
            continue
        # A leading "-" would read as an option to record-run's --title and lose the note.
        text = " ".join(_MARKDOWN_RE.sub("", line).split()).rstrip(":").lstrip("-").strip()
        sentences = _SENTENCE_END_RE.split(text)
        while sentences:
            title = sentences.pop(0)
            if len(title) < 20 and sentences and not _STATUS_SENTENCE_RE.fullmatch(title):
                title = f"{title} {sentences.pop(0)}"
            # A heading or "(quiet)" says nothing: try the next one, else the
            # caller keeps its own title.
            if len(title) >= _MIN_REPLY_TITLE:
                yield title


# ---------------------------------------------------------------------------
# Payload, project identity, and opt-out
# ---------------------------------------------------------------------------


def _capture_ignore_file() -> Path:
    override = os.environ.get("OBMEM_CAPTURE_IGNORE_FILE", "").strip()
    return Path(override).expanduser() if override else Path.home() / ".config" / "obmem" / "capture-ignore.txt"


def capture_ignore_patterns() -> List[str]:
    """Optional per-user list of files whose edits alone are not worth a note.

    One glob per line, ``#`` for comments, ``~`` expanded; ``*`` also crosses
    ``/``. Meant for files that are already their own record (a running
    notebook, a scratch log), where a vault note would only copy them.
    """
    try:
        lines = _capture_ignore_file().read_text(encoding="utf-8", errors="replace").splitlines()
    except (OSError, ValueError):  # a bad list must never stop capture altogether
        return []
    patterns = []
    for line in lines:
        line = line.strip()
        if line and not line.startswith("#"):
            patterns.append(os.path.expanduser(line))
    return patterns


def only_ignored_edits(edited: List[str]) -> bool:
    """True when a turn edited files and every one is on the capture-ignore list."""
    patterns = capture_ignore_patterns()
    if not edited or not patterns:
        return False
    return all(
        any(fnmatch.fnmatch(os.path.expanduser(path), pattern) for pattern in patterns)
        for path in edited
    )


def read_payload(raw: str) -> Optional[Dict[str, Any]]:
    raw = raw.strip()
    if not raw:
        return None
    try:
        payload = json.loads(raw)
    except json.JSONDecodeError:
        return None
    return payload if isinstance(payload, dict) else None


def _git_toplevel(path: str) -> Optional[str]:
    try:
        result = subprocess.run(
            ["git", "-C", path, "rev-parse", "--show-toplevel"],
            text=True, encoding="utf-8", errors="replace", capture_output=True, check=False, timeout=5,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    top = result.stdout.strip()
    return top if result.returncode == 0 and top else None


def project_root(payload: Dict[str, Any]) -> str:
    """Stable project root: the directory the agent was launched in, not a nested cwd.

    The cwd moves when an agent cds into a subfolder, which used to file notes under
    a different project. Prefer CLAUDE_PROJECT_DIR, then Antigravity workspacePaths,
    then the git toplevel of cwd.
    """
    env_root = os.environ.get("CLAUDE_PROJECT_DIR", "").strip()
    if env_root and Path(env_root).is_dir():
        return str(Path(env_root).resolve())
    raw_workspace = payload.get("cwd") or payload.get("workspace")
    ws_paths = payload.get("workspacePaths")
    if isinstance(ws_paths, list):
        for item in ws_paths:
            if isinstance(item, str) and item.strip():
                raw_workspace = item.strip()
                break
    cwd = str(Path(raw_workspace or ".").resolve())
    return _git_toplevel(cwd) or cwd


def project_name(root: str) -> str:
    return Path(root).name or "Project"


def hooks_disabled(root: str) -> bool:
    """Opt out globally with OBMEM_HOOKS=off, or per project with a .obmem-off file."""
    if os.environ.get("OBMEM_HOOKS", "").strip().lower() in _DISABLED_VALUES:
        return True
    return (Path(root) / ".obmem-off").exists()


def vault_mapped(workspace: str) -> bool:
    try:
        check = subprocess.run(
            [obmem_bin(), "show-vault", "--workspace", workspace],
            text=True, encoding="utf-8", errors="replace", capture_output=True, check=False, timeout=10,
        )
    except (OSError, subprocess.SubprocessError):
        return False
    return check.returncode == 0


def active_context(payload: Dict[str, Any]) -> Optional[Tuple[str, str]]:
    """Return (workspace, project name) when the hooks should run, else None."""
    root = project_root(payload)
    if hooks_disabled(root) or not vault_mapped(root):
        return None
    return root, project_name(root)


# ---------------------------------------------------------------------------
# Transcript reading (Stop and PreCompact payloads carry no prompt text)
# ---------------------------------------------------------------------------


def _load_transcript(path: str) -> List[Dict[str, Any]]:
    entries: List[Dict[str, Any]] = []
    try:
        with open(path, encoding="utf-8", errors="replace") as handle:
            for line in handle:
                try:
                    entry = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if isinstance(entry, dict):
                    entries.append(entry)
    except OSError:
        return []
    return entries


def _user_prompt_text(entry: Dict[str, Any]) -> str:
    """Text of a real user prompt entry, or '' for tool results and meta entries."""
    if entry.get("type") != "user" or entry.get("isMeta") or entry.get("isSidechain"):
        return ""
    content = (entry.get("message") or {}).get("content")
    if isinstance(content, str):
        text = content.strip()
    elif isinstance(content, list):
        if any(isinstance(b, dict) and b.get("type") == "tool_result" for b in content):
            return ""
        text = " ".join(
            b.get("text", "") for b in content if isinstance(b, dict) and b.get("type") == "text"
        ).strip()
    else:
        return ""
    # Local slash-command wrappers and hook echoes are not prompts.
    if text.startswith("<") and not text.startswith("<pasted"):
        return ""
    return text


def recent_prompts(transcript_path: str, limit: int = 5) -> List[str]:
    # A compaction summary, an interrupt marker and another session's message are
    # stored as user entries but are not requests.
    entries = [e for e in _load_transcript(transcript_path) if not e.get("isCompactSummary") and _is_typed(e)]
    prompts = [p for p in map(_user_prompt_text, entries)
               if p and not p.startswith("[Request interrupted") and not _PEER_WRAPPER_RE.match(p)]
    return prompts[-limit:]



# ---------------------------------------------------------------------------
# The summary Claude Code writes when it compacts a session
# ---------------------------------------------------------------------------

# "1. Primary Request and Intent:" / "1. **Primary Request and Intent:**" / "4. Errors and fixes: none",
# and without a colon: "1. **Primary Request and Intent**" / "## 3. Files and Code (repo root /x)".
# Only the section names Claude Code writes, at the start of the line: numbered
# items inside a section ("   1. Fix the bug:") are not headers. Without the
# colon the whole name must match, so an item "2. Files moved" is not one either.
_SECTION_NAMES = (r"Primary Request|Key Technical|Files|Errors|Problem Solving|All user messages|"
                  r"Pending Tasks?|Current Work|Optional Next Step")
_SECTION_FULL_NAMES = (r"Primary Request and Intent|Key Technical Concepts|Files and Code(?: Sections)?|"
                       r"Errors and Fixes|Problem Solving|All User Messages|Pending Tasks?|Current Work|"
                       r"Optional Next Steps?")
_SECTION_RE = re.compile(
    rf"^ ?(?:#{{1,4}}[ \t]+)?\**\d+\.[ \t]*\**[ \t]*(?:"
    rf"(?P<name>(?:{_SECTION_NAMES})[^:*\n]{{0,60}}?)[ \t]*\**[ \t]*:[ \t]*\**[ \t]*(?P<rest>.*)"
    rf"|(?P<bare>{_SECTION_FULL_NAMES})[ \t]*\**[ \t]*(?P<note>\(.*)?)$",
    re.MULTILINE | re.IGNORECASE)
_COMPACT_LEAD_RE = re.compile(r"^.*?(?:Summary:|summary below covers[^\n]*\n)", re.DOTALL)
_COMPACT_TAIL_RE = re.compile(
    r"\n\s*If you need specific details from before compaction.*$|"
    r"\n\s*Continue the conversation from where it left off.*$", re.DOTALL)
# The parts worth keeping, in note order, with a character budget each. The
# user's own messages are left out: the turns that mattered have their own notes.
_SUMMARY_KEEP = (
    ("primary request", 700),
    ("errors and fix", 700),
    ("problem solving", 700),
    ("pending task", 400),
    ("current work", 600),
)


def compact_summary(transcript_path: str) -> str:
    """Text of the summary written by the latest compaction, or '' if not on disk yet.

    Only a summary after the last compact boundary counts: an older one belongs
    to an earlier compaction that already has its note.
    """
    entries = _load_transcript(transcript_path)
    boundary = max((i for i, e in enumerate(entries)
                    if e.get("type") == "system" and e.get("subtype") == "compact_boundary"), default=-1)
    for entry in reversed(entries[boundary + 1:]):
        if entry.get("type") == "user" and entry.get("isCompactSummary"):
            return _entry_text(entry) or ""
    return ""


def digest_compact_summary(text: str) -> Tuple[str, str]:
    """(topic, digest) from a compaction summary.

    The topic is the opening of its current-work section (else the request). The digest keeps
    the request, fixes, findings, pending work and current work, each cut to a
    budget, so the note stays short and searchable.
    """
    text = _REMINDER_BLOCK_RE.sub(" ", text)
    text = _COMPACT_TAIL_RE.sub("", _COMPACT_LEAD_RE.sub("", text, count=1)).strip()
    heads = list(_SECTION_RE.finditer(text))
    sections: Dict[str, str] = {}
    for i, head in enumerate(heads):
        end = heads[i + 1].start() if i + 1 < len(heads) else len(text)
        rest = head.group("rest") or head.group("note") or ""
        if rest.count("**") % 2:  # the heading's own closing bold mark
            rest = rest.replace("**", "", 1)
        name = (head.group("name") or head.group("bare")).strip().lower()
        # Before any cut below: half a key no longer looks like one.
        sections[name] = redact_secrets((rest + "\n" + text[head.end():end]).strip())
    parts = []
    for key, budget in _SUMMARY_KEEP:
        name = next((n for n in sections if n.startswith(key)), None)
        if name and sections[name]:
            parts.append(f"{name.capitalize()}: {truncate(sections[name], budget)}")
    if not parts:
        return "", truncate(redact_secrets(text), 3000)
    # What the session was doing when it compacted names the note best; the
    # request is the fallback. Label lines ("Earlier this session:") are skipped.
    topic = ""
    for key in ("current work", "primary request"):
        body = next((v for n, v in sections.items() if n.startswith(key)), "")
        for line in body.splitlines():
            line = " ".join(re.sub(r"^\s*(?:[-*+>]|\d+[.)])\s+|\*+|`", "", line).split())
            if len(line) >= 15 and not line.endswith(":"):
                topic = re.split(r"(?<=[.!?])\s+", line)[0].lstrip("-").strip()
                break
        if topic:
            break
    return topic, truncate("\n\n".join(parts), 2900)

_TAG_RE = re.compile(r"<[^>]+>")
_REMINDER_BLOCK_RE = re.compile(r"<system-reminder>.*?</system-reminder>", re.DOTALL)
_TASK_SUMMARY_RE = re.compile(r"<summary>(.*?)</summary>", re.DOTALL)
_PEER_WRAPPER_RE = re.compile(r"^Another Claude session sent a message:\s*", re.IGNORECASE)
_IDLE_NOTICE_PREFIX = "[Cross-session idle notice]"
_RECORD_RUN_RE = re.compile(r"\bobmem\s+record-run\b")
# Lines `obmem record-run` prints only after the note is written: proof it
# really ran. The later ones survive when long output is cut from the top.
_RECORDED_MARKERS = ("Recorded run note:", "auto-relate:", "Auto-audit:")


def _entry_text(entry: Dict[str, Any]) -> Optional[str]:
    """Plain text of a user entry, or None for tool results."""
    message = entry.get("message")
    content = message.get("content") if isinstance(message, dict) else None
    if isinstance(content, str):
        return content.strip()
    if isinstance(content, list):
        if any(isinstance(b, dict) and b.get("type") == "tool_result" for b in content):
            return None
        return " ".join(
            b.get("text", "") for b in content if isinstance(b, dict) and b.get("type") == "text"
        ).strip()
    return None


def _strip_tags(text: str) -> str:
    return " ".join(_TAG_RE.sub(" ", _PEER_WRAPPER_RE.sub("", text)).split())


def turn_start_prompt(entry: Dict[str, Any]) -> str:
    """The prompt text if this entry starts a turn, else ''.

    A turn starts on a typed prompt and also on anything that wakes the session
    by itself: a message from another session, a background task notice, an idle
    notice. Those used to be skipped (they start with '<' or are meta entries),
    so the Stop hook paired the reply to a message from another session with the last typed
    prompt and re-logged every edit since it.
    """
    if entry.get("type") != "user" or entry.get("isSidechain"):
        return ""
    text = _entry_text(entry)
    if text is None:
        return ""
    origin = entry.get("origin") if isinstance(entry.get("origin"), dict) else {}
    kind = origin.get("kind")
    if text.startswith("[Request interrupted"):
        return ""
    if kind == "peer":
        body = str(origin.get("body") or "").strip() or _strip_tags(text)
        return f"Message from {origin.get('name') or 'another session'}: {body}"
    if kind == "task-notification":
        match = _TASK_SUMMARY_RE.search(text)
        return "Background task: " + (" ".join(match.group(1).split()) if match else _strip_tags(text))
    if kind == "human":
        if entry.get("isMeta"):
            return ""
        if text.startswith("<") and not text.startswith("<pasted"):
            return _strip_tags(text)
        return text
    if entry.get("isMeta"):
        return text if text.startswith(_IDLE_NOTICE_PREFIX) else ""
    # Transcripts without an origin field: typed prompts only.
    if text.startswith("<") and not text.startswith("<pasted"):
        return ""
    return text


def _is_typed(entry: Dict[str, Any]) -> bool:
    if entry.get("isMeta"):
        return False  # idle notices and other injected entries are not typed
    origin = entry.get("origin") if isinstance(entry.get("origin"), dict) else {}
    return origin.get("kind") in (None, "human")


def _result_text(block: Dict[str, Any]) -> str:
    content = block.get("content")
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return " ".join(b.get("text", "") for b in content if isinstance(b, dict) and isinstance(b.get("text"), str))
    return ""


def _after_finished_reply(entries: List[Dict[str, Any]], index: int) -> bool:
    """True when the session was idle before this entry (the last reply did not end in a tool call).

    A message or task notice that lands mid-turn is delivered between a tool
    result and the next reply; it is part of that turn, not the start of one.
    """
    for entry in reversed(entries[:index]):
        if entry.get("isSidechain"):
            continue
        if entry.get("type") == "user" and _entry_text(entry) is None:
            return False  # a tool result: the turn was still running
        if entry.get("type") == "assistant":
            content = (entry.get("message") or {}).get("content") if isinstance(entry.get("message"), dict) else None
            blocks = [b for b in content if isinstance(b, dict)] if isinstance(content, list) else []
            return not blocks or blocks[-1].get("type") != "tool_use"
    return True


_USER_REQUEST_RE = re.compile(r"<USER_REQUEST>\s*(.*?)\s*</USER_REQUEST>", re.DOTALL)
_AGY_META_BLOCK_RE = re.compile(
    r"<(?:ADDITIONAL_METADATA|USER_SETTINGS_CHANGE)>.*?</(?:ADDITIONAL_METADATA|USER_SETTINGS_CHANGE)>",
    re.DOTALL,
)
_EXIT_NONZERO_RE = re.compile(r"Command exited with code (?!0\b)\d+")


def extract_user_request(text: str) -> str:
    """Unwrap Antigravity's <USER_REQUEST> envelope and drop metadata blocks."""
    if not text:
        return ""
    match = _USER_REQUEST_RE.search(text)
    if match:
        return match.group(1).strip()
    return _AGY_META_BLOCK_RE.sub("", text).strip()


def _unwrap_tool_arg(value: Any) -> str:
    """Decode protojson string-encoded tool arguments from Antigravity transcripts."""
    if not isinstance(value, str):
        return ""
    stripped = value.strip()
    if len(stripped) >= 2 and stripped[0] == '"' and stripped[-1] == '"':
        try:
            decoded = json.loads(stripped)
            if isinstance(decoded, str):
                return decoded
        except json.JSONDecodeError:
            pass
    return stripped


def _is_antigravity_transcript(entries: List[Dict[str, Any]]) -> bool:
    return any(
        "step_index" in entry or entry.get("type") in ("USER_INPUT", "PLANNER_RESPONSE")
        for entry in entries
    )


def _last_turn_antigravity(entries: List[Dict[str, Any]]) -> Dict[str, Any]:
    """Summarise the latest turn from an Antigravity transcript.jsonl file."""
    start = None
    prompt = ""
    for index in range(len(entries) - 1, -1, -1):
        entry = entries[index]
        if entry.get("type") != "USER_INPUT":
            continue
        source = str(entry.get("source") or "")
        if source and source not in ("USER_EXPLICIT", "USER"):
            continue
        text = extract_user_request(str(entry.get("content") or ""))
        if text:
            start = index
            prompt = text
            break
    if start is None:
        return {"prompt": "", "assistant": "", "tools": [], "edited_files": [],
                "recorded": False, "start_id": ""}
    tools: List[str] = []
    edited: List[str] = []
    assistant_text = ""
    recorded = False
    saw_record_run = False
    for entry in entries[start + 1:]:
        step_type = entry.get("type")
        if step_type == "PLANNER_RESPONSE":
            content = entry.get("content")
            if isinstance(content, str) and content.strip():
                assistant_text = content.strip()
            tool_calls = entry.get("tool_calls")
            for call in tool_calls if isinstance(tool_calls, list) else []:
                if not isinstance(call, dict):
                    continue
                name = str(call.get("name") or "")
                if not name:
                    continue
                tools.append(name)
                args = call.get("args") if isinstance(call.get("args"), dict) else {}
                if name in ANTIGRAVITY_EDIT_TOOLS or name in EDIT_TOOLS:
                    raw_path = (
                        args.get("Path")
                        or args.get("TargetFile")
                        or args.get("file_path")
                        or args.get("path")
                        or args.get("notebook_path")
                    )
                    file_path = _unwrap_tool_arg(raw_path)
                    if file_path and file_path not in edited:
                        edited.append(file_path)
                if name == "run_command":
                    cmd_line = _unwrap_tool_arg(args.get("CommandLine") or args.get("command") or "")
                    if _RECORD_RUN_RE.search(cmd_line):
                        saw_record_run = True
        elif step_type == "GENERIC" and saw_record_run:
            content = entry.get("content")
            if (isinstance(content, str)
                    and not _EXIT_NONZERO_RE.search(content)
                    and any(marker in content for marker in _RECORDED_MARKERS)):
                recorded = True
    first = entries[start]
    step_idx = first.get("step_index")
    start_id = f"step-{step_idx}" if step_idx is not None else f"line-{start}"
    return {
        "prompt": prompt,
        "assistant": assistant_text,
        "tools": tools,
        "edited_files": edited,
        "recorded": recorded,
        "start_id": start_id,
    }


def latest_user_step_key(transcript_path: Optional[str], prompt: str) -> str:
    """Stable identifier for the current user turn (used to deduplicate PreInvocation calls).

    Returns "" when the transcript does not identify the turn: a key built from the
    prompt text alone would also match a later turn that repeats the same question,
    and that turn's recall would be wrongly skipped.
    """
    digest = hashlib.sha1(prompt.encode("utf-8")).hexdigest()[:12]
    if transcript_path:
        entries = _load_transcript(transcript_path)
        for index in range(len(entries) - 1, -1, -1):
            entry = entries[index]
            if entry.get("type") == "USER_INPUT":
                step_idx = entry.get("step_index", index)
                return f"step-{step_idx}-{digest}"
    return ""


def last_turn(transcript_path: str) -> Dict[str, Any]:
    """Summarise the latest turn: prompt, final assistant text, edited files.

    Supports both Claude Code and Antigravity JSONL transcript formats.
    ``recorded`` is True when the turn already ran ``obmem record-run`` itself;
    ``start_id`` identifies the entry that started the turn.
    """
    entries = _load_transcript(transcript_path)
    if _is_antigravity_transcript(entries):
        return _last_turn_antigravity(entries)
    start = None
    prompt = ""
    for index in range(len(entries) - 1, -1, -1):
        prompt = turn_start_prompt(entries[index])
        if prompt and (_is_typed(entries[index]) or _after_finished_reply(entries, index)):
            start = index
            break
    if start is None:
        return {"prompt": "", "assistant": "", "tools": [], "edited_files": [],
                "recorded": False, "start_id": ""}
    tools: List[str] = []
    edited: List[str] = []
    assistant_text = ""
    recorded = False
    record_ids: set = set()
    for entry in entries[start + 1:]:
        if entry.get("isSidechain"):
            continue
        if entry.get("type") == "user":
            # Only a record-run that actually wrote a note counts (not a grep or echo of the text).
            content = (entry.get("message") or {}).get("content") if isinstance(entry.get("message"), dict) else None
            for block in content if isinstance(content, list) else []:
                if (isinstance(block, dict) and block.get("type") == "tool_result"
                        and str(block.get("tool_use_id", "")) in record_ids and not block.get("is_error")
                        and any(marker in _result_text(block) for marker in _RECORDED_MARKERS)):
                    recorded = True
            continue
        if entry.get("type") != "assistant":
            continue
        message = entry.get("message") if isinstance(entry.get("message"), dict) else {}
        content = message.get("content")
        for block in content if isinstance(content, list) else []:
            if not isinstance(block, dict):
                continue
            if block.get("type") == "tool_use":
                name = str(block.get("name", ""))
                tools.append(name)
                tool_input = block.get("input") if isinstance(block.get("input"), dict) else {}
                file_path = tool_input.get("file_path") or tool_input.get("notebook_path")
                if name in EDIT_TOOLS and file_path and file_path not in edited:
                    edited.append(str(file_path))
                if name == "Bash" and _RECORD_RUN_RE.search(str(tool_input.get("command", ""))):
                    record_ids.add(str(block.get("id", "")))
            elif block.get("type") == "text" and isinstance(block.get("text"), str) and block["text"].strip():
                assistant_text = block["text"].strip()
    first = entries[start]
    return {
        "prompt": prompt,
        "assistant": assistant_text,
        "tools": tools,
        "edited_files": edited,
        "recorded": recorded,
        "start_id": str(first.get("uuid") or first.get("promptId") or f"line-{start}"),
    }


# ---------------------------------------------------------------------------
# Stop-hook de-duplication: one auto note per turn, even if Stop fires again
# ---------------------------------------------------------------------------

_SEEN_MAX_AGE = 14 * 24 * 3600


def _seen_dir() -> Path:
    override = os.environ.get("OBMEM_STOP_STATE", "").strip()
    return Path(override) if override else Path.home() / ".cache" / "obmem" / "stop-hook-seen"


def _seen_file(session_id: str) -> Path:
    # One small file per session: concurrent sessions never rewrite each other's state.
    return _seen_dir() / (hashlib.sha1(session_id.encode("utf-8")).hexdigest() + ".txt")


def mark_compacted(session_id: str) -> None:
    """Remember when this session last lost its context to compaction."""
    if not session_id:
        return
    try:
        target = _seen_file(session_id).with_suffix(".compacted")
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(str(time.time()), encoding="utf-8")
    except OSError:
        pass


def compacted_at(session_id: str) -> float:
    """Epoch seconds of the session's last compaction, or 0.0 if none."""
    if not session_id:
        return 0.0
    try:
        return float(_seen_file(session_id).with_suffix(".compacted").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return 0.0


def claim_summary(session_id: str, text: str) -> bool:
    """True the first time a given compaction summary is claimed for this session.

    The claim is an exclusive file create, so two hooks racing over the same
    summary save one note between them, and a summary from an earlier
    compaction is never saved again.
    """
    if not session_id or not text:
        return False
    digest = hashlib.sha1(text.encode("utf-8")).hexdigest()[:16]
    target = _seen_file(session_id).with_name(f"{_seen_file(session_id).stem}-{digest}.claim")
    try:
        target.parent.mkdir(parents=True, exist_ok=True)
        os.close(os.open(target, os.O_CREAT | os.O_EXCL | os.O_WRONLY))
        return True
    except FileExistsError:
        return False
    except OSError:
        return True  # state dir unusable: saving twice beats never saving


def summary_claimed(session_id: str, text: str) -> bool:
    if not session_id or not text:
        return False
    digest = hashlib.sha1(text.encode("utf-8")).hexdigest()[:16]
    return _seen_file(session_id).with_name(f"{_seen_file(session_id).stem}-{digest}.claim").exists()


def turn_already_logged(session_id: str, start_id: str) -> bool:
    if not session_id or not start_id:
        return False
    try:
        return _seen_file(session_id).read_text(encoding="utf-8").strip() == start_id
    except (OSError, ValueError):
        return False


def mark_turn_logged(session_id: str, start_id: str) -> None:
    if not session_id or not start_id:
        return
    try:
        target = _seen_file(session_id)
        target.parent.mkdir(parents=True, exist_ok=True)
        tmp = target.with_suffix(f".{os.getpid()}.tmp")
        tmp.write_text(start_id, encoding="utf-8")
        tmp.replace(target)
        cutoff = time.time() - _SEEN_MAX_AGE
        for old in [*target.parent.glob("*.txt"), *target.parent.glob("*.claim")]:
            try:
                if old.stat().st_mtime < cutoff:
                    old.unlink()
            except OSError:
                pass
    except OSError:
        pass


def _preinvocation_dir() -> Path:
    override = os.environ.get("OBMEM_PREINVOCATION_STATE", "").strip()
    return Path(override) if override else Path.home() / ".cache" / "obmem" / "preinvocation-seen"


def _preinvocation_file(session_id: str) -> Path:
    return _preinvocation_dir() / (hashlib.sha1(session_id.encode("utf-8")).hexdigest() + ".txt")


def prompt_already_searched(session_id: str, turn_key: str) -> bool:
    """True if PreInvocation already ran memory recall for this user turn."""
    if not session_id or not turn_key:
        return False
    try:
        return _preinvocation_file(session_id).read_text(encoding="utf-8").strip() == turn_key
    except (OSError, ValueError):
        return False


def mark_prompt_searched(session_id: str, turn_key: str) -> None:
    if not session_id or not turn_key:
        return
    try:
        target = _preinvocation_file(session_id)
        target.parent.mkdir(parents=True, exist_ok=True)
        tmp = target.with_suffix(f".{os.getpid()}.tmp")
        tmp.write_text(turn_key, encoding="utf-8")
        tmp.replace(target)
        cutoff = time.time() - _SEEN_MAX_AGE
        for old in target.parent.glob("*.txt"):
            try:
                if old.stat().st_mtime < cutoff:
                    old.unlink()
            except OSError:
                pass
    except OSError:
        pass


def record_run(workspace: str, project: str, *, title: str, prompt: str, summary: str,
               actions: str, tags: str, session: str = "", decisions: str = "") -> subprocess.CompletedProcess:
    cmd = [
        obmem_bin(), "record-run",
        "--project", project,
        # "=": text that starts with a dash would otherwise read as an option and lose the note.
        "--title=" + truncate(redact_secrets(title), 80),
        "--prompt=" + truncate(redact_secrets(prompt), 3000),
        "--summary=" + truncate(redact_secrets(summary), 3000),
        "--actions=" + truncate(redact_secrets(actions), 1000),
        "--tags", tags,
        "--workspace", workspace,
        # Captured turns are titled after the message that started them, so
        # title-matched links would join notes by sender, not topic.
        "--no-auto-relate",
    ]
    if decisions:
        cmd.append("--decisions=" + truncate(redact_secrets(decisions), 600))
    # Through the environment, not a flag: an older obmem without --session would
    # reject the flag and lose the note; it simply ignores the variable.
    env = {**os.environ, "OBMEM_SESSION_ID": session} if session else None
    try:
        return subprocess.run(cmd, text=True, encoding="utf-8", errors="replace", capture_output=True, check=False, timeout=60, env=env)
    except (OSError, subprocess.SubprocessError) as exc:
        return subprocess.CompletedProcess(cmd, 1, "", str(exc))
