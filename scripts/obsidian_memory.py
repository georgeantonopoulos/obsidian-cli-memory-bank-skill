#!/usr/bin/env python3
"""
Manage a project knowledge memory bank in Obsidian via Obsidian CLI.
"""

from __future__ import annotations

import argparse
import contextlib
import errno
import io
import json
import math
import os

try:  # advisory file locks
    import fcntl
except ImportError:  # Windows
    fcntl = None  # type: ignore[assignment]
try:
    import msvcrt
except ImportError:
    msvcrt = None  # type: ignore[assignment]
import plistlib
import posixpath
import re
import shutil
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, Iterable, Iterator, List, Optional, Sequence, Tuple


SKILL_ROOT = Path(__file__).resolve().parents[1]
STATE_DIR = SKILL_ROOT / "state"
STATE_FILE = STATE_DIR / "vault_config.json"
USER_STATE_FILE = Path.home() / ".local" / "state" / "obsidian-cli-memory-bank" / "vault_config.json"
PROJECT_ROOT = "Project Memory"
PROJECTS_INDEX_PATH = Path(PROJECT_ROOT) / "Projects Index.md"
DEFAULT_AUDIT_EVERY_RUNS = 5
COMPACTION_NOTE_LIMIT = 14
COMPACTION_SOURCE_LIMIT = 80
STOP_WORDS = {
    "about",
    "above",
    "after",
    "again",
    "agent",
    "also",
    "and",
    "another",
    "around",
    "asked",
    "because",
    "before",
    "between",
    "but",
    "can",
    "check",
    "code",
    "codex",
    "command",
    "current",
    "done",
    "each",
    "file",
    "files",
    "fix",
    "fixed",
    "for",
    "from",
    "had",
    "has",
    "have",
    "into",
    "just",
    "local",
    "make",
    "memory",
    "more",
    "next",
    "note",
    "notes",
    "now",
    "out",
    "path",
    "project",
    "prompt",
    "record",
    "recorded",
    "repo",
    "run",
    "runs",
    "source",
    "same",
    "should",
    "that",
    "the",
    "then",
    "this",
    "through",
    "updated",
    "use",
    "user",
    "using",
    "vault",
    "was",
    "were",
    "what",
    "when",
    "where",
    "which",
    "while",
    "with",
    "work",
    "working",
    "hyperprompt",
    "learnings",
    "medium",
    "simple",
    "single",
    "multi",
    "wide",
    "tool",
    "claude",
    "auto",
    "log",
    "summary",
    "insight",
}
GOTCHA_WORDS = {
    "access",
    "blocked",
    "broken",
    "bug",
    "cannot",
    "crash",
    "duplicate",
    "error",
    "fail",
    "failed",
    "fails",
    "fallback",
    "gotcha",
    "missing",
    "not",
    "permission",
    "permissions",
    "regression",
    "risk",
    "unsupported",
    "verify",
    "warning",
    "wrong",
}
TOPIC_RULES: List[Tuple[str, str]] = [
    ("arri", r"\b(arri|arriraw|arricore|alexa|ari|hde|logc4?)\b"),
    ("braw", r"\b(braw|blackmagic)\b"),
    ("color-management", r"\b(color|aces|acescg|ap0|ap1|ocio|openexr|exr|saturation|chromaticities|logc3|srgb|p3)\b"),
    ("export", r"\b(export|exports|exporter|conversion|transcode|transcoder)\b"),
    ("permissions", r"\b(permission|permissions|access|grant access|sandbox)\b"),
    ("mxf", r"\b(mxf|dnxhd|vc3)\b"),
    ("video-export", r"\b(h264|h\.264|prores|mov|mp4|avassetwriter|avfoundation|videotranscoder)\b"),
    # Bare "channel" and "sample" are not audio evidence. An image compositor
    # says both constantly about RGBA channels and pixel sampling, which filed
    # most of one project's node-graph work under Audio.
    (
        "audio",
        r"\b(?:audio|pcm|waveform|loudness|lufs|stereo|mono|decibel)\b"
        r"|\bsample[\s-]?rate\b"
        r"|\baudio[\s-]?channel\b",
    ),
    ("duration", r"\b(duration|fps|framerate|frame-rate|framecount|frame-count|retiming)\b"),
    ("queue", r"\b(queue|queued|batch)\b"),
    ("release", r"\b(beta|testflight|release|ship|build|archive|version)\b"),
    ("testing", r"\b(test|tests|xcode|regression|fixture|verify|verified|validation|runtime|launch)\b"),
    ("performance", r"\b(performance|slow|speed|faster|cache|memory|balloon|optimi[sz]e|benchmark)\b"),
    ("debugging", r"\b(crash|bug|postmortem|warning|failure|failed|fails|error|root cause|lessons)\b"),
    ("git", r"\b(git|commit|push|branch|pr|pull request|merge|main)\b"),
    ("docs-research", r"\b(docs|documentation|research|plan|spec|guide|investigate|investigation)\b"),
    ("tooling", r"\b(computer use|plugin|mcp|hook|notify|claude|codex|obsidian|memory sync)\b"),
    ("ui", r"\b(ui|sidebar|selection|panel|view|button|layout|scroll)\b"),
]


def slugify(value: str) -> str:
    normalized = value.strip().lower()
    normalized = re.sub(r"[^a-z0-9]+", "-", normalized)
    normalized = re.sub(r"-{2,}", "-", normalized)
    return normalized.strip("-")


def sanitize_note_title_component(value: str, fallback: str = "Project") -> str:
    # Keep note titles readable while blocking path traversal/separator injection.
    sanitized = value.strip()
    sanitized = sanitized.replace("/", " ").replace("\\", " ")
    sanitized = sanitized.replace("..", " ")
    # `[ ] # ^ |` end or split a wiki link to the note.
    sanitized = re.sub(r"[:*?\"<>|\[\]#^]+", " ", sanitized)
    sanitized = re.sub(r"\s+", " ", sanitized).strip()
    # Obsidian hides files whose name starts with a dot, so links to a
    # ".claude Home" note would never open.
    sanitized = sanitized.lstrip(". ").strip()
    return sanitized or fallback


def normalize_workspace(path: Path) -> str:
    return str(path.resolve())


def _while_in_use(action):
    """Run ``action``; on Windows, try again for up to a second while another
    process has the file open."""
    for _ in range(100 if os.name == "nt" else 0):
        try:
            return action()
        except PermissionError:
            time.sleep(0.01)
    return action()


def _md_files(folder: Path, pattern: str = "*.md", *, deep: bool = False) -> Iterator[Path]:
    """The notes in ``folder``, with ``deep`` also below it. Every listing goes
    through here: on drives without extended attributes (WebDAV, exFAT, many
    network shares) macOS keeps a binary ``._name.md`` file beside each note."""
    for path in folder.rglob(pattern) if deep else folder.glob(pattern):
        if not path.name.startswith("._"):
            yield path


class ConfigStore:
    def __init__(self, state_file: Optional[Path] = None) -> None:
        if state_file is None:
            env_state = os.environ.get("OBMEM_STATE_FILE")
            state_file = Path(env_state).expanduser() if env_state else STATE_FILE
        if state_file == STATE_FILE and USER_STATE_FILE.exists():
            state_file = USER_STATE_FILE
        self.state_file = state_file
        self.state_file.parent.mkdir(parents=True, exist_ok=True)
        if self.state_file.exists():
            self._harden_permissions()

    def load(self) -> Dict[str, object]:
        if not self.state_file.exists():
            return {
                "default_vault_path": "",
                "workspace_vaults": {},
                "audit_every_runs": DEFAULT_AUDIT_EVERY_RUNS,
                "run_counters": {},
            }
        for wait in (0.02, 0.05, 0.1, 0.2, 0):
            try:
                data = json.loads(_while_in_use(self.state_file.read_bytes).decode("utf-8-sig"))
                why = "" if isinstance(data, dict) else "not an object"
            except json.JSONDecodeError as exc:
                why = f"line {exc.lineno}: {exc.msg}"
            except UnicodeDecodeError:
                why = "not UTF-8 text"
            if not why:
                break
            time.sleep(wait)  # another obmem may be halfway through writing it
        else:
            # Never start over from defaults: the next save would drop every saved vault.
            raise SystemExit(f"Settings file is not valid JSON ({why}): {self.state_file}\n"
                             "Fix it, or move it away and run obmem set-vault again.")
        if "workspace_vaults" not in data or not isinstance(data["workspace_vaults"], dict):
            data["workspace_vaults"] = {}
        if "default_vault_path" not in data:
            data["default_vault_path"] = ""
        if "audit_every_runs" not in data or not isinstance(data["audit_every_runs"], int):
            data["audit_every_runs"] = DEFAULT_AUDIT_EVERY_RUNS
        if "run_counters" not in data or not isinstance(data["run_counters"], dict):
            data["run_counters"] = {}
        return data

    def save(self, data: Dict[str, object]) -> None:
        try:
            self._write_state(data)
        except PermissionError:
            if self.state_file != STATE_FILE:
                raise
            self.state_file = USER_STATE_FILE
            self.state_file.parent.mkdir(parents=True, exist_ok=True)
            self._write_state(data)

    def _write_state(self, data: Dict[str, object]) -> None:
        text = json.dumps(data, indent=2, sort_keys=True) + "\n"
        # Replaced whole: a save running at the same moment must never read it half written.
        target = self.state_file.resolve()
        temp = target.with_name(f".{target.name}.{os.getpid()}.{threading.get_ident()}.tmp")
        try:
            with os.fdopen(os.open(temp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), "w", encoding="utf-8") as out:
                out.write(text)
            _while_in_use(lambda: os.replace(temp, target))
        except PermissionError:
            # The folder is read-only, or another process keeps the file open
            # (Windows) and it cannot be replaced: write in place.
            target.write_text(text, encoding="utf-8", newline="\n")
        finally:
            with contextlib.suppress(OSError):
                temp.unlink()
        self._harden_permissions()

    @contextlib.contextmanager
    def _updating(self) -> Iterator[Dict[str, object]]:
        """The state to change, saved at the end of the block. Locked, so
        simultaneous updates do not drop each other's change."""
        try:
            handle = open(self.state_file.with_name(self.state_file.name + ".lock"), "a")
        except OSError:  # a folder we cannot write to: update without the lock
            handle = None
        try:
            with _note_lock(handle) if handle else contextlib.nullcontext():
                data = self.load()
                yield data
                self.save(data)
        finally:
            if handle:
                handle.close()

    def set_vault(self, vault_path: Path, workspace: Optional[Path]) -> Dict[str, object]:
        normalized_vault = str(vault_path.resolve())
        with self._updating() as data:
            if workspace is not None:
                key = normalize_workspace(workspace)
                data["workspace_vaults"][key] = normalized_vault  # type: ignore[index]
            if not data.get("default_vault_path"):
                data["default_vault_path"] = normalized_vault
        return data

    def resolve_vault(self, workspace: Optional[Path]) -> str:
        data = self.load()
        workspace_map: Dict[str, str] = data.get("workspace_vaults", {})  # type: ignore[assignment]
        if workspace is not None:
            current = workspace.resolve()
            # Support nested directories by checking nearest ancestor first.
            for candidate in [current, *current.parents]:
                key = str(candidate)
                if key in workspace_map:
                    return workspace_map[key]
        return str(data.get("default_vault_path", ""))

    def get_audit_every_runs(self) -> int:
        data = self.load()
        value = data.get("audit_every_runs", DEFAULT_AUDIT_EVERY_RUNS)
        if not isinstance(value, int):
            return DEFAULT_AUDIT_EVERY_RUNS
        return max(0, value)

    def get_search_ranker(self) -> str:
        ranker = self.load().get("search_ranker", "local")
        return ranker if ranker in ("local", "auto", "jev") else "local"

    def set_search_ranker(self, ranker: str) -> None:
        if ranker not in ("local", "auto", "jev"):
            raise ValueError(f"Invalid search ranker: {ranker}")
        with self._updating() as data:
            data["search_ranker"] = ranker

    def set_audit_every_runs(self, runs: int) -> None:
        with self._updating() as data:
            data["audit_every_runs"] = max(0, runs)

    def bump_run_counter(self, workspace: Path, project_slug: str) -> int:
        key = self._counter_key(workspace, project_slug)
        with self._updating() as data:
            counters: Dict[str, int] = data["run_counters"]  # type: ignore[assignment]
            counters[key] = int(counters.get(key, 0)) + 1
        return counters[key]

    def reset_run_counter(self, workspace: Path, project_slug: str) -> None:
        with self._updating() as data:
            data["run_counters"].pop(self._counter_key(workspace, project_slug), None)  # type: ignore[attr-defined]

    @staticmethod
    def _counter_key(workspace: Path, project_slug: str) -> str:
        return f"{normalize_workspace(workspace)}::{project_slug}"

    def _harden_permissions(self) -> None:
        try:
            self.state_file.chmod(0o600)
        except OSError:
            # Best-effort on filesystems that may not support chmod semantics.
            pass


@dataclass
class NotePaths:
    project_slug: str
    project_dir: Path
    home: Path
    moc: Path
    run_log: Path
    decisions: Path
    questions: Path
    architecture: Path
    roadmap: Path
    debugging_notes: Path
    release_notes: Path
    current_memory: Path
    topics_dir: Path
    compactions_dir: Path
    archived_runs_dir: Path
    archived_topics_dir: Path
    archived_compactions_dir: Path
    runs_dir: Path


def build_note_paths(project_name: str) -> NotePaths:
    project_slug = slugify(project_name) or "project"
    project_dir = Path(PROJECT_ROOT) / project_slug
    project_display_name = sanitize_note_title_component(project_name, fallback="Project")
    project_home_name = f"{project_display_name} Home".strip()
    if project_home_name == "Home":
        project_home_name = "Project Home"
    home = project_dir / f"{project_home_name}.md"
    moc = project_dir / "MOC.md"
    run_log = project_dir / "Run Log.md"
    decisions = project_dir / "Decisions.md"
    questions = project_dir / "Open Questions.md"
    architecture = project_dir / "Architecture.md"
    roadmap = project_dir / "Roadmap.md"
    debugging_notes = project_dir / "Debugging Notes.md"
    release_notes = project_dir / "Release Notes.md"
    current_memory = project_dir / "Current Memory.md"
    topics_dir = project_dir / "Topics"
    compactions_dir = project_dir / "Compactions"
    archived_runs_dir = project_dir / "Archive" / "Runs"
    archived_topics_dir = project_dir / "Archive" / "Topics"
    archived_compactions_dir = project_dir / "Archive" / "Compactions"
    runs_dir = project_dir / "Runs"
    return NotePaths(
        project_slug=project_slug,
        project_dir=project_dir,
        home=home,
        moc=moc,
        run_log=run_log,
        decisions=decisions,
        questions=questions,
        architecture=architecture,
        roadmap=roadmap,
        debugging_notes=debugging_notes,
        release_notes=release_notes,
        current_memory=current_memory,
        topics_dir=topics_dir,
        compactions_dir=compactions_dir,
        archived_runs_dir=archived_runs_dir,
        archived_topics_dir=archived_topics_dir,
        archived_compactions_dir=archived_compactions_dir,
        runs_dir=runs_dir,
    )


class ObsidianCLI:
    def __init__(self, vault_path: Path, dry_run: bool = False) -> None:
        self.vault_path = vault_path
        self.dry_run = dry_run

    def run(self, command: str, *args: str, retries: int = 2) -> str:
        local_result = self.run_local(command, *args)
        if local_result is not None:
            return local_result

        cmd = ["obsidian", command, *args]
        if self.dry_run:
            printable = " ".join(cmd)
            return f"[dry-run] {printable}"
        last_error: RuntimeError | None = None
        for attempt in range(1 + retries):
            completed = subprocess.run(
                cmd,
                cwd=self.vault_path,
                text=True, encoding="utf-8", errors="replace",
                capture_output=True,
                check=False,
            )
            if completed.returncode == 0 and not _contains_cli_error(
                completed.stdout
            ) and not _contains_cli_error(completed.stderr):
                return completed.stdout.strip()
            last_error = RuntimeError(
                f"Obsidian CLI failed ({completed.returncode}) for: {' '.join(cmd)}\n"
                f"stdout:\n{completed.stdout}\n"
                f"stderr:\n{completed.stderr}"
            )
            if _is_transient_ipc_error(completed) and attempt < retries:
                time.sleep(1)
                continue
            break
        raise last_error  # type: ignore[misc]

    def run_local(self, command: str, *args: str) -> Optional[str]:
        if command == "create":
            relative_path = _arg_value(args, "path")
            content = _arg_value(args, "content") or ""
            if not relative_path:
                return None
            return self.write_file(Path(relative_path), content, overwrite=False)
        if command == "append":
            relative_path = _arg_value(args, "path")
            content = _arg_value(args, "content") or ""
            if not relative_path:
                return None
            return self.append_file(Path(relative_path), content)
        if command == "read":
            relative_path = _arg_value(args, "path")
            if not relative_path:
                return None
            return self.read_file(Path(relative_path))
        if command == "search":
            query = _arg_value(args, "query") or " ".join(args)
            return self.search_files(
                query, include_archive="include-archive" in args,
                limit=int(_arg_value(args, "limit") or 25),
            )
        if command == "unresolved":
            return self.audit_unresolved(
                verbose="verbose" in args,
                scope=self._audit_scope(args),
            )
        if command == "orphans":
            return self.audit_orphans(scope=self._audit_scope(args))
        if command == "deadends":
            return self.audit_deadends(scope=self._audit_scope(args))
        if command == "backlinks":
            relative_path = _arg_value(args, "path")
            if not relative_path:
                return None
            return self.audit_backlinks(Path(relative_path), counts_only="counts" in args)
        return None

    def _audit_scope(self, args: Tuple[str, ...]) -> Optional[Path]:
        raw_scope = _arg_value(args, "scope")
        return Path(raw_scope) if raw_scope else None

    def _audit_notes(self, scope: Optional[Path]) -> List[Path]:
        root = self.vault_path.resolve()
        if scope is not None:
            candidate = (self.vault_path / scope).resolve()
            try:
                candidate.relative_to(root)
            except ValueError as exc:
                raise RuntimeError(f"Audit scope escapes vault: {scope.as_posix()}") from exc
            root = candidate
        if not root.exists():
            return []
        return list(_md_files(root, deep=True))

    def write_file(self, relative_path: Path, content: str, *, overwrite: bool) -> str:
        absolute = self.vault_path / relative_path
        if self.dry_run:
            return f"[dry-run] write {relative_path.as_posix()}"
        if absolute.exists() and not overwrite:
            return f"exists:{relative_path.as_posix()}"
        absolute.parent.mkdir(parents=True, exist_ok=True)
        absolute.write_text(content, encoding="utf-8", newline="\n")
        return f"created:{relative_path.as_posix()}"

    def append_file(self, relative_path: Path, content: str) -> str:
        absolute = self.vault_path / relative_path
        if self.dry_run:
            return f"[dry-run] append {relative_path.as_posix()}"
        absolute.parent.mkdir(parents=True, exist_ok=True)
        absolute.touch(exist_ok=True)
        handle, lock = _open_locked(absolute, "a+b")
        with handle, _closing(lock):
            # Appended markdown entries must start on their own line even when
            # a prior writer omitted its trailing newline. Checked under the
            # lock, together with the write, so a link rewrite can't interleave.
            handle.seek(0, os.SEEK_END)
            needs_separator = False
            if handle.tell():
                handle.seek(-1, os.SEEK_END)
                needs_separator = handle.read(1) not in (b"\n", b"\r")
            handle.seek(0, os.SEEK_END)
            if needs_separator:
                handle.write(b"\n")
            handle.write(content.encode("utf-8"))
        return f"appended:{relative_path.as_posix()}"

    def read_file(self, relative_path: Path) -> str:
        absolute = self.vault_path / relative_path
        if self.dry_run:
            return f"[dry-run] read {relative_path.as_posix()}"
        if not absolute.exists():
            raise RuntimeError(f"Note not found: {relative_path.as_posix()}")
        return absolute.read_text(encoding="utf-8")

    def search_files(self, query: str, *, include_archive: bool = False, limit: int = 25) -> str:
        scoped_path, terms = _parse_local_search_query(query)
        root = self.vault_path / scoped_path if scoped_path else self.vault_path
        if self.dry_run:
            return f"[dry-run] search {query}"
        if not root.exists():
            return "Found 0 hits."

        patterns = _compile_term_patterns(terms)
        exclude_session, exclude_since = _excluded_session()

        # First pass: per-note term frequencies and lengths. BM25 needs corpus
        # statistics, so nothing can be scored until every note has been seen.
        documents: List[Tuple[str, List[int], int]] = []
        # The cheap substring screen uses each term's root so "sourcing"
        # still lets a note that only says "source" through to the word match.
        lowered_terms = [term.lower() for term in terms if term]
        # The other spelling's root too: "colour" lets a note saying "color" through.
        screen_terms = [
            tuple(_word_root(form) for form in (term, *_spelling_variants(term)))
            if _word_forms_regex(term) else (term,)
            for term in lowered_terms
        ]
        for note in _markdown_files(root, self.vault_path, skip_archive=not include_archive):
            relative = note.relative_to(self.vault_path).as_posix()
            try:
                text = note.read_text(encoding="utf-8")
            except UnicodeDecodeError:
                continue
            haystack = f"{note.stem}\n{text}"
            # Most notes hold none of the terms; a plain substring check skips
            # them before the slower whole-word counting.
            lowered = haystack.lower()
            if terms and not any(root in lowered for roots in screen_terms for root in roots):
                continue
            if exclude_session and _written_by(text, exclude_session, exclude_since):
                continue
            if _is_wrapper_run(relative, text):
                continue
            # The title is worth more than a passing mention in the body, so it
            # is counted twice rather than given a separate scoring branch.
            title = note.stem
            frequencies = [
                len(pattern.findall(haystack)) + len(pattern.findall(title))
                if any(root in lowered for root in roots) else 0
                for pattern, roots in zip(patterns, screen_terms)
            ]
            if not terms or any(frequencies):
                length = max(len(_WORD_RE.findall(haystack)), 1)
                documents.append((relative, frequencies, length))

        hits = _rank_documents(documents, len(patterns))
        lines = [f"Found {len(hits)} hits; showing {min(limit, len(hits))}."]
        lines.extend(f"  {path} (score {score})" for score, path in hits[:limit])
        return "\n".join(lines)

    def audit_unresolved(self, *, verbose: bool, scope: Optional[Path] = None) -> str:
        index = _NoteIndex(self.vault_path.resolve())
        counts: Dict[str, int] = {}
        sources: Dict[str, List[str]] = {}
        for note in self._audit_notes(scope):
            body = note.read_text(encoding="utf-8", errors="replace")
            relative = note.resolve().relative_to(self.vault_path.resolve())
            base = Path(relative.parent.as_posix().casefold())
            for target in _extract_wikilinks(body, preserve_paths=True):
                if index.resolves(target, base):
                    continue
                counts[target] = counts.get(target, 0) + 1
                sources.setdefault(target, []).append(relative.as_posix())

        if not counts:
            return "0 unresolved link target(s)."
        lines = [f"{len(counts)} unresolved link target(s)."]
        for target, count in sorted(counts.items()):
            lines.append(f"- [[{target}]]: {count}")
            if verbose:
                for source in sources.get(target, [])[:5]:
                    lines.append(f"  - {source}")
        return "\n".join(lines)

    def audit_orphans(self, *, scope: Optional[Path] = None) -> str:
        all_notes = list(_md_files(self.vault_path, deep=True))
        linked = _linked_note_stems(all_notes)
        orphans = []
        for note in self._audit_notes(scope):
            relative = note.relative_to(self.vault_path.resolve())
            if "Archive" in relative.parts:
                continue
            if note.stem not in linked:
                orphans.append(note)
        if not orphans:
            return "0 orphan note(s)."
        lines = [f"{len(orphans)} orphan note(s)."]
        lines.extend(
            f"- {note.relative_to(self.vault_path.resolve()).as_posix()}"
            for note in orphans
        )
        return "\n".join(lines)

    def audit_deadends(self, *, scope: Optional[Path] = None) -> str:
        deadends: List[Path] = []
        for note in self._audit_notes(scope):
            if not _extract_wikilinks(note.read_text(encoding="utf-8", errors="replace")):
                deadends.append(note)
        if not deadends:
            return "0 dead-end note(s)."
        lines = [f"{len(deadends)} dead-end note(s)."]
        lines.extend(
            f"- {note.relative_to(self.vault_path.resolve()).as_posix()}"
            for note in deadends
        )
        return "\n".join(lines)

    def audit_backlinks(self, relative_path: Path, *, counts_only: bool) -> str:
        target = (self.vault_path / relative_path).stem
        backlinks: List[str] = []
        for note in _md_files(self.vault_path, deep=True):
            if note.relative_to(self.vault_path) == relative_path:
                continue
            if target in _extract_wikilinks(note.read_text(encoding="utf-8", errors="replace")):
                backlinks.append(note.relative_to(self.vault_path).as_posix())
        if counts_only:
            return f"{len(backlinks)} backlink(s) to [[{target}]]."
        lines = [f"{len(backlinks)} backlink(s) to [[{target}]]."]
        lines.extend(f"- {path}" for path in backlinks)
        return "\n".join(lines)

    def create_new(self, relative_path: Path, content: str) -> bool:
        """Write a note only if the name is free; False if another writer has it."""
        if self.dry_run:
            print(self.write_file(relative_path, content, overwrite=False))
            return True
        absolute = self.vault_path / relative_path
        absolute.parent.mkdir(parents=True, exist_ok=True)
        try:
            with open(absolute, "x", encoding="utf-8", newline="\n") as handle:
                handle.write(content)
        except FileExistsError:
            return False
        return True

    def ensure_note(self, relative_path: Path, content: str) -> str:
        absolute = self.vault_path / relative_path
        if absolute.exists():
            return f"exists:{relative_path.as_posix()}"
        try:
            return self.run(
                "create",
                f"path={relative_path.as_posix()}",
                f"content={content}",
                "silent",
            )
        except RuntimeError:
            absolute.parent.mkdir(parents=True, exist_ok=True)
            absolute.write_text(content, encoding="utf-8", newline="\n")
            return f"created (direct write):{relative_path.as_posix()}"

    def append(self, relative_path: Path, content: str) -> str:
        return self.run(
            "append",
            f"path={relative_path.as_posix()}",
            f"content={content}",
        )

    def read(self, relative_path: Path) -> str:
        return self.run("read", f"path={relative_path.as_posix()}")


def escape_yaml(value: str) -> str:
    escaped = value.replace('"', '\\"')
    return f"\"{escaped}\""


def now_iso() -> str:
    return datetime.now().astimezone().isoformat(timespec="seconds")


def build_frontmatter(
    *,
    note_type: str,
    project: str,
    tags: List[str],
    extra: Optional[Dict[str, str]] = None,
) -> str:
    lines = [
        "---",
        f"type: {escape_yaml(note_type)}",
        f"project: {escape_yaml(project)}",
        f"created: {escape_yaml(now_iso())}",
        f"updated: {escape_yaml(now_iso())}",
    ]
    if tags:
        lines.append("tags:")
        for tag in tags:
            lines.append(f"  - {escape_yaml(tag)}")
    if extra:
        for key, value in extra.items():
            lines.append(f"{key}: {escape_yaml(value)}")
    lines.append("---")
    return "\n".join(lines)


def build_seed_notes(project_name: str, paths: NotePaths) -> Dict[Path, str]:
    project_home_title = paths.home.stem
    frontmatter_home = build_frontmatter(
        note_type="project-home",
        project=project_name,
        tags=["project-home", paths.project_slug],
    )
    home = "\n".join(
        [
            frontmatter_home,
            "",
            f"# {project_home_title}",
            "",
            f"Primary hub for [[{paths.moc.stem}]], [[{paths.run_log.stem}]], [[{paths.decisions.stem}]], and [[{paths.questions.stem}]].",
            "",
            "## Active Focus",
            "- [ ] Add first execution summary",
            "",
            "## Knowledge Map",
            f"- [[{paths.current_memory.stem}]]",
            f"- [[{paths.moc.stem}]]",
            f"- [[{paths.decisions.stem}]]",
            f"- [[{paths.questions.stem}]]",
            f"- [[{paths.run_log.stem}]]",
            "",
            "## Retrieval Cues",
            "- Add stable keywords for high-value searches.",
        ]
    )

    moc = "\n".join(
        [
            build_frontmatter(
                note_type="moc",
                project=project_name,
                tags=["moc", paths.project_slug],
            ),
            "",
            f"# {paths.moc.stem}",
            "",
            f"Parent note: [[{project_home_title}]]",
            "",
            "## Core Topics",
            f"- [[{paths.current_memory.stem}]]",
            "",
            "## Working Sets",
            f"- [[{paths.decisions.stem}]]",
            f"- [[{paths.questions.stem}]]",
            f"- [[{paths.run_log.stem}]]",
            "",
            "## Recent Runs",
            "- Add the latest execution notes here for quick traversal.",
        ]
    )

    run_log = "\n".join(
        [
            build_frontmatter(
                note_type="run-log",
                project=project_name,
                tags=["runs", paths.project_slug],
            ),
            "",
            f"# {paths.run_log.stem}",
            "",
            f"Parent note: [[{project_home_title}]]",
            "",
            "## Entries",
            "- Add run notes with timestamp and key outcomes.",
        ]
    )

    decisions = "\n".join(
        [
            build_frontmatter(
                note_type="decisions",
                project=project_name,
                tags=["decisions", paths.project_slug],
            ),
            "",
            f"# {paths.decisions.stem}",
            "",
            f"Parent note: [[{project_home_title}]]",
            "",
            "## Decision Register",
            "- Record irreversible or expensive choices and rationale.",
        ]
    )

    questions = "\n".join(
        [
            build_frontmatter(
                note_type="open-questions",
                project=project_name,
                tags=["questions", paths.project_slug],
            ),
            "",
            f"# {paths.questions.stem}",
            "",
            f"Parent note: [[{project_home_title}]]",
            "",
            "## Open Questions",
            "- Track unknowns that block confident execution.",
        ]
    )

    current_memory = "\n".join(
        [
            build_frontmatter(
                note_type="current-memory",
                project=project_name,
                tags=["current-memory", "compacted", paths.project_slug],
            ),
            "",
            f"# {paths.current_memory.stem}",
            "",
            f"Parent note: [[{project_home_title}]]",
            f"MOC: [[{paths.moc.stem}]]",
            "",
            "## High-Signal Memory",
            "- Run `obmem compact-project --project \"PROJECT\"` to distill run logs here.",
            "",
            "## Topic Index",
            "- Topic notes will appear under `Topics/` after compaction.",
            "",
            "## Latest Compaction",
            "- None yet.",
        ]
    )

    notes = {
        paths.home: home,
        paths.moc: moc,
        paths.run_log: run_log,
        paths.decisions: decisions,
        paths.questions: questions,
        paths.current_memory: current_memory,
    }
    # Seed notes are written into a shared vault: qualify every project-local
    # link so a second project with the same hub/topic names cannot capture it.
    local_links = {path.stem: _wikilink(path) for path in notes}
    local_links[project_home_title] = _wikilink(paths.home)
    for path, body in list(notes.items()):
        for stem, link in local_links.items():
            body = body.replace(f"[[{stem}]]", link)
        notes[path] = body
    return notes


def parse_tags(raw_tags: str) -> List[str]:
    if not raw_tags.strip():
        return []
    tags = [tag.strip() for tag in raw_tags.split(",")]
    return [tag for tag in tags if tag]


def ensure_vault_ready(vault_path: Path) -> None:
    if not vault_path.exists():
        raise SystemExit(f"Vault path does not exist: {vault_path}")
    if not vault_path.is_dir():
        raise SystemExit(f"Vault path is not a directory: {vault_path}")


def _contains_cli_error(text: str) -> bool:
    lowered = text.lower()
    return re.search(r"(^|\n)\s*error[:\s]", lowered) is not None


def _is_transient_ipc_error(result: subprocess.CompletedProcess[str]) -> bool:
    combined = (result.stdout or "") + (result.stderr or "")
    return "unable to connect to main process" in combined.lower()


def _arg_value(args: Tuple[str, ...], key: str) -> Optional[str]:
    prefix = f"{key}="
    for arg in args:
        if arg.startswith(prefix):
            return arg[len(prefix) :]
    return None


def _parse_local_search_query(query: str) -> Tuple[Optional[Path], List[str]]:
    path_match = re.search(r'path:"([^"]+)"', query)
    scoped_path = Path(path_match.group(1)) if path_match else None
    without_path = re.sub(r'path:"[^"]+"', " ", query)
    tokens = re.findall(r"[A-Za-z0-9_#.+-]+", without_path)
    ignored = {"or", "and", "not", "path"}
    terms = [token for token in tokens if token.lower() not in ignored]
    return scoped_path, terms


_WORD_RE = re.compile(r"[A-Za-z0-9_#.+-]+")

# Standard BM25 constants. ``b`` is what stops a very long note from winning on
# raw term counts alone, which is the whole reason this replaced substring
# counting.
_BM25_K1 = 1.5
_BM25_B = 0.75

# How much a distilled note may outrank a raw run at equal relevance. Priority
# spans 15..120, so this is at most a 30% boost: enough to break a tie toward
# Current Memory or a Topic note, never enough to float an irrelevant one to
# the top.
_PRIORITY_BOOST_DIVISOR = 400.0


# Run notes named after the message that started the turn rather than its work:
# a continued-session summary, a task notice, a subagent's hand-back or a
# pre-compaction save. Their bodies hold whatever the session was doing, so they
# match almost any search and crowd out the notes that record the work itself.
_WRAPPER_RUN_TITLE_RE = re.compile(
    r"^(?:This session is being continued from a previous conversation"
    r"|Background task\b"
    r"|Message from [^\n]{0,120}?(?:\[Subagent hand-back\]|subagent)"
    r"|Pre-compaction snapshot\b)",
    re.IGNORECASE)
_RUN_H1_RE = re.compile(r"^# (.+)$", re.MULTILINE)


def _is_wrapper_run(relative: str, text: str) -> bool:
    """A run note titled after a wrapper message (see _WRAPPER_RUN_TITLE_RE)."""
    if "/Runs/" not in relative:
        return False
    title = _RUN_H1_RE.search(text[:4000])
    return bool(title and _WRAPPER_RUN_TITLE_RE.match(title.group(1).strip()))


def _markdown_files(root: Path, vault: Path, *, skip_archive: bool) -> Iterator[Path]:
    """Every .md file under ``root``; skipped Archive folders are not walked.

    As before, only an Archive inside some folder counts, not one at the vault root.
    """
    for folder, subfolders, files in os.walk(root):
        if skip_archive and Path(folder) != vault:
            subfolders[:] = [name for name in subfolders if name != "Archive"]
        subfolders.sort()
        for name in sorted(files):
            if name.endswith(".md") and not name.startswith("._"):  # see _md_files
                yield Path(folder) / name


_WORD_FORM_SUFFIXES = r"(?:e|es|s|ed|d|ing|er|ers|y|ies|ied|ying)?"


def _word_root(term: str) -> str:
    """Strip one plural or tense ending so word forms share a root.

    ``sourcing``, ``sources`` and ``source`` all become ``sourc``; ``testers``
    becomes ``tester``; ``queries`` becomes ``quer``. A root is never shorter
    than four letters, so ``uses``, ``news`` and ``rule`` stay whole, and
    endings like ``-ss``, ``-us`` and ``-is`` (process, status, analysis) are
    not plurals.
    """
    word = term.lower()
    candidates: List[str] = []
    for ending in ("ies", "ied", "ing", "ed"):
        # "proceed" and "need" end in -eed, which is not a past tense.
        if word.endswith(ending) and not word.endswith("eed"):
            candidates.append(word[: -len(ending)])
            break
    tense_root = candidates[0] if candidates else ""
    # "-es" is its own ending only after s, x, z, ch and sh (classes, fixes);
    # elsewhere the e belongs to the word (sources, rules).
    if word.endswith(("sses", "xes", "zes", "ches", "shes")):
        candidates.append(word[:-2])
    if word.endswith("s") and not word.endswith(("ss", "us", "is")):
        candidates.append(word[:-1])
    if not candidates:
        candidates.append(word)
    # A tense ending may leave three letters ("saved" -> "sav", "coding" ->
    # "cod"): the word was long enough to be specific. A bare plural may not,
    # or "news" would match "new".
    root = next((c for c in candidates
                 if len(c) >= (3 if c == tense_root else 4)), word)
    # A final e or consonant-y belongs to the root's forms (source/sourcing).
    # Not after a stripped tense ending: "proceed" -> "proce" keeps its e.
    if (root != tense_root and len(root) >= 5
            and (root.endswith("e") or (root.endswith("y") and root[-2:-1] not in "aeiou"))):
        root = root[:-1]
    # "stopped" -> "stop": a doubled final consonant comes from the ending.
    if root != word and len(root) >= 4 and root[-1] == root[-2] and root[-1] not in "aeiouls":
        root = root[:-1]
    return root


def _word_forms_regex(term: str) -> str:
    """Regex body matching common English forms of a plain word, or "".

    Only lowercase-able alphabetic terms of four or more letters get forms;
    short words, acronyms in caps (``PR``, ``MIT``), numbers and identifiers
    with symbols still match exactly.
    """
    if len(term) < 4 or not term.isalpha() or not term.isascii() or term.isupper():
        return ""
    root = _word_root(term)
    # A doubled consonant may return before the ending (stop -> stopped).
    double = f"(?:{re.escape(root[-1])})?" if root[-1] not in "aeiouy" else ""
    return f"{re.escape(root)}{double}{_WORD_FORM_SUFFIXES}"


# British and American spellings of one word. Notes mix them ("color" 2,150
# times, "colour" 1,328), so a search in one spelling must find the other.
# Pairs are word starts: the rest of the word ("-ed", "-ite") carries over.
_SPELLING_PAIRS = (
    ("colour", "color"), ("behaviour", "behavior"), ("favour", "favor"), ("flavour", "flavor"),
    ("honour", "honor"), ("labour", "labor"), ("neighbour", "neighbor"), ("humour", "humor"),
    ("rumour", "rumor"), ("harbour", "harbor"), ("armour", "armor"), ("vapour", "vapor"),
    ("grey", "gray"), ("licenc", "licens"), ("defenc", "defens"), ("offenc", "offens"),
    ("aluminium", "aluminum"), ("mould", "mold"), ("jewellery", "jewelry"),
)
# Whole words whose British "-ue" has no simple word-start swap.
_SPELLING_WORDS = (
    ("catalogue", "catalog"), ("catalogues", "catalogs"), ("catalogued", "cataloged"),
    ("cataloguing", "cataloging"), ("dialogue", "dialog"), ("dialogues", "dialogs"),
)
# centre/center, metre/meter: the -re and -er endings swap with what follows.
_RE_ER_STEMS = ("cent", "met", "lit", "theat", "fib", "calib", "spect", "lust", "somb", "sab", "meag")
_RE_ER_ENDINGS = (("re", "er"), ("res", "ers"), ("red", "ered"), ("ring", "ering"))
# cancelled/canceled, modelling/modeling: verbs whose final l doubles in British.
_DOUBLE_L_STEMS = (
    "cancel", "travel", "model", "label", "level", "fuel", "signal", "channel", "tunnel",
    "total", "dial", "marvel", "counsel", "panel", "pencil", "shovel", "swivel", "trial",
    "rival", "equal", "funnel", "quarrel", "jewel", "duel",
)
# organise/organize, analyse/analyze, organisation/organization.
_ISE_IZE_RE = re.compile(r"^([a-z]{3,}[iy])([sz])(e|es|ed|ing|er|ers|able|ation|ations)$")


def _spelling_variants(term: str) -> List[str]:
    """The other spelling of a British or American word ("colour" -> "color")."""
    word = term.lower()
    variants: List[str] = []
    for british, american in _SPELLING_PAIRS:
        if word.startswith(british):
            variants.append(american + word[len(british):])
        elif word.startswith(american):
            variants.append(british + word[len(american):])
    for british, american in _SPELLING_WORDS:
        if word == british:
            variants.append(american)
        elif word == american:
            variants.append(british)
    for stem in _RE_ER_STEMS:
        for british, american in _RE_ER_ENDINGS:
            if word == stem + british:
                variants.append(stem + american)
            elif word == stem + american:
                variants.append(stem + british)
    for stem in _DOUBLE_L_STEMS:
        for ending in ("ed", "ing", "er", "ers"):
            if word == f"{stem}l{ending}":
                variants.append(stem + ending)
            elif word == stem + ending:
                variants.append(f"{stem}l{ending}")
    match = _ISE_IZE_RE.match(word)
    if match:
        swapped = "z" if match.group(2) == "s" else "s"
        variants.append(match.group(1) + swapped + match.group(3))
    return [variant for variant in dict.fromkeys(variants) if variant != word]


def _compile_term_patterns(terms: Iterable[str]) -> List["re.Pattern[str]"]:
    """Match whole words, not substrings.

    Counting substrings made ``AI`` match inside *available*, *maintain* and
    *chain*, so a long note that never mentioned the subject could outscore one
    written entirely about it. A boundary is only asserted on the sides where
    the term itself is alphanumeric, so ``C++``, ``#tag`` and ``.env`` still
    match.
    """
    patterns: List["re.Pattern[str]"] = []
    for term in terms:
        if not term:
            continue
        forms = _word_forms_regex(term)
        if forms:
            alternatives = [forms, *filter(None, map(_word_forms_regex, _spelling_variants(term)))]
            patterns.append(re.compile(rf"\b(?:{'|'.join(alternatives)})\b", re.IGNORECASE))
            continue
        escaped = re.escape(term)
        prefix = r"\b" if term[0].isalnum() or term[0] == "_" else ""
        suffix = r"\b" if term[-1].isalnum() or term[-1] == "_" else ""
        patterns.append(re.compile(f"{prefix}{escaped}{suffix}", re.IGNORECASE))
    return patterns


def _rank_documents(
    documents: List[Tuple[str, List[int], int]],
    term_count: int,
) -> List[Tuple[int, str]]:
    """Order notes by BM25 relevance, nudged by the distilled-memory priority.

    Summing one IDF-weighted term at a time means a note matching every query
    term naturally beats one matching a single common term many times, which is
    the behaviour retrieval actually wants from a memory bank.
    """
    if not documents:
        return []
    if term_count == 0:
        # An empty query lists everything; fall back to priority order alone.
        ordered = sorted(
            documents,
            key=lambda item: (-_search_priority(item[0]), item[0]),
        )
        return [(0, relative) for relative, _frequencies, _length in ordered]

    total = len(documents)
    document_frequency = [0] * term_count
    for _relative, frequencies, _length in documents:
        for index, frequency in enumerate(frequencies):
            if frequency:
                document_frequency[index] += 1
    average_length = sum(length for _r, _f, length in documents) / total
    inverse_frequency = [
        math.log(1.0 + (total - count + 0.5) / (count + 0.5))
        for count in document_frequency
    ]

    hits: List[Tuple[int, str]] = []
    for relative, frequencies, length in documents:
        relevance = 0.0
        for index, frequency in enumerate(frequencies):
            if not frequency:
                continue
            normalization = _BM25_K1 * (
                1.0 - _BM25_B + _BM25_B * length / average_length
            )
            relevance += (
                inverse_frequency[index]
                * frequency
                * (_BM25_K1 + 1.0)
                / (frequency + normalization)
            )
        if relevance <= 0.0:
            continue
        boosted = relevance * (
            1.0 + _search_priority(relative) / _PRIORITY_BOOST_DIVISOR
        )
        hits.append((round(boosted * 100), relative))

    hits.sort(key=lambda item: (-item[0], item[1]))
    return hits


def _search_priority(relative_path: str) -> int:
    """Prefer distilled memory over raw execution logs during retrieval."""
    if relative_path.endswith("/Current Memory.md"):
        return 120
    if "/Archive/" in relative_path:
        return 15
    if "/Topics/" in relative_path:
        return 110
    if "/Compactions/" in relative_path:
        return 95
    if relative_path.endswith(("/Decisions.md", "/Open Questions.md", "/Architecture.md")):
        return 90
    if relative_path.endswith(("/MOC.md", "/Roadmap.md", "/Debugging Notes.md", "/Release Notes.md")):
        return 80
    if "/Runs/" in relative_path:
        return 25
    return 50


def _extract_wikilinks(body: str, *, preserve_paths: bool = False) -> List[str]:
    body = re.sub(r"```.*?```|~~~.*?~~~", "", body, flags=re.DOTALL)
    body = re.sub(r"`[^`\n]*`", "", body)
    links: List[str] = []
    seen = set()
    # A link never spans lines: a cut-off `[[name...` must not run on to the
    # next note link's `]]` and be reported as a link to `name...`.
    for raw in re.findall(r"\[\[([^\]\n]+)\]\]", body):
        # A table cell escapes the alias pipe as `\|`; the backslash is not
        # part of the target.
        target = raw.split("|", maxsplit=1)[0].split("#", maxsplit=1)[0].rstrip("\\").strip()
        if not target:
            continue
        stem = target if preserve_paths else Path(target).name
        if stem.casefold().endswith(".md"):
            stem = stem[:-3]
        if stem and stem not in seen:
            seen.add(stem)
            links.append(stem)
    return links


_TEXT_WIKILINK_RE = re.compile(r"!?\[\[([^\[\]\n]+)\]\]")
_TEXT_CODE_RE = re.compile(r"```.*?```|~~~.*?~~~|`[^`\n]*`", re.DOTALL)


class _NoteIndex:
    """Which wiki link targets open a file in the vault, read once on demand.

    Follows Obsidian's rules, so record-run and `audit unresolved` agree with
    what the app shows: names match case-insensitively; a bare name matches any
    note's name, or any attachment's full file name (`diagram.png`); a target
    with a folder matches a vault-relative path, the end of one
    (`Topics/General`), or a path relative to the linking note's folder.
    Hidden folders such as `.obsidian` are not part of the vault's notes.
    """

    def __init__(self, vault_path: Path) -> None:
        self.vault_path = vault_path
        self._names: Optional[set] = None
        self._paths: Optional[set] = None
        self._suffixes: Optional[set] = None

    def _load(self) -> None:
        self._names, self._paths, self._suffixes = set(), set(), set()
        root = self.vault_path
        if not root.exists():
            return
        for file in root.rglob("*"):
            relative = file.relative_to(root)
            if any(part.startswith(".") for part in relative.parts) or not file.is_file():
                continue
            if file.suffix.casefold() == ".md":
                key = relative.with_suffix("").as_posix().casefold()
                self._names.add(file.stem.casefold())
            else:
                key = relative.as_posix().casefold()
                self._names.add(file.name.casefold())
            self._paths.add(key)
            parts = key.split("/")
            for start in range(1, len(parts)):
                self._suffixes.add("/".join(parts[start:]))

    def resolves(self, target: str, base: Optional[Path] = None) -> bool:
        """`base` is the linking note's folder, relative to the vault."""
        if self._names is None:
            self._load()
        key = target.strip().casefold()
        if key.endswith(".md"):
            key = key[:-3]
        if "/" not in key:
            return key in self._names
        if key.lstrip("/") in self._paths or key in self._suffixes:
            return True
        if base is not None:
            joined = os.path.normpath((base / key).as_posix()).replace(os.sep, "/")
            return joined in self._paths
        return False


def _without_dead_links(text: str, index: _NoteIndex) -> str:
    """Put `[[...]]` that would open no note inside backticks.

    Free text handed to record-run (prompts, summaries, copied files) can hold
    double brackets that are not meant as links, such as TOML `[[package]]`
    tables, or links to notes in another tool or vault. Written as is, each one
    is a broken link in Obsidian, and Run Log, MOC and compaction copy it on.
    In backticks the text reads the same and links nowhere. Links to real notes
    and anything already in code are left as written.
    """
    if not text or "[[" not in text:
        return text

    def replace(match: "re.Match[str]") -> str:
        raw = match.group(1)
        target = raw.split("|", maxsplit=1)[0].split("#", maxsplit=1)[0].rstrip("\\").strip()
        # A backtick in the link would end the code span early; leave it be.
        if not target or "`" in raw or index.resolves(target):
            return match.group(0)
        return f"`{match.group(0)}`"

    pieces: List[str] = []
    last = 0
    for code in _TEXT_CODE_RE.finditer(text):
        pieces.append(_TEXT_WIKILINK_RE.sub(replace, text[last:code.start()]))
        pieces.append(code.group(0))
        last = code.end()
    pieces.append(_TEXT_WIKILINK_RE.sub(replace, text[last:]))
    return "".join(pieces)


def _linked_note_stems(notes: List[Path]) -> set[str]:
    linked: set[str] = set()
    for note in notes:
        linked.update(_extract_wikilinks(note.read_text(encoding="utf-8", errors="replace")))
    return linked


def ensure_project_dirs(vault_path: Path, paths: NotePaths, dry_run: bool) -> None:
    targets = [
        vault_path / paths.project_dir,
        vault_path / paths.runs_dir,
        vault_path / paths.topics_dir,
        vault_path / paths.compactions_dir,
        vault_path / paths.archived_runs_dir,
        vault_path / paths.archived_topics_dir,
    ]
    for target in targets:
        if dry_run:
            print(f"[dry-run] mkdir -p {target}")
            continue
        target.mkdir(parents=True, exist_ok=True)


def ensure_projects_index(cli: ObsidianCLI, paths: NotePaths) -> None:
    entry = f"- {_wikilink(paths.home)} (`{paths.project_slug}`)"
    index_content = "\n".join(
        [
            build_frontmatter(
                note_type="projects-index",
                project="Global",
                tags=["projects", "index"],
            ),
            "",
            "# Projects Index",
            "",
            "Master index of project homes in this vault.",
            "",
            "## Projects",
            entry,
        ]
    )
    cli.ensure_note(PROJECTS_INDEX_PATH, index_content)
    index_abs = cli.vault_path / PROJECTS_INDEX_PATH
    if not index_abs.exists():
        return
    existing = index_abs.read_text(encoding="utf-8")
    if entry in existing:
        return
    cli.append(PROJECTS_INDEX_PATH, entry)


def bootstrap_project(cli: ObsidianCLI, project: str) -> NotePaths:
    paths = build_note_paths(project)
    ensure_project_dirs(cli.vault_path, paths, cli.dry_run)
    project_dir = cli.vault_path / paths.project_dir
    if project_dir.is_dir():
        canonical_homes = [
            candidate
            for candidate in _md_files(project_dir)
            if candidate.name.casefold() == paths.home.name.casefold()
            or slugify(candidate.stem.removesuffix(" Home")) == paths.project_slug
        ]
        if len(canonical_homes) == 1:
            paths.home = canonical_homes[0].relative_to(cli.vault_path)
    notes = build_seed_notes(project, paths)
    print(f"Bootstrapping project memory in vault: {cli.vault_path}")
    for relative_path, content in notes.items():
        result = cli.ensure_note(relative_path, content)
        print(f"- {relative_path.as_posix()}: {result or 'created'}")
    ensure_projects_index(cli, paths)
    return paths


def resolve_workspace_path(workspace_arg: Optional[str]) -> Path:
    workspace = Path(workspace_arg).expanduser() if workspace_arg else Path.cwd()
    return workspace.resolve()


# ---------------------------------------------------------------------------
# Bidirectional linking helpers
# ---------------------------------------------------------------------------

RELATED_HEADING = "## Related"
_RELATED_HEADING_LINE_RE = re.compile(r"^## Related[ \t]*$", re.MULTILINE)


def _parse_related_arg(raw: Optional[str]) -> List[str]:
    """Parse a comma/newline-separated list of note references."""
    if not raw:
        return []
    parts = re.split(r"[,\n]+", raw)
    return [part.strip() for part in parts if part.strip()]


def resolve_note_path(vault_path: Path, paths: NotePaths, reference: str) -> Optional[Path]:
    """Resolve a note reference to an existing vault-relative path.

    Accepts:
      - ``Project Memory/project/Runs/2026-04-11-1530-foo.md`` (full relative path)
      - ``2026-04-11-1530-foo`` (file stem, searched under the project)
      - ``Decisions`` / ``MOC`` / ``Project Home`` (hub short names)
      - ``[[2026-04-11-1530-foo]]`` (wikilink form)
    Returns ``None`` when nothing matches; callers should warn but not abort.
    """
    raw = reference.strip()
    if not raw:
        return None
    # Strip wikilink wrappers if provided.
    wikilink_match = re.match(r"^\[\[(.+?)\]\]$", raw)
    if wikilink_match:
        raw = wikilink_match.group(1).strip()
    raw = raw.split("|", 1)[0].split("#", 1)[0]
    # Full relative path under Project Memory/.
    candidate = Path(raw)
    if candidate.suffix.lower() == ".md":
        absolute = vault_path / candidate
        if absolute.exists():
            return candidate
    else:
        # Try as relative path with .md appended.
        with_ext = Path(raw + ".md")
        if (vault_path / with_ext).exists():
            return with_ext

    # Treat as short name — search within the project directory by stem.
    project_abs = vault_path / paths.project_dir
    if not project_abs.exists():
        return None
    target_stem = raw[:-3] if raw.endswith(".md") else raw
    for preferred in (project_abs / f"{target_stem}.md", project_abs / "Topics" / f"{target_stem}.md"):
        if preferred.is_file():
            return preferred.relative_to(vault_path)
    matches = [p for p in _md_files(project_abs, deep=True) if p.stem == target_stem]
    return matches[0].relative_to(vault_path) if len(matches) == 1 else None


_BRIEF_SENTENCE_RE = re.compile(r"(?<=[.!?])\s+(?=[A-Z0-9`*\[(])")
# A full stop after these does not end the sentence.
_ABBREVIATIONS = {"e.g.", "i.e.", "etc.", "vs.", "approx.", "incl.", "cf.", "no.", "fig."}


def _first_sentence(flat: str) -> str:
    for match in _BRIEF_SENTENCE_RE.finditer(flat):
        words = flat[: match.start()].split()
        if words and words[-1].lower() in _ABBREVIATIONS:
            continue
        return flat[: match.start()]
    return flat


def _balanced(text: str) -> str:
    """Drop a trailing half link or half code span: an unclosed `[[` or an odd
    backtick would make wikilink parsers read on into the next line."""
    open_link = text.rfind("[[")
    if open_link != -1 and text.find("]]", open_link) == -1:
        text = text[:open_link]
    if text.count("`") % 2:
        text = text[: text.rfind("`")]
    return text.rstrip(" ,;:-")


def _brief(text: str, limit: int) -> str:
    """First sentence of `text` on one line, cut to `limit` characters.

    Index lines and Related entries point at a note; they don't repeat it. A
    full copy of each summary in Run Log, MOC and up to ten Related lists made
    those copies a fifth of a busy vault, and let neighbours match searches
    meant for the note itself.
    """
    flat = " ".join((text or "").split()).lstrip("-* ")
    first = _balanced(_first_sentence(flat))
    if len(first) <= limit:
        return first
    cut = first[: limit - 3]
    if " " in cut[limit // 2:]:
        cut = cut[: cut.rfind(" ")]
    return _balanced(cut) + "..."


_INDEX_BRIEF_CHARS = 160
_RELATED_BRIEF_CHARS = 120


def _related_entry(target_stem: str, reason: Optional[str]) -> str:
    if "/" in target_stem:
        target = Path(target_stem)
        base = f"- {_wikilink(target)}"
    else:
        base = f"- [[{target_stem}]]"
    reason = " ".join((reason or "").split())
    return f"{base} — {reason}" if reason else base


def _has_link_to(body: str, target_stem: str) -> bool:
    """Return True if ``body`` already contains a wikilink to ``target_stem``."""
    pattern = re.compile(r"\[\[" + re.escape(target_stem) + r"(?:\|[^\]]*)?\]\]")
    return pattern.search(body) is not None


def _append_to_related_section(body: str, entry: str) -> str:
    """Insert ``entry`` into an existing ``## Related`` section, or append a new one.

    The function is idempotent for the section itself — duplicate entries are
    filtered by the caller via ``_has_link_to``.
    """
    # Only a line that is exactly "## Related": a substring test also matched
    # "## Related Topics" on topic notes (and the words inside a code block),
    # so links and their reasons piled up in the wrong section.
    heading = _RELATED_HEADING_LINE_RE.search(body)
    if heading:
        # Insert the entry at the end of the Related section (before the next
        # heading or EOF). We split once on the heading, locate the section's
        # end, and splice the new line in.
        head, tail = body[: heading.start()], body[heading.start() + len(RELATED_HEADING):]
        lines = tail.splitlines()
        # Find the first subsequent heading (## or #) that terminates the section.
        end_index = len(lines)
        for idx, line in enumerate(lines[1:], start=1):  # skip the heading line itself
            stripped = line.lstrip()
            if stripped.startswith("## ") or stripped.startswith("# "):
                end_index = idx
                break
        # Trim trailing blank lines inside the section so the new entry sits flush.
        insert_at = end_index
        while insert_at > 1 and lines[insert_at - 1].strip() == "":
            insert_at -= 1
        new_lines = lines[:insert_at] + [entry] + lines[insert_at:]
        return head + RELATED_HEADING + "\n".join(new_lines)
    # No section yet — append one at EOF with a blank line before it.
    separator = "" if body.endswith("\n\n") else ("\n" if body.endswith("\n") else "\n\n")
    return body + separator + RELATED_HEADING + "\n\n" + entry + "\n"


def ensure_related_link(
    cli: ObsidianCLI,
    note_path: Path,
    target_stem: str,
    reason: Optional[str],
) -> str:
    """Ensure ``note_path`` contains a ``## Related`` link to ``target_stem``.

    Idempotent: if the link already exists anywhere in the note, returns
    ``skipped``. Uses direct file writes (not Obsidian CLI append) because the
    operation needs to read, parse sections, and write atomically.
    """
    absolute = cli.vault_path / note_path
    if not absolute.exists():
        return f"missing:{note_path.as_posix()}"
    if target_stem in (note_path.stem, note_path.with_suffix("").as_posix(), note_path.as_posix()):
        return f"self:{note_path.as_posix()}"
    if cli.dry_run:
        return f"[dry-run] weave {note_path.as_posix()} ← [[{target_stem}]]"
    body = absolute.read_text(encoding="utf-8")
    if _has_link_to(body, target_stem):
        return f"skipped:{note_path.as_posix()} (already linked)"
    updated = _append_to_related_section(body, _related_entry(target_stem, reason))
    if not updated.endswith("\n"):
        updated += "\n"
    absolute.write_text(updated, encoding="utf-8", newline="\n")
    return f"linked:{note_path.as_posix()} ← [[{target_stem}]]"


def _remove_related_entry(body: str, target_stem: str) -> Tuple[str, bool]:
    """Drop the ``## Related`` bullet pointing at ``target_stem``.

    Only whole list entries are removed, so a mention of the note elsewhere in
    the prose is left alone; the caller reports ``absent`` when nothing matched.
    """
    pattern = re.compile(r"\[\[" + re.escape(target_stem) + r"(?:\|[^\]]*)?\]\]")
    lines = body.splitlines()
    kept: List[str] = []
    removed = False
    in_related = False
    for line in lines:
        stripped = line.lstrip()
        if stripped.startswith("#"):
            in_related = stripped.strip() == RELATED_HEADING
        if in_related and stripped.startswith(("-", "*")) and pattern.search(line):
            removed = True
            continue
        kept.append(line)
    if not removed:
        return body, False
    updated = "\n".join(kept)
    if body.endswith("\n") and not updated.endswith("\n"):
        updated += "\n"
    return updated, True


def remove_related_link(cli: ObsidianCLI, note_path: Path, target_stem: str) -> str:
    """Inverse of :func:`ensure_related_link`. Idempotent."""
    absolute = cli.vault_path / note_path
    if not absolute.exists():
        return f"missing:{note_path.as_posix()}"
    if cli.dry_run:
        return f"[dry-run] unweave {note_path.as_posix()} ↛ [[{target_stem}]]"
    body = absolute.read_text(encoding="utf-8")
    updated, removed = _remove_related_entry(body, target_stem)
    # Legacy links used bare stems. Only match those within the same project;
    # a qualified link to another project's same-named note must survive.
    target_path = Path(target_stem)
    if "/" in target_stem and target_path.parts[:2] == note_path.parts[:2]:
        legacy_stem = target_path.name.removesuffix(".md")
        updated, legacy_removed = _remove_related_entry(updated, legacy_stem)
        removed = removed or legacy_removed
    if not removed:
        return f"absent:{note_path.as_posix()} (no [[{target_stem}]] entry)"
    absolute.write_text(updated, encoding="utf-8", newline="\n")
    return f"unlinked:{note_path.as_posix()} ↛ [[{target_stem}]]"


def unweave_bidirectional(
    cli: ObsidianCLI,
    source_path: Path,
    neighbor_paths: List[Path],
) -> List[str]:
    """Remove A↔B edges between ``source_path`` and each neighbor.

    Both directions are removed together for the same reason they are created
    together: a half-removed edge leaves the graph asserting a relationship
    from one side only.
    """
    statuses: List[str] = []
    for neighbor in neighbor_paths:
        statuses.append(remove_related_link(cli, source_path, neighbor.with_suffix("").as_posix()))
        statuses.append(remove_related_link(cli, neighbor, source_path.with_suffix("").as_posix()))
    return statuses


def _note_brief(path: Path) -> Optional[str]:
    """One-line description of a note for a Related entry pointing at it.

    Run notes use their Summary, topics their first Key Takeaway; anything
    else gets no description rather than a guess.
    """
    try:
        body = path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None
    for heading in ("Summary", "Key Takeaways"):
        text = _section(body, heading)
        if text:
            first = text.split("\n\n", 1)[0]
            if heading == "Key Takeaways":
                first = text.splitlines()[0]
            return _brief(first, _RELATED_BRIEF_CHARS) or None
    return None


def weave_bidirectional(
    cli: ObsidianCLI,
    source_path: Path,
    neighbor_paths: List[Path],
    reason: Optional[str] = None,
    *,
    describe_neighbors: bool = False,
) -> List[str]:
    """Create A↔B edges between ``source_path`` and each neighbor.

    ``reason`` labels every edge. With ``describe_neighbors``, ``reason`` is
    the source's own summary: it labels only the neighbor's link back to the
    source, and each link from the source is labelled with that neighbor's
    summary instead, so a Related list says what each linked note is about
    rather than repeating the note it sits in.

    Returns a list of human-readable status strings (one per edge attempt,
    two statuses per neighbor: forward + reverse).
    """
    results: List[str] = []
    for neighbor in neighbor_paths:
        forward_reason = _note_brief(cli.vault_path / neighbor) if describe_neighbors else reason
        forward = ensure_related_link(cli, source_path, neighbor.with_suffix("").as_posix(), forward_reason)
        results.append(f"→ {forward}")
        reverse = ensure_related_link(cli, neighbor, source_path.with_suffix("").as_posix(), reason)
        results.append(f"← {reverse}")
    return results


def _parse_search_output_paths(output: str) -> List[str]:
    """Extract vault-relative note paths from Obsidian CLI search output.

    The Obsidian CLI ``search`` command prints result lines that include the
    matching file path. Formats have varied across versions, so this parser
    accepts any line containing a ``.md`` token under ``Project Memory/``.
    """
    paths: List[str] = []
    seen = set()
    for line in output.splitlines():
        match = re.search(r"(Project Memory/[^\s\"'`]+\.md)", line)
        if not match:
            continue
        candidate = match.group(1)
        if candidate in seen:
            continue
        seen.add(candidate)
        paths.append(candidate)
    return paths


# A note that already lists this many Related links takes no more automatic ones.
_RELATED_CAP = 12
_RELATED_LINK_RE = re.compile(r"^- \[\[", re.MULTILINE)


def _note_tags(head: str) -> List[str]:
    """Tags from frontmatter: block list, inline [a, b] list, or a single value."""
    tags = _extract_frontmatter(head.replace("\r\n", "\n")).get("tags", [])
    if isinstance(tags, str):
        tags = tags.strip("[]").split(",")
    return [str(tag).strip().strip("\"'") for tag in tags]


def _good_neighbor(path: Path) -> bool:
    """Automatic links go between notes someone wrote on purpose.

    Notes the hooks capture from a turn (tag ``auto-log``) are titled after the
    message that started it, so title matching linked them by sender
    ("Message from X: ...") rather than by topic; they stay reachable from
    Run Log, MOC and compaction. Mirrored memory files (``memory-sync``) were
    written on purpose and stay linkable. A note whose Related list is already
    full is skipped too, so one popular note can't collect dozens of links.
    """
    try:
        with path.open(encoding="utf-8", errors="replace") as handle:
            head = handle.read(4096)
    except OSError:
        return False
    tags = _note_tags(head)
    if "auto-log" in tags and "memory-sync" not in tags:
        return False
    try:
        text = path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return False
    related = re.search(r"^## Related\s*$(.*?)(?=^#{1,2} |\Z)", text, re.MULTILINE | re.DOTALL)
    return not related or len(_RELATED_LINK_RE.findall(related.group(1))) < _RELATED_CAP


def auto_discover_neighbors(
    cli: ObsidianCLI,
    paths: NotePaths,
    query: str,
    limit: int,
    exclude: Optional[Path] = None,
) -> List[Path]:
    """Run an Obsidian search scoped to the project and return the top N notes.

    ``exclude`` is used so a just-written run note never links to itself.
    Hub notes (Project Home, MOC, Run Log, Decisions, Open Questions) are
    skipped because ``record-run`` already writes those in the header.
    """
    if not query.strip() or limit <= 0:
        return []
    or_query = _build_or_query(query)
    scoped_query = f"{or_query} path:\"{PROJECT_ROOT}/{paths.project_slug}\""
    try:
        output = cli.run("search", f"query={scoped_query}")
    except RuntimeError as exc:
        print(f"auto-relate: search failed, skipping weave ({exc})")
        return []
    # Compaction reports restate many runs, so title matching picked them for
    # almost every new run (3 of 5 links on a typical note, 33 incoming on one
    # report); they stay reachable from Current Memory and their topics.
    hub_stems = {
        paths.home.stem,
        paths.moc.stem,
        paths.run_log.stem,
        paths.decisions.stem,
        paths.questions.stem,
        paths.architecture.stem,
        paths.roadmap.stem,
        paths.debugging_notes.stem,
        paths.release_notes.stem,
        paths.current_memory.stem,
    }
    results: List[Path] = []
    for raw_path in _parse_search_output_paths(output):
        candidate = Path(raw_path)
        if exclude and candidate == exclude:
            continue
        if candidate.stem in hub_stems:
            continue
        if not (cli.vault_path / candidate).exists():
            continue
        if "Compactions" in candidate.parts:
            continue
        if not _good_neighbor(cli.vault_path / candidate):
            continue
        results.append(candidate)
        if len(results) >= limit:
            break
    return results


# ---------------------------------------------------------------------------
# Compaction helpers
# ---------------------------------------------------------------------------


@dataclass
class RunMemory:
    path: Path
    stem: str
    title: str
    created: str
    tags: List[str]
    prompt: str
    summary: str
    actions: str
    decisions: str
    questions: str
    keywords: List[str]
    source_path: Optional[Path] = None
    source_stem: Optional[str] = None


@dataclass
class TopicMemory:
    key: str
    title: str
    path: Path
    runs: List[RunMemory]
    keywords: List[str]
    related: List[str]


def _extract_frontmatter(body: str) -> Dict[str, object]:
    if not body.startswith("---\n"):
        return {}
    end = body.find("\n---", 4)
    if end == -1:
        return {}
    data: Dict[str, object] = {}
    current_list: Optional[str] = None
    for raw_line in body[4:end].splitlines():
        if raw_line.startswith("  - ") and current_list:
            values = data.setdefault(current_list, [])
            if isinstance(values, list):
                values.append(raw_line[4:].strip().strip('"'))
            continue
        current_list = None
        if ":" not in raw_line:
            continue
        key, value = raw_line.split(":", maxsplit=1)
        key = key.strip()
        value = value.strip()
        if value == "":
            data[key] = []
            current_list = key
        else:
            data[key] = value.strip('"')
    return data


def _frontmatter_body(body: str) -> Tuple[str, str]:
    if not body.startswith("---\n"):
        return "", body
    end = body.find("\n---", 4)
    if end == -1:
        return "", body
    split_at = end + len("\n---")
    return body[:split_at], body[split_at:].lstrip("\n")


def _section(body: str, heading: str) -> str:
    pattern = re.compile(
        r"^## " + re.escape(heading) + r"\s*$\n(?P<body>.*?)(?=^## |\Z)",
        re.MULTILINE | re.DOTALL,
    )
    match = pattern.search(body)
    if not match:
        return ""
    return match.group("body").strip()


_UPDATE_SECTION_RE = re.compile(r"^## Update \d{1,2}:\d{2}\s*$\n(?P<body>.*?)(?=^## |\Z)",
                                re.MULTILINE | re.DOTALL)


def _run_updates(body: str) -> List[Dict[str, str]]:
    """The ``## Update HH:MM`` sections a merged save adds, oldest first.

    Each holds the save's summary, then its actions, then "Decisions:" and
    "Open questions:" paragraphs (see ``_merge_into_run``)."""
    updates: List[Dict[str, str]] = []
    for match in _UPDATE_SECTION_RE.finditer(body):
        paragraphs = [p.strip() for p in re.split(r"\n\s*\n", match.group("body")) if p.strip()]
        if not paragraphs:
            continue
        update = {"summary": paragraphs[0], "actions": "", "decisions": "", "questions": ""}
        for paragraph in paragraphs[1:]:
            if paragraph.startswith("Decisions:"):
                update["decisions"] = paragraph[len("Decisions:"):].strip()
            elif paragraph.startswith("Open questions:"):
                update["questions"] = paragraph[len("Open questions:"):].strip()
            else:
                update["actions"] = (update["actions"] + "\n" + paragraph).strip()
        updates.append(update)
    return updates


def _latest_summary(body: str) -> str:
    updates = _run_updates(body)
    return updates[-1]["summary"] if updates else _section(body, "Summary")


_SENTENCE_BREAK_RE = re.compile(r"(?<=[.!?;])\s+")
_SENTENCE_ABBREVIATIONS = {"e.g.", "i.e.", "etc.", "vs.", "approx.", "incl.", "cf.", "no.", "fig.", "mr.", "dr."}
# Markdown that carries no meaning once a reply is flattened into sentences:
# Insight-box markers, rules, code fences, heading marks, and **bold** pairs
# (only pairs around text, so globs like src/**/*.ts survive).
_MARKUP_RE = re.compile(r"`?★ Insight[^`\n]*`?|`?─{3,}`?|```\w*|^#{1,6}[ \t]+", re.MULTILINE)
_BOLD_RE = re.compile(r"\*\*(?=\S)(.+?)(?<=\S)\*\*")
_LIST_ITEM_RE = re.compile(r"^[ \t]*(?:[-*+]|\d+[.)])[ \t]+", re.MULTILINE)
# A label whose value sits on the next line: join them so the secret check
# below still sees "password: <value>" as one piece.
_SECRET_LABEL_BREAK_RE = re.compile(r"(?i)\b(api[ _-]?key|access token|password|passphrase|secret|token)\s*([:=])\s*\n\s*")


def _starts_sentence(char: str) -> bool:
    return char.isupper() or char.isdigit() or char in "`\"'([*"


def _split_sentences(unit: str) -> List[str]:
    """Split at . ! ? (and the Greek question mark ;) followed by the start of
    a sentence in any script, but not after common abbreviations."""
    parts: List[str] = []
    start = 0
    for match in _SENTENCE_BREAK_RE.finditer(unit):
        following = unit[match.end(): match.end() + 1]
        if not following or not _starts_sentence(following):
            continue
        before = unit[start: match.start()]
        if before.endswith(";") and following.isascii():
            continue  # an English ';' joins clauses; only a Greek question mark ends one
        words = before.split()
        if words and words[-1].lower() in _SENTENCE_ABBREVIATIONS:
            continue
        parts.append(before)
        start = match.end()
    parts.append(unit[start:])
    return parts


def _plain_sentences(text: str) -> List[str]:
    """Sentences from a summary or reply. Paragraphs and list items are their
    own units (a single line break is just a wrapped line), Insight boxes and
    markdown marks are dropped, and a sentence ends at . ! ? before the start
    of the next one, so pieces don't begin mid-thought."""
    if not text or not text.strip() or text.strip().lower() == "none.":
        return []
    text = _SECRET_LABEL_BREAK_RE.sub(r"\1\2 ", text)
    text = _LIST_ITEM_RE.sub("\n\n", _BOLD_RE.sub(r"\1", _MARKUP_RE.sub(" ", text)))
    result: List[str] = []
    for unit in re.split(r"\n[ \t]*\n", text):
        unit = re.sub(r"\s+", " ", unit).strip(" -")
        for part in _split_sentences(unit):
            part = part.strip(" -")
            if len(part) >= 12:
                result.append(part)
    return result


_DISTILLED_NOISE_RE = re.compile(
    r"(?:"
    r"</?(?:realtime_delegation|transcript_delta|input)>"
    r"|\bthe tasks typically have to do with coding-related tasks\b"
    r"|\btranslate fixed phrases\b"
    r"|\bby following these conventions\b"
    r"|\bdo not (?:respond to the user|answer (?:the )?request|perform additional work)\b"
    r"|\bdo not (?:include quotes|use punctuation|produce a generic title)\b"
    r"|\byou write the one-line activity\b"
    r"|\bexamples?:\s*-\s*user:"
    r"|^\s*\{\s*\"(?:title|summary|description)\"\s*:"
    r")",
    re.IGNORECASE,
)
_TRANSCRIPT_BLOCK_RE = re.compile(
    r"<realtime_delegation\b.*?</realtime_delegation>"
    r"|<transcript_delta\b.*?</transcript_delta>"
    r"|<input\b.*?</input>",
    re.IGNORECASE | re.DOTALL,
)
_DISTILLED_SECRET_VALUE_RE = re.compile(
    r"\b(?:api[ _-]?key|access token|password)\s*[:=]\s*\S+"
    r"|\b(?:using|with|from)\s+(?:the\s+)?(?:supplied\s+)?(?:private key|key pair)\b"
    r"|\b\S+\.pem\b",
    re.IGNORECASE,
)
_EMAIL_RE = re.compile(r"\b[A-Z0-9._%+-]+@[A-Z0-9.-]+\.[A-Z]{2,}\b", re.IGNORECASE)
_PHONE_RE = re.compile(r"(?<!\d)(?:\+?30[ .-]?)?69\d{8}(?!\d)")
_PRIVATE_IP_RE = re.compile(
    r"\b(?:10(?:\.\d{1,3}){3}|192\.168(?:\.\d{1,3}){2}|"
    r"172\.(?:1[6-9]|2\d|3[01])(?:\.\d{1,3}){2})\b"
)
_INTERNAL_HOST_RE = re.compile(
    r"\b(?:ip-\d+(?:-\d+){3}\.[A-Z0-9.-]+|[A-Z0-9.-]+\.internal(?:\.[A-Z0-9.-]+)?)\b",
    re.IGNORECASE,
)
_PRIVATE_LINK_RE = re.compile(
    r"https?://\S*(?:sharepoint\.com/personal|dropbox\.com/request|"
    r"[?&](?:access_token|auth|key|sig|signature|token)=)\S*",
    re.IGNORECASE,
)


# Reply openers that say nothing on their own ("Done -", "Yes,", "Honest answer up
# front:"). Only when punctuation follows: "No migration is required" keeps its "No".
_FILLER_LEAD_RE = re.compile(
    r"^(?:yes|done|ok(?:ay)?|sure|honest answer(?: up front)?|short answer|in short)[ \t]*[,.:;!\u2014-]+[ \t]*",
    re.IGNORECASE,
)
_CONTINUATION_RE = re.compile(r"^(?:and|or|but|so|which|then|that|with|to|because|not|while|plus)[\s,]")


def _is_fragment(sentence: str) -> bool:
    """Unfinished (ends on ':', ': 1.' or '...'), a single word, half a code
    span, or the tail of a cut sentence ('and then ...')."""
    return (
        len(sentence) < 12
        or len(sentence.split()) < 2
        or bool(re.search(r"(?::|:\s*\d+[.)]|\.\.\.|\u2026)$", sentence))
        or sentence.count("`") % 2 == 1
        or bool(_CONTINUATION_RE.match(sentence))
    )


def _distilled_sentences(text: str) -> List[str]:
    """Return active-memory-safe sentences while leaving raw evidence untouched."""
    result: List[str] = []
    cleaned_text = _TRANSCRIPT_BLOCK_RE.sub(" ", text)
    for sentence in _plain_sentences(cleaned_text):
        if _DISTILLED_NOISE_RE.search(sentence) or _DISTILLED_SECRET_VALUE_RE.search(sentence):
            continue
        sentence = _PRIVATE_LINK_RE.sub("[redacted private link]", sentence)
        sentence = _EMAIL_RE.sub("[redacted email]", sentence)
        sentence = _PHONE_RE.sub("[redacted phone]", sentence)
        sentence = _PRIVATE_IP_RE.sub("[redacted private address]", sentence)
        sentence = _INTERNAL_HOST_RE.sub("[redacted internal host]", sentence)
        sentence = re.sub(r"\s+", " ", sentence).strip()
        sentence = _FILLER_LEAD_RE.sub("", sentence).strip()
        if _is_fragment(sentence):
            continue
        result.append(sentence)
    return result


def _distilled_preview(*values: str) -> str:
    for value in values:
        sentences = _distilled_sentences(value)
        if sentences:
            return sentences[0]
    return "Details retained in archived source."


def _keywords(text: str, tags: Optional[Iterable[str]] = None, limit: int = 12) -> List[str]:
    counts: Dict[str, int] = {}
    for tag in tags or []:
        token = slugify(tag)
        if token and token not in STOP_WORDS and token not in {"run", "compacted"}:
            counts[token] = counts.get(token, 0) + 5
    for token in re.findall(r"[A-Za-z][A-Za-z0-9.+_-]{2,}", text.lower()):
        normalized = slugify(token)
        if not normalized or normalized in STOP_WORDS or len(normalized) < 3:
            continue
        counts[normalized] = counts.get(normalized, 0) + 1
    ranked = sorted(counts.items(), key=lambda item: (-item[1], item[0]))
    return [token for token, _count in ranked[:limit]]


def _topic_title(key: str) -> str:
    return " ".join(part.upper() if len(part) <= 4 else part.capitalize() for part in key.split("-"))


# Words that say how a note was captured rather than what the work was about.
# Auto-logging hooks stamp their own identity onto every note they record, so
# these appear in most runs of most projects and can only blur topics together.
# The tag fallback already ignored them; rule matching has to as well, or a
# note about the viewer gets filed under tooling because a hook wrote it.
CAPTURE_VOCABULARY = frozenset(
    {
        "antigravity",
        "auto-log",
        "claude",
        "codex",
        "cursor",
        "hook",
        "hooks",
        "hyperprompt",
        "notify",
        "turn",
    }
)

_CAPTURE_RE = re.compile(
    r"\b(?:" + "|".join(re.escape(word) for word in sorted(CAPTURE_VOCABULARY)) + r")\b",
    re.IGNORECASE,
)


def _strip_capture_vocabulary(text: str) -> str:
    return _CAPTURE_RE.sub(" ", text)


def _compact_topic_key(run: RunMemory, project_slug: str) -> str:
    ignored_tags = {
        project_slug,
        "run",
        "bugfix",
        "fix",
        "setup",
        "memory-bank",
        "memory",
        "cli",
        "test",
        "tests",
        "workflow",
        "claude",
        "hyperprompt",
        "auto-log",
        "auto",
        "log",
        "codex",
        "notify",
        "hook",
        "turn",
        "swift",
        "adopt",
        "all",
        "none",
        "app",
        "build",
        "confirmed",
        "main",
        "changes",
        "change",
        "added",
        "found",
        "already",
    }
    combined = " ".join([run.title, run.prompt, run.summary, run.actions, run.decisions, run.questions])
    # Score every rule and keep the strongest, rather than returning whichever
    # rule happens to be declared first. First-match-wins let a single common
    # word ("build", "channel", "test") capture a run whose actual subject was
    # matched far more specifically by a later rule.
    #
    # Distinct vocabulary is the signal, not raw occurrences: a run that says
    # "channel" thirty times is not more about audio than one that names four
    # different audio concepts once each.
    subject = _strip_capture_vocabulary(" ".join(_distilled_sentences(combined))).lower()
    best_key: Optional[str] = None
    best_score = 0
    for key, pattern in TOPIC_RULES:
        score = len({match.group(0).lower() for match in re.finditer(pattern, subject)})
        if score > best_score:
            best_key, best_score = key, score
    if best_key:
        return best_key
    for tag in run.tags:
        normalized = slugify(tag)
        if normalized and normalized not in ignored_tags and normalized not in STOP_WORDS:
            return normalized
    return "general"


def _parse_run_memory(
    vault_path: Path,
    relative_path: Path,
    *,
    include_compacted: bool = False,
) -> Optional[RunMemory]:
    absolute = vault_path / relative_path
    if not absolute.exists():
        return None
    body = absolute.read_text(encoding="utf-8")
    frontmatter = _extract_frontmatter(body)
    if frontmatter.get("status") == "compacted" and not include_compacted:
        return None
    tags_raw = frontmatter.get("tags", [])
    tags = [str(tag) for tag in tags_raw] if isinstance(tags_raw, list) else []
    title = str(frontmatter.get("title") or absolute.stem)
    prompt = _section(body, "Prompt")
    summary = _section(body, "Summary")
    actions = _section(body, "Actions Taken")
    decisions = _section(body, "Decisions")
    questions = _section(body, "Open Questions")
    # Requests a compaction without a summary of its own left below this one.
    since = _section(body, _SINCE_HEADING.removeprefix("## "))
    summary = "\n".join(filter(None, [summary, since]))
    # Merged saves: the latest update states where the work ended up.
    updates = _run_updates(body)
    if updates:
        summary = updates[-1]["summary"]
        actions = "\n".join(filter(None, [actions] + [u["actions"] for u in updates]))
        decisions = "\n".join(filter(None, [decisions] + [u["decisions"] for u in updates]))
        questions = "\n".join(filter(None, [questions] + [u["questions"] for u in updates]))
    combined = " ".join([title, prompt, summary, actions, decisions, questions])
    return RunMemory(
        path=relative_path,
        stem=relative_path.stem,
        title=title,
        created=str(frontmatter.get("created") or ""),
        tags=tags,
        prompt=prompt,
        summary=summary,
        actions=actions,
        decisions=decisions,
        questions=questions,
        keywords=_keywords(combined, tags=tags),
    )


def _unique_sentences(values: Iterable[str], limit: int) -> List[str]:
    result: List[str] = []
    seen: set[str] = set()
    for value in values:
        for sentence in _distilled_sentences(value):
            key = re.sub(r"[^a-z0-9]+", " ", sentence.lower()).strip()
            if not key or key in seen:
                continue
            seen.add(key)
            result.append(sentence)
            if len(result) >= limit:
                return result
    return result


def _gotcha_sentences(runs: List[RunMemory], limit: int) -> List[Tuple[str, RunMemory]]:
    matches: List[Tuple[str, RunMemory]] = []
    seen: set[str] = set()
    for run in runs:
        text = " ".join([run.prompt, run.summary, run.actions, run.decisions, run.questions])
        for sentence in _distilled_sentences(text):
            lowered = sentence.lower()
            if not _contains_gotcha_word(lowered):
                continue
            key = re.sub(r"[^a-z0-9]+", " ", lowered).strip()
            if key in seen:
                continue
            seen.add(key)
            matches.append((sentence, run))
            if len(matches) >= limit:
                return matches
    return matches


def _contains_gotcha_word(sentence: str) -> bool:
    for word in GOTCHA_WORDS:
        pattern = r"(?<![a-z0-9])" + re.escape(word) + r"(?![a-z0-9])"
        if re.search(pattern, sentence):
            return True
    return False


def _build_topics(paths: NotePaths, runs: List[RunMemory]) -> List[TopicMemory]:
    grouped: Dict[str, List[RunMemory]] = {}
    for run in runs:
        grouped.setdefault(_compact_topic_key(run, paths.project_slug), []).append(run)

    topics: List[TopicMemory] = []
    for key, group in sorted(grouped.items(), key=lambda item: (-len(item[1]), item[0])):
        raw_text = " ".join(
            " ".join([run.title, run.summary, run.actions, run.decisions, run.questions])
            for run in group
        )
        text = " ".join(_distilled_sentences(raw_text))
        keywords = _keywords(text, tags=[key], limit=12)
        title = _topic_title(key)
        path = paths.topics_dir / f"{sanitize_note_title_component(title)}.md"
        topics.append(TopicMemory(key=key, title=title, path=path, runs=group, keywords=keywords, related=[]))

    for topic in topics:
        scores: List[Tuple[int, str]] = []
        topic_sources = {run.stem for run in topic.runs}
        topic_keywords = set(topic.keywords)
        for other in topics:
            if other.key == topic.key:
                continue
            shared_keywords = len(topic_keywords.intersection(other.keywords))
            shared_sources = len(topic_sources.intersection({run.stem for run in other.runs}))
            score = shared_keywords + shared_sources * 3
            if score > 0:
                scores.append((score, other.key))
        topic.related = [key for _score, key in sorted(scores, key=lambda item: (-item[0], item[1]))[:3]]
    return topics


def _topic_by_key(topics: List[TopicMemory]) -> Dict[str, TopicMemory]:
    return {topic.key: topic for topic in topics}


def _wikilink(path_or_stem: Path | str) -> str:
    if isinstance(path_or_stem, Path):
        target = path_or_stem.as_posix()
        if target.lower().endswith(".md"):
            target = target[:-3]
        alias = path_or_stem.name[:-3] if path_or_stem.name.lower().endswith(".md") else path_or_stem.name
        return f"[[{target}|{alias}]]"
    stem = Path(path_or_stem).stem
    return f"[[{stem}]]"


def _write_note(cli: ObsidianCLI, relative_path: Path, content: str) -> str:
    if cli.dry_run:
        return f"[dry-run] write {relative_path.as_posix()}"
    absolute = cli.vault_path / relative_path
    absolute.parent.mkdir(parents=True, exist_ok=True)
    if not content.endswith("\n"):
        content += "\n"
    absolute.write_text(content, encoding="utf-8", newline="\n")
    return f"wrote:{relative_path.as_posix()}"


def _newest_first(runs: List[RunMemory]) -> List[RunMemory]:
    """Runs ordered newest first, for the distilled lists that are capped.

    Takeaways, decisions and gotchas keep only the first few unique sentences.
    Read oldest first, a topic with many runs kept its first weeks forever
    ("not committed yet", "108 tests pass") and never showed later work, and
    those stale lines were what recall pasted into new sessions.
    """
    return sorted(runs, key=lambda run: (run.created, run.path.as_posix()), reverse=True)


def _build_topic_note(project: str, paths: NotePaths, topic: TopicMemory, topics: List[TopicMemory]) -> str:
    by_key = _topic_by_key(topics)
    newest = _newest_first(topic.runs)
    summaries = _unique_sentences((run.summary for run in newest), COMPACTION_NOTE_LIMIT)
    decisions = _unique_sentences((run.decisions for run in newest if run.decisions.lower() != "none."), 10)
    actions = _unique_sentences((run.actions for run in newest), 10)
    gotchas = _gotcha_sentences(newest, 10)
    # The newest runs, listed oldest first: the takeaways and gotcha sources
    # above come from the newest runs, so those must be the ones listed.
    source_runs = list(reversed(newest[:COMPACTION_SOURCE_LIMIT]))

    lines = [
        build_frontmatter(
            note_type="topic-memory",
            project=project,
            tags=["topic-memory", "compacted", paths.project_slug, topic.key],
            extra={"topic": topic.title},
        ),
        "",
        f"# {topic.title}",
        "",
        f"Current memory: {_wikilink(paths.current_memory)}",
        f"MOC: {_wikilink(paths.moc)}",
        "",
        "## Key Takeaways",
    ]
    lines.extend(f"- {item}" for item in summaries or ["No durable summary extracted yet."])
    lines.extend(["", "## Gotchas"])
    lines.extend(
        f"- {sentence} Source: {_wikilink(run.path)}" for sentence, run in gotchas
    )
    if not gotchas:
        lines.append("- None extracted.")
    lines.extend(["", "## Decisions"])
    lines.extend(f"- {item}" for item in decisions or ["None extracted."])
    lines.extend(["", "## Useful Actions"])
    lines.extend(f"- {item}" for item in actions or ["None extracted."])
    lines.extend(["", "## Related Topics"])
    related_topics = [by_key[key] for key in topic.related if key in by_key]
    lines.extend(f"- {_wikilink(related.path)}" for related in related_topics)
    if not related_topics:
        lines.append("- None yet.")
    lines.extend(["", "## Source Runs"])
    lines.extend(f"- {_wikilink(run.path)}: {_distilled_preview(run.summary, run.title)}" for run in source_runs)
    if len(topic.runs) > len(source_runs):
        lines.append(f"- {len(topic.runs) - len(source_runs)} additional archived source run(s) omitted from this list.")
    return "\n".join(lines)


def _build_current_memory_note(
    project: str,
    paths: NotePaths,
    compaction_path: Path,
    topics: List[TopicMemory],
    runs: List[RunMemory],
) -> str:
    newest = _newest_first(runs)
    gotchas = _gotcha_sentences(newest, COMPACTION_NOTE_LIMIT)
    decisions = _unique_sentences((run.decisions for run in newest if run.decisions.lower() != "none."), COMPACTION_NOTE_LIMIT)
    top_topics = topics[:20]
    lines = [
        build_frontmatter(
            note_type="current-memory",
            project=project,
            tags=["current-memory", "compacted", paths.project_slug],
            extra={"source_runs": str(len(runs))},
        ),
        "",
        f"# {paths.current_memory.stem}",
        "",
        f"Parent note: {_wikilink(paths.home)}",
        f"MOC: {_wikilink(paths.moc)}",
        f"Latest compaction: {_wikilink(compaction_path)}",
        "",
        "## High-Signal Memory",
    ]
    for topic in top_topics:
        # A reply's opener ("a few things.", "No, this isn't the skill.") is a
        # poor one-line preview; take the newest sentence that says something.
        candidates = _unique_sentences((run.summary for run in _newest_first(topic.runs)), 8)
        preview = next((c for c in candidates if len(c.split()) >= 6), candidates[0] if candidates else "")
        suffix = f" — {preview}" if preview else ""
        lines.append(f"- {_wikilink(topic.path)} ({len(topic.runs)} source run(s)){suffix}")
    if not top_topics:
        lines.append("- No topics compacted yet.")
    lines.extend(["", "## Important Gotchas"])
    lines.extend(f"- {sentence} Source: {_wikilink(run.path)}" for sentence, run in gotchas)
    if not gotchas:
        lines.append("- None extracted.")
    lines.extend(["", "## Durable Decisions"])
    lines.extend(f"- {item}" for item in decisions or ["None extracted."])
    lines.extend(["", "## Archive"])
    lines.append(f"- Archived raw source runs live under `{paths.archived_runs_dir.as_posix()}`.")
    lines.append("- Raw runs remain available as evidence, but retrieval should start from this note and topic notes.")
    return "\n".join(lines)


def _build_compaction_note(
    project: str,
    paths: NotePaths,
    compaction_path: Path,
    topics: List[TopicMemory],
    runs: List[RunMemory],
    batch_runs: Optional[List[RunMemory]] = None,
) -> str:
    gotchas = _gotcha_sentences(_newest_first(runs), COMPACTION_NOTE_LIMIT)
    batch_count = len(batch_runs) if batch_runs is not None else len(runs)
    lines = [
        build_frontmatter(
            note_type="compaction",
            project=project,
            tags=["compaction", "archive", paths.project_slug],
            extra={"source_runs": str(len(runs))},
        ),
        "",
        f"# {compaction_path.stem}",
        "",
        f"Current memory: {_wikilink(paths.current_memory)}",
        f"MOC: {_wikilink(paths.moc)}",
        "",
        "## Result",
        f"- Compacted {batch_count} new raw run note(s) and distilled {len(runs)} total source run(s) into {len(topics)} topic note(s).",
        f"- Archived source run notes under `{paths.archived_runs_dir.as_posix()}` without deleting them.",
        "- Pruned raw run links from hub indexes so the graph starts from distilled memory.",
        "",
        "## Topics",
    ]
    lines.extend(f"- {_wikilink(topic.path)}: {len(topic.runs)} source run(s)" for topic in topics)
    lines.extend(["", "## Gotchas Preserved"])
    lines.extend(f"- {sentence} Source: {_wikilink(run.path)}" for sentence, run in gotchas)
    if not gotchas:
        lines.append("- None extracted.")
    lines.extend(["", "## Source Runs"])
    for run in runs[:COMPACTION_SOURCE_LIMIT]:
        lines.append(f"- {_wikilink(run.path)}: {_distilled_preview(run.summary, run.title)}")
    if len(runs) > COMPACTION_SOURCE_LIMIT:
        lines.append(f"- {len(runs) - COMPACTION_SOURCE_LIMIT} additional archived source run(s) omitted from this list.")
    return "\n".join(lines)


def _without_related_section(body: str) -> str:
    pattern = re.compile(r"\n?## Related\s*\n.*?(?=\n## |\Z)", re.MULTILINE | re.DOTALL)
    return pattern.sub("", body).rstrip() + "\n"


def _archive_run_body(
    project: str,
    run: RunMemory,
    original_body: str,
    compaction_path: Path,
    topic_paths: List[Path],
) -> str:
    frontmatter, content = _frontmatter_body(original_body)
    metadata = build_frontmatter(
        note_type="run",
        project=project,
        tags=run.tags,
        extra={
            "title": run.title,
            "status": "compacted",
            "compacted_into": compaction_path.stem,
        },
    )
    content = _without_related_section(content)
    header_lines = [
        "",
        "## Archived Source",
        f"- Compacted into {_wikilink(compaction_path)}.",
    ]
    header_lines.extend(f"- Topic: {_wikilink(topic_path)}" for topic_path in topic_paths[:3])
    header = "\n".join(header_lines)
    if "## Archived Source" in content:
        content = re.sub(
            r"## Archived Source\s*\n.*?(?=\n## |\Z)",
            header.strip(),
            content,
            flags=re.MULTILINE | re.DOTALL,
        )
    else:
        content = content.rstrip() + "\n" + header
    # Remove old hub breadcrumbs from archived runs; the compaction and topic
    # links are the deliberate graph edges now.
    content = re.sub(
        r"^(Parent note|MOC|Run log|Decision register|Question log): .*$\n?",
        "",
        content,
        flags=re.MULTILINE,
    )
    return metadata + "\n\n" + content.strip() + "\n"


def _archive_runs(
    cli: ObsidianCLI,
    project: str,
    paths: NotePaths,
    compaction_path: Path,
    topics: List[TopicMemory],
    runs_to_archive: List[RunMemory],
) -> List[Tuple[Path, Path]]:
    topic_for_run: Dict[Path, List[Path]] = {}
    for topic in topics:
        for run in topic.runs:
            topic_for_run.setdefault(run.path, []).append(topic.path)

    moved: List[Tuple[Path, Path]] = []
    for run in runs_to_archive:
        # The destination is assigned before compaction notes are generated;
        # active source names remain stable and are used to perform the move.
        source_abs = cli.vault_path / (run.source_path or paths.runs_dir / f"{run.source_stem or run.stem}.md")
        if not source_abs.exists():
            continue
        dest = run.path if run.path.parent == paths.archived_runs_dir else paths.archived_runs_dir / run.path.name
        dest_abs = cli.vault_path / dest
        suffix = 2
        while dest_abs.exists() and dest_abs != source_abs:
            dest = paths.archived_runs_dir / f"{run.path.stem}-{suffix}.md"
            dest_abs = cli.vault_path / dest
            suffix += 1
        source_rel = source_abs.relative_to(cli.vault_path)
        if cli.dry_run:
            moved.append((source_rel, dest))
            continue
        body = source_abs.read_text(encoding="utf-8")
        archived_body = _archive_run_body(
            project,
            run,
            body,
            compaction_path,
            topic_for_run.get(run.path, []),
        )
        dest_abs.parent.mkdir(parents=True, exist_ok=True)
        dest_abs.write_text(archived_body, encoding="utf-8", newline="\n")
        if dest_abs != source_abs:
            source_abs.unlink()
        moved.append((source_rel, dest))
    return moved


def _archive_stale_topics(
    cli: ObsidianCLI,
    paths: NotePaths,
    active_topic_paths: List[Path],
    compaction_path: Path,
    moved: Optional[List[Tuple[Path, Path]]] = None,
) -> int:
    """Move topics this compaction no longer produces to Archive/Topics; each
    (source, destination) pair is added to ``moved`` so links can follow."""
    topics_dir = cli.vault_path / paths.topics_dir
    if not topics_dir.exists():
        return 0
    active_names = {path.name for path in active_topic_paths}
    archived = 0
    for topic_abs in sorted(_md_files(topics_dir)):
        if topic_abs.name in active_names:
            continue
        source = topic_abs.relative_to(cli.vault_path)
        dest = paths.archived_topics_dir / topic_abs.name
        dest_abs = cli.vault_path / dest
        suffix = 2
        while dest_abs.exists():
            dest = paths.archived_topics_dir / f"{topic_abs.stem}-{suffix}.md"
            dest_abs = cli.vault_path / dest
            suffix += 1
        if moved is not None:
            moved.append((source, dest))
        if cli.dry_run:
            archived += 1
            continue
        body = topic_abs.read_text(encoding="utf-8")
        body = _without_related_section(body)
        body = body.rstrip() + "\n\n## Archived Topic\n"
        body += f"- Superseded by {_wikilink(compaction_path)}.\n"
        dest_abs.parent.mkdir(parents=True, exist_ok=True)
        dest_abs.write_text(body, encoding="utf-8", newline="\n")
        topic_abs.unlink()
        archived += 1
    return archived


def _remove_lines_linking_stems(cli: ObsidianCLI, relative_path: Path, stems: set[str]) -> int:
    absolute = cli.vault_path / relative_path
    if not absolute.exists():
        return 0
    body = absolute.read_text(encoding="utf-8")
    removed = 0
    kept: List[str] = []
    for line in body.splitlines():
        links = set(_extract_wikilinks(line))
        if links.intersection(stems):
            removed += 1
            continue
        kept.append(line)
    if removed and not cli.dry_run:
        absolute.write_text("\n".join(kept).rstrip() + "\n", encoding="utf-8", newline="\n")
    return removed


_PATH_LINK_RE = re.compile(r"(?<!!)\[\[([^\]|#\n]+)(#[^\]|\n]*)?(\\?\|[^\]\n]*)?\]\]")
_INLINE_CODE_RE = re.compile(r"`[^`\n]+`")
_FENCE_RE = re.compile(r"^[ \t]{0,3}(`{3,}|~{3,})")


class _closing:
    """Release a lock taken by _open_locked when the block ends."""

    def __init__(self, lock) -> None:
        self.lock = lock

    def __enter__(self):
        return self.lock

    def __exit__(self, *exc) -> None:
        self.lock.__exit__()


def _link_key(target: str) -> str:
    """How Obsidian matches a path link: no .md, no trailing table escape, any case."""
    target = target.strip().rstrip("\\").strip()
    if target.lower().endswith(".md"):
        target = target[:-3]
    return target.lower()


class _note_lock:
    """Exclusive lock on an open note (no-op where the file system has no
    locks, as on some network drives; a few only pretend to have them).

    Taken by ``append_file`` and by link rewrites during compaction. Other
    obmem writers (Related-link weaving, index line edits) and other programs
    such as the Obsidian app don't take it, so it narrows lost-update races
    between obmem sessions rather than ruling them out."""

    # Windows locks a range of bytes, and other programs cannot read that range:
    # lock one byte far past the end of any note.
    _BYTE = 0x7FFFFFFE

    def __init__(self, handle) -> None:
        self.handle = handle
        self.locked = False

    def _windows(self, mode: int) -> None:
        fd = self.handle.fileno()
        position = os.lseek(fd, 0, os.SEEK_CUR)
        try:
            os.lseek(fd, self._BYTE, os.SEEK_SET)
            msvcrt.locking(fd, mode, 1)
        finally:
            os.lseek(fd, position, os.SEEK_SET)

    def __enter__(self) -> "_note_lock":
        try:
            if fcntl is not None:
                fcntl.flock(self.handle.fileno(), fcntl.LOCK_EX)
                self.locked = True
            # Nobody holds it this long: a drive that always says no has no locks.
            deadline = time.monotonic() + 30
            while msvcrt is not None and not self.locked and time.monotonic() < deadline:
                try:
                    self._windows(msvcrt.LK_NBLCK)
                    self.locked = True
                except PermissionError:  # someone else has it
                    time.sleep(0.01)
        except OSError as exc:
            # EINVAL is what Windows answers for a drive without locks; EBADF is
            # what NFS on Linux answers for a file opened only for reading.
            if exc.errno not in (errno.ENOTSUP, errno.EOPNOTSUPP, errno.ENOLCK, errno.ENOSYS, errno.EINVAL, errno.EBADF):
                raise
        return self

    def __exit__(self, *exc) -> None:
        if not self.locked:
            return
        self.locked = False
        self.handle.flush()  # what was written has to land before the next one reads
        if fcntl is not None:
            fcntl.flock(self.handle.fileno(), fcntl.LOCK_UN)
        else:
            self._windows(msvcrt.LK_UNLCK)


def _open_locked(path: Path, mode: str):
    """Open ``path`` and lock it, reopening if a rewrite replaced the file while
    we waited (the lock we got would be on the old, unlinked copy)."""
    for _ in range(20):
        handle = path.open(mode)
        lock = _note_lock(handle)
        lock.__enter__()
        try:
            # Windows does not let anyone replace a file we hold open.
            if fcntl is None or os.fstat(handle.fileno()).st_ino == os.stat(path).st_ino:
                return handle, lock
        except OSError:
            pass
        lock.__exit__()
        handle.close()
    raise OSError(f"note kept changing while waiting for its lock: {path}")


def _rewrite_note(path: Path, transform) -> int:
    """Apply ``transform(body) -> (new_body, count)`` to a note while holding its
    lock, and replace it atomically (temp file + rename), so a crash never leaves
    half a note and a locked appender waiting on it re-opens the new file.
    Returns the count, or 0 if nothing changed or the note can't be read."""
    try:
        handle, lock = _open_locked(path, "rb")
    except OSError:
        return 0
    try:
        temp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
        for _ in range(5):
            before = path.read_bytes()
            raw = before.decode("utf-8")
            body = raw.replace("\r\n", "\n")  # the transforms match on plain line feeds
            updated, count = transform(body)
            if not count or updated == body:
                return 0
            if "\r\n" in raw and raw.count("\r\n") == raw.count("\n"):  # a Windows note stays one
                updated = updated.replace("\n", "\r\n")
            after = updated.encode("utf-8")
            torn = False
            try:
                with temp.open("wb") as out:
                    out.write(after)
                    out.flush()
                    os.fsync(out.fileno())
                # On a drive without working locks another session may have added
                # a line meanwhile: start again from the note as it is now.
                if path.read_bytes() != before:
                    continue
                try:
                    os.replace(temp, path)
                except OSError as exc:
                    # Windows refuses to replace a file that is open, and ours is
                    # (network drives can too, while an appender has it).
                    if not (isinstance(exc, PermissionError) or exc.errno == errno.EBUSY):
                        raise
                    if path.read_bytes() != before:  # changed while we tried
                        continue
                    try:
                        _write_in_place(path, before, after)
                    except _TornNote:
                        torn = True
                        print(f"Could not finish writing {path}; its full text is in {temp}", file=sys.stderr)
                        return 0
                return count
            finally:
                if not torn:  # else the temp file is the only whole copy
                    with contextlib.suppress(OSError):
                        temp.unlink()
        return 0
    except (OSError, UnicodeDecodeError):
        return 0
    finally:
        lock.__exit__()
        handle.close()


class _TornNote(Exception):
    """Neither the new nor the old text could be written whole."""


def _write_in_place(path: Path, before: bytes, after: bytes) -> None:
    """Overwrite an open note; put the old text back if that fails halfway."""
    def write(text: bytes) -> None:
        with path.open("r+b") as target:
            target.write(text)
            target.truncate()
            target.flush()
            os.fsync(target.fileno())

    try:
        write(after)
    except BaseException:  # Ctrl-C too
        try:
            write(before)
        except OSError as exc:
            raise _TornNote(str(path)) from exc
        raise


def _outside_code(body: str, replace) -> str:
    """Apply ``replace`` to the text outside fenced blocks and inline code.

    A fence closes only on a line with the same character and at least as many
    of them, so a ```` block that shows a ``` example stays protected."""
    out: List[str] = []
    prose: List[str] = []
    fence = ""

    def flush() -> None:
        if not prose:
            return
        text = "".join(prose)
        pieces: List[str] = []
        last = 0
        for code in _INLINE_CODE_RE.finditer(text):
            pieces.append(replace(text[last:code.start()]))
            pieces.append(code.group(0))
            last = code.end()
        pieces.append(replace(text[last:]))
        out.append("".join(pieces))
        prose.clear()

    for line in body.splitlines(keepends=True):
        marker = _FENCE_RE.match(line)
        if fence:
            out.append(line)
            if marker and marker.group(1)[0] == fence[0] and len(marker.group(1)) >= len(fence) \
                    and not line.strip()[len(marker.group(1)):].strip():
                fence = ""
        elif marker and not (marker.group(1)[0] == "`" and "`" in line.strip()[len(marker.group(1)):]):
            flush()
            fence = marker.group(1)
            out.append(line)
        else:
            prose.append(line)
    flush()
    return "".join(out)


def _archive_old_compactions(
    cli: ObsidianCLI,
    paths: NotePaths,
    compaction_path: Path,
    moved: Optional[List[Tuple[Path, Path]]] = None,
) -> int:
    """Move every compaction report but the newest to Archive/Compactions.

    Each report copies the topic takeaways of its day, so older ones repeat
    what Current Memory and the topics now hold and crowd search results.
    They stay in the archive as evidence; each (source, destination) pair is
    added to ``moved`` so links can follow.
    """
    reports_dir = cli.vault_path / paths.compactions_dir
    if not reports_dir.exists():
        return 0
    archived = 0
    for report_abs in sorted(_md_files(reports_dir)):
        source = report_abs.relative_to(cli.vault_path)
        if source == compaction_path:
            continue
        dest = paths.archived_compactions_dir / report_abs.name
        suffix = 2
        while (cli.vault_path / dest).exists():
            dest = paths.archived_compactions_dir / f"{report_abs.stem}-{suffix}.md"
            suffix += 1
        if moved is not None:
            moved.append((source, dest))
        archived += 1
        if cli.dry_run:
            continue
        body = report_abs.read_text(encoding="utf-8")
        body = body.rstrip() + "\n\n## Archived Compaction\n"
        body += f"- Superseded by {_wikilink(compaction_path)}.\n"
        dest_abs = cli.vault_path / dest
        dest_abs.parent.mkdir(parents=True, exist_ok=True)
        dest_abs.write_text(body, encoding="utf-8", newline="\n")
        report_abs.unlink()
    return archived


def _repoint_moved_links(cli: ObsidianCLI, moved: List[Tuple[Path, Path]]) -> Tuple[int, int]:
    """Follow archived runs and retired topics with every path link that named them.

    A link by bare name ([[2026-...-fix-export]]) still resolves after the move;
    a path link ([[Project Memory/p/Runs/2026-...-fix-export|...]]) does not.
    Related lists, older compaction notes and other projects' notes hold such
    links, and only the registers used to be updated, so each compaction left
    them broken. Embeds and code are left as written; heading and alias are kept.
    Returns (links re-pointed, notes changed).
    """
    if not moved:
        return 0, 0
    old_to_new = {
        _link_key(source.with_suffix("").as_posix()): dest.with_suffix("").as_posix() for source, dest in moved
    }
    needles = {Path(old).name for old in old_to_new}
    root = cli.vault_path / PROJECT_ROOT
    links = notes = 0
    for note in _md_files(root, deep=True) if root.exists() else []:
        try:
            body = note.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError):
            continue
        lowered = body.lower()
        if not any(needle in lowered for needle in needles):
            continue
        def _transform(text: str) -> Tuple[str, int]:
            count = 0

            def _repoint(match: "re.Match[str]") -> str:
                nonlocal count
                dest = old_to_new.get(_link_key(match.group(1)))
                if dest is None:
                    return match.group(0)
                count += 1
                escape = "\\" if match.group(1).rstrip().endswith("\\") else ""
                return f"[[{dest}{escape}{match.group(2) or ''}{match.group(3) or ''}]]"

            updated = _outside_code(text, lambda chunk: _PATH_LINK_RE.sub(_repoint, chunk))
            return updated, count

        count = _transform(body)[1] if cli.dry_run else _rewrite_note(note, _transform)
        if count:
            links += count
            notes += 1
    return links, notes


def _hook_helpers():
    """The Stop hook's own title rules, so a retitled note reads like a new one."""
    hooks = Path(__file__).resolve().parent.parent / "claude-code" / "hooks"
    if not (hooks / "obsidian_hook_common.py").is_file():
        raise SystemExit("retitle-runs needs the repository checkout (claude-code/hooks); run it from there.")
    if str(hooks) not in sys.path:
        sys.path.insert(0, str(hooks))
    import obsidian_hook_common  # noqa: PLC0415

    return obsidian_hook_common


_PASTE_TAG_TITLE_RE = re.compile(r"</?pasted_content\b")
_H1_RE = re.compile(r"^# [^\r\n]*", re.MULTILINE)
_FRONTMATTER_RE = re.compile(r"\A---\r?\n.*?^---[ \t]*\r?$", re.MULTILINE | re.DOTALL)
_FRONTMATTER_TITLE_RE = re.compile(r"^title: [^\r\n]*", re.MULTILINE)
_RUN_STAMP_RE = re.compile(r"^\d{4}-\d{2}-\d{2}-\d{4}-")
# Path links plus embeds: a renamed note must not leave ![[old]] behind.
_ANY_LINK_RE = re.compile(_PATH_LINK_RE.pattern.replace("(?<!!)", "", 1))


def _wrapper_titled_runs(run_dirs: Iterable[Path]) -> Iterator[Tuple[Path, str]]:
    """Captured notes (tag auto-log) titled after the message that started the
    turn ("Message from Reviewer: ...", "Background task: ..."), with the title the
    Stop hook now gives such a note: the reply's opening sentence."""
    common = _hook_helpers()
    for run_dir in run_dirs:
        for note in sorted(_md_files(run_dir)) if run_dir.is_dir() else []:
            if not _RUN_STAMP_RE.match(note.stem):
                continue
            try:
                body = note.read_text(encoding="utf-8")
            except (OSError, UnicodeDecodeError):
                continue
            if "auto-log" not in _note_tags(body[:4096]):
                continue
            heading = _H1_RE.search(body)
            if not heading:
                continue
            old = heading.group(0)[2:].strip()
            if not (_PASTE_TAG_TITLE_RE.search(old) or common.is_wrapper_prompt(common.strip_reminders(old))):
                continue
            summary = _section(body, "Summary")
            if common.is_progress_reply(summary):
                continue
            title = common.truncate(common.reply_title(summary), 80)
            if title and slugify(title):
                yield note, title


def _retitle_text(text: str, title: str) -> Tuple[str, int]:
    """New frontmatter title (inside the frontmatter only) and heading."""
    front = _FRONTMATTER_RE.match(text)
    if front:
        block = _FRONTMATTER_TITLE_RE.sub(
            lambda _: f"title: {json.dumps(title, ensure_ascii=False)}", front.group(0), count=1
        )
        text = block + text[front.end():]
    start = front.end() if front else 0
    return text[:start] + _H1_RE.sub(lambda _: f"# {title}", text[start:], count=1), 1


def retitle_wrapper_runs(
    cli: ObsidianCLI, run_dirs: Sequence[Path], failures: Optional[List[str]] = None
) -> List[Tuple[Path, Path, str]]:
    """Rename wrapper-titled captured notes after their reply and re-point links.

    The file name is the title search weighs most, so "message-from-reviewer-..."
    made those notes match any prompt that named the sender. Each note keeps its
    timestamp; its heading, frontmatter title and file name take the new title,
    and every link to it (path, partial path, bare name or embed; alias kept
    unless it was the old name) follows. A note whose name is not unique in the
    vault is left alone, since a bare link to it can't be told apart. Links are
    re-pointed even if a rename fails partway, so the vault never keeps a dead
    link. Returns (old path, new path, title), vault-relative, of notes renamed
    (or that would be, in a dry run). Notes or links that could not be written
    are added to ``failures``.
    """
    failures = [] if failures is None else failures
    stem_counts: Dict[str, int] = {}
    for existing in _md_files(cli.vault_path, deep=True):
        stem_counts[existing.stem.lower()] = stem_counts.get(existing.stem.lower(), 0) + 1
    planned: List[Tuple[Path, Path, str]] = []
    taken = set(stem_counts)
    for note, title in _wrapper_titled_runs(run_dirs):
        if stem_counts.get(note.stem.lower(), 0) > 1:
            continue
        base = f"{note.stem[:15]}-{slugify(title)}"[:120].rstrip("-")
        stem, suffix = base, 2
        while stem.lower() in taken:
            stem, suffix = f"{base}-{suffix}", suffix + 1
        taken.add(stem.lower())
        planned.append((note.relative_to(cli.vault_path), note.with_name(f"{stem}.md").relative_to(cli.vault_path), title))
    if cli.dry_run or not planned:
        return planned

    renamed: List[Tuple[Path, Path, str]] = []
    try:
        for old, new, title in planned:
            try:
                (cli.vault_path / old).rename(cli.vault_path / new)
            except OSError as exc:
                failures.append(f"not renamed, {old.as_posix()}: {exc}")
                continue
            renamed.append((old, new, title))
            if not _rewrite_note(cli.vault_path / new, lambda text, title=title: _retitle_text(text, title)):
                failures.append(f"renamed but heading not rewritten, {new.as_posix()}")
    finally:
        failures.extend(_repoint_renamed_links(cli.vault_path, renamed))
    return renamed


def _repoint_renamed_links(vault: Path, renamed: Sequence[Tuple[Path, Path, str]]) -> List[str]:
    """Re-point links to renamed notes; returns the notes whose links could not be written."""
    if not renamed:
        return []
    by_path = {_link_key(old.with_suffix("").as_posix()): new for old, new, _ in renamed}
    by_name = {old.stem.lower(): new for old, new, _ in renamed}

    def _transform(text: str) -> Tuple[str, int]:
        count = 0

        def _repoint(match: "re.Match[str]") -> str:
            nonlocal count
            key = _link_key(match.group(1))
            name = key.rsplit("/", 1)[-1]
            new = by_path.get(key)
            if new is None and name in by_name:
                candidate = by_name[name]
                old_path = _link_key(candidate.with_name(name).with_suffix("").as_posix())
                if "/" not in key or old_path.endswith("/" + key):
                    new = candidate
            if new is None:
                return match.group(0)
            count += 1
            raw = match.group(1).strip().rstrip("\\").strip()
            if raw.lower().endswith(".md"):
                raw = raw[:-3]
            prefix = raw[: len(raw) - len(name)]  # the folders the link spelled out, as written
            alias = match.group(3) or ""
            if alias.lstrip("\\|").strip().lower() == name:
                alias = alias[: alias.index("|") + 1] + new.stem
            trail = "\\" if match.group(1).rstrip().endswith("\\") else ""
            return f"[[{prefix}{new.stem}{trail}{match.group(2) or ''}{alias}]]"

        return _outside_code(text, lambda chunk: _ANY_LINK_RE.sub(_repoint, chunk)), count

    needles = set(by_name)
    failed: List[str] = []
    for note in _md_files(vault, deep=True):
        try:
            text = note.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError):
            continue
        if any(needle in text.lower() for needle in needles) and _transform(text)[1] and not _rewrite_note(note, _transform):
            failed.append(f"links not updated, {note.relative_to(vault).as_posix()}")
    return failed


def _retarget_run_links(cli: ObsidianCLI, relative_path: Path, moved: List[Tuple[Path, Path]]) -> int:
    """Point links at archived runs instead of deleting the lines that hold them.

    Decision and question registers carry the only copy of what was decided, so a
    compacted run's entry stays and its link follows the run into the archive.
    """
    absolute = cli.vault_path / relative_path
    if not absolute.exists() or not moved:
        return 0
    archived = {source.stem: dest.with_suffix("").as_posix() for source, dest in moved}
    retargeted = 0

    def _retarget(match: "re.Match[str]") -> str:
        nonlocal retargeted
        target, alias = match.group(1), match.group(2)
        dest = archived.get(Path(target).stem)
        if dest is None or target == dest:
            return match.group(0)
        retargeted += 1
        return f"[[{dest}|{alias or Path(target).stem}]]"

    body = absolute.read_text(encoding="utf-8")
    updated = re.sub(r"\[\[([^\]|#]+)(?:\|([^\]]*))?\]\]", _retarget, body)
    if retargeted and not cli.dry_run:
        absolute.write_text(updated, encoding="utf-8", newline="\n")
    return retargeted


def _append_unique_line(cli: ObsidianCLI, relative_path: Path, line: str) -> None:
    absolute = cli.vault_path / relative_path
    if cli.dry_run:
        return
    if not absolute.exists():
        return
    body = absolute.read_text(encoding="utf-8")
    if line in body:
        return
    separator = "" if body.endswith("\n") else "\n"
    absolute.write_text(body + separator + line + "\n", encoding="utf-8", newline="\n")


def _collect_uncompacted_runs(
    vault_path: Path,
    paths: NotePaths,
    limit: Optional[int],
    *,
    include_archive: bool = False,
) -> List[RunMemory]:
    runs: List[RunMemory] = []
    source_dirs = [paths.runs_dir]
    if include_archive:
        source_dirs.append(paths.archived_runs_dir)
    for source_dir in source_dirs:
        absolute_dir = vault_path / source_dir
        if not absolute_dir.exists():
            continue
        for note in sorted(_md_files(absolute_dir)):
            parsed = _parse_run_memory(
                vault_path,
                note.relative_to(vault_path),
                include_compacted=source_dir == paths.archived_runs_dir,
            )
            if parsed:
                runs.append(parsed)
            if limit and len(runs) >= limit:
                return runs
    return runs


def _collect_archived_runs(vault_path: Path, paths: NotePaths) -> List[RunMemory]:
    runs: List[RunMemory] = []
    absolute_dir = vault_path / paths.archived_runs_dir
    if not absolute_dir.exists():
        return runs
    for note in sorted(_md_files(absolute_dir)):
        parsed = _parse_run_memory(
            vault_path,
            note.relative_to(vault_path),
            include_compacted=True,
        )
        if parsed:
            runs.append(parsed)
    return runs


def _merge_run_history(historical: List[RunMemory], active: List[RunMemory]) -> List[RunMemory]:
    """Combine archived evidence with the current batch without path collisions."""
    by_path: Dict[str, RunMemory] = {run.path.as_posix(): run for run in historical}
    for run in active:
        by_path[run.path.as_posix()] = run
    return sorted(by_path.values(), key=lambda run: (run.created, run.path.as_posix()))


def _plan_archive_destinations(
    vault_path: Path, paths: NotePaths, runs: List[RunMemory]
) -> None:
    """Assign stable archive paths before any distilled links are rendered."""
    reserved: set[Path] = set()
    archive_dir = vault_path / paths.archived_runs_dir
    for run in runs:
        run.source_path = run.path
        run.source_stem = run.stem
        desired = paths.archived_runs_dir / run.path.name
        candidate = desired
        suffix = 2
        while (archive_dir / candidate.name).exists() or candidate in reserved:
            candidate = paths.archived_runs_dir / f"{desired.stem}-{suffix}.md"
            suffix += 1
        reserved.add(candidate)
        run.path = candidate
        run.stem = candidate.stem


def _unique_compaction_path(vault_path: Path, desired: Path) -> Path:
    """A report name not used live or in Archive/Compactions, so bare-name
    links never point at two reports."""
    archived = desired.parent.parent / "Archive" / "Compactions"
    candidate = desired
    suffix = 2
    while (vault_path / candidate).exists() or (vault_path / archived / candidate.name).exists():
        candidate = desired.with_name(f"{desired.stem}-{suffix}{desired.suffix}")
        suffix += 1
    return candidate


def cmd_set_vault(args: argparse.Namespace) -> None:
    store = ConfigStore()
    vault_path = Path(args.vault_path).expanduser()
    ensure_vault_ready(vault_path)
    workspace = Path(args.workspace).expanduser() if args.workspace else Path.cwd()
    store.set_vault(vault_path=vault_path, workspace=workspace)
    print(f"Saved vault: {vault_path.resolve()} for workspace: {workspace.resolve()}")


def resolve_vault_or_exit(workspace_arg: Optional[str]) -> Path:
    store = ConfigStore()
    workspace = resolve_workspace_path(workspace_arg)
    vault = store.resolve_vault(workspace=workspace)
    if not vault:
        raise SystemExit(
            "No saved vault for this workspace. Ask user for an absolute vault path, then run:\n"
            "python3 scripts/obsidian_memory.py set-vault --vault-path \"/absolute/path/to/vault\""
        )
    vault_path = Path(vault).expanduser()
    ensure_vault_ready(vault_path)
    return vault_path


def cmd_show_vault(args: argparse.Namespace) -> None:
    vault_path = resolve_vault_or_exit(args.workspace)
    print(vault_path)


def cmd_list_projects(args: argparse.Namespace) -> None:
    vault_path = resolve_vault_or_exit(args.workspace)
    project_root = vault_path / PROJECT_ROOT
    projects = (
        sorted(
            path.name
            for path in project_root.iterdir()
            if path.is_dir() and not path.name.startswith(".")
        )
        if project_root.exists()
        else []
    )
    print(f"Found {len(projects)} project(s).")
    for project in projects:
        print(f"- {project}")


def cmd_bootstrap(args: argparse.Namespace) -> None:
    vault_path = resolve_vault_or_exit(args.workspace)
    cli = ObsidianCLI(vault_path=vault_path, dry_run=args.dry_run)
    project = args.project.strip()
    bootstrap_project(cli, project)


def _has_content(value: Optional[str]) -> bool:
    return bool(value and value.strip() and value.strip().rstrip(".").lower() not in ("none", "n/a", "-"))


def _run_extra(args: argparse.Namespace) -> Dict[str, str]:
    """Title, plus the session that wrote the note so prompt search can skip
    notes the current conversation already holds."""
    extra = {"title": args.title.strip()}
    session = (getattr(args, "session", None) or os.environ.get("OBMEM_SESSION_ID")
               or os.environ.get("CLAUDE_CODE_SESSION_ID") or "").strip()
    if session:
        extra["session"] = session
    return extra


# A save made while the work is still going ("suite running", "not committed
# yet") is superseded within minutes by the next one. Within this window such
# saves, and near-copies of a recent save, are added to the earlier note as an
# update instead of becoming notes of their own.
_MERGE_WINDOW_SECONDS = 3 * 3600
_MERGE_SIMILARITY = 0.8
_PENDING_LEAD_RE = re.compile(
    r"\b(?:not yet|yet to be"
    r"|(?:not|isn['’]t|aren['’]t|haven['’]t|hasn['’]t) (?:yet )?(?:been )?"
    r"(?:released|committed|pushed|merged|tested|built|verified|finished)"
    r"|still (?:running|waiting|pending|building|testing|in progress)"
    r"|(?:is|are|am|now) (?:waiting (?:for|on)|in progress|pending)"
    r"|untested)\b",
    re.IGNORECASE)
_RUN_STAMP_RE = re.compile(r"^(\d{4}-\d{2}-\d{2}-\d{4})-")


def _lead_sentence(text: str) -> str:
    first = re.split(r"(?<=[.!?])\s+|\n", (text or "").strip(), maxsplit=1)[0]
    return first[:240]


def _is_pending(summary: str) -> bool:
    return bool(_PENDING_LEAD_RE.search(_lead_sentence(summary)))


def _merge_target(runs_dir: Path, session: str, summary: str,
                  now: Optional[datetime] = None) -> Optional[Tuple[Path, str]]:
    """The recent run note this save should be added to, with the reason, or None.

    Same session and either save still pending: they describe one piece of work
    in progress. Any session and nearly the same summary: a repeat save."""
    import difflib

    now = now or datetime.now()
    candidates: List[Tuple[datetime, Path]] = []
    try:
        entries = list(_md_files(runs_dir))
    except OSError:
        return None
    for note in entries:
        stamp = _RUN_STAMP_RE.match(note.name)
        if not stamp:
            continue
        try:
            when = datetime.strptime(stamp.group(1), "%Y-%m-%d-%H%M")
        except ValueError:
            continue
        age = (now - when).total_seconds()
        if -60 <= age <= _MERGE_WINDOW_SECONDS:
            candidates.append((when, note))
    new_summary = " ".join((summary or "").split())
    new_pending = _is_pending(summary)
    for _, note in sorted(candidates, reverse=True):
        try:
            text = note.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError):
            continue
        front = text.split("\n---", 1)[0] if text.startswith("---") else ""
        if _is_compaction_note(front):  # rewritten by the session's next compaction
            continue
        found = _FRONT_SESSION_RE.search(front)
        note_session = found.group(1).strip() if found else ""
        # A note already merged into: its newest update says whether the work is still open.
        old_summary = " ".join(_latest_summary(text).split())
        if session and note_session == session and (new_pending or _is_pending(old_summary)):
            return note, "same session, work still in progress"
        if new_summary and old_summary and difflib.SequenceMatcher(
                None, new_summary.lower(), old_summary.lower()).ratio() >= _MERGE_SIMILARITY:
            return note, "nearly the same as a recent save"
    return None


# Both tags: a note someone records *about* compaction carries only the second.
_COMPACTION_TAGS = {"auto-log", "compaction"}


def _is_compaction_note(front: str) -> bool:
    return _COMPACTION_TAGS <= set(re.findall(r'^\s*- "?([\w-]+)"?\s*$', front, re.MULTILINE))


# How the SessionStart hook opens the list it saves when it finds no summary.
_FALLBACK_SUMMARY = "Recent requests before compaction:"


def _would_lose_summary(summary: str, note_text: str) -> bool:
    """True if ``summary`` is only a fallback list and the note holds a real summary."""
    return (summary.strip().startswith(_FALLBACK_SUMMARY)
            and f"\n## Summary\n{_FALLBACK_SUMMARY}" not in note_text)


def _compaction_target(runs_dir: Path, session: str, now: Optional[datetime] = None) -> Optional[Path]:
    """Today's compaction note of this session, which the next compaction updates, or None.

    Each compaction summary restates the session so far, so a long session
    otherwise leaves dozens of near-copies a day that crowd out other notes."""
    if not session:
        return None
    day = (now or datetime.now()).strftime("%Y-%m-%d")
    for note in sorted(_md_files(runs_dir, f"{day}-*.md"), reverse=True):
        try:
            text = note.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError):
            continue
        front = text.split("\n---", 1)[0] if text.startswith("---") else ""
        found = _FRONT_SESSION_RE.search(front)
        if not found or found.group(1).strip() != session or not _is_compaction_note(front):
            continue
        return note
    return None


_EARLIER_HEADING = "## Earlier Compactions"
# A fallback list below a real summary. It sits above "Actions Taken", so the
# next real summary, which covers those requests, takes its place too.
_SINCE_HEADING = "## Requests Since"


def _add_fallback(body: str, summary: str) -> Tuple[str, int]:
    """Keep the note's real summary and put the fallback list below it, in place
    of an earlier fallback list."""
    end = body.rfind("\n## Actions Taken\n")
    if end < 0:
        return body, 0
    earlier = body.rfind(f"\n{_SINCE_HEADING}\n{_FALLBACK_SUMMARY}", 0, end)
    kept = body[:end if earlier < 0 else earlier].rstrip("\n")
    body = f"{kept}\n\n{_SINCE_HEADING}\n{summary.strip()}\n{body[end:]}"
    # Not `created`: the summary above is still from before this compaction.
    return re.sub(r"^updated:.*$", lambda _m: f"updated: {escape_yaml(now_iso())}",
                  body, count=1, flags=re.MULTILINE), 1


def _replace_compaction(note: Path, args: argparse.Namespace) -> bool:
    """Put the newest summary in ``note``; the one it replaces leaves its title.

    A fallback list of requests never replaces a real summary; it goes below it."""
    title = args.title.strip()

    def transform(body: str) -> Tuple[str, int]:
        if _would_lose_summary(args.summary, body):
            return _add_fallback(body, args.summary)
        old_title = re.search(r"^# (.+)$", body, re.MULTILINE)
        summary = re.search(r"^## Summary\n.*(?=^## Actions Taken$)", body, re.MULTILINE | re.DOTALL)
        if not old_title or not summary:
            return body, 0
        body = body[:summary.start()] + f"## Summary\n{args.summary.strip()}\n\n" + body[summary.end():]
        body = body[:old_title.start()] + f"# {title}" + body[old_title.end():]
        stamp = escape_yaml(now_iso())
        # `created` too: prompt search uses it to tell whether the session
        # still holds this text in its context.
        for field, value in (("title", escape_yaml(title)), ("created", stamp), ("updated", stamp)):
            body = re.sub(rf"^{field}:.*$", lambda _m: f"{field}: {value}", body, count=1, flags=re.MULTILINE)
        earlier = f"- Until {datetime.now().strftime('%H:%M')}: {old_title.group(1).strip()}"
        body = body.rstrip("\n")
        # The last one, below the actions: a summary can quote the heading.
        heading = body.rfind(f"\n{_EARLIER_HEADING}\n")
        if heading > body.rfind("\n## Actions Taken\n"):
            at = heading + len(_EARLIER_HEADING) + 2
            body = f"{body[:at]}{earlier}\n{body[at:]}"
        else:
            body += f"\n\n{_EARLIER_HEADING}\n{earlier}"
        return body + "\n", 1

    return bool(_rewrite_note(note, transform))


def _refresh_descriptions(vault_path: Path, paths: NotePaths, note: Path) -> None:
    """Make the lines that describe ``note`` elsewhere match its new summary:
    Run Log, MOC, and the Related entry in each note it links to."""
    link = _wikilink(note)

    def refresh(target: Path, lead: str, limit: int) -> None:
        def transform(body: str) -> Tuple[str, int]:
            # Read under the lock, so the newest of two simultaneous saves wins.
            brief = _brief(_section((vault_path / note).read_text(encoding="utf-8"), "Summary"), limit)
            return re.subn(rf"^{re.escape(lead)}.*$", lambda _m: lead + brief, body, flags=re.MULTILINE)

        _rewrite_note(vault_path / target, transform)

    for index in (paths.run_log, paths.moc):
        refresh(index, f"- {link}: ", _INDEX_BRIEF_CHARS)
    try:
        related = _section((vault_path / note).read_text(encoding="utf-8"), "Related")
    except (OSError, UnicodeDecodeError):
        return
    for target in re.findall(r"^- \[\[([^\]|#]+)", related, re.MULTILINE):
        refresh(Path(f"{target}.md"), f"- {link} — ", _RELATED_BRIEF_CHARS)


def _merge_into_run(note: Path, args: argparse.Namespace) -> bool:
    """Add this save to ``note`` as a dated update; True if it was written."""
    stamp = datetime.now().strftime("%H:%M")
    parts = [f"## Update {stamp}", "", args.summary.strip()]
    if _has_content(args.actions):
        parts += ["", args.actions.strip()]
    if _has_content(args.decisions):
        parts += ["", f"Decisions: {args.decisions.strip()}"]
    if _has_content(args.questions):
        parts += ["", f"Open questions: {args.questions.strip()}"]
    addition = "\n".join(parts)

    def transform(body: str) -> Tuple[str, int]:
        updated = re.sub(r'^updated:.*$', f"updated: {escape_yaml(now_iso())}",
                         body, count=1, flags=re.MULTILINE)
        return updated.rstrip("\n") + "\n\n" + addition + "\n", 1

    return bool(_rewrite_note(note, transform))


def cmd_record_run(args: argparse.Namespace) -> None:
    store = ConfigStore()
    workspace = resolve_workspace_path(args.workspace)
    vault_path = resolve_vault_or_exit(args.workspace)
    cli = ObsidianCLI(vault_path=vault_path, dry_run=args.dry_run)
    project = args.project.strip()
    paths = bootstrap_project(cli, project)
    # Free text is written to the run note and copied into Run Log, MOC, the
    # registers and later topics, so a dead link here would break in each.
    notes = _NoteIndex(vault_path)
    for field in ("title", "prompt", "summary", "actions", "decisions", "questions"):
        value = getattr(args, field, None)
        if isinstance(value, str):
            setattr(args, field, _without_dead_links(value, notes))

    compaction = _COMPACTION_TAGS <= set(parse_tags(args.tags))
    if compaction and not getattr(args, "no_merge", False) and not (
            _has_content(args.decisions) or _has_content(args.questions)):
        earlier = _compaction_target(vault_path / paths.runs_dir, _run_extra(args).get("session", ""))
        if earlier is not None:
            note = earlier.relative_to(vault_path)
            if cli.dry_run:
                print(f"[dry-run] would update the summary in {note.as_posix()}")
                return
            if _replace_compaction(earlier, args):
                _refresh_descriptions(vault_path, paths, note)
                print(f"Recorded run note: {note.as_posix()}")
                print("Updated this session's compaction note from today; use --no-merge for a new note.")
                return
    elif not compaction and not getattr(args, "no_merge", False):
        target = _merge_target(vault_path / paths.runs_dir,
                               _run_extra(args).get("session", ""), args.summary)
        if target is not None:
            found, reason = target
            note = found.relative_to(vault_path)
            if cli.dry_run:
                print(f"[dry-run] would merge into {note.as_posix()} ({reason})")
                return
            if _merge_into_run(found, args):
                if _has_content(args.decisions):
                    cli.append(paths.decisions, f"- {_wikilink(note)}: {args.decisions.strip()}")
                if _has_content(args.questions):
                    cli.append(paths.questions, f"- {_wikilink(note)}: {args.questions.strip()}")
                print(f"Recorded run note: {note.as_posix()}")
                print(f"Merged into the earlier note ({reason}); use --no-merge for a new note.")
                return

    run_slug = slugify(args.title) or "run"
    timestamp = datetime.now().strftime("%Y-%m-%d-%H%M")
    run_note_path = paths.runs_dir / f"{timestamp}-{run_slug}.md"
    run_tags = parse_tags(args.tags) + [paths.project_slug, "run"]
    frontmatter = build_frontmatter(
        note_type="run",
        project=project,
        tags=run_tags,
        extra=_run_extra(args),
    )
    run_note = "\n".join(
        [
            frontmatter,
            "",
            f"# {args.title.strip()}",
            "",
            f"Parent note: {_wikilink(paths.home)}",
            f"MOC: {_wikilink(paths.moc)}",
            f"Run log: {_wikilink(paths.run_log)}",
            f"Decision register: {_wikilink(paths.decisions)}",
            f"Question log: {_wikilink(paths.questions)}",
            "",
            "## Prompt",
            args.prompt.strip(),
            "",
            "## Summary",
            args.summary.strip(),
            "",
            "## Actions Taken",
            args.actions.strip(),
            "",
        ]
        # Empty sections are left out rather than written as "None.".
        + (["", "## Decisions", args.decisions.strip()] if _has_content(args.decisions) else [])
        + (["", "## Open Questions", args.questions.strip()] if _has_content(args.questions) else [])
    )
    # Another save with this title in the same minute, maybe from a session
    # saving right now, has the name: take the next one instead of losing a note.
    copy = 2
    while not cli.create_new(run_note_path, run_note):
        run_note_path = paths.runs_dir / f"{timestamp}-{run_slug}-{copy}.md"
        copy += 1
    index_line = f"- {_wikilink(run_note_path)}: {_brief(args.summary, _INDEX_BRIEF_CHARS)}"
    cli.append(paths.run_log, index_line)
    cli.append(paths.moc, index_line)
    if _has_content(args.decisions):
        cli.append(paths.decisions, f"- {_wikilink(run_note_path)}: {args.decisions.strip()}")
    if _has_content(args.questions):
        cli.append(paths.questions, f"- {_wikilink(run_note_path)}: {args.questions.strip()}")
    print(f"Recorded run note: {run_note_path.as_posix()}")

    # Bidirectional weaving — runs automatically unless explicitly disabled.
    neighbor_paths: List[Path] = []
    explicit_refs = _parse_related_arg(getattr(args, "related", None))
    for ref in explicit_refs:
        resolved = resolve_note_path(vault_path, paths, ref)
        if resolved is None:
            print(f"auto-relate: could not resolve '{ref}' — skipped")
            continue
        if resolved == run_note_path:
            continue
        if resolved not in neighbor_paths:
            neighbor_paths.append(resolved)

    auto_mode = not getattr(args, "no_auto_relate", False)
    limit = int(getattr(args, "auto_relate_limit", 5) or 5)
    if auto_mode and len(neighbor_paths) < limit:
        query = getattr(args, "auto_relate_query", None)
        if not query:
            # Derive a query from the title + tags: strong lexical signal, cheap.
            derived = [args.title.strip()]
            if args.tags:
                derived.append(args.tags.replace(",", " "))
            query = " ".join(derived).strip()
        remaining = limit - len(neighbor_paths)
        discovered = auto_discover_neighbors(
            cli,
            paths,
            query,
            remaining,
            exclude=run_note_path,
        )
        for candidate in discovered:
            if candidate not in neighbor_paths:
                neighbor_paths.append(candidate)

    if neighbor_paths:
        print(f"auto-relate: weaving {len(neighbor_paths)} neighbor(s)")
        reason = _brief(args.summary, _RELATED_BRIEF_CHARS) or None
        for status in weave_bidirectional(
            cli, run_note_path, neighbor_paths, reason, describe_neighbors=True
        ):
            print(f"  {status}")
    elif auto_mode:
        print("auto-relate: no neighbors found (run becomes a root node)")
    audit_every = store.get_audit_every_runs()
    if audit_every <= 0:
        return
    run_count = store.bump_run_counter(workspace, paths.project_slug)
    if run_count < audit_every:
        print(f"Auto-audit: skipped ({run_count}/{audit_every} runs).")
        return
    print(f"Auto-audit: threshold reached ({run_count}/{audit_every}), running audit.")
    run_audit_checks(cli, paths)
    store.reset_run_counter(workspace, paths.project_slug)


def _build_or_query(raw_query: str) -> str:
    """Join multi-word queries with OR so each keyword contributes results.

    Obsidian search AND-matches space-separated terms by default, which
    causes zero results when not all keywords appear in the same note.
    Wrapping in ``(word1 OR word2 OR ...)`` makes each keyword additive.
    Single-word queries are passed through unchanged.
    """
    words = raw_query.split()
    if len(words) <= 1:
        return raw_query
    return "(" + " OR ".join(words) + ")"


# Below this, Jev's single-best pick is too spread across notes to override Noul order.
JEV_CHOICE_MIN_CONFIDENCE = 0.5

# Seconds the whole Jev request may take. urlopen's own timeout applies to each
# socket wait, not the request, so a slow DNS lookup or a trickling reply ran
# past 20 s and stalled the prompt hook. OBMEM_JEV_TIMEOUT overrides it.
_DEFAULT_JEV_TIMEOUT = 10.0


def _jev_timeout() -> float:
    try:
        value = float(os.environ.get("OBMEM_JEV_TIMEOUT", _DEFAULT_JEV_TIMEOUT))
    except ValueError:
        return _DEFAULT_JEV_TIMEOUT
    return value if math.isfinite(value) and value > 0 else _DEFAULT_JEV_TIMEOUT


def _jev_post(request: "urllib.request.Request") -> Any:
    """Send the Jev request and return its answers, within ``_jev_timeout()`` seconds.

    The request runs in a daemon thread, so giving up does not wait for the
    socket; the thread ends with the process. A timeout raises OSError, which
    callers already treat as a failed request.
    """
    budget = _jev_timeout()
    outcome: Dict[str, Any] = {}

    def send() -> None:
        try:
            with urllib.request.urlopen(request, timeout=budget) as response:
                outcome["answers"] = json.load(response)["answers"]
        except BaseException as exc:  # handed back to the caller's thread
            outcome["error"] = exc

    worker = threading.Thread(target=send, name="jev-request", daemon=True)
    worker.start()
    worker.join(budget)
    if worker.is_alive():
        raise TimeoutError(f"Jev did not answer within {budget:g} s")
    if "error" in outcome:
        raise outcome["error"]
    return outcome["answers"]


def _jev_rerank(
    cli: ObsidianCLI, query: str, hits: List[Tuple[int, str]], api_key: str,
    intent: str = "",
) -> List[Tuple[int, str, float, bool]]:
    """Score a bounded local shortlist in one Jev request; keep paths and ties stable.

    Follows TypeSafe's re-ranking guidance: one Noul per candidate, the question
    names the fields it reads in backticks, and criteria separate useful evidence
    from mere keyword overlap. ``intent`` (the fuller request) gives Jev more to
    judge than the keyword query alone.

    One request carries both question kinds, as in TypeSafe's skill-suggestion
    cookbook: a Choice over the whole shortlist picks the single best note
    (relative), and each candidate's Noul says whether it is useful at all
    (absolute), which callers use as a relevance gate. Returns
    (local score, path, noul, is_best) sorted best-first.
    """
    questions = {}
    options: Dict[str, Any] = {}
    option_index: Dict[str, int] = {}
    for index, (_score, path) in enumerate(hits):
        excerpt = _note_excerpt(cli.read(Path(path)), max_chars=1200, query=query)
        option = _jev_option_name(path, option_index)
        option_index[option] = index
        options[option] = {"title": Path(path).stem, "excerpt": excerpt}
        questions[f"candidate_{index}"] = {
            "type": "noul",
            "instructions": {
                "title": Path(path).stem,
                "excerpt": excerpt,
                "question": (
                    "Does `excerpt` record a specific decision, fix, setting, or fact "
                    "that helps with the `request` in state?"
                ),
            },
            "criteria": {
                "true": (
                    "`excerpt` states a concrete decision, fix, configuration, or fact "
                    "about the subject of `request`."
                ),
                "false": (
                    "`excerpt` only shares keywords or a broad topic with `request`, or "
                    "only logs that work happened without the reusable detail."
                ),
            },
        }
    if len(hits) > 1:
        questions["best_note"] = {
            "type": "choice",
            "instructions": (
                "Which note most directly records a decision, fix, setting, or fact that "
                "helps with the `request` in state?"
            ),
            "criteria": options,
        }
    payload = json.dumps({
        "model": "jev-latest",
        "state": {"request": intent.strip() or query, "keywords": query},
        "questions": questions,
    }).encode("utf-8")
    request = urllib.request.Request(
        "https://api.typesafe.ai/v1/systemone",
        data=payload,
        headers={"Authorization": f"Bearer {api_key}", "Content-Type": "application/json"},
        method="POST",
    )
    try:
        answers = _jev_post(request)
    except urllib.error.HTTPError as exc:
        raise RuntimeError(f"Jev ranking request failed (HTTP {exc.code})") from exc
    except (OSError, ValueError, KeyError, TypeError) as exc:
        raise RuntimeError("Jev ranking request failed") from exc
    ranked = []
    try:
        for index, (score, path) in enumerate(hits):
            answer = answers[f"candidate_{index}"]
            probability = answer["noul"]
            if (answer["type"] != "noul" or isinstance(probability, bool)
                    or not isinstance(probability, (int, float))
                    or not math.isfinite(probability) or not 0 <= probability <= 1):
                raise ValueError("invalid Jev answer")
            ranked.append((score, path, float(probability)))
    except (KeyError, TypeError, ValueError) as exc:
        raise RuntimeError("Jev returned an incomplete ranking") from exc
    # The Choice only reorders when it is confident; an unsure, missing, or
    # partial pick leaves the Noul order alone.
    best_index = -1
    best = answers.get("best_note") if isinstance(answers, dict) else None
    confidence = best.get("confidence") if isinstance(best, dict) else None
    if (isinstance(best, dict) and best.get("choice") in option_index
            and isinstance(confidence, (int, float)) and confidence >= JEV_CHOICE_MIN_CONFIDENCE):
        best_index = option_index[best["choice"]]
    ordered = sorted(
        range(len(ranked)),
        key=lambda i: (i != best_index, -ranked[i][2], i),
    )
    return [(*ranked[i], i == best_index) for i in ordered]


def _first_hits(output: str, limit: int) -> str:
    """A local search result cut to its first ``limit`` hits, header included."""
    lines = output.splitlines()
    match = re.match(r"Found (\d+) hits; showing \d+\.$", lines[0]) if lines else None
    if match is None:
        return output
    hits = lines[1:1 + limit]
    return "\n".join([f"Found {match.group(1)} hits; showing {len(hits)}.", *hits])


def _jev_option_name(path: str, taken: Dict[str, int]) -> str:
    """Readable, unique Choice option: the note path inside its project folder."""
    parts = Path(path).with_suffix("").parts
    name = "/".join(parts[2:]) if len(parts) > 2 and parts[0] == PROJECT_ROOT else "/".join(parts)
    candidate, suffix = name, 2
    while candidate in taken:
        candidate, suffix = f"{name} ({suffix})", suffix + 1
    return candidate


_FRONT_SESSION_RE = re.compile(r'^session:\s*"?(.*?)"?\s*$', re.MULTILINE)
_FRONT_CREATED_RE = re.compile(r'^created:\s*"?(.*?)"?\s*$', re.MULTILINE)


def _excluded_session() -> Tuple[str, float]:
    """Session whose notes search leaves out ($OBMEM_EXCLUDE_SESSION), and the
    time ($OBMEM_EXCLUDE_SINCE, epoch seconds) before which they count again."""
    session = os.environ.get("OBMEM_EXCLUDE_SESSION", "").strip()
    try:
        since = float(os.environ.get("OBMEM_EXCLUDE_SINCE", "0") or 0)
    except ValueError:
        since = 0.0
    return session, since


def _written_by(text: str, session: str, since: float) -> bool:
    """True when the note's frontmatter names `session` (and, with `since`,
    the note was created at or after it)."""
    if not text.startswith("---"):
        return False
    end = text.find("\n---", 3)
    head = text[:end] if end != -1 else text[:2000]
    match = _FRONT_SESSION_RE.search(head)
    if not match or match.group(1).replace('\\"', '"') != session:
        return False
    if not since:
        return True
    created = _FRONT_CREATED_RE.search(head)
    try:
        return datetime.fromisoformat(created.group(1)).timestamp() >= since if created else True
    except ValueError:
        return True


def cmd_search(args: argparse.Namespace) -> None:
    vault_path = resolve_vault_or_exit(args.workspace)
    cli = ObsidianCLI(vault_path=vault_path, dry_run=args.dry_run)
    if getattr(args, "all_projects", False):
        scope = PROJECT_ROOT
    elif args.project and slugify(args.project):
        scope = f"{PROJECT_ROOT}/{slugify(args.project)}"
    else:
        raise SystemExit("obmem search: give --project or --all-projects")
    or_query = _build_or_query(args.query)
    scoped_query = f"{or_query} path:\"{scope}\""
    limit = getattr(args, "limit", 3)
    ranker = getattr(args, "ranker", None) or ConfigStore().get_search_ranker()
    api_key = os.environ.get("TYPESAFE_API_KEY", "")
    use_jev = not args.dry_run and (ranker == "jev" or ranker == "auto" and bool(api_key))
    if ranker == "jev" and not api_key and not args.dry_run:
        raise RuntimeError("Jev ranking requires TYPESAFE_API_KEY")
    if limit > 30 and use_jev:
        if ranker == "jev":
            raise RuntimeError("Jev ranking supports --limit up to 30")
        use_jev = False
    # Jev judges each candidate (one question per note): the 10 best local
    # matches, or as many hits as were asked for, up to 30.
    candidate_limit = min(30, max(limit, 10)) if use_jev else limit
    local_args = [f"query={scoped_query}", f"limit={limit}"]
    command_args = [f"query={scoped_query}", f"limit={candidate_limit}"]
    if getattr(args, "include_archive", False):
        command_args.append("include-archive")
        local_args.append("include-archive")
    output = cli.run("search", *command_args)
    if not use_jev:
        print(output)
        return
    candidates = []
    for line in output.splitlines()[1:]:
        match = re.fullmatch(r"\s+(.+\.md) \(score (\d+)\)", line)
        if match is None:
            if ranker == "jev":
                raise RuntimeError("Cannot read local search results for Jev ranking")
            print("Jev ranking skipped: unrecognized local search results", file=sys.stderr)
            print(cli.run("search", *local_args))
            return
        candidates.append((int(match.group(2)), match.group(1)))
    try:
        # A single candidate is still judged so --min-jev can gate it.
        ranked = _jev_rerank(cli, args.query, candidates, api_key, getattr(args, "intent", "") or "") if candidates else []
    except RuntimeError as exc:
        if ranker == "jev":
            raise
        print(f"Jev ranking skipped: {exc}; using local results", file=sys.stderr)
        # The shortlist is the same local ranking, longer: cut it rather than
        # search the vault a second time.
        print(_first_hits(output, limit))
        return
    if not candidates:
        print(output)
        return
    min_jev = getattr(args, "min_jev", None)
    if min_jev is not None:
        top = max(item[2] for item in ranked)
        ranked = [item for item in ranked if item[2] >= min_jev]
        if not ranked:
            print(
                f"Found {len(candidates)} hits; none cleared the Jev threshold "
                f"{min_jev:.2f} (best {top:.2f})."
            )
            return
    shown = ranked[:limit]
    header = output.splitlines()[0].replace(f"showing {len(candidates)}", f"showing {len(shown)}")
    print(f"{header} Ranked by Jev.")
    for score, path, probability, is_best in shown:
        print(f"  {path} (score {score}; Jev {probability:.2f}{'; best' if is_best else ''})")



# --- ask: one follow-up question to memory, with a verdict on the evidence ---

_ASK_EXTRA_STOP = frozenset(
    "a an the or and nor not of to in on at by for from with is are was were be been do does did "
    "we our us i me my you your it its this that these those what which who whom "
    "how why when where whether should would could can will shall may might "
    "there here any some ever again still yet please".split()
)
_ASK_HIT_RE = re.compile(r"^\s{2}(.+\.md) \(score (\d+)(?:; Jev ([\d.]+))?(?:; best)?\)$")
# A note counts as an answer when Jev (if it ranked) judged it relevant and one
# line of the excerpt carries at least 60% of the question's search words.
ASK_FOUND_JEV = 0.7
_ASK_INDEX_RE = re.compile(r"/(?:Compactions|Archive)/|/(?:Run Log|MOC)\.md$")
ASK_FOUND_LINE_COVER = 0.6


def _ask_keywords(question: str, limit: int = 6) -> List[str]:
    """Distinct content words from the question, in the order asked."""
    words: List[str] = []
    for token in re.findall(r"[A-Za-z0-9][A-Za-z0-9.+_-]*", question):
        token = token.strip("._-").lower()
        if (len(token) < 2 or token in words or token in STOP_WORDS
                or token in _ASK_EXTRA_STOP):
            continue
        words.append(token)
    return words[:limit]


def _ask_line_cover(excerpt: str, terms: List[str]) -> Tuple[float, int]:
    """Best share of search words found on one line, and words found anywhere."""
    patterns = _compile_term_patterns(terms)
    if not patterns:
        return 0.0, 0
    best = max((sum(1 for pat in patterns if pat.search(line))
                for line in excerpt.splitlines()), default=0)
    anywhere = sum(1 for pat in patterns if pat.search(excerpt))
    return best / len(patterns), anywhere


def _ask_verdict(jev: Optional[float], cover: float, terms: int) -> str:
    if jev is None:
        # Word overlap alone is a poor judge: notes that share the question's
        # words often hold a different decision, so leave the call to the agent.
        return "unchecked"
    if terms < 2:
        # One search word cannot show the line answers anything.
        return "found" if jev >= ASK_FOUND_JEV else "weak"
    return "found" if cover >= ASK_FOUND_LINE_COVER and jev >= ASK_FOUND_JEV else "weak"


_ASK_RUN_RE = re.compile(r"^Project Memory/([^/]+)/Runs/(\d{4}-\d{2}-\d{2}-\d{4})[^/]*\.md$")
_ASK_REGISTER_RE = re.compile(
    r"^- \[\[Project Memory/[^/]+/Runs/((\d{4}-\d{2}-\d{2}-\d{4})[^|\]]*)(?:\|[^\]]*)?\]\]:\s*(.+)$")
ASK_LATER_DAYS = 7
ASK_LATER_NEXT = 3
ASK_LATER_MAX = 5


def _ask_later_decisions(cli: "ObsidianCLI", read_paths: List[str], anchors: List[str],
                         terms: List[str]) -> List[Tuple[str, str]]:
    """Decisions recorded after the run notes in ``anchors``, from their
    project's Decisions.md register, that may replace what those notes say.

    A note that matches the question can hold a decision that a later run
    reversed, and the later note often shares none of the question's words.
    The register lists every run's decisions in date order, so the entries
    just after the answer, and later ones on the same subject, are cheap to
    show. Returns (stem, decision) pairs, oldest first."""
    read_stems = {Path(p).stem for p in read_paths}
    found: Dict[Tuple[str, str], Tuple[bool, str]] = {}
    by_project: Dict[str, List[Tuple[str, str]]] = {}
    for path in anchors:
        match = _ASK_RUN_RE.match(path)
        if match:
            by_project.setdefault(match.group(1), []).append((Path(path).stem, match.group(2)))
    for project, notes in by_project.items():
        try:
            register = cli.read(Path(f"Project Memory/{project}/Decisions.md"))
        except (OSError, RuntimeError):
            continue
        entries: List[Tuple[str, str, str, datetime]] = []
        for line in register.splitlines():
            match = _ASK_REGISTER_RE.match(line.strip())
            if not match:
                continue
            text = match.group(3).strip()
            if re.fullmatch(r"(?i)none( yet)?\.?", text):
                continue
            try:
                when = datetime.strptime(match.group(2), "%Y-%m-%d-%H%M")
            except ValueError:
                continue  # a hand-edited line with an impossible date
            entries.append((match.group(1), match.group(2), text, when))
        entries.sort(key=lambda entry: entry[1])
        for stem, stamp in notes:
            try:
                start = datetime.strptime(stamp, "%Y-%m-%d-%H%M")
            except ValueError:
                continue
            own = " ".join(text for s, _st, text, _w in entries if s == stem)
            subject = _compile_term_patterns(terms + _ask_keywords(own, limit=8))
            later = [e for e in entries if e[1] > stamp and e[0] not in read_stems and e[0] != stem]
            # "Near" counts runs, not lines: one run may record several decisions.
            near_stems = list(dict.fromkeys(e[0] for e in later))[:ASK_LATER_NEXT]
            for other, other_stamp, text, when in later:
                near = other in near_stems
                same_subject = (when - start).days <= ASK_LATER_DAYS and any(
                    pat.search(other.replace("-", " ")) or pat.search(text) for pat in subject)
                if same_subject or near:
                    rank = (not near, other_stamp)
                    key = (other, text)
                    if key not in found or rank < found[key]:
                        found[key] = rank
    # The entries right after the answer win the slots (a reversal usually
    # follows within a few runs); show the kept ones in date order.
    kept = sorted(found.items(), key=lambda item: item[1])[:ASK_LATER_MAX]
    return sorted(key for key, _rank in kept)


def cmd_ask(args: argparse.Namespace) -> None:
    """Search, read the best unseen notes around the matching lines, and say
    whether the evidence answers the question: found, weak or nothing."""
    terms = [t for t in (args.query.split() if args.query else _ask_keywords(args.question)) if t]
    if not terms:
        raise SystemExit("obmem ask: the question has no searchable words; pass --query")
    exclude = {e.strip().removesuffix(".md") for e in (args.exclude or []) if e.strip()}
    search_args = argparse.Namespace(
        workspace=args.workspace, dry_run=args.dry_run, project=args.project,
        all_projects=args.all_projects, query=" ".join(terms), intent=args.question,
        limit=min(30, args.notes + len(exclude) + 3), ranker=args.ranker,
        include_archive=args.include_archive, min_jev=None,
    )
    buffer = io.StringIO()
    with contextlib.redirect_stdout(buffer):
        cmd_search(search_args)
    if args.dry_run:
        print(buffer.getvalue(), end="")
        return
    hits = []
    for line in buffer.getvalue().splitlines():
        match = _ASK_HIT_RE.match(line)
        if not match:
            continue
        path = match.group(1)
        if path.removesuffix(".md") in exclude or Path(path).stem in exclude:
            continue
        hits.append((path, float(match.group(3)) if match.group(3) else None))
    # Index pages repeat one-line copies of other notes: a title match there
    # reads as an answer without the detail, so read them only as a last resort.
    hits.sort(key=lambda hit: bool(_ASK_INDEX_RE.search(hit[0])))
    print(f"Question: {args.question}")
    print(f"Searched for: {' '.join(terms)}")
    if not hits:
        print("Status: nothing (no unseen note matches these words)")
        print("Next: try other words once (a name, file or error from the code); "
              "if still nothing and the gap changes what you build, ask the user.")
        return
    vault_path = resolve_vault_or_exit(args.workspace)
    cli = ObsidianCLI(vault_path=vault_path, dry_run=False)
    query = " ".join(terms)
    read = []
    for path, jev in hits[: args.notes]:
        try:
            text = cli.read(Path(path))
        except (OSError, RuntimeError):
            continue
        excerpt = _note_excerpt(text, max_chars=args.max_chars, query=query)
        cover, anywhere = _ask_line_cover(excerpt, terms)
        read.append((path, jev, cover, anywhere, excerpt, _ask_verdict(jev, cover, len(terms))))
    if not read:
        print("Status: nothing (matching notes could not be read)")
        return
    verdicts = {item[5] for item in read}
    status = "found" if "found" in verdicts else "unchecked" if verdicts == {"unchecked"} else "weak"
    best = max(read, key=lambda item: (item[5] == "found", item[2], item[1] or 0))
    jev_text = f"Jev {best[1]:.2f}; " if best[1] is not None else ""
    print(f"Status: {status} ({jev_text}best line holds "
          f"{round(best[2] * len(terms))} of {len(terms)} search words)")
    print("Read (pass to --exclude on a follow-up):")
    for path, jev, cover, anywhere, _excerpt, verdict in read:
        score = f"Jev {jev:.2f}, " if jev is not None else ""
        print(f"  {path} ({verdict}; {score}{anywhere}/{len(terms)} words in excerpt)")
    for path, _jev, _cover, _anywhere, excerpt, _verdict in read:
        print(f"\n--- {path} ---\n{excerpt}")
    # Any note that may be the answer (found, judged relevant by Jev, or not
    # judged at all) gets checked for later decisions that could replace it.
    anchors = [item[0] for item in read
               if item[5] != "weak" or (item[1] is not None and item[1] >= ASK_FOUND_JEV)]
    later = _ask_later_decisions(cli, [item[0] for item in read], anchors, terms)
    if later:
        print("\nLater decisions in this project (check none replaces the answer above):")
        for stem, text in later:
            print(f"  {text}  [{stem}]")
    if status == "found" and later:
        print("\nNext: use it unless a later decision above replaces it (read that note "
              "with read-note if unsure); confirm current state in the code or repo.")
    elif status == "found":
        print("\nNext: use it as evidence; confirm current state in the code or repo.")
    elif status == "unchecked":
        if later:
            print("\nIf an excerpt answers it, check no later decision above replaces it.")
        print("\nNext: no relevance check ran (Jev off), so judge the excerpts yourself. "
              "If they do not settle it, ask again with other words and --exclude the notes above.")
    else:
        if later:
            print("\nIf an excerpt answers it, check no later decision above replaces it.")
        print("\nNext: if this does not settle it, ask again with other words "
              "(names from these notes or the code) and --exclude the notes above. "
              "After two weak follow-ups, ask the user if the gap changes what you build.")


def _probability(value: str) -> float:
    number = float(value)
    if not 0 <= number <= 1:
        raise argparse.ArgumentTypeError("must be between 0 and 1")
    return number


def _positive_int(value: str) -> int:
    number = int(value)
    if number < 1:
        raise argparse.ArgumentTypeError("must be at least 1")
    return number


def _nonnegative_int(value: str) -> int:
    number = int(value)
    if number < 0:
        raise argparse.ArgumentTypeError("must be zero or greater")
    return number


def _note_excerpt(text: str, *, offset: int = 0, max_chars: int = 6000,
                  query: Optional[str] = None) -> str:
    """Return a bounded, verbatim window with explicit source offsets."""
    if query:
        patterns = _compile_term_patterns(_parse_local_search_query(query)[1])
        # Prefer the line covering most query terms, not repeated boilerplate.
        best_score = 0
        cursor = 0
        for line in text.splitlines(keepends=True):
            matches = [match for pattern in patterns if (match := pattern.search(line))]
            score = len(matches)
            if score > best_score:
                best_score = score
                first_match = min(match.start() for match in matches)
                offset = max(0, cursor + first_match - min(300, max_chars // 4))
            cursor += len(line)
    offset = min(offset, len(text))
    end = min(len(text), offset + max_chars)
    excerpt = text[offset:end]
    if offset or end < len(text):
        excerpt += f"\n[Excerpt: characters {offset}:{end} of {len(text)}."
        if end < len(text):
            excerpt += f" Continue with --offset {end};"
        excerpt += " use --full for the complete note.]"
    return excerpt


def cmd_read_note(args: argparse.Namespace) -> None:
    vault_path = resolve_vault_or_exit(args.workspace)
    cli = ObsidianCLI(vault_path=vault_path, dry_run=args.dry_run)
    output = cli.read(Path(args.path))
    if not args.dry_run and not getattr(args, "full", False):
        output = _note_excerpt(
            output, offset=getattr(args, "offset", 0),
            max_chars=getattr(args, "max_chars", 6000),
            query=getattr(args, "query", None),
        )
    print(output)


def cmd_link_notes(args: argparse.Namespace) -> None:
    """Weave bidirectional ``## Related`` links between existing notes.

    Unlike ``record-run --auto-relate`` (which fires at creation time), this
    command targets nodes that already exist — use it to retrofit a
    star-shaped vault or to add edges discovered after the fact.
    """
    vault_path = resolve_vault_or_exit(args.workspace)
    cli = ObsidianCLI(vault_path=vault_path, dry_run=args.dry_run)
    paths = build_note_paths(args.project.strip())

    source = resolve_note_path(vault_path, paths, args.source)
    if source is None:
        raise SystemExit(f"Source note not found: {args.source}")

    target_refs = _parse_related_arg(args.target)
    if not target_refs:
        raise SystemExit("At least one --to target is required.")

    neighbor_paths: List[Path] = []
    for ref in target_refs:
        resolved = resolve_note_path(vault_path, paths, ref)
        if resolved is None:
            print(f"link-notes: could not resolve '{ref}' — skipped")
            continue
        if resolved == source:
            print(f"link-notes: '{ref}' is the source note — skipped")
            continue
        if resolved not in neighbor_paths:
            neighbor_paths.append(resolved)

    if not neighbor_paths:
        raise SystemExit("No valid target notes to link.")

    print(f"Weaving {len(neighbor_paths)} bidirectional link(s) from {source.as_posix()}")
    for status in weave_bidirectional(cli, source, neighbor_paths, args.reason):
        print(f"  {status}")


def cmd_unlink_notes(args: argparse.Namespace) -> None:
    """Remove bidirectional ``## Related`` links between existing notes.

    The inverse of ``link-notes``, and the repair path for an edge that
    ``record-run --auto-relate`` wove between notes that turned out to be
    unrelated.
    """
    vault_path = resolve_vault_or_exit(args.workspace)
    cli = ObsidianCLI(vault_path=vault_path, dry_run=args.dry_run)
    paths = build_note_paths(args.project.strip())

    source = resolve_note_path(vault_path, paths, args.source)
    if source is None:
        raise SystemExit(f"Source note not found: {args.source}")

    target_refs = _parse_related_arg(args.target)
    if not target_refs:
        raise SystemExit("At least one --to target is required.")

    neighbor_paths: List[Path] = []
    for ref in target_refs:
        resolved = resolve_note_path(vault_path, paths, ref)
        if resolved is None:
            print(f"unlink-notes: could not resolve '{ref}' — skipped")
            continue
        if resolved == source:
            print(f"unlink-notes: '{ref}' is the source note — skipped")
            continue
        if resolved not in neighbor_paths:
            neighbor_paths.append(resolved)

    if not neighbor_paths:
        raise SystemExit("No valid target notes to unlink.")

    print(f"Removing {len(neighbor_paths)} bidirectional link(s) from {source.as_posix()}")
    for status in unweave_bidirectional(cli, source, neighbor_paths):
        print(f"  {status}")


def cmd_compact_project(args: argparse.Namespace) -> None:
    vault_path = resolve_vault_or_exit(args.workspace)
    cli = ObsidianCLI(vault_path=vault_path, dry_run=args.dry_run)
    project = args.project.strip()
    paths = bootstrap_project(cli, project)
    limit = args.max_runs if args.max_runs and args.max_runs > 0 else None
    batch_runs = _collect_uncompacted_runs(
        vault_path,
        paths,
        limit,
        include_archive=False,
    )
    historical_runs = _collect_archived_runs(vault_path, paths)
    if not batch_runs and not (getattr(args, "include_archive", False) and historical_runs):
        print(f"No new run notes found in {paths.runs_dir.as_posix()}.")
        # Still retire reports an older obmem left behind next to the newest one.
        # "-compact-p-2" was written after "-compact-p" in the same minute.
        reports = sorted(
            _md_files(vault_path / paths.compactions_dir),
            key=lambda report: (report.stem[:15], int(m.group(1)) if (m := re.search(r"-(\d+)$", report.stem[16:])) else 1),
        ) if (vault_path / paths.compactions_dir).exists() else []
        if len(reports) > 1:
            moved_reports: List[Tuple[Path, Path]] = []
            # Current Memory names the report it was built from; keep that one.
            newest = reports[-1].relative_to(vault_path)
            current_abs = vault_path / paths.current_memory
            named = re.search(r"^Latest compaction: \[\[([^\]|#]+)", current_abs.read_text(encoding="utf-8"), re.M) \
                if current_abs.exists() else None
            if named and (vault_path / f"{named.group(1)}.md") in reports:
                newest = Path(f"{named.group(1)}.md")
            count = _archive_old_compactions(cli, paths, newest, moved_reports)
            repointed, notes = _repoint_moved_links(cli, moved_reports)
            print(f"Archived older compaction reports: {count} into {paths.archived_compactions_dir.as_posix()}; "
                  f"links moved: {repointed} in {notes} note(s)")
        return
    runs = _merge_run_history(historical_runs, batch_runs)

    if not args.no_archive:
        _plan_archive_destinations(vault_path, paths, batch_runs)
        # Keep the merged view in sync with the paths used in generated links.
        runs = _merge_run_history(historical_runs, batch_runs)

    timestamp = datetime.now().strftime("%Y-%m-%d-%H%M")
    compaction_path = _unique_compaction_path(
        vault_path,
        paths.compactions_dir / f"{timestamp}-compact-{paths.project_slug}.md",
    )
    topics = _build_topics(paths, runs)

    print(
        f"Compacting {len(batch_runs)} new run note(s) from {paths.runs_dir.as_posix()}; "
        f"distilling {len(runs)} total source run(s) including archived history."
    )
    print(f"Distilled topic count: {len(topics)}")

    compaction_note = _build_compaction_note(
        project,
        paths,
        compaction_path,
        topics,
        runs,
        batch_runs=batch_runs,
    )
    print(_write_note(cli, compaction_path, compaction_note))

    current_note = _build_current_memory_note(project, paths, compaction_path, topics, runs)
    print(_write_note(cli, paths.current_memory, current_note))

    for topic in topics:
        print(_write_note(cli, topic.path, _build_topic_note(project, paths, topic, topics)))
    moved_topics: List[Tuple[Path, Path]] = []
    stale_topics = _archive_stale_topics(
        cli,
        paths,
        [topic.path for topic in topics],
        compaction_path,
        moved_topics,
    )
    if stale_topics:
        print(f"Archived stale topic notes: {stale_topics} into {paths.archived_topics_dir.as_posix()}")
    old_reports = _archive_old_compactions(cli, paths, compaction_path, moved_topics)
    if old_reports:
        print(f"Archived older compaction reports: {old_reports} into {paths.archived_compactions_dir.as_posix()}")

    # Intentional neural-network edges: distilled memory is densely linked,
    # archived source notes are sparse evidence.
    ensure_related_link(cli, paths.current_memory, compaction_path.with_suffix("").as_posix(), "latest compaction")
    ensure_related_link(cli, compaction_path, paths.current_memory.with_suffix("").as_posix(), "distilled project memory")
    for topic in topics:
        ensure_related_link(cli, paths.current_memory, topic.path.with_suffix("").as_posix(), f"{len(topic.runs)} source run(s)")
        ensure_related_link(cli, topic.path, paths.current_memory.with_suffix("").as_posix(), "current project memory")
        ensure_related_link(cli, compaction_path, topic.path.with_suffix("").as_posix(), f"{len(topic.runs)} source run(s)")
        ensure_related_link(cli, topic.path, compaction_path.with_suffix("").as_posix(), "compaction source map")
    topic_map = _topic_by_key(topics)
    for topic in topics:
        related_paths = [topic_map[key].path for key in topic.related if key in topic_map]
        if related_paths:
            weave_bidirectional(cli, topic.path, related_paths, "shared compacted context")

    moved: List[Tuple[Path, Path]] = []
    if not args.no_archive:
        moved = _archive_runs(
            cli,
            project,
            paths,
            compaction_path,
            topics,
            batch_runs,
        )
        print(f"Archived source runs: {len(moved)} into {paths.archived_runs_dir.as_posix()}")
    else:
        print("Archive step skipped by --no-archive.")

    stems = {run.source_stem or run.stem for run in batch_runs}
    pruned = 0
    # The run log and MOC are indexes of raw runs, so their entries give way to the
    # compaction summary. Registers keep every entry; only the link moves.
    for hub in [paths.run_log, paths.moc]:
        pruned += _remove_lines_linking_stems(cli, hub, stems)
    retargeted = sum(_retarget_run_links(cli, hub, moved) for hub in [paths.decisions, paths.questions])
    repointed, repointed_notes = _repoint_moved_links(cli, moved + moved_topics)
    summary = (
        f"- {_wikilink(compaction_path)}: Compacted {len(batch_runs)} run note(s) "
        f"and distilled {len(runs)} total source run(s) into {len(topics)} topic note(s); "
        f"archived raw sources under `{paths.archived_runs_dir.as_posix()}`."
    )
    _append_unique_line(cli, paths.run_log, summary)
    _append_unique_line(cli, paths.moc, summary)
    retrieval_rule = "and topic notes before raw archived run notes for retrieval."
    decisions_abs = vault_path / paths.decisions
    if not (decisions_abs.exists() and retrieval_rule in decisions_abs.read_text(encoding="utf-8")):
        _append_unique_line(cli, paths.decisions, f"- {_wikilink(compaction_path)}: Prefer {_wikilink(paths.current_memory)} {retrieval_rule}")
    print(f"Pruned hub/index lines pointing at compacted runs: {pruned}")
    print(f"Register links moved to archived runs: {retargeted}")
    print(f"Other links moved to archived runs, topics and reports: {repointed} in {repointed_notes} note(s)")

    active_runs = len(list(_md_files(vault_path / paths.runs_dir))) if (vault_path / paths.runs_dir).exists() else 0
    archived_runs = len(list(_md_files(vault_path / paths.archived_runs_dir))) if (vault_path / paths.archived_runs_dir).exists() else 0
    print(f"Active run notes remaining: {active_runs}")
    print(f"Archived run notes available as evidence: {archived_runs}")
    print(f"Current memory: {paths.current_memory.as_posix()}")
    print(f"Compaction note: {compaction_path.as_posix()}")


def cmd_audit(args: argparse.Namespace) -> None:
    vault_path = resolve_vault_or_exit(args.workspace)
    cli = ObsidianCLI(vault_path=vault_path, dry_run=args.dry_run)
    paths = build_note_paths(args.project.strip())
    project_dir = vault_path / paths.project_dir
    if not project_dir.is_dir():
        raise SystemExit(
            f"Project memory not found: {paths.project_dir.as_posix()}. "
            "Run 'obmem list-projects' and reuse an existing project name, "
            "or initialize a new project first."
        )
    run_audit_checks(cli, paths)


def run_audit_checks(cli: ObsidianCLI, paths: NotePaths) -> None:
    scope = f"scope={paths.project_dir.as_posix()}"
    checks = [
        ("unresolved", ["counts", "verbose", scope]),
        ("orphans", [scope]),
        ("deadends", [scope]),
        ("backlinks", [f"path={paths.home.as_posix()}", "counts"]),
    ]
    for command, command_args in checks:
        print(f"## {command}")
        output = cli.run(command, *command_args)
        print(output)
        print("")


# Architecture, Roadmap, Debugging Notes and Release Notes were seeded in every
# project but nothing writes to them; most still hold only the template.
_TEMPLATE_HUB_NAMES = ("Architecture", "Roadmap", "Debugging Notes", "Release Notes")
_TEMPLATE_HUB_PLACEHOLDERS = {
    "- Capture the key systems, boundaries, and integration points.",
    "- Track near-term milestones and larger follow-up work.",
    "- Capture active failures, root-cause notes, and reproduction details.",
    "- Summarize notable releases, migrations, and rollout concerns.",
}
_TEMPLATE_HUB_HEADINGS = {
    "## Current Shape", "## Current Priorities", "## Current Investigations",
    "## Shipped Changes", "## Linked Context",
}
# Only links to the notes the seed itself wrote: a curated link list is content.
_SEED_LINK_NAMES = {name.casefold() for name in (
    *_TEMPLATE_HUB_NAMES, "MOC", "Run Log", "Decisions", "Open Questions", "Current Memory")}
_WIKILINK_RE = re.compile(r"!?\[\[([^\]|#^]+)(?:[#^][^\]|]*)?(?:\|[^\]]*)?\]\]")


def _link_target(raw: str) -> str:
    target = raw.strip().casefold()
    return target[:-3] if target.endswith(".md") else target


def is_template_hub(text: str) -> bool:
    """True when a hub note holds nothing but the lines its seed template wrote."""
    _, body = _frontmatter_body(text)
    for line in body.splitlines():
        line = line.strip()
        if not line or line in _TEMPLATE_HUB_PLACEHOLDERS or line in _TEMPLATE_HUB_HEADINGS:
            continue
        if line.startswith("# ") and line[2:].strip() in _TEMPLATE_HUB_NAMES:
            continue
        if line.startswith(("Parent note: [[", "MOC: [[")) and line.endswith("]]") and line.count("[[") == 1:
            continue
        links = _WIKILINK_RE.fullmatch(line[2:]) if line.startswith("- ") else None
        if links and Path(_link_target(links.group(1))).name in _SEED_LINK_NAMES:
            continue
        return False
    return True


def _hub_link_line_re(stems: Sequence[str]) -> "re.Pattern[str]":
    """A list line holding nothing but a link to one of these hubs."""
    names = "|".join(re.escape(stem) for stem in stems)
    return re.compile(
        rf"^- \[\[(?:[^\]|]*/)?(?:{names})(?:\.md)?(?:\|[^\]]*)?\]\][ \t]*(?:\n|\Z)",
        re.MULTILINE | re.IGNORECASE)


def _read_note(path: Path) -> Optional[str]:
    """Text of a real note file, or None for symlinks and unreadable files."""
    if path.is_symlink() or not path.is_file():
        return None
    try:
        return path.read_text(encoding="utf-8", errors="surrogateescape")
    except OSError:
        return None


def _link_hits(target: str, folder: str, hub_key: str) -> bool:
    """Whether a link target written in `folder` can open the hub at `hub_key`.

    Keys are vault-relative, casefolded and without `.md`. Follows the same
    rules as _NoteIndex: a bare name matches any note of that name; a target
    with a folder matches the full path, the end of one, or a path relative to
    the linking note's folder.
    """
    key = _link_target(target)
    if "/" not in key:
        return key == hub_key.rsplit("/", 1)[-1]
    stripped = key.lstrip("/")
    if stripped == hub_key or hub_key.endswith("/" + stripped):
        return True
    return posixpath.normpath(posixpath.join(folder, key)) == hub_key


def prune_template_hubs(vault_path: Path, project_dirs: Sequence[Path], apply: bool) -> Tuple[List[Path], List[Path]]:
    """(template hubs, hubs kept) across the given projects.

    A hub is removed only when it holds nothing but its seed template and no
    note anywhere in the vault links to it, other than bare link lines in its
    own project. With apply, those link lines go too, so no link is left broken.
    """
    bare_line = _hub_link_line_re(_TEMPLATE_HUB_NAMES)
    project_root = vault_path / PROJECT_ROOT
    # Every link in the vault: (target, linking note's folder key, note, bare hub line, note's project).
    links: List[Tuple[str, str, Path, bool, Optional[Path]]] = []
    for note in _md_files(vault_path, deep=True):
        rel = note.relative_to(vault_path)
        if any(part.startswith(".") for part in rel.parts):
            continue
        text = _read_note(note)
        if text is None:
            continue
        folder = rel.parent.as_posix().casefold()
        folder = "" if folder == "." else folder
        same_project = None
        if note.is_relative_to(project_root) and len(note.relative_to(project_root).parts) > 1:
            same_project = project_root / note.relative_to(project_root).parts[0]
        for line in text.splitlines(keepends=True):
            is_bare = bool(bare_line.fullmatch(line) or bare_line.fullmatch(line + "\n"))
            for match in _WIKILINK_RE.finditer(line):
                links.append((match.group(1), folder, note, is_bare, same_project))
    removed: List[Path] = []
    kept: List[Path] = []
    for project_dir in project_dirs:
        gone: Dict[str, str] = {}
        for name in _TEMPLATE_HUB_NAMES:
            hub = project_dir / f"{name}.md"
            text = _read_note(hub)
            if text is None:
                continue
            rel = hub.relative_to(vault_path)
            hub_key = rel.with_suffix("").as_posix().casefold()
            # Bare link lines in this project are stripped along with the hub, so they do not keep it.
            linked = any(
                src != hub and not (is_bare and src_project == project_dir) and _link_hits(target, folder, hub_key)
                for target, folder, src, is_bare, src_project in links)
            if not linked and is_template_hub(text):
                removed.append(rel)
                gone[name] = hub_key
            else:
                kept.append(rel)
        if not apply or not gone:
            continue
        link_line = _hub_link_line_re(list(gone))
        gone_files = {f"{name}.md" for name in gone}
        for note in _md_files(project_dir, deep=True):
            text = _read_note(note)
            if text is None or note.name in gone_files:
                continue
            folder = note.relative_to(vault_path).parent.as_posix().casefold()

            def strip(match: "re.Match[str]") -> str:
                target = _WIKILINK_RE.search(match.group(0))
                # Only lines that open a hub being deleted; links to another project's hub stay.
                if target and any(_link_hits(target.group(1), folder, key) for key in gone.values()):
                    return ""
                return match.group(0)

            updated = link_line.sub(strip, text)
            if updated != text:
                note.write_text(updated, encoding="utf-8", newline="\n", errors="surrogateescape")
        for name in gone:
            (project_dir / f"{name}.md").unlink()
    return removed, kept


def cmd_prune_hubs(args: argparse.Namespace) -> None:
    vault_path = resolve_vault_or_exit(args.workspace)
    root = vault_path / PROJECT_ROOT
    if args.project:
        project_dirs = [vault_path / build_note_paths(args.project.strip()).project_dir]
        if not project_dirs[0].is_dir():
            raise SystemExit(f"Project memory not found: {project_dirs[0].relative_to(vault_path).as_posix()}")
    else:
        project_dirs = sorted(p for p in root.iterdir() if p.is_dir()) if root.is_dir() else []
    removed, kept = prune_template_hubs(vault_path, project_dirs, apply=args.apply)
    verb = "Removed" if args.apply else "Would remove"
    print(f"{verb} {len(removed)} template-only hub note(s) in {len(project_dirs)} project(s).")
    for path in removed[: args.limit]:
        print(f"- {path.as_posix()}")
    if len(removed) > args.limit:
        print(f"- ... and {len(removed) - args.limit} more")
    print(f"Kept {len(kept)} hub note(s) with written content or a link to them in a sentence:")
    for path in kept:
        print(f"- {path.as_posix()}")
    if not args.apply and removed:
        print("Nothing changed. Re-run with --apply to delete them and drop the links that point at them.")


def cmd_retitle_runs(args: argparse.Namespace) -> None:
    vault_path = resolve_vault_or_exit(args.workspace)
    root = vault_path / PROJECT_ROOT
    if args.project:
        project_dirs = [vault_path / build_note_paths(args.project.strip()).project_dir]
        if not project_dirs[0].is_dir():
            raise SystemExit(f"Project memory not found: {project_dirs[0].relative_to(vault_path).as_posix()}")
    else:
        project_dirs = sorted(p for p in root.iterdir() if p.is_dir()) if root.is_dir() else []
    run_dirs = [d / "Runs" for d in project_dirs]
    if args.include_archive:
        run_dirs += [d / "Archive" / "Runs" for d in project_dirs]
    cli = ObsidianCLI(vault_path=vault_path, dry_run=not args.apply)
    failures: List[str] = []
    renamed = retitle_wrapper_runs(cli, run_dirs, failures)
    verb = "Renamed" if args.apply else "Would rename"
    print(f"{verb} {len(renamed)} captured note(s) titled after a wrapper message.")
    for old, new, title in renamed[: args.limit]:
        print(f"- {old.stem} -> {title}")
    if len(renamed) > args.limit:
        print(f"- ... and {len(renamed) - args.limit} more")
    if not args.apply and renamed:
        print("Nothing changed. Re-run with --apply to rename them and re-point their links.")
    if failures:
        print(f"{len(failures)} write(s) failed; fix them by hand or restore from backup:", file=sys.stderr)
        for line in failures:
            print(f"- {line}", file=sys.stderr)
        raise SystemExit(1)


def cmd_init_project(args: argparse.Namespace) -> None:
    vault_path = resolve_vault_or_exit(args.workspace)
    cli = ObsidianCLI(vault_path=vault_path, dry_run=args.dry_run)
    project = args.project.strip()
    bootstrap_project(cli, project)
    if args.with_stub:
        stub = argparse.Namespace(
            project=project,
            title="Initial memory bank setup",
            prompt="Initialize project knowledge base from blank state.",
            summary="Created seed notes and projects index entry.",
            actions="Bootstrapped project structure and linked anchor notes.",
            decisions="Adopt per-project folder under Project Memory.",
            questions="Define topic-specific notes next.",
            tags="setup,memory-bank",
            workspace=args.workspace,
            dry_run=args.dry_run,
            related=None,
            no_auto_relate=True,  # init stub has no history to relate to
            auto_relate_query=None,
            auto_relate_limit=5,
        )
        cmd_record_run(stub)


def cmd_doctor(args: argparse.Namespace) -> None:
    workspace = Path(args.workspace).expanduser() if args.workspace else Path.cwd()
    print(f"Workspace: {workspace.resolve()}")
    store = ConfigStore()
    mapped = store.resolve_vault(workspace)
    audit_every = store.get_audit_every_runs()
    if mapped:
        print(f"Mapped vault: {mapped}")
    else:
        print("Mapped vault: <none>")
    print(f"Auto-audit frequency: every {audit_every} run(s)")
    cli_path = shutil.which("obsidian-cli") or shutil.which("obsidian")
    if cli_path:
        print(f"PATH CLI executable: {cli_path} (optional; file-backed mode is available)")
    else:
        print("PATH CLI executable: not found (OK; file-backed mode is available)")
    bundled_cli = Path("/Applications/Obsidian.app/Contents/MacOS/obsidian-cli")
    if bundled_cli.is_file():
        version = "unknown"
        info_plist = bundled_cli.parents[1] / "Info.plist"
        try:
            with info_plist.open("rb") as handle:
                version = str(plistlib.load(handle).get("CFBundleShortVersionString", "unknown"))
        except (OSError, plistlib.InvalidFileException):
            pass
        print(f"Obsidian desktop: {version}")
        print(f"Bundled Obsidian CLI executable: {bundled_cli}")
        if cli_path and Path(cli_path).resolve() != bundled_cli.resolve():
            print("CLI distinction: PATH resolves to a separate executable, not the bundled desktop CLI.")
    if not mapped:
        print("Vault mapping: MISSING (run set-vault)")
        return
    vault_path = Path(mapped).expanduser()
    ensure_vault_ready(vault_path)
    if os_access(vault_path):
        print("Vault path access: OK")
    else:
        print("Vault path access: NOT WRITABLE")


def os_access(path: Path) -> bool:
    try:
        test_dir = path / PROJECT_ROOT
        test_dir.mkdir(parents=True, exist_ok=True)
        return True
    except OSError:
        return False


def cmd_set_audit_frequency(args: argparse.Namespace) -> None:
    store = ConfigStore()
    store.set_audit_every_runs(args.runs)
    print(f"Saved auto-audit frequency: every {max(0, args.runs)} run(s).")


def cmd_set_search_ranker(args: argparse.Namespace) -> None:
    ConfigStore().set_search_ranker(args.ranker)
    print(f"Saved local search ranker preference: {args.ranker}")


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Obsidian project memory bank helper")
    subparsers = parser.add_subparsers(dest="command", required=True)

    parser_set = subparsers.add_parser("set-vault", help="Save vault path for workspace")
    parser_set.add_argument("--vault-path", required=True, help="Absolute path to vault")
    parser_set.add_argument("--workspace", help="Workspace path to bind vault to")
    parser_set.set_defaults(func=cmd_set_vault)

    parser_show = subparsers.add_parser("show-vault", help="Show resolved vault path")
    parser_show.add_argument("--workspace", help="Workspace path override")
    parser_show.set_defaults(func=cmd_show_vault)

    parser_projects = subparsers.add_parser(
        "list-projects",
        help="List existing project memory folders in the resolved vault",
    )
    parser_projects.add_argument("--workspace", help="Workspace path override")
    parser_projects.set_defaults(func=cmd_list_projects)

    parser_bootstrap = subparsers.add_parser("bootstrap", help="Create seed project notes")
    parser_bootstrap.add_argument("--project", required=True, help="Project display name")
    parser_bootstrap.add_argument("--workspace", help="Workspace path override")
    parser_bootstrap.add_argument("--dry-run", action="store_true", help="Print commands only")
    parser_bootstrap.set_defaults(func=cmd_bootstrap)

    parser_init = subparsers.add_parser(
        "init-project",
        help="Initialize project folders, seed notes, and optional first run stub",
    )
    parser_init.add_argument("--project", required=True, help="Project display name")
    parser_init.add_argument("--workspace", help="Workspace path override")
    parser_init.add_argument("--with-stub", action="store_true", help="Create starter run note")
    parser_init.add_argument("--dry-run", action="store_true", help="Print commands only")
    parser_init.set_defaults(func=cmd_init_project)

    parser_run = subparsers.add_parser("record-run", help="Create a run note and append indexes")
    parser_run.add_argument("--project", required=True, help="Project display name")
    parser_run.add_argument("--title", required=True, help="Run note title")
    parser_run.add_argument("--prompt", required=True, help="Prompt summary")
    parser_run.add_argument("--summary", required=True, help="Run summary")
    parser_run.add_argument("--actions", required=True, help="Actions taken")
    parser_run.add_argument("--decisions", help="Decision summary")
    parser_run.add_argument("--questions", help="Open questions summary")
    parser_run.add_argument("--tags", default="", help="Comma-separated tags")
    parser_run.add_argument(
        "--session",
        help="Id of the agent session writing the note (default: $OBMEM_SESSION_ID or "
             "$CLAUDE_CODE_SESSION_ID). Prompt search skips notes from the asking session.",
    )
    parser_run.add_argument(
        "--related",
        help=(
            "Comma-separated list of neighbor notes to link bidirectionally. "
            "Accepts file stems, short names, or vault-relative paths. "
            "Combines with --auto-relate unless --no-auto-relate is passed."
        ),
    )
    parser_run.add_argument(
        "--no-merge",
        action="store_true",
        help="Always write a new run note. By default a save made while the work "
             "is still in progress, or one nearly the same as a save from the last "
             "3 hours, is added to that earlier note as an update.",
    )
    parser_run.add_argument(
        "--no-auto-relate",
        action="store_true",
        help="Disable automatic neighbor discovery; only --related links are woven.",
    )
    parser_run.add_argument(
        "--auto-relate-query",
        help="Override the search query used for automatic neighbor discovery "
             "(defaults to title + tags).",
    )
    parser_run.add_argument(
        "--auto-relate-limit",
        type=int,
        default=5,
        help="Maximum number of bidirectional neighbor links to create (default: 5).",
    )
    parser_run.add_argument("--workspace", help="Workspace path override")
    parser_run.add_argument("--dry-run", action="store_true", help="Print commands only")
    parser_run.set_defaults(func=cmd_record_run)

    parser_link = subparsers.add_parser(
        "link-notes",
        help="Create bidirectional ## Related links between existing notes",
    )
    parser_link.add_argument("--project", required=True, help="Project display name")
    parser_link.add_argument(
        "--from",
        dest="source",
        required=True,
        help="Source note (file stem, short name, or vault-relative path)",
    )
    parser_link.add_argument(
        "--to",
        dest="target",
        required=True,
        help="Target note(s) — comma-separated, same reference forms as --from",
    )
    parser_link.add_argument(
        "--reason",
        help="Optional short description appended to each '## Related' entry",
    )
    parser_link.add_argument("--workspace", help="Workspace path override")
    parser_link.add_argument("--dry-run", action="store_true", help="Print planned edits only")
    parser_link.set_defaults(func=cmd_link_notes)

    parser_unlink = subparsers.add_parser(
        "unlink-notes",
        help="Remove bidirectional ## Related links between existing notes",
    )
    parser_unlink.add_argument("--project", required=True, help="Project display name")
    parser_unlink.add_argument(
        "--from",
        dest="source",
        required=True,
        help="Source note (file stem, short name, or vault-relative path)",
    )
    parser_unlink.add_argument(
        "--to",
        dest="target",
        required=True,
        help="Target note(s) — comma-separated, same reference forms as --from",
    )
    parser_unlink.add_argument("--workspace", help="Workspace path override")
    parser_unlink.add_argument("--dry-run", action="store_true", help="Print planned edits only")
    parser_unlink.set_defaults(func=cmd_unlink_notes)

    parser_search = subparsers.add_parser("search", help="Search project memory")
    search_scope = parser_search.add_mutually_exclusive_group(required=True)
    search_scope.add_argument("--project", help="Project display name")
    search_scope.add_argument("--all-projects", action="store_true",
                              help="Search every project's memory instead of one")
    parser_search.add_argument("--query", required=True, help="Search query")
    parser_search.add_argument(
        "--intent",
        help="Fuller request text for Jev to judge relevance against (default: --query). Not used for local search.",
    )
    parser_search.add_argument(
        "--min-jev", type=_probability, metavar="P",
        help="When Jev ranks, hide notes whose relevance is below P (0-1); prints a no-match line if none pass.",
    )
    parser_search.add_argument("--limit", type=_positive_int, default=3, help="Maximum hits (default: 3; use 25 for broader discovery)")
    parser_search.add_argument(
        "--ranker", choices=("local", "auto", "jev"),
        help="Override private preference (default: local). auto uses Jev with TYPESAFE_API_KEY",
    )
    parser_search.add_argument(
        "--include-archive",
        action="store_true",
        help="Also search archived evidence notes under Archive/.",
    )
    parser_search.add_argument("--workspace", help="Workspace path override")
    parser_search.add_argument("--dry-run", action="store_true", help="Print commands only")
    parser_search.set_defaults(func=cmd_search)

    parser_ask = subparsers.add_parser(
        "ask", help="Follow-up recall: search, read matching lines, and say found/weak/nothing",
    )
    ask_scope = parser_ask.add_mutually_exclusive_group(required=True)
    ask_scope.add_argument("--project", help="Project display name")
    ask_scope.add_argument("--all-projects", action="store_true", help="Ask every project's memory")
    parser_ask.add_argument("--question", required=True,
                            help="The specific open question, as a sentence (Jev judges notes against it)")
    parser_ask.add_argument("--query", help="Search words to use instead of those taken from --question")
    parser_ask.add_argument("--exclude", action="append", metavar="PATH",
                            help="Note already read (path or stem); repeat for several")
    parser_ask.add_argument("--notes", type=_positive_int, default=2, help="Notes to read (default: 2)")
    parser_ask.add_argument("--max-chars", type=_positive_int, default=2000,
                            help="Characters per note excerpt (default: 2000)")
    parser_ask.add_argument("--ranker", choices=("local", "auto", "jev"), help="Override the saved ranker")
    parser_ask.add_argument("--include-archive", action="store_true", help="Also search archived evidence")
    parser_ask.add_argument("--workspace", help="Workspace path override")
    parser_ask.add_argument("--dry-run", action="store_true", help="Print commands only")
    parser_ask.set_defaults(func=cmd_ask)

    parser_search_ranker = subparsers.add_parser(
        "set-search-ranker", help="Save a private search ranking preference (default: local)",
    )
    parser_search_ranker.add_argument("--ranker", choices=("local", "auto", "jev"), required=True)
    parser_search_ranker.set_defaults(func=cmd_set_search_ranker)

    parser_compact = subparsers.add_parser(
        "compact-project",
        help="Distill raw run notes into Current Memory, topic notes, and archived evidence",
    )
    parser_compact.add_argument("--project", required=True, help="Project display name")
    parser_compact.add_argument(
        "--max-runs",
        type=int,
        default=0,
        help="Maximum new active run notes to compact; archived history remains in the distilled result",
    )
    parser_compact.add_argument(
        "--no-archive",
        action="store_true",
        help="Write distilled notes but leave raw runs in Runs/",
    )
    parser_compact.add_argument(
        "--include-archive",
        action="store_true",
        help="Re-distill archived evidence even when there are no new active runs",
    )
    parser_compact.add_argument("--workspace", help="Workspace path override")
    parser_compact.add_argument("--dry-run", action="store_true", help="Print planned edits only")
    parser_compact.set_defaults(func=cmd_compact_project)

    parser_read = subparsers.add_parser("read-note", help="Read one note by path")
    parser_read.add_argument("--path", required=True, help="Path relative to vault root")
    parser_read.add_argument("--max-chars", type=_positive_int, default=6000, help="Maximum note characters (default: 6000)")
    read_position = parser_read.add_mutually_exclusive_group()
    read_position.add_argument("--offset", type=_nonnegative_int, default=0, help="Start at this character offset")
    read_position.add_argument("--query", help="Center excerpt near the line matching most query terms")
    parser_read.add_argument("--full", action="store_true", help="Read the complete note without truncation")
    parser_read.add_argument("--workspace", help="Workspace path override")
    parser_read.add_argument("--dry-run", action="store_true", help="Print commands only")
    parser_read.set_defaults(func=cmd_read_note)

    parser_audit = subparsers.add_parser("audit", help="Audit project graph integrity")
    parser_audit.add_argument("--project", required=True, help="Project display name")
    parser_audit.add_argument("--workspace", help="Workspace path override")
    parser_audit.add_argument("--dry-run", action="store_true", help="Print commands only")
    parser_audit.set_defaults(func=cmd_audit)

    parser_prune_hubs = subparsers.add_parser(
        "prune-hubs",
        help="List (or with --apply delete) Architecture/Roadmap/Debugging/Release hubs that hold only their template",
    )
    parser_prune_hubs.add_argument("--project", help="One project (default: every project)")
    parser_prune_hubs.add_argument("--workspace", help="Workspace path override")
    parser_prune_hubs.add_argument("--apply", action="store_true", help="Delete them; without it nothing changes")
    parser_prune_hubs.add_argument("--limit", type=int, default=20, help="Paths to list")
    parser_prune_hubs.set_defaults(func=cmd_prune_hubs)
    parser_retitle = subparsers.add_parser(
        "retitle-runs",
        help="Retitle captured notes named after a wrapper message (\"Message from X: ...\") after their reply",
    )
    parser_retitle.add_argument("--project", help="One project (default: every project)")
    parser_retitle.add_argument("--workspace", help="Workspace path override")
    parser_retitle.add_argument("--include-archive", action="store_true", help="Also archived runs")
    parser_retitle.add_argument("--apply", action="store_true", help="Rename them; without it nothing changes")
    parser_retitle.add_argument("--limit", type=int, default=20, help="Renames to list")
    parser_retitle.set_defaults(func=cmd_retitle_runs)

    parser_doctor = subparsers.add_parser("doctor", help="Validate CLI/vault readiness")
    parser_doctor.add_argument("--workspace", help="Workspace path override")
    parser_doctor.set_defaults(func=cmd_doctor)

    parser_audit_frequency = subparsers.add_parser(
        "set-audit-frequency",
        help="Set automatic audit cadence for record-run (0 disables auto-audit)",
    )
    parser_audit_frequency.add_argument(
        "--runs",
        required=True,
        type=int,
        help="Run interval for automatic audit (e.g., 5 means every 5 runs)",
    )
    parser_audit_frequency.set_defaults(func=cmd_set_audit_frequency)

    return parser


def main() -> None:
    for stream in (sys.stdout, sys.stderr):  # notes are UTF-8; a Windows pipe is not
        if isinstance(stream, io.TextIOWrapper):
            stream.reconfigure(encoding="utf-8", errors="replace")
    parser = build_parser()
    args = parser.parse_args()
    try:
        args.func(args)
    except FileNotFoundError as exc:
        if exc.filename == "obsidian":
            raise SystemExit(
                "Could not find 'obsidian' CLI in PATH. Enable/register Obsidian CLI first."
            ) from exc
        raise
    except RuntimeError as exc:
        raise SystemExit(str(exc)) from exc


if __name__ == "__main__":
    main()
