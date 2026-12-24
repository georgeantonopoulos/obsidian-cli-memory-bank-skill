# Changelog

## Unreleased

- **Two saves with the same title in the same minute are both kept.** The
  second one was reported as recorded but never written, because its note had
  the same file name. This also holds for sessions saving at the same moment,
  which could also crash on the settings file while another save rewrote it.

- **Secrets are redacted before text is cut to length.** A key that crossed the
  cut in a reply or a compaction summary left its first half in the note.

- **Secrets in JSON are redacted.** `"password": "..."` was saved as it was,
  because of the quote after the name.

- **Text that starts with a dash no longer loses the note or the search.** The
  hooks passed it to `obmem` in a form that read as an option.

- **One compaction note per session per day.** Every compaction left its own
  run note, though each summary restates the session so far; in one busy vault
  that was 1,342 notes in a month from 164 session-days. A later compaction the
  same day now replaces the summary in the session's note and keeps the earlier
  titles as a list. Lists of recent work use the time of that last rewrite, and
  Run Log, MOC and Related entries describe the new summary.
  Compaction notes and ordinary notes no longer merge into
  each other. The list of recent requests saved when no summary is found never
  replaces a real summary; it goes below it, until the next summary covers it.
  `--no-merge` still forces a new note.

- **Notes from other projects have to be relevant, not just share words.** The
  prompt hook adds one note from another project when it ranks above this
  project's own. With Jev on, it now needs a relevance of 0.75, no more than 0.1
  below this project's best note. On 80 real prompts it added 10 such notes
  instead of 13, and on 39 questions about another project it still found 27 of
  the 28 right notes.

- **Vaults on network drives and exFAT disks work on macOS.** macOS keeps a
  hidden `._name.md` file beside each note there. They were counted as notes,
  and saving or compacting crashed when one was read. One limit stays: some
  network drives let two programs hold the same lock, so two saves to the same
  note at the same moment can still overwrite each other (see Known Limits in
  the README).

- **Windows works, and is tested on every change.** Notes were saved with
  Windows line endings, which later updates did not recognise: a session kept a
  note for every compaction, and replaced summaries kept old lines. Windows also
  refuses to replace a note that is open, so links to archived runs stayed old;
  such a note is now written in place. Simultaneous saves take a lock there too,
  and accents, arrows and other non-English text survive the command and hooks.
  Notes that already have Windows line endings are updated correctly everywhere.

- **An appended line lands before the note is unlocked.** It could be written
  just after, over the change of a session that was waiting.

- **A damaged settings file is reported, not a crash.** `obmem` names the file
  and leaves it as it is, also when it is empty or not UTF-8.

- **Compaction summaries without colons are read by section.** Claude Code now
  often writes `1. **Primary Request and Intent**` or `## 1. ...` with no colon,
  which the parser missed: the note then had no title and only the start of the
  raw text or a stray section. On 1,518 recent summaries, untitled ones went
  from 451 to 5 and ones with all five kept sections from 1,037 to 1,417.

- **Subagent reports are no longer searched.** Newer Claude Code versions wrap
  them in an `<agent-message>` tag, which the existing skip rule did not match,
  so their file names and line numbers were used as search words.

- **Stop notes store what was asked, not the wrapper.** A turn that began with
  a continued-session summary stored about 3,000 characters of that summary as
  its prompt; it now stores the last typed request. Other wrapper prompts are
  cut to 500 characters. A title no longer comes from an opening "The suite is
  running." when a later sentence says more. An optional `answer-prompts.txt`
  lets tools with approval buttons have the question and answer saved as a
  decision.

- **Hook messages to Claude use plain sentences.** The SessionStart and
  prompt hooks no longer say "MANDATORY" or "WARNING"; each instruction now
  states the step and its reason (load the skill because it holds the recall
  and record rules; record milestones because the Stop hook only captures
  turns that edited files). A failed vault health check now tells the user
  that memory may not work this session. Current models over-apply rules written as all-caps
  pressure. What the hooks ask for is unchanged.

- **The prompt hook no longer stalls a prompt for 20 s.** When the Jev request
  hung, the memory search waited out the hook's 20 s limit, so the prompt sat
  for 20 s and got no memory. urlopen's timeout covers each socket wait, not
  the request, so the Jev request now runs under a wall-clock limit
  (`OBMEM_JEV_TIMEOUT`, default 10 s; the prompt hook passes 1.5 s) and falls
  back to local ranking, reusing the shortlist instead of searching the vault
  again. The hook also cuts a search off at 5 s, other obmem calls at 3 s, and
  gives up entirely after 8 s. With Jev made to hang, 10 prompts took 20.3 s
  each before and 2.6 s after, still with memory; with Jev answering normally,
  timing is unchanged.

- **Native Antigravity plugin and lifecycle hooks.** Added `antigravity/` (`plugin.json`, `hooks.json`, `skills/obsidian-cli-memory-bank/SKILL.md`, `install.sh`, and `INSTALL.md`) and extended the shared hook scripts (`claude-code/hooks/`) to understand Antigravity's camelCase payloads, `transcript.jsonl` format, and JSON hook contracts (`SessionStart`, `PreInvocation`, and `Stop`) without duplicating hook logic or changing Claude Code behavior. `PreInvocation` deduplicates per user turn so memory search runs once per prompt across tool-call loops and surfaces a one-line inline `Memory:` notice via `metadata.user_markdown`; `Stop` auto-captures edited turns (`antigravity,auto-log`) on `NO_TOOL_CALL` completion and always returns `{"decision": "allow"}`. Shared hooks also fall back to `~/.local/bin/obmem` and Homebrew paths when GUI runtimes launch with a minimal `PATH`.

- **`obmem ask`: follow-up questions to memory.** When the first recall leaves
  a specific question open, `obmem ask --project X --question "..."` searches,
  reads the two best notes not already read (`--exclude`) around their
  matching lines, and ends with a status: `found`, `weak`, `nothing`, or
  `unchecked` when Jev did not run. Index pages (MOC, Run Log, compactions)
  are read last. The skill now says to follow up at most twice, then ask the
  user one multiple-choice question at a time and record the answer as a
  decision. Checked on 60 questions about past decisions in a real vault
  (45 worded directly, 15 vaguely), with Jev on: `found` showed the expected
  decision line 38 of 40 times on direct questions; on vague questions it said
  `weak` for 10 of 15, prompting a second search. Without Jev, word overlap
  alone said "found" wrongly 6 of 16 times, so it reports `unchecked`.

- **`obmem ask` lists later decisions.** A note can match the question yet hold a
  decision a later run replaced, and the replacing note often shares none of the
  question's words. When `ask` reads a run note that may be the answer, it now lists
  the next decisions after it in the project's `Decisions.md`, plus later ones on
  the same subject within a week (5 at most), so the agent can check none replaces it.
- **Wrapper prompts of your own tools are configurable.** Prompts that start
  with a label your own tooling adds (for example `[Nightly: ...]`) can be
  listed in `~/.config/obmem/wrapper-prompts.txt` (or the path in
  `OBMEM_WRAPPER_PROMPTS_FILE`), one regular expression per line, matched at
  the start of the prompt. Notes from those turns are titled from the reply.
  The file is empty by default; built-in patterns cover only Claude Code's own
  wrappers.

- **Search matches other forms of a word.** `sourcing` now finds notes that
  say `source`, `testers` finds `tester`, `decided` finds `decide`. Plain words
  of four or more letters share a root (one plural or tense ending removed);
  short words, all-caps acronyms (`AI`, `PR`, `MIT`), numbers and identifiers
  still match exactly, and a root only matches at the start of a word. On the
  local recall set (local ranker, same vault, back to back): plain search finds
  the decision for 37 of 45 questions instead of 33; the prompt hook shows it
  for 38 instead of 35, and 7 of 15 vaguely worded questions instead of 5.

- **Auto-saved notes are named after what was done.** When a turn was started
  by a message from another session or a subagent, a background task notice,
  the summary that continues a compacted session, or a labelled prompt sent by
  a tool (patterns listed in `~/.config/obmem/wrapper-prompts.txt`), the Stop hook now titles the note with the first sentence
  of the reply instead of the wrapper's opening words ("This session is being
  continued...", "Message from X: [Subagent hand-back]..."). 211 of the 328
  auto-saved notes in the live vault were started that way. Typed prompts keep
  their own title, and a reply too short to say anything ("(quiet)") keeps the
  old one. `<system-reminder>` blocks are dropped from the saved prompt.

- **Compaction notes keep the real summary.** The PreCompact hook used to save
  a "Pre-compaction snapshot: <project>" note holding only the last five
  prompts, cut short; 136 of the 1,261 run notes in the live vault were these,
  all with the same title. The SessionStart hook now saves, after compaction,
  the summary Claude Code itself wrote: the request, errors and fixes, findings,
  pending work and current work (about 3,000 characters; the user's own
  messages and the concept and file lists are left out). The note is titled
  "Compaction: <what the session was doing>". The note is saved by a detached
  background process, so session start does not wait for it (0.2 s in a real
  run). Each compaction gets one note: PreCompact marks the session and claims
  the summary already on disk, so an earlier compaction's summary is never
  saved again, and a second start after the same compaction saves nothing. If
  no new summary appears within 20 seconds, the recent prompts are saved as
  before.

- **No more empty hub notes.** New projects no longer get Architecture,
  Roadmap, Debugging Notes and Release Notes: nothing ever wrote to them, and
  409 of the 424 in the live vault's 106 projects still held only the
  template. `obmem prune-hubs` lists the template-only ones and `--apply`
  deletes them and the bare link lines in Home, MOC and sibling hubs. A hub
  with writing in it, Related links, or a link to it in a sentence is kept. On
  a copy of the live vault: 409 files gone, 0 broken links before and after,
  and a second run finds nothing.

- **Fewer Jev calls.** The prompt hook no longer searches memory for messages
  that come from tools or other sessions instead of the user (background task
  notices, messages from another Claude session, the summary that continues a
  compacted session); `skip:<regex>` lines in the query-ignore file add more.
  Jev now judges the 10 best local matches of each search instead of up to
  30, so a prompt's two searches send 20 notes instead of 60.

- **Prompts can recall another project's decision.** The prompt hook also
  searches every project. When the top note of that search belongs to another
  project, that one note is added (labelled as from another project, shorter
  excerpt). Otherwise the output is unchanged. The two searches run side by
  side; with Jev ranking on, each prompt makes two Jev calls instead of one.

- **`obmem search --all-projects`** searches every project's memory instead of
  one. `search` now needs either `--project` or `--all-projects`.

- **Faster local search.** Notes that contain none of the keywords are skipped
  before scoring, and `Archive/` folders are no longer walked when archive is
  excluded. Results are unchanged.

- **Excerpts show the lines that match.** The prompt hook pastes in the top
  notes; for a note longer than the excerpt (a decision register, a topic), it
  now shows the note's title and the lines around the one that holds most of
  the search keywords, instead of only the opening. Excerpt size is unchanged.

- **Optional capture ignore list** (`~/.config/obmem/capture-ignore.txt`): a
  turn whose only edits are to listed files (for example a running notebook)
  no longer gets an automatic run note, since the file is already the record.

## 0.2.0

Claude Code hooks only; the `obmem` CLI and vault format are unchanged.

### Better recall

- **Prompts find the note that answers them.** Search results keep their
  ranked order; previously a raw run note that held the answer was pushed
  behind summary pages (MOC, Decisions) that only listed it in one line. Now
  only `MOC`, `Run Log`, `Compactions/` and `Archive/` go last.
- **Versions, prices and error codes are searched.** `2.4.1`, `$4.99`, `404`
  are kept as keywords and ranked first (before, `$4.99` became `99` and
  `2.4.1` was dropped). Up to five keywords are searched instead of four.
- **Relayed messages search their topic.** When Claude Code delivers a message
  from another session or a background-task notice, its wrapper and delivery
  words (SendMessage, notification, session) are no longer used as keywords.
  Typed prompts keep those words, since there they are usually the subject.
- **Optional ignore list** (`~/.config/obmem/query-ignore.txt`) for words that
  never help, such as names of people or agents you often mention.

### Cleaner automatic run notes

- **Each auto note matches the turn it came from.** A turn started by a
  background-task notice or a message from another session is now its own
  turn; before, its reply was filed under the previous typed prompt and that
  prompt's file edits were logged again. A notice that arrives mid-turn stays
  part of that turn.
- **No duplicates.** If the turn already ran `obmem record-run` successfully,
  no auto note is added, and each turn is logged at most once.
- Hooks never fail the session on an unexpected transcript line.

### Updating

- `pipx upgrade obsidian-cli-memory-bank` (or reinstall from git).
- Copied hooks: copy all six `claude-code/hooks/*.py` again. Symlinked hooks
  need nothing. No `settings.json` change and no vault migration.
- New state: `~/.cache/obmem/stop-hook-seen/` (one tiny file per session,
  pruned after 14 days; override with `OBMEM_STOP_STATE`).

## 0.1.0

- First release.
