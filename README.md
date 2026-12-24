# Obsidian CLI Memory Bank

![Obsidian CLI Memory Bank header](assets/obmem-header.png)

[![Tests](https://github.com/georgeantonopoulos/obsidian-cli-memory-bank-skill/actions/workflows/tests.yml/badge.svg)](https://github.com/georgeantonopoulos/obsidian-cli-memory-bank-skill/actions/workflows/tests.yml)
[![Python](https://img.shields.io/badge/python-3.10%2B-3776AB?logo=python&logoColor=white)](https://www.python.org/)
[![Obsidian](https://img.shields.io/badge/Obsidian-memory%20bank-7C3AED?logo=obsidian&logoColor=white)](https://obsidian.md/)
[![Agent ready](https://img.shields.io/badge/AI%20agents-Codex%20%7C%20Claude%20Code%20%7C%20Cursor%20%7C%20Antigravity-111827)](#runtime-integrations)

A portable skill that gives AI coding agents persistent, structured memory inside Obsidian. Works across runtimes — Claude Code, Codex, Cursor, Antigravity, or anything that can shell out to a CLI.

Each project gets its own interlinked note graph: a home page, a map of content, a decision log, a run log, and timestamped session notes — all wired together with wikilinks so Obsidian's backlink graph becomes a navigable project history.

**Use it when you want agents to remember the work, not just the chat window.**

## Why People Use It

- **Persistent project memory for AI coding agents** — Keep decisions, gotchas, commands, fixes, and open questions in a local Markdown vault.
- **Obsidian-native knowledge graph** — Notes are real `.md` files with wikilinks, backlinks, and MOCs instead of a hidden database.
- **Automatic memory compaction** — Turn hundreds of noisy run notes into a small active memory surface while archiving raw evidence.
- **Local-first and portable** — Works with Codex, Claude Code, Cursor, Antigravity, shell scripts, cron jobs, or any tool that can call `obmem`.
- **Search without the sludge** — Default search reads distilled active memory first and skips archived evidence unless you opt in.

## Good For

AI agent memory, Obsidian automation, local knowledge management, coding assistant context, Claude Code hooks, Codex hooks, Cursor webhook memory, project decision logs, Markdown knowledge graphs, developer notes, and long-running software projects.

## What It Does

- **Vault mapping** — Associates a workspace directory with an Obsidian vault path. Ask once, persist forever.
- **Project scaffolding** — Creates `Project Memory/<project>/` with Home, MOC, Run Log, Decisions, and Open Questions notes, pre-linked to each other.
- **Run logging** — Records each agent session as a structured note: what was asked, what changed, why, and what's still open.
- **Memory compaction** — Distills noisy `Runs/` history into `Current Memory`, topic notes, and archived evidence notes without deleting raw sources.
- **Context retrieval** — Searches the vault before answering so prior decisions and context surface automatically.
- **Recall from other projects** (Claude Code and Antigravity hooks) — When the best match for your prompt belongs to another project, that one note is added too.
- **Recent work by date** (Claude Code and Antigravity hooks) — Ask "what did we work on lately?" to get the newest sessions across all projects, listed by date.
- **One note per session per day for compactions** (Claude Code hooks) — Each later compaction replaces the summary in the same note, so a long session doesn't fill the vault with near-copies.
- **Clicked answers saved as decisions** (Claude Code and Antigravity hooks, optional) — Some tools send the button you clicked to the agent as a prompt. Add a pattern for that wording to `~/.config/obmem/answer-prompts.txt`, and each question and answer is saved to the decision log. [Setup](claude-code/INSTALL.md#what-the-hooks-do).
- **Graph hygiene** — Audits for unresolved links, active-memory orphan notes, dead ends, and backlink coverage; cold `Archive/` evidence is excluded from orphan counts.

## How It Helps Discovery

Most agent memory systems either disappear inside a product database or dump every turn into a pile of logs. This project takes a different path: every memory is a normal Obsidian note, compacted into a small active graph, linked with meaningful wikilinks, and searchable from the CLI.

That makes it useful for:

- agents that need project context before editing code;
- teams that want durable decisions without another SaaS account;
- developers who already live in Obsidian;
- experiments with retrieval, compaction, and graph-shaped memory.

## Install

```bash
# Install the CLI (isolated via pipx)
brew install pipx && pipx ensurepath
pipx install git+https://github.com/georgeantonopoulos/obsidian-cli-memory-bank-skill.git

# Verify
obmem doctor
```

On Windows, install [Git](https://git-scm.com/) and Python first, then run this in PowerShell:

```powershell
py -m pip install --user pipx
py -m pipx ensurepath
py -m pipx install git+https://github.com/georgeantonopoulos/obsidian-cli-memory-bank-skill.git
```

Open a new terminal so `obmem` is found, and check it with `obmem doctor`. For the Claude Code hooks on Windows, see [`claude-code/INSTALL.md`](claude-code/INSTALL.md#windows).

**Requirements**: macOS, Linux or Windows, Python 3.10+ and write access to the vault folder. `obmem` uses file-backed vault
operations for create, append, read, search, and audit, so Obsidian desktop does not need to be
running. If `obsidian-cli` is installed, `doctor` reports it as an optional helper, but the memory
bank does not depend on the app IPC bridge.

## Quick Start

```bash
# 1. Map your workspace to a vault
obmem set-vault --vault-path "/path/to/your/obsidian/vault"

# 2. Reuse an existing project identity when possible
obmem list-projects

# 3. Bootstrap a new project only when needed
obmem init-project --project "My Project" --with-stub

# 4. Record a session
obmem record-run \
  --project "My Project" \
  --title "Implement queue retry" \
  --summary "Added retry model and queue wiring." \
  --prompt "User asked for per-item retry in export queue." \
  --actions "Updated queue item state, manager logic, and UI actions." \
  --decisions "Retry count defaults to 2 for safety." \
  --tags "queue,retry"
# A progress save ("not yet committed", "still running") or a near-copy of a save from
# the last 3 hours is added to that earlier note as an "## Update" section instead of
# a new note. Pass --no-merge to force a separate note.

# 5. Search for prior context
obmem search --project "My Project" --query "retry queue"

# 6. Audit graph health for this project only
obmem audit --project "My Project"

# 7. Preview compaction before moving or pruning notes
obmem compact-project --project "My Project" --max-runs 25 --dry-run
```

### Optional Jev ranking

Search is local by default, even when `TYPESAFE_API_KEY` is set. Each user can
opt in to Jev with their own TypeSafe API key. Jev receives the query, note titles,
and up to 1,200 source characters from each of the 10 best local matches (or as
many as `--limit` asks for, up to 30), then ranks that shortlist before the CLI
shows the best three. Archived notes stay
excluded unless you pass `--include-archive`.

```bash
# Enter your own key privately for this shell session (input is hidden).
export TYPESAFE_API_KEY="$(python3 -c 'import getpass; print(getpass.getpass("TypeSafe API key: "))')"

# Enable Jev for one search, or save your private preference for future searches.
obmem search --project "My Project" --query "retry queue" --ranker jev
obmem set-search-ranker --ranker auto
obmem search --project "My Project" --query "retry queue"

# Give Jev the full question to judge against; keywords still drive local search.
obmem search --project "My Project" --query "retry queue" --intent "Why did we cap retries at 3?"

# Switch back to local search at any time.
obmem set-search-ranker --ranker local
```

Jev scores each note with one Noul question whose criteria separate a concrete
decision, fix, or fact from mere keyword overlap. It separates notes best when
`--intent` is a specific question; broad keyword-only queries give flat scores.
The same request asks one Choice question for the single best note; when Jev is
confident (0.5 or higher) that note leads and is marked `best`.

```bash
# Hide notes Jev judges irrelevant; prints "none cleared the Jev threshold" if nothing passes.
obmem search --project "My Project" --query "retry queue" --intent "Why did we cap retries at 3?" --min-jev 0.3
```

Unrelated questions typically score below 0.05 and related ones above 0.5.

The saved ranking preference lives in the CLI's private, Git-ignored state file;
the API key stays in your environment or your own secret manager. Never put a
key in the repository, a committed `.env` file, or a command argument. `auto`
uses local ranking if the key is absent or Jev fails. `--ranker jev` requires
a working key and reports API failures. `--ranker local` overrides a saved
preference for one search. Jev ranking supports `--limit` up to 30; larger
discovery searches stay local.

## Runtime Integrations

The skill works anywhere an agent can run shell commands. For runtimes with lifecycle hooks, adapter scripts automate the memory operations at the right moments:

| Lifecycle Point | What Happens | Claude Code | Antigravity | Codex |
|----------------|-------------|-------------|-------------|-------|
| Session start | Health-check vault connectivity | `SessionStart` | `SessionStart` | — |
| Before response | Search vault for relevant context | `UserPromptSubmit` | `PreInvocation` | — |
| After response | Log a structured run note | `Stop` | `Stop` | `agent-turn-complete` |
| Before compaction | Mark the session as compacted | `PreCompact` | — | — |
| After compaction | Save the compaction summary (one run note per session per day) | `SessionStart` (`compact`) | — | — |
| After memory write | Mirror `MEMORY.md` to vault | `PostToolUse` | — | — |

### Claude Code

Full integration with 5 lifecycle hooks. See [`claude-code/INSTALL.md`](claude-code/INSTALL.md) for setup.

```bash
# 1. Install CLI (if not done above)
pipx install git+https://github.com/georgeantonopoulos/obsidian-cli-memory-bank-skill.git

# 2. Install the skill
mkdir -p ~/.claude/skills/obsidian-cli-memory-bank
cp claude-code/SKILL.md ~/.claude/skills/obsidian-cli-memory-bank/SKILL.md

# 3. Install hooks
cp claude-code/hooks/*.py ~/.claude/hooks/
chmod +x ~/.claude/hooks/obsidian_*.py

# 4. Add hook entries to ~/.claude/settings.json (see INSTALL.md for JSON)
```

**Hooks provided:**

| Script | Event | Purpose |
|--------|-------|---------|
| `obsidian_sessionstart_hook.py` | `SessionStart` | Validates vault health once per session |
| `obsidian_preprompt_hook.py` | `UserPromptSubmit` | Searches Obsidian before each response |
| `obsidian_poststop_hook.py` | `Stop` | Logs a run note after each agent stop |
| `obsidian_precompact_hook.py` | `PreCompact` | Marks the session as compacted, so earlier own notes can be recalled again |
| `obsidian_memory_sync_hook.py` | `PostToolUse` | Mirrors `MEMORY.md` writes to vault |

All hooks silently no-op when no vault is mapped for the current workspace.

**Tuning the prompt search (optional).** The search picks a few keywords from each prompt. If your prompts often mention words that never help find a note (the names of people or agents you work with, a recurring sign-off), list them in `~/.config/obmem/query-ignore.txt`, one per line:

```text
# names: skipped only when written with a capital ("Rose", but not "rose gold")
Rose
# lowercase words: always skipped
standup
# re: patterns: matching text is removed before keywords are picked
re:\(sent from my phone\)
# skip: patterns: no search at all for a prompt that matches
skip:^\[Nightly report\]
```

No file means no extra words. Messages that come from tools or other sessions rather than from you (background task notices, messages from another Claude session, the summary that continues a compacted session) are never searched; add `skip:` lines for others your setup sends. Set `OBMEM_QUERY_IGNORE_FILE` to use another path.

**Skipping notes for files that are their own record (optional).** The Stop hook saves a note for every turn that edited files. If a turn only edits a file that is already a running record (a notebook, a scratch log), the note just copies it. List such files in `~/.config/obmem/capture-ignore.txt`, one glob per line:

```text
# a manager's running notebook
~/notes/notebook.md
```

A turn is skipped only when every file it edited matches. Set `OBMEM_CAPTURE_IGNORE_FILE` to use another path.

**Titling notes from tools that label their prompts (optional).** A note is normally titled from the prompt. When a turn starts with a wrapper rather than your own words (a message from another session, a background task notice, a continued-session summary), the Stop hook titles it from the first sentence of the reply instead. If your own tooling starts turns with a fixed label, list a regular expression for it in `~/.config/obmem/wrapper-prompts.txt`, one per line, matched at the start of the prompt:

```text
# prompts sent by a nightly job
\[Nightly\b[^\]]{0,60}\]
```

No file means only the built-in wrappers count. Invalid lines, and lines that would match any prompt (such as `.*`), are skipped. Set `OBMEM_WRAPPER_PROMPTS_FILE` to use another path.

**Updating.** `pipx upgrade obsidian-cli-memory-bank`, then copy all hook scripts again (`cp claude-code/hooks/*.py ~/.claude/hooks/`); they share `obsidian_hook_common.py`, so old and new copies must not be mixed. Symlinked hooks need nothing. See [`CHANGELOG.md`](CHANGELOG.md).

### Codex

```bash
# Install the skill
mkdir -p "$CODEX_HOME/skills"
cp -R ./ "$CODEX_HOME/skills/obsidian-cli-memory-bank"

# Install the notify hook (auto-logs each turn)
chmod +x scripts/install_codex_notify_hook.sh scripts/codex_notify_hook.py
./scripts/install_codex_notify_hook.sh
```

The installer is non-destructive — it won't overwrite unmanaged `notify = ...` settings in `~/.codex/config.toml`.

### Cursor

For Cursor background-agent webhooks:

```bash
python3 /path/to/obsidian-cli-memory-bank-skill/scripts/cursor_notify_hook.py \
  --skill-repo /path/to/obsidian-cli-memory-bank-skill
```

Supports webhook fields: `event`, `status`, `id`, `summary`, `source`, `target`, and optional transcript fields (`messages`/`conversation`).

**Optional security hardening:**
- Set `CURSOR_WEBHOOK_SECRET` for HMAC-SHA256 verification
- Pass signature via `CURSOR_WEBHOOK_SIGNATURE` or include `signature` in the payload

If your payload lacks a workspace path, set `CURSOR_WORKSPACE` or `CURSOR_PROJECT_DIR`.

### Antigravity

Full integration packaged as a native Antigravity plugin (`plugin.json` + `hooks.json` + `skills/obsidian-cli-memory-bank/SKILL.md`). See [`antigravity/INSTALL.md`](antigravity/INSTALL.md) for all installation options (global, self-contained copy, workspace `.agents/plugins/`, or skill-only).

```bash
# 1. Install CLI (if not done above)
pipx install git+https://github.com/georgeantonopoulos/obsidian-cli-memory-bank-skill.git

# 2. Install the Antigravity plugin (symlinks to ~/.gemini/config/plugins/obsidian-cli-memory-bank)
chmod +x antigravity/install.sh antigravity/hooks/run_hook.py
./antigravity/install.sh
```

Use `./antigravity/install.sh --copy` for a self-contained copy, or `--workspace /path/to/repo` for a project-scoped `.agents/plugins/` install.

**Hooks provided (`antigravity/hooks.json`):**

| Event | Purpose |
|-------|---------|
| `SessionStart` | Validates vault connectivity once per session and injects recall/capture guidance |
| `PreInvocation` | Searches Obsidian once per new user turn (deduplicated across tool-loop calls) and injects excerpts with an inline `Memory:` notice |
| `Stop` | Parses Antigravity's `transcript.jsonl` on normal completion and logs edited turns (`antigravity,auto-log`) without blocking stop |

All hooks silently no-op when no vault is mapped for the current workspace and honor the same optional config files (`query-ignore.txt`, `capture-ignore.txt`, `wrapper-prompts.txt`, `answer-prompts.txt`) and env vars (`OBMEM_HOOKS`, `OBMEM_STOP_LOG`, `OBMEM_JEV_MIN`) as Claude Code.

Direct CLI calls work without hooks, and the legacy custom JSON runner adapter (`scripts/antigravity_notify_hook.py`) remains available for backward compatibility.

### Other Runtimes

For any agent that can run shell commands:

1. Load `SKILL.md` into your agent's system prompt or project instructions.
2. Run `obmem` commands before/after tasks.
3. If the runtime exposes lifecycle events, adapt the hook scripts in `claude-code/hooks/` or `scripts/` — the pattern is always: parse the event payload, call `obmem` with the right arguments.

## Repository Structure

```
├── SKILL.md                          # Universal skill instructions (all runtimes)
├── antigravity/
│   ├── plugin.json                   # Native Antigravity plugin manifest
│   ├── hooks.json                    # Antigravity lifecycle hooks (SessionStart, PreInvocation, Stop)
│   ├── INSTALL.md                    # Antigravity setup guide
│   ├── install.sh                    # Global or workspace plugin installer
│   ├── hooks/run_hook.py             # Launcher dispatching to shared hook scripts
│   └── skills/obsidian-cli-memory-bank/
│       └── SKILL.md                  # Antigravity-aware skill
├── claude-code/
│   ├── SKILL.md                      # Claude Code-native skill (uses obmem CLI)
│   ├── INSTALL.md                    # Claude Code setup guide
│   └── hooks/                        # Shared lifecycle hook scripts (Claude Code + Antigravity)
├── scripts/
│   ├── obsidian_memory.py            # Core CLI (also available as obmem via pipx)
│   ├── hook_common.py                # Shared hook runtime helpers
│   ├── codex_notify_hook.py          # Codex adapter
│   ├── claude_notify_hook.py         # Claude Code adapter (package-based alternative)
│   ├── cursor_notify_hook.py         # Cursor webhook adapter
│   ├── antigravity_notify_hook.py    # Legacy Antigravity JSON runner adapter
│   ├── install_codex_notify_hook.sh  # Codex hook installer
│   └── tests/                        # Unit tests for all adapters and hooks
├── references/
│   └── obsidian-cli-patterns.md      # Obsidian CLI command reference
└── agents/
    └── openai.yaml                   # UI metadata for compatible systems
```

## CLI Reference

```bash
obmem show-vault                      # Display mapped vault for current workspace
obmem set-vault --vault-path "..."    # Map workspace to vault
obmem doctor                          # Health check (optional CLI, vault mapping, permissions)
obmem list-projects                   # List existing project memory folders
obmem bootstrap --project "Name"      # Create project note structure
obmem init-project --project "Name"   # Bootstrap + stub content in one step
obmem record-run --project "Name" ... # Log a session note
obmem compact-project --project "Name" # Distill Runs/ into Current Memory, Topics, and Archive/Runs
obmem compact-project --project "Name" --include-archive # Refresh distilled memory from archive when no new runs exist
obmem prune-hubs                       # List Architecture/Roadmap/Debugging/Release hubs still holding only their template
obmem prune-hubs --apply               # Delete those and drop the bare link lines that point at them
obmem search --project "Name" --query "x"  # Search active distilled memory by keyword
obmem search --project "Name" --query "x" --include-archive # Include archived evidence in search
obmem search --all-projects --query "x"   # Search every project's memory
obmem read-note --path "..."          # Read up to 6,000 source characters
obmem read-note --path "..." --query "retry queue" # Focus on matching evidence
obmem ask --project "Name" --question "Why cap retries at 3?" # Follow-up: read best unseen notes, say found/weak
obmem read-note --path "..." --offset 6000 # Continue a truncated note
obmem read-note --path "..." --full    # Explicit complete-note read
obmem audit --project "Name"          # Check graph hygiene inside one project
obmem set-audit-frequency --runs N    # Auto-audit every N runs (0 = off)
```

Use `--workspace "/path"` on any command to target a different workspace.

## Persistence

- Vault mappings persist in `state/vault_config.json` (git-ignored).
- Auto-audit triggers every 5 runs by default (configurable via `set-audit-frequency`).
- `compact-project` moves new source notes from `Runs/` to `Archive/Runs/`, marks them `status: "compacted"`, prunes noisy run links from the Run Log and MOC indexes, keeps every Decisions and Open Questions entry (its link moves to the archived run), and rebuilds `Current Memory.md` plus `Topics/*.md` from the new batch and prior archived history. Repeated `--max-runs` batches are cumulative instead of destructive.
- Active distilled notes drop transcript wrappers and instruction boilerplate and redact common private values. Raw archived evidence is not rewritten; use `--include-archive` to refresh distilled memory after filter improvements even when no new runs exist.
- Search skips `Archive/` by default and ranks compacted memory and topic notes ahead of raw run logs, so retrieval starts from distilled knowledge. Use `--include-archive` when you need archived evidence.
- Hook adapters are additive — the skill works fine without any hooks installed.
- Obsidian desktop, its official bundled CLI, a separately installed `obsidian-cli`, and `obmem` have independent update paths. Core `obmem` operations remain file-backed.
- Choose manual recording or hook recording for a task; using both creates duplicate memory.
- Sanitize prompts and summaries before persistence. Never record secrets, credentials, access links, or unnecessary personal data.

## Known Limits

- **Vaults on a network drive**: some network drives let two programs hold the same file lock. Two sessions that save to the same note at the same moment can then overwrite each other's change; saves one after the other are fine. If several sessions write to one vault at once, keep it on a local disk.
- **Not tested**: vaults on Windows file shares and on NFS.

## Star History

[![Star History Chart](https://api.star-history.com/svg?repos=georgeantonopoulos/obsidian-cli-memory-bank-skill&type=Date)](https://www.star-history.com/#georgeantonopoulos/obsidian-cli-memory-bank-skill&Date)

## Tests

```bash
python3 -m unittest discover -s scripts/tests -p 'test_*.py' -v
```

## Contributing

Issues and small pull requests are welcome, especially around:

- new runtime adapters and hook examples;
- better compaction rules for large vaults;
- safer graph hygiene checks;
- README examples from real but sanitized workflows;
- packaging and install improvements.

Please keep examples free of private vault paths, company names, transcripts, tokens, or personal notes.

## Security Notes

- The `state/` directory may contain vault paths; it is git-ignored.
- `.env*`, caches, and platform artifacts are git-ignored.
- Review command output before sharing logs publicly.

## Update / Uninstall

```bash
pipx upgrade obsidian-cli-memory-bank
pipx uninstall obsidian-cli-memory-bank
```

## License

MIT. See [`LICENSE`](LICENSE).

### Retrieval budgets

CLI search returns 3 ranked hits by default; use `--limit 10` (or another positive number) for broader discovery. Internal graph-link searches retain their existing 25-hit budget. `read-note` defaults to 6,000 source characters, with `--max-chars` to adjust the budget and explicit character offsets for continuation. `--query` selects a verbatim window near the line covering the most query terms; it may omit surrounding qualifications, so continue reading when needed. `--full` retains complete-note access. These limits reduce returned context; they do not avoid the local corpus scan or imply measured model-quota savings.
