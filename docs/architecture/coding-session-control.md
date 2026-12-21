# Coding-session control

How the parts that let a person steer what a coding agent reads are built. Each section
names the modules that implement one part, the files and statements it reads and writes,
and how it fails. The user-facing behaviour is in the feature pages each section links.

## One instruction source

A repository keeps its rules in one file and `loom instructions sync` copies them into the
files other coding agents read
([one source for every client](../features/integrations/agent-instructions.md#one-source-for-every-client)).
Everything runs on the client: no op, no table and no setting.

**Rules.** `sdk/python/loom/instruction_sync.py` holds them as pure functions over text.
`render` reads the source without Loom's setup block and without a block generated from
another file. `parse_sync` takes a file's generated block: one header line, whole and
alone on its line, with one end marker after it, and no other `<!-- loom-sync:` text. A
configured client's target that holds that text otherwise is malformed; any other file
only quotes it. `placed` writes the block in place, or at the end when the setup block or
a lesson line follows it (`order_ok`), and `without_span` removes one as the plugins'
`withoutBlock` removes the setup block. `double_load` gives the reason a client reads the
source without a copy, among them an import (`imports`: `@path` at the start of a line or
after a space, outside code and outside the file's own copy, whose import of a source that
names itself would remove the copy that holds it), and `target_drift` the drift of one
copy; `targets` runs both for every client. The header's hash (`digest`) is over the
rendered words, so a re-wrap is no drift, and over each line of a fenced code block, where
whitespace carries meaning, without trailing blanks, the indent the block's lines share
and the blank lines that end a fence left open, so a copy's blank line before its end
marker is not hashed.

**Command.** `sdk/python/loom/cli_instructions.py` reads every file before it writes one:
the source, `.loom/instructions.toml` and each client's target, refused when it is a
symbolic link, leaves the root, is not UTF-8 or is over 1 MiB. The target of a client it
does not write is skipped when it cannot be read. The files that decide a double load and
are never written, `.claude/CLAUDE.md` and `.gemini/settings.json` (`DECIDING`), are read
as their clients read them: through a symbolic link to a file inside the root
(`link_target`), and with U+FFFD for a byte that is not UTF-8. One that cannot be read
(a link that leaves the root, a second link, a linked folder, a file over 1 MiB) counts as
holding text (`UNREAD`), so the copy is written: a copy too many repeats the rules, a copy
too few loses them. A source in a `.git` folder is refused: a clone's config can hold
credentials. So is a source with a colon, which names a drive outside the root on Windows.
A refusal of any file writes nothing. A write goes through a temporary file renamed over
the target, with its mode kept, so a failure halfway leaves each file old or new. The
temporary file has a random name and is created only where nothing is (`O_EXCL`), so a
link committed under its name is refused, never followed.

**Lint.** `loom code lint-instructions` reads the same files at the clone's head
(`server/code/app/index/instructions_lint.py::_sync_drift`: the config, the source, the four
targets, and the two files that decide a double load through at most one link each, as
capped blob reads that skip a file the lint read already) and reports each copy's drift
with the rules' server copy, `server/code/domain/index/instruction_sync.py`, which holds
the SDK module's code byte for byte because the server does not import the SDK. A
symbolic link in the tree (`gitrepo.ls_tree_modes`) is no file to it, as to the command: a
file that decides a double load is read through a link whose blob names a regular file,
and the command refuses a link where it reads a file whole. The config, the source or a
configured target that is a link or lies in a linked folder is drift `link` on that file,
with the command's line (`link_refused`), and no other drift is reported. Where the config names
no client it renders no source, so only an orphaned block drifts. A generated block in an
instruction file that is no client's target is an orphan too, which the command does not
look for; a file the lint reads only through `--glob` holds no copy. A file over
`code_ingest_max_file_bytes` is reported as not linted, with no drift, and so is a source
over it that is none of the run's files. A configured copy of a source over the cap has no
drift other than a malformed block. Before it extracts references it empties the lines of
a generated block whose source the run read (`blanked`), so a copy does not repeat the
source's stale references.

**One format, four readers.** The plugins' setup (`lib/agent-instructions.mjs`) puts its
block above a generated block, so the copy stays below it: its `SYNC_LINE_RE` and
`generatedAt` take a block exactly where `parse_sync` does, and the setup block and lesson
marker patterns are the plugins' and the server's. `memory.instructions_plan`
(`server/memory/domain/instruction_lines.py`) reads a generated block's lines as stated
rules, but for its code fences and comment blocks, and edits none of them. Its learned
section ends at the header, and a new one goes above the copy wherever the copy sits, so a
rule it adds stays above the copy. A comment left open above the header ends there, as for
the client, so the new section goes above that comment.
`tests/unit/test_instruction_sync_parity.py` fails when the server copy, a shared pattern,
a removal or the plan's block markers differ.

**Limits.** A copy holds the source's lesson lines, so one lesson marker can sit in two
files of a commit; `memory.instructions_sync` records the marker at the first of those
paths in path order (`server/memory/app/instructions.py::_apply_markers`). A plan for the
target that holds a copy lists a copied line whose memory changed with `applied` false:
the change reaches the copy through the source's own plan and the next sync. A `CLAUDE.md`
above the repository is not read, so every machine gets the same result. An edit of the
source's prose that changes only whitespace leaves the copies current until an edit that
changes a word.

**Source entry points.**

- `sdk/python/loom/instruction_sync.py`: `render`, `parse_sync`, `placed`, `digest`,
  `double_load`, `target_drift`, `targets`, `parse_config` and `config_text`.
- `sdk/python/loom/cli_instructions.py`: `run`, `plan_files` and `read_target`.
- `sdk/python/loom/_files.py`: `write_atomic`.
- `server/code/domain/index/instruction_sync.py`, the server copy, and
  `server/code/app/index/instructions_lint.py` (`lint_repo`, `_sync_drift`).

**Invariants.**

- Text outside the generated block keeps its bytes, line endings and byte order mark.
- A run writes nothing when it refuses: every file is read and every plan is built
  before the first write.
- The command writes only the four targets and `.loom/instructions.toml`, never through a
  symbolic link or outside the root.
- The SDK module and the server copy hold the same code, and the command and the lint
  take a target's block, skip reasons and drift from the same `targets`.

## Off the record

The coding-agent plugins (`integrations/claude-code-plugin/`, and the Codex plugin that
runs the same scripts) let the person keep part of a session out of Loom. Everything here
runs on the client: the server sees only what a hook sends, and no op or tool changes a
session's controls.

A person types `loom: off-record` as the first line of a prompt, and the rest of the
session is kept out of Loom until `loom: on-record`. `loom: no-recall` answers one prompt
without recall, and `loom: save` hands the session's recent turns to Loom at once
([saving now](#saving-now)). The user-facing behaviour is in
[the Claude Code plugin page](../features/integrations/claude-code.md#off-the-record);
this section is how the plugin holds it.

### The session record

Each session has one record, `~/.loom/state/sessions/<first 12 hex of sha1(lowercased
session id)>.json`, written by `lib/durable-state.mjs`: a private temporary file renamed
over the record, so no reader sees half of one. It holds:

- `off` and `ever_off`, and `spans`: the off ranges `[start_ms, end_ms | null)`, at most
  50 (the two oldest merge, so the off range only widens);
- `closes`: for each span an `on-record` ended, the hash of the text typed after the
  switch, so that text, stamped by the host a moment before the end, is still sent;
- `inherited_before_ms`: history before this time was copied from another session and is
  never sent;
- `lineage` and `parent`: the session it continues;
- `no_recall`: the prompt a pending `loom: no-recall` covers;
- `carried`: `clear` when the session started off because the one it replaced with
  `/clear` was off;
- `client`: the client whose hook wrote the record first;
- `main_root`: the main checkout git named at the start that created the record
  ([the record's main root](#the-records-main-root));
- `work`: the workstream the session is bound to, or `null`
  ([workstreams](#workstreams)).

A record that cannot be read (no permission, a symlink, a hard link, torn JSON, a wrong
shape) reads as off and is never written. A record whose session never went off is
removed after 90 days untouched; one that ever went off is kept, so a later import of the
session's notes can skip what its spans cover.

When the record cannot be written, the switch writes an offhold file,
`$TMPDIR/loom-offhold-<12 hex>.hold.json`, whole through a temporary file and a rename. While it
exists the session reads off, whatever the record says, and its spans are merged in; one
whose spans cannot be read holds the whole session off. It lasts as long as the temp
directory, which the confirmation says. The stale-state sweep leaves it for 24 hours,
then removes it once the transcript it names is gone, and always after 90 days.

### Applying a switch

`lib/session-switches.mjs` parses the first line of a prompt (`parseSwitch`): the switch
words in any case and spacing, then any punctuation and the prompt's text
(`loom: off the record, fix it`), the skill form `/…:loom-switch <word>` or
`$loom-switch <word>`, and a near miss (`loom: offrecrd`, within two edits of a multi-word
form or one edit of `off`, `help` or `save`), which is refused rather than passed to the
model as text. A one-word form (`off`, `on`, `help`, `save`) with text after it on its line
is refused too, since the line may be ordinary text, and its refusal quotes the word alone
(`"off …"`); the refusal of `save …` says to type `loom: save` alone, or
`loom: save "<sentence>"`. `save` followed only by punctuation is the save form, and `save`
followed by a quoted text (`"` or `“` to `"` or `”`, the first quote to the last) of 1 to
2,000 code points is the verbatim form; an empty or longer quote is refused. Past
a whole-argument near miss, text after the first one to three words before any punctuation
refuses the line only when running it would keep or search what the person meant to hide: a
mistyped off-record form whose first word is `off` or one edit from it and that is no nearer
an on-record form, a no-recall one edit off whose first word is `no`, either of them also
typed as one word, or a one-edit typo of `off` (`loom: of-record keep this`,
`loom: offrecord keep this`). A refusal quotes the mistyped words, never the text after
them. Lines such as `loom: recall …`, `loom: now recall …`, `loom: ok record …`,
`loom: No, recall …`, `loom: onrecord …` or `loom: held …` stay text. No send keeps a
refused line, and the importer reads it the same way. A host cannot rewrite a prompt, so the
agent still sees a refused line wherever it is not blocked: always in Codex, which cannot
block a prompt, and in Claude Code when more lines follow. A `loom:` line that names no
switch passes through. Claude Code's launcher (`hooks/loom-record.mjs`), the Codex and
generic prompt hook (`hooks/loom-session-switch.mjs`) and Cline's prompt hook
(`integrations/cline/loom-cline.mjs`) call `applyPromptSwitch`, which writes the record and
returns one line for the person and one for the agent, or, for a switch that sends
something, an `action` the hook runs before it answers ([saving now](#saving-now)).
`applyPromptSwitch` stays synchronous and makes no request: `lib/session-switches.mjs` is
in the code hook's bundle through `lib/off-record-gate.mjs`, so it imports nothing that
sends. A switch that needs the server, `loom: help` in a session bound to a workstream
among them, is an action. An `off-record` that neither the
record nor an offhold file can hold leaves the session on, so the hooks of the prompt's
later events, such as its tool calls, would read it on: the prompt is not run. Claude Code
blocks it, and Codex tells the agent not to carry out the prompt and to reply with Loom's
line alone. Cline shows the model nothing its prompt hook answers, so its hook keeps the
answer for the next tool call: that call's context starts with it, or, for a prompt that
must not run, Cline cancels the call with the person's line, which ends the agent's turn.
Its hook keeps that answer in the temp directory, so an `off-record` kept nowhere because
that directory cannot be written is not held under Cline: the prompt runs and its tool
calls read the session on. Cline gives its prompt hook no way to stop the prompt, and with
`~/.loom/state` unwritable too the hold has nowhere else to be kept.

Codex runs its prompt hooks side by side, so a hook beside the switch writer may read the
record first. Every hook therefore reads the session through `offView`, which reads an
`off-record` prompt as off before its writer ran and any other prompt as stored: no hook
sends what an `off-record` prompt typed, and none treats an `on-record` as done before it
was written.

The agent learns the switches from the start: where the memory plane runs and the client
applies switches, the primer holds `SWITCHES_LINE`, which tells the agent to give a person
who asks it not to save or recall something the line to type. The `loom-memory` skill
says the same, but a model asked only not to save a secret answers without loading a
skill.

### What an off session sends

The one transport, `requestJson` in `lib/loom-client.mjs`, asks the send gate
(`lib/off-record-gate.mjs`) first. A hook arms the gate when it reads its payload: a job
the launcher stamped `loom_off_record`, or a session that reads off. The gate sets
`LOOM_GATE_OFF=1`, which the detached copies and flushers it starts inherit. While armed,
only the run ledger's mark leaves: a `run.begin` with goal `(off the record)`, an empty
`user_request` and `metadata.off_record`, and a `run.complete` with an empty
`final_response` and no recalled keys. Every other request answers as one that got no
response.

The hooks also return early while off, so the gate is a second wall, not the only one.
Claude Code's launcher runs only `OFF_RECORDERS` (the ledger at a prompt and at the
session's end, where capture and session memory also remove the session's local state)
and only the waited scripts that send nothing (`local`). A PreToolUse hook on the Loom
MCP tools (`hooks/loom-tool-hold.mjs`, wired by both plugins for a server with `loom` as a
word of its name: Codex runs it for an MCP tool and honours its deny) denies the agent's
own calls, and
`bin/loom-brief.mjs` refuses with exit code 3. Cline's PreToolUse hook runs it too, only
while the session is off, and cancels a denied call, which ends the agent's turn. Cline
shows a cancelled call's line to the person and never to the model, so that line starts
with the person's line of the prompt's switch when no earlier tool call carried it, and
the agent is told the session is off by the first tool call that goes on after a later
prompt. Codex runs that hook only once the person trusts it and the generic wiring has
none, so under both, and under Cline, whose hold stops the agent's work, every prompt of
an off session also tells the agent not to call the tools.

### What is never sent later

Every send of a session's turns, also in a session that never went off, passes the
filters `keptTurns` (journal and parsed turns) and `keptObjs` (raw transcript rows). They
drop a turn timed inside a span or before `inherited_before_ms`, a turn after an
`off-record` line that no span accounts for up to the next `on-record` line, every switch
line and skill echo, and a compaction summary written after the session first went off.
The prompt typed after any switch line but `off-record` stays, in a raw row as a copy that
holds only that text, unless an earlier line or a span holds it off; the span an
`on-record` closed, matched by its `closes` key, does not hold off that prompt's own text. A
line a span accounts for (one that covers it, or starts within two minutes after it) is off
as far as that span reaches: a bare `on-record` that ended it may leave no row. A
transcript prompt's switch is read from its text blocks, each without the blocks a client
writes to open it or in place of a prompt, the ones `loom ingest-transcript` strips too,
such as an
IDE's open file, a system reminder or a shell command's output (`promptText`), so neither a
pasted image nor such a block before the line hides it. The text after them stays as typed,
so the rest of an `on-record` matches the key its prompt hook stored. A block ends at the
first closing tag of its name, even one inside its own content, such as a file a shell
command printed: text left after the strip that still holds such a tag reads as no switch
unless it is an `off-record` line. A turn with no time is dropped from a session that ever
went off or holds copied history. A switch line found in sent
turns that no span accounts for (a prompt hook that did not run, such as an untrusted Codex
hook) becomes a span of the record (`noteLineSpans`); a line the record accounts for by
then, such as one another Stop hook kept since this one read the record, is left as the
record holds it. A session brief condenses its whole
window, so it skips a window that touches a span, and one whose unaccounted line could not
be kept as a span holds its cursor until it can. The working-memory note sums up the
session from its first prompt, so none is written for a session that ever went off. Its
hook reads only the transcript's first 256 KiB and last MiB and the turn journal's last 400
rows, and conversation capture or session memory may be off, so it keeps as a span an
`off-record` line no span accounts for in what it reads, and writes no note while such a
line cannot be kept. The middle it leaves out of a longer transcript may hold the
`on-record` that ends such a line, so the line's span is then read from the whole
transcript, up to 64 MiB, and stays open past that. Once later turns push the line out of
what the hook reads, the span still stops the note.

### Lineage at session start

`startSession` in `lib/session-lineage.mjs` resolves the record before the start hook
sends anything, by the first rule that matches:

1. a readable record stands (a resume, also after a reboot cleared the temp directory);
2. an unreadable one is off and never written;
3. a fork of a session with a readable record takes its lineage, its spans (open ends
   closed at the fork), its copied-history bound and its workstream, and is off from the
   fork when that session is;
4. a fork of an unknown session never sends its copied history, and neither does a session
   whose transcript fills 32 MiB before a row names another session, or opens but fails
   to read;
5. a `/clear` of a session that is off stays off;
6. otherwise a fresh record.

A fork names its parent in its transcript's first rows (Claude Code's `sessionId`,
Codex's `session_meta`). The start reads whole rows until one names a session other than
its own, up to 32 MiB: Claude Code writes a row's `sessionId` after its message, which a
pasted image makes megabytes long, and a Codex fork writes its own `session_meta` before
the copied one, each holding the checkout's instructions. A transcript that fills 32 MiB
with no such row, or that opens but fails to read, is a fork of an unknown session
(rule 4): such a fork, or the resume of a long session whose record was lost, sends no
history from before the start. A
`/clear` names no parent: the start hook reads the session the same client process ran
before from the MCP project context file (`$TMPDIR/loom-mcp-project-<12 hex>.json`),
which every start publishes for any client, before it publishes the new session there.
Codex runs a session's start hook with its first prompt, not when it resumes the session,
so a resumed off session cleared before any prompt in that Codex process was never
published there, and the session the `/clear` starts is on the record. A new record that
must hold spans or a copied-history bound but cannot be written holds the whole session
off through an offhold file; when that fails too, the start says the session reads on.

An off session's start sends no request: it does the local setup (the plugin options, the
pytest result file, the command-convention state), prints the agent's line and the
person's notice and exits.

### Codex hook trust

Codex runs a plugin hook only once the person trusts it. An untrusted prompt hook writes
and answers no switch, but the hooks beside it still read an `off-record` line (`offView`),
and the capture at the end of the reply keeps it as a span (`noteLineSpans`): the session
goes off with no answer, after what its tool calls sent before then. An `on-record` line
never closes a span, and the capture hooks return while the session is off, so it stays
off until the prompt hook is trusted and `loom: on-record` is typed again: the safe side.
An untrusted tool hold lets the agent call Loom tools while off. An untrusted start hook
writes no record, so a fork or a `/clear` of an off session starts on the record.
Each Codex hook touches a marker per script and event under `~/.loom/state/hooks/`;
`loom-status` compares the markers of the scripts one event starts together and warns
about one that has not run since its neighbours did. The tool hold runs only before a
Loom tool call, so a PostToolUse hook that sees one marks it, and `loom-status` warns when
the hold has not run since. The start hook runs with a session's first prompt and writes
its record, so a prompt hook that finds the session with no record marks that prompt, and
`loom-status` warns when the start hook has not run since. A later prompt of the session
leaves the mark: a session started before the hooks were trusted has no record until it
resumes or compacts.

The agent hears it too: the prompt hook answers every `off-record`, `on-record` and
`no-recall` switch that reaches the agent with text starting `Loom:` or `Loom could not`
in its context (under Codex after the lead that asks the agent to relay it), and the
server's MCP primer on a plugin's memory connection (`server/transport/mcp_primer.py`)
tells the agent that a switch with no such answer did not take effect, so it says so and
names the likely causes: hooks the host has not trusted (`/hooks`) or a plugin older than
the switches. An unanswered `off-record` may still turn the session off at the capture, as
above; told that it did not apply, the person types it again once the hook is trusted.

### The ledger mark

The run of a session that ever went off carries `metadata.off_record: true` and
`off_record_spans` (its span count) on every `run.begin` the plugin sends and on its
`run.complete` (`markedBegin` and `completeBody` in `lib/run-hook.mjs`); while the session
is off, the begin's goal is `(off the record)`. The plugin never re-sends a begin to an
open run to add the mark, because a begin on an existing run replaces its metadata; a run
the server closes on idle after its session went off carries no mark.

The server keeps the mark:

- When run metadata passes its 8,000-character limit and is replaced by a marker,
  `_kept_when_cut` (`server/tasks/app/run.py`) keeps `off_record` when it is `true` and
  `off_record_spans` when it is an integer from 0 to 1,000.
- `run.list`'s memory-activity fold (`MEMORY_ACTIVE` and `HOLLOW` in
  `server/tasks/store/runs.py`) counts the mark as activity, so the Runs page's default
  list keeps an off-the-record run, which relied on and wrote nothing. The fold reads
  `metadata` for every run of the namespace under `FINAL`, after the `(org, namespace)`
  key prefix.
- The Runs page shows an **Off the record** badge on such a run, in the list and the
  replay, and reads the withheld goal as "Goal withheld: off the record".

The answers and notices the switches print start with the prefixes in
`server/memory/domain/loom_output.py`, so a transcript chunk or search hit that quotes
one back is never served as evidence. That includes the agent's reply to a switch typed
with a prompt after it that leaves the session on the record (`no-recall`, `on-record`, a
refused switch), always under Codex and in the skill form under Claude Code: the reply
starts with the switch's answer, the plugin sends it as written, and search drops it, the
answer to the prompt included.

## Saving now

`loom: save` hands the session's turns since its memory cursor to extraction from the
prompt hook, instead of waiting for the next compaction, Stop rule or session end.
`loom: save "<sentence>"` writes the quoted text as one memory ([the verbatim
form](#the-verbatim-form)). The user-facing behaviour is in
[the Claude Code plugin page](../features/integrations/claude-code.md#off-the-record).

### The action

`applyPromptSwitch` answers a save itself where it cannot run: an off session gets "still
off the record; nothing was saved", and a client whose prompt hook hands nothing off
(Cline and the generic wiring; only `claude-code` and `codex` hand off) gets "save is not
available in this client" for the window form, as Cline, whose prompt hook runs no action
(`promptSwitchAnswer`), does for the verbatim form. Otherwise it returns
`action: {kind: "save"}`, and the hook imports `lib/switch-actions.mjs`, which no other
prompt loads, and runs `runSwitchAction`
within `SWITCH_ACTION_MS` (12 seconds). `saveWindow` answers that session memory is off
when the memory plane, `LOOM_SESSION_MEMORY` or a token is missing. Else it calls
`memoryHandOff("save")` with a new window id, the tag `save:<id>`, `defer: false`, a
120-second request bound and the header `x-loom-hook-name: loom-save`. A save has no due
rule: any window a hand-off would send goes. Then `briefHandOff("save")`
moves the brief, sent as trigger `stop` (an automatic trigger, so the recording switch
applies) with the bar of a later save, so a session of discussion alone still saves one.
Each call is raced against the action's deadline; the flusher that each starts outlives
the hook.

The hook places the action where it cannot hold the prompt past the host's limit:

- Claude Code (`hooks/loom-record.mjs`): a prompt that is only the switch is blocked, and
  the action runs alone before the block's reason is printed. A prompt with more text
  runs the action beside the waited scripts (`runHooksTogether`'s `alongside`), whose
  waits are capped so the hook answers within `PROMPT_HOOK_ANSWER_MS` (28 seconds) of its
  start, under Claude Code's 30-second default for UserPromptSubmit. The closing exit
  waits for the action too.
- Codex and the generic wiring (`hooks/loom-session-switch.mjs`): the hook's exit timer
  moves to `SWITCH_ACTION_MS` plus 1 second once it has parsed a save, and the Codex
  `hooks.json` gives the hook 15 seconds.

The action's answer is one of these:

| Hand-off result                                     | Answer                                                                              |
| --------------------------------------------------- | ----------------------------------------------------------------------------------- |
| sent                                                | saving the last N turns now, and whether off-the-record turns were left out         |
| another hand-off holds the lease                    | nothing to save: Loom took the turns when that hand-off started                     |
| nothing after the cursor, after an earlier hand-off | nothing to save, with that hand-off's age and, under 10 minutes, a findability note |
| nothing, and no hand-off ever ran                   | nothing to save yet: fewer than 2 turns                                             |
| no answer by the deadline, a failed spawn, a throw  | the save failed, with the reason                                                    |

### The verbatim form

`saveVerbatim` in `lib/switch-actions.mjs` posts one `memory.set` within the action's
deadline and the hook's request bound, and answers from its reply; no flusher runs and
no model is called on the client. The body:

- `memory_key` is `said_<slug>_<8 hex>` (`verbatimKey`). The slug joins the text's
  lowercased `[a-z0-9]+` words with `_`, stops at 50 characters and drops a trailing
  `_`. The suffix is the first eight hex digits of the SHA-256 digest of the exact
  text. Without a slug the key is `said_<8 hex>`. The server scopes the key by the
  identity on `memory.set`, so a resend under the same identity restates the same row.
- `value` is the text, `memory_type` is `semantic`, and `session_id` and
  `run_id` are the session's, so the row lands in the session's run (both are left out
  without a session id);
- `tags` are a capture's (`captureTags` in `lib/session-memory.mjs`: `source:<client>`,
  the scope's and the line of work's), `work:<name>` when the session is bound,
  `source_role:user`, so the server reads the row as said by the person, and `save:<id>`;
- no `proposed`, `pinned` or `sensitivity`: the server's blacklist, sensitivity check and
  the namespace's review rule decide.

A text that `redactSecrets` would change is not sent. The memory plane off or no token
answers that session memory is off; `LOOM_SESSION_MEMORY=off` does not, since the person
writes the memory and it is no capture. The reply is classed by `outcomeOf`:

| Reply                                                                    | Answer                                                          |
| ------------------------------------------------------------------------ | --------------------------------------------------------------- |
| a write                                                                  | kept, with the first 60 characters, the key and the delete hint |
| a write stored as a proposal (`status`, or a `review_required` advisory) | the same, and that it waits for review                          |
| `noop`: the store held the content (`merged_into_key`)                   | already held under that key; nothing new kept, no delete hint   |
| refused                                                                  | not kept, with the reason                                       |
| unreached or unknown                                                     | could not reach the server; send it again                       |

The merge answer offers no delete because the row that holds the text may be another
writer's. The quoted text is in no `rest`, so beyond its `memory.set` it reaches no send
(the run's prompt, a conversation turn, a recall lookup), no `stripSwitch` result and no
import, and `isSwitchRow` drops the switch line from every capture, so the text is never
extracted. Claude Code can erase a prompt but not rewrite it, so a verbatim save
line blocks its prompt even with lines after it, kept or refused as too long, and the
answer ends "Your other lines were not run; send them again without the save line.";
Codex gets the lead that tells the agent not to carry out the prompt. Under Cline, which
answers that save is not available or that the quote is too long, the lines after it run:
its model has read the whole prompt, and nothing was kept.

### The lease

The save takes the session's memory cursor lease like any hand-off
(`lib/cursor-lease.mjs`), waiting at most 2 seconds for one another hand-off holds. Its
flusher holds it for the post's bound plus one status request (the order check below),
plus the takeover margin, and releases it once the post's outcome is known. A Stop or
PreCompact that finds it held sends nothing; its turns join the next window.

From the take to the spawn or the release a hand-off yields to no timer or I/O: it takes
the lease, then spawns the flusher, which holds it, or releases it when no flusher starts.
It awaits git only for SessionEnd, which takes no lease. The action's deadline can
therefore cut only the 2-second wait, before the lease is taken, so a hook that gives up
at its deadline leaves no lease behind. A process that dies while it holds the lease (a
hook the host kills in that span, or a flusher) leaves it until its `until`: about 145
seconds for a save (the 120-second bound, one 15-second status request and the 10-second
margin). Until then a Stop or PreCompact sends nothing and a save answers nothing to
save, aged from the lease's start. The first hand-off after that takes the stale lease
over and sends the turns still after the cursor.

### The order check

A save must not overtake a window of the same session that still waits for extraction:
a later window's facts are compared against the earlier ones, so they must land after
them. Before the save posts, its flusher (`savePending` in `lib/flush-job.mjs`) reads the
`queued` events of the notices file from the last 30 minutes (`ORDER_WINDOW_MS`) and asks
memory.extraction_status_mine once for their queue ids. When one is pending, running or
held, the save posts with `defer: true`, joins the queue behind them in the session's
order, and reports through the deferred path. A session with no queued window makes no
extra request. The check runs on the client, so it also holds against an earlier server.

### Outcomes

The flusher classes the post's answer as it does for any hand-off (`outcomeOf` in
`lib/flush-job.mjs`) and writes the outcome to the notices file (`runReport`). It polls
for at most 10 minutes from the post's answer (`SAVE_POLL_MS`), each request bounded at
15 seconds:

- **Refused or unreached** (a 3xx or 4xx, a 5xx with a Loom error code, or no request
  reached the server): the cursor rolls back, so the turns go again at the session's next
  capture, and the line says the save failed, with the reason, and offers `loom: save` to
  retry now. After a 401 or 403 it says this token cannot save here, so nothing was kept,
  and promises no retry, since the same token fails again.
- **Unknown** (no answer in time, a reset, a 5xx without a Loom error body,
  `EXTRACTION_QUEUE_UNAVAILABLE` or `outcome_unknown`): the cursor stays moved and the
  window is never resent, since a resend could extract it twice. The flusher lists the
  rows tagged `save:<id>` every 30 seconds (`LIST_POLL_MS`) and reports the first list
  that finds any; with none by the deadline, the line says Loom could not confirm what
  the save kept.
- **Deferred** (a reply with a queue id, as after the order check): the flusher asks
  memory.extraction_status_mine every 15 seconds (`STATUS_POLL_MS`) and lists the rows
  once the batch is done. A batch that failed, that the server does not know for the
  token, or that is not done by the deadline reads as could not confirm.
- **Inline** (an answer with no queue id): the flusher lists the rows at once, and the line names
  what was kept, what waits for review, or that nothing was new; a list that fails reads
  as could not confirm.
- **Pending**: a save with no outcome yet is said to be still being processed, once,
  and its outcome comes with a later prompt. A flusher that died writes no outcome, so
  its save reads as could not confirm 60 seconds (`UNCONFIRMED_GRACE_MS`) past the
  latest the flusher runs, or at once when a later hand-off of the session was sent
  while the save held no queue id.

### Delivery

The save's flusher writes what the save kept to the session's notices file
(`lib/save-report.mjs`): the counts kept and held, the first titles and keys, or why it
failed. The next prompt that reaches the model reports it: the prompt hook calls
`withDueNotices` with the started save's id skipped, so a save is never reported as pending
in its own answer, and puts the due lines after the switch's own. A prompt Claude Code
blocks delivers none; they wait for the next one. Under Codex the lines reach the agent
in its context with the lead that asks it to relay them. A `loom: save` line that reaches
the agent with no Loom answer was not applied, and the `loom-memory` skill tells the agent
never to say Loom saved it. The save's own answers start with a prefix
`server/memory/domain/loom_output.py` lists, so search never serves one as evidence.

## Line of work

Every hook request names the line of work it serves, so the server serves a session or
branch memory only there ([scoped
memories](memory-architecture.md#scoped-memories)). `lib/line-of-work.mjs` reads it:

- **Repository**: `X-Loom-Repo`, the `repo:<10 hex>` identity of the checkout's remote
  (`repoIdentity`), and beside it `X-Loom-Client`.
- **Branch**: `X-Loom-Branch`, from `git symbolic-ref`, lowercased; none outside a
  repository, on a detached HEAD or on the default branch (the `HEAD` of the `upstream`
  or `origin` remote, else `main` and `master`), where a branch note holds for the
  session.
- **Lineage**: `X-Loom-Lineage`, the session the record continues
  ([lineage at session start](#lineage-at-session-start)): a resume, a compaction and a
  fork keep it, a `/clear` starts a new one.

`requestJson` adds the headers after the off-record gate, so a blocked request runs no
git, and reads the line on the first request of a hook process, once per session and
directory: `PreToolUse` runs on every tool call. A header that the secret redactor would
change is not sent, a header the caller sets wins, and a failure sends no line, never
holds the request. A capture (`sessionMemoryBody`) tags its facts with `branch:<b>` and,
for a session that continues another, `lineage:<id>`; the extractor decides which facts
the user limited to the session or the branch.

**Over MCP.** The MCP headers helper (`bin/loom-mcp-headers.mjs`) runs once per
connection, so it sends `X-Loom-Repo` and `X-Loom-Client` and never a branch or a
lineage: a `git checkout` or a `/clear` later in the session would leave the header
stale, and a stale header would serve memories outside their scope. The agent's routine
`loom_search` therefore serves no session or branch memory, even in its own session or
on its own branch; the hook surfaces (the startup primer, prompt recall, file context,
`context.pack`) do. The plugin's server instructions tell the agent to pass
`include_scoped: true` when the user refers to this task, session or branch.

**End of a task.** The `loom-memory` skill lists the session's scoped memories, names the
ones from this task to the person and asks whether any should apply everywhere, which
`memory.apply_everywhere` does.

**Ended notes.** A session memory ends once its lineage has had no run open for a day
(`memory_session_scope_idle_seconds`), and a branch memory once a pull request from its
branch merged at or after it was written ([scoped
memories](memory-architecture.md#scoped-memories)). Once a week the session-start hook
asks the startup `context.pack` for the caller's ended session and branch memories of
the repository (`scoped_ended_since`: when that count's line last printed, or the pack
last answered none, else a week ago; `lib/session-start.mjs::scopedEndedSince`). The
attention section marks a count once its line prints, and `scopedEndedAnswered` marks an
answer of none, so either is asked again a week later. A count left in `Also waiting:`
behind another line of its slot, and an answer without the count (an older server, or a
count the server could not read), are asked again at the next start.
When any ended, it prints one attention line naming the keys that fit
(`lib/attention.mjs::endedScopeAttention`): `2 session or branch notes ended since 5 Dec
("deploy_url", "skip_e2e"); offer to apply one everywhere with loom_op
memory.apply_everywhere.`

## Workstreams

A workstream is named work that spans sessions and branches, with one session brief at
`work/<name>`. The session record's `work` field binds a session to one:
`{name, org, namespace, at_ms}`, or `null`. `setSessionWork` in `lib/session-lineage.mjs`
writes it with every other field kept.

- **Carried over.** A resume and a compaction keep the record, and with it the binding.
  A fork copies its parent's binding when the parent's record can be read, and a fork of
  an unknown session starts with none ([lineage at session start](#lineage-at-session-start)).
  A `/clear` starts a new record with none. Codex starts a forked thread with the
  SessionStart source `fork`, which the Codex plugin's start hook matches, so a Codex fork
  also takes its parent's off spans.
- **One brief key.** `resolveBriefKey` in `lib/session-brief.mjs` names the brief that
  every brief hand-off (`briefHandOff`) and the `loom-brief` helper's `get` and `save`
  use, in this order: `LOOM_SESSION_BRIEF_KEY`, then `work/<name>`, then
  `autoBriefKey(project, branch)` with the branch as `git rev-parse --abbrev-ref HEAD`
  gives it (`briefBranch`, letter case kept). `autoBriefKey` gives the same key as the
  server's `auto_brief_key`, which `tests/unit/test_session_brief.py` checks. An explicit
  key passed to the helper wins over all three.
- **Tagged memories.** Each memory hand-off of a bound session carries `work:<name>`
  (`workTags` in `lib/session-handoff.mjs`). The tag is not a scope tag, so it hides no
  memory; a search can filter on it.
- **Scope.** A binding applies only while the hooks' org and namespace are the ones it
  names: once the token or the configured scope names another, the key and the tag
  ignore it.
- **Malformed values.** The record check does not read `work`, so a malformed binding
  reads as none (`workOf`) and the rest of the record stays readable. A failed check
  would read the whole session off.
- **Interleaved writes.** The record is written without a lock, so a writer that read
  it before the binding was written (a Stop noting line spans, an off or on switch) can
  drop the binding with its own write. `setSessionWork` reads the record back and writes
  once more when the binding is missing; a second miss returns false.

### The switch

`loom: work <name>`, `loom: work new <name>` and `loom: work close` change the binding,
and `loom: work` alone lists the open workstreams. `parseSwitch` reads `work` not run
into another word, then one word, or `new` and one word, which `normalizeWorkName` must
accept; any other `work` line is refused with the forms and the name rule.
`applyPromptSwitch` answers an off session itself, and a prompt hook that runs no action (Cline's,
`runsActions: false`) with "not available in this client". Otherwise it returns
`action: {kind: "work"}`, which `runSwitchAction` runs within `SWITCH_ACTION_MS`, as for
a save ([the action](#the-action)). The twin in `server/cli/client_state.py` reads the
same lines, so the transcript import drops them as switch rows.

`workAction` in `lib/switch-actions.mjs` sends nothing when the memory plane is off or
there is no token, and bounds each request by the request bound and the action's
deadline:

- **Leave first.** Before a create, a reopen, a close or a new binding, `leave` runs
  `briefHandOff("save")` to the key the session saves to now, with `rollback: false`: the
  brief cursor stays past the turns before the switch whatever the post answers, and a
  window under the bar or with no events is passed over, so none of those turns reaches
  the next workstream's brief. Its lease wait is at most 2 seconds and leaves one request
  bound for the post after it. A lease still held then (the brief job of a save, a
  compaction or another work switch) changes nothing, and the answer says the brief is
  still being saved, since binding anyway would send the turns from before the switch to
  the new brief. With
  `LOOM_SESSION_BRIEF_KEY` set or briefs off, `leave` runs no hand-off: the key does not
  change.
- **New.** `session.brief_save` with `if_revision: 0`, empty sections and trigger
  `manual` creates revision 1; the server checks the revision under the brief's claim, so
  two sessions racing one name get one create and one 409. A 409 reads the brief and
  answers who saved it last and, for a brief saved from one repository, which one (its
  project when it stores none), or that it is closed. The binding is written only after
  the create.
- **Continue.** `session.brief_get` with its sections. A missing name lists `work/` briefs
  once (`session.brief_list`, which an older server answers unfiltered; the plugin filters
  the keys itself) and answers with up to three names within two edits or sharing the
  first four characters. The bound workstream, open, changes nothing. A closed one is
  reopened with `session.brief_close` (`state: "open"`) before the binding. The answer and
  the brief notice are built before any write. The answer for an open workstream names
  the repository only for a brief saved from one, and the project for one that stores
  none.
- **List.** `session.brief_list` with `key_prefixes: ["work/"]`, `state: "open"` and a
  limit of 11, most recently saved first; the answer shows 10, one line each, and says
  more exist when the eleventh came back. A line names the workstream, marked when it is
  the bound one; its last branch, with the repository's name when it differs from the
  session's repository's name, and the branch count when there are several; who saved it
  last, unless the caller did; its age; and its goal's first line. The line shows the
  name without the owner, so it compares names too: a workstream saved from a fork of the
  session's repository, or from its upstream, names no repository, since "in loom" from a
  `loom` checkout would read as that checkout. The bound workstream, when the list leaves
  it out (closed, or saved earlier), comes from one `session.brief_get` with its sections.
  Since that answer does not say who is calling, its line always names who saved it; and
  since it names no repository for the head (`repos` lists them first saved first), the
  line names a repository only for a workstream saved from one. An older server names
  `key_prefixes` or `state` in `ignored_args` and would list every brief, so the answer
  says workstreams need a newer server. The list binds nothing and runs no `leave`. Each
  line is a line of the person's answer; Codex's lead then asks for "these lines", since
  an agent told "this line" relays the first alone, and a due save report follows the
  list on a line of its own.
- **Close.** `session.brief_close` (`state: "closed"`), then the binding is cleared; a
  coded 404 (the brief is gone) clears it too. The close does not wait for `leave`'s
  save, whose bound (90 seconds by default) outlasts the action's 12 seconds, so the
  flusher can post that save after the close. It then adds a revision to the closed
  brief, which stays closed: the close mark stays newer than the brief's `created_at`,
  which a save keeps. After a close that found the brief gone, that save creates it
  again, open.
- **Failures.** A refused request answers with the server's reason, and one that was not
  answered says the server could not be reached; neither binds. An older server's 404
  with a string detail (no `session.brief_close`), and the 503 `OVERLOADED` a fleet still
  running a build without workstream marks answers, say workstreams need a newer server.
  An older `session.brief_get` serves no `closed_at`, `branches` or `repos`, so a
  workstream reads open and the answer names the brief's own branch. When
  `setSessionWork` returns false, nothing is bound and no brief notice is queued; what
  the server committed stays, and sending the switch again binds.

**The brief to the agent.** A continue writes a `brief` event to the session's notices
file (`lib/save-report.mjs`): a header naming the key, the revision and its age, then the
goal, status, next steps and open questions inside a recalled-data block, since another
member may have written them. `briefNotice` keeps it within 2,000 characters and, as a
notices line, 4,000 UTF-8 bytes, so concurrent appends do not interleave: it drops open
questions, then next steps, from the last, then cuts the status and the goal to the
longest prefix that fits, never the header or the block's close tag. `withDueNotices`
delivers the newest brief not yet told as agent context at the next prompt that reaches
the model, and marks older ones told unshown; off the record it waits. Each binding the
switch records marks the briefs not yet told as told (`forgetBriefs`), before a continue
queues its own: under Claude Code a prompt that is only a switch is blocked and delivers
nothing, so after `work new` or `work close` the next prompt would otherwise give the
agent the brief of a workstream the session has left. The brief must reach the agent
inline, so the answer stays within 10,000 bytes of UTF-8 (`PRIMER_TEXT_MAX`; Claude Code
shows 10,000 characters whole, and Codex keeps about as many bytes inline): on a prompt
that carries a brief, `mergedAnswer` in `hooks/loom-record.mjs` drops whole script
contexts from the last until the answer fits, never the switch line or the brief. Under
Codex, `relayContext` puts it after the person's line.

### Help and the session start

`loom: help` names the session's workstream in its state line. In an on-record session
bound to one it is an action (`helpLine` in `lib/switch-actions.mjs`): one
`session.brief_get`, bounded at 1.5 seconds, adds "(closed)" when the brief is closed,
and a get that fails or comes late leaves it out. Help is the switch people type when
Loom misbehaves, so the bound is shorter than other actions', and an action that throws
or whose library fails to load still answers the help text (`actionFailedLine`). The
action, and that answer, name the workstream only when the binding is the hook's org and
namespace. An off session's help names the binding with no request, and an unbound
session's help sends nothing.

The start hook (`lib/workstream-start.mjs`) adds two things:

- **The pointer.** A new or cleared session on the record and bound to none, in a
  checkout with a remote and on a branch other than the default, sends one
  `session.brief_list` with key prefixes `work/` and the branch brief's key, the
  repository, the branch, `saved_within_days: 30`, `state: "open"` and a limit of 3. When
  exactly one workstream comes back and the branch brief was not saved after the
  workstream's last save from this branch (`branch_saved_at`), a last-slot item of the
  needs-attention section points the agent at it and the person's notice gives the line
  to type. The notice is keyed by the workstream: one workstream's shows at most once a
  day in a namespace, and does not hold back another's. The hook never binds: only the
  person does. No answer, or one that names a filter in `ignored_args` (an older
  server), points at none.
- **The continued workstream.** A resumed, compacted or forked start of a session bound
  to a workstream in the hook's scope shows a priority-3 notice naming it at each such
  start; a fork's also says that `loom: work new <name>` starts separate work, since a
  fork shares its parent's brief.

## User corrections

A coding plugin's session capture can declare that it counts the turns where the person
corrects the agent (`count_user_corrections` on `memory.set_from_messages`), and send the
memory keys the session was served (`served_keys`) so that a correction can name the one it
contradicts ([user corrections](../features/memory/user-corrections.md)). The server decides
the rest. The fetch step asks for corrections only when every gate holds
(`server/memory/app/user_corrections.py`, `should_ask`): the declaration, a coding capture
that a model reads (`LOOM_MEMORY_EXTRACT_SESSION_CAPTURES`),
`LOOM_MEMORY_USER_CORRECTIONS_ENABLED`, the namespace's `user_corrections` switch and a
fleet at the table's migration. The same step adds the run's read-receipt keys to the
plugin's and reads up to 8 heads (`served_context`). The corrections then come from a
model call of their own (`find_corrections`, the prompt `PROMPT` in
`server/memory/domain/user_corrections.py`), made at the same time as the fact extraction,
whose prompt and input are the same for every capture. The recorder writes the turns and
the corrections that pass `validate` when the call answered with its list. A switch line
(`loom: …`) is never examined. An event is read by its author and the namespace's admins
(`memory.user_corrections.list`).

**The plugin's side.** The plugin declares a capture only after a session start showed the
person, once per server, org and namespace, that Loom counts corrections there, and only
while its own switch is on (`LOOM_USER_CORRECTIONS`, the plugin option `user_corrections`,
`user_corrections` in `~/.loom/config.json`; `lib/user-corrections.mjs`,
`captureDeclaration`). The keys it sends are the ones the session recalled, read from the
recalled stash before the session end removes it. Its file-context lookups send the
session's run in `X-Loom-Run-Id`, so the rows they print are among the run's receipt keys.

**Offers and the mark.** The session start asks for the person's open offers
(`memory.user_corrections.list` with `offers_only`) and gives them to the agent in the
needs-attention section's last slot, which prints one line a start: an offer's line is
followed by one naming accept and decline, and the rest are counted in "Also waiting" with
no such line. The agent asks the person and answers with `memory.user_corrections.accept`
or `.decline` (`server/memory/app/user_corrections_ops.py`). An offer's line shows again only
when its count of sessions rose and a week passed (`onRise` in `lib/attention.mjs`), or at
the next start after an undecline reopened it: its `reopened_at` is part of the item's key. A
memory a correction contradicts carries `(contradicted by the user on <date>; confirm
first)` on search hits, recalled lines and file-context rows for its author, or for
everyone once two authors made one, until it is revised or the corrections are dismissed
(`server/memory/app/search/user_contradicted.py`); the plugin's prompt recall strips the
label from a line's lead as it strips the other labels.

## Restatements of a replaced value

A fact is often stated twice under different keys: `staging_deploy_day` says deploys run
on Fridays, and `deploy_schedule_note` says the same in other words. When the first is
replaced, the second is out of date, and the write-time conflict check does not see it:
the check compares the new value, and the second memory is close to the old one. So a
write that replaces a live value also judges the replaced value against the namespace
and flags the rows that still state it
([a replaced value's restatements](../features/memory/conflicts-and-refusal.md#a-replaced-values-restatements)).

**Probe.** `server/memory/app/restates.py`. The replaced text rides the write's own
embed request (`embed_with_retired`; `memory.bulk_set` adds the texts of its revisions
to its one batch request, `bulk_retired_texts`). After the write, `flag_restaters`
reads the successor's head and the replaced text's peers together
(`memory_repo.heads_by_ids`, `conflicts.peer_rows` in the writer's scope), and keeps the
decided, unpinned rows of other keys at the conflict threshold that the write's own
verdict did not flag, that do not restate the new value, and whose pair is not allowed
against the new text (`candidates`, `conflicts.without_exempt`). The peers are of the
replaced value's type (`RestateProbe.retired_type`), the rows a write of that value is
compared with. When `memory.set` or `memory.bulk_set` changes the key's type, the probe
also reads the peers of the new type (`successor_type`), whose flags the conflict
resolver can judge against the successor; rows of any other type are not read. Each
type's peers are kept at that type's threshold. The policy, allowlist and threshold are
the ones the write was judged by (`WriteConfig`), a threshold only for the type the
write was judged at; a batch's probe also takes each type's floor and the namespace row
the batch read (`RestateProbe.floors`, `namespace_row`). The probe reads the rest. Under
`append_only` it reads nothing, and a successor with no vector (`high`, `episodic`,
`profile`) probes nothing (`_disputes`).

**Mark.** `conflicts.mark_restaters` writes each kept row through
`write_versions_by_ids`, judged, with the successor's content hash as a guard: the row
becomes `conflicted`, the successor's id joins its `conflict_with`, its version goes up.
A row that moved since the peer read (pinned, revised, retired) is left, and one already
flagged against the successor is listed and not written again. The successor is never
written, and a revision's own row names no peer, so the flag is one-sided:
`conflicts.resolve` writes a peer only when the peer names the row it decides
(`conflicts_ops._sides`), and a resolve of the restater decides it alone. An `allow`
binds no pair to a superseded or duplicate peer (`conflicts_ops._allow_pairs`), so a
restater allowed against the row that replaced its value is bound to the two live texts.

**Record.** One `memory.restates_flagged` audit row per probe that flagged a row: the
successor's id, key and hash, the replaced value's hash, and for each row flagged its
id, key, identity, content hash, whether it already awaited a decision, and the version
and `conflict_with` written. No value. The Review queue reads these rows once per visit
(`frontend/src/views/admin/restates.ts`): a row whose one open conflict is the
restatement, at the hash and `conflict_with` the flag wrote, is decided against the
successor with `allow` or `contract`; a row with another open conflict keeps the usual
decisions and shows the restatement as a note. A row whose `conflict_with` the reader's
scope cut (`conflict_with_hidden`) shows the note too, and when no listed row names it
back, no side B and no decision: a later flag may be the id cut, which a resolve writes,
so a token that reads the whole namespace decides it. The queue compares
`conflict_with`, not the version: a later flag or unlink of the row writes at its read
version + 1, which an epoch-nanosecond version read as a JSON number does not show.
`memory.health` reports `conflicted` (`conflicts_ops.conflicted_count`): the count the
session primer's conflicts line reads, and `total` beside the Review queue's
`open_conflicts`, cached per read scope for `LOOM_MEMORY_CONFLICTS_COUNT_TTL_S`.

**After the response.** The probe's reads run before the write answers; the mark and
its audit row run in a task after it (`after_write.schedule`), at most
`LOOM_BULK_CONFLICT_CHECK_CONCURRENCY` probes of a batch at a time. Nothing the write
answers depends on the mark, which waits for key write locks and writes about fifteen
statements, so a write that flags rows costs its answer only the reads. It also holds no
lock the mark waits for: a conditional write or a pin holds its own key's lock until it
answers, and the conflict resolver, which can hold a restater's lock while it waits for
that key, gets it then.

**Lock.** A mark holds the key write lock of each row it flags over its write and its
audit row, taken in lock-name order as the conflict resolver takes a pair's
(`restates._key_locks`). A writer that holds a row's lock (the resolver settling it,
another probe's mark) writes the row wholly before the mark reads it or after the mark
wrote it, so neither change is lost: probes that share a restater write it in turn and
all land, and the marks of other restaters run at once. A mark waits for all its locks
within one of the lock's waits, each lock for what the ones before it left. A row whose
lock is not taken in that time is left out of the mark, the probe's other rows are
flagged, and the rows left out are logged and recorded as a `restates.mark` drop
(`lock_busy`). Under the Postgres authority the lock is the process's alone: a write on
another replica orders against the mark at the commit, which writes the mark only over
the heads it read, and a mark refused there is recorded as a drop (`failed`).

**Cost.** A replacement that probes adds one text to its embed request and, before it
answers, the head read (two statements) and the peer read (two or three), run together.
When a row is flagged, the mark after the response adds each flagged row's key write
lock (taken one after another; three statements each under the ClickHouse authority,
none under Postgres), the guarded write of the flagged rows (about fifteen statements,
one insert) and one audit row. Under `append_only` a point write still adds the replaced
text to its embed request, since it reads the policy beside that request, and probes
nothing; a batch reads its namespace row before its embed request and adds none.
`memory.update_by_id` runs the probe's reads beside same-key supersession
(`update._supersede_and_probe`), and `memory.set` beside its projections and chunks. A
batch probes at most its conflict-check cap of revisions and other-session retirements
together, `LOOM_BULK_CONFLICT_CHECK_CONCURRENCY` at a time, after the settlement of its
own verdicts, which can write the same rows. The retired rows' texts take one more embed
request after the insert.

**Failure.** The probe never raises: a failed read leaves the rows unflagged and the
write's answer as it was, and the response's `degraded` names `restates_unflagged`. A
mark that fails after the response leaves its rows unflagged, logs a warning and records
them as a `restates.mark` drop (`failed`) in `loom.memory_drops`. The mark writes only
while the successor holds the hash the write gave it. Between the response and the
mark's read, which comes after the restaters' key locks (taken one after another, up to
one lock wait when one is busy), a later write of the successor's key leaves the
restaters unflagged: that write's probe judges the value it replaced, which they do not
restate. The mark logs them and records them as a drop (`successor_moved`). A
`memory.health` whose count cannot be read answers without `conflicted` and names
`conflicted_unread`.

**Not probed.** A dry run, a proposal, a `definition`, a `high` row, an undecided write,
an unchanged value, a write its own verdict made a merge or a duplicate, and a
pipeline's revision.

## Native memory beside Loom

Claude Code's auto memory and Codex's memories keep notes of their own, which Loom does not
read. The start hook (`lib/native-memory.mjs`) says once when such notes sit beside Loom, and
`loom-status` and `loom doctor --client` (`server/cli/native_memory.py`) report the same state
in the same words. Nothing here writes a client's settings or its notes; the agent's line says
never to change that setting.

### The project's main root

Claude Code names a project's memory folder after the main checkout, also from a linked
worktree or a subdirectory. `mainRootOf` (`lib/main-root.mjs`) runs one
`git rev-parse --git-common-dir --show-toplevel` in the symlink-resolved start (1.5 s, memoized
per start). A common dir ending in `.git` gives the main checkout; any other (a submodule's
`.git/modules/x`) gives the top level. A relative common dir is joined where git ran, and one
that does not exist is no answer. With no answer, the root is known only when no ancestor of
the start holds a `.git`: outside a repository Claude Code names the folder after the start.

### Claude Code's state

The settings files, lowest first: `<config dir>/settings.json`, the start's
`.claude/settings.json` and `.claude/settings.local.json`, then managed settings. Claude Code
reads the project files in the start directory only, also in a linked worktree or a
subdirectory, while it names the folder after the main root. The last boolean
`autoMemoryEnabled` wins, default on. `CLAUDE_CODE_DISABLE_AUTO_MEMORY` from the `env` block of
the highest settings file that sets it, else from the shell, overrides the files: `1`, `true`,
`yes` or `on` is off, `0`, `false`, `no` or `off` is on, any other value decides nothing. A
block wins over the shell because Claude Code copies the merged `env` into its hooks'
environment. The folder is the highest absolute or `~/` `autoMemoryDirectory` outside the shared
project `settings.json` (when the start is the home directory, that file is the user's own,
whose folder applies), else `<config dir>/projects/<CLAUDE_CODE_PROJECT_DIR_NAME>/memory` when
`CLAUDE_CONFIG_DIR` is set, else `<config dir>/projects/<slug of the main root>/memory`; a slug
past 200 characters needs exactly one matching folder. The count is the top-level `*.md` notes
other than `MEMORY.md`, at most 1000. Session start and `loom-status` read neither the macOS
managed preferences nor the Windows registry policy (`SOFTWARE\Policies\ClaudeCode`); the doctor
reads both.

The start directory is the payload's `cwd` at session start. Under Claude Code, `loom-status` and
the doctor run in the agent's shell, which a `cd` moves, so they take the directory this session's
transcript folder is named for: the current directory or one above it, else a working directory
the transcript records (`lib/claude-start-dir.mjs`, `_claude_start_dir`).

### Codex's state

`$CODEX_HOME/config.toml`, and the main root's `.codex/config.toml` when that project is
trusted. Memories are on when `features.memories` is true and `memories.use_memories` is not
false. The count is the rollout summaries in `memories/` or `memories_v2/`, as
`memories.version` or the folders present decide. A value the plugin's small TOML reader cannot
read (an inline table, an array, a multi-line value) leaves the state unknown, and session start
and `loom-status` say nothing; the doctor reads it.

### What session start says

Per client and folder, a mark file `~/.loom/state/loom-native-memory-<12 hex>.json` holds when
native memory was last turned on (`on_since_ms`), when it was first seen off (`off_seen_ms`),
the newest note written while off (`written_off_ms`) and when `native_memory=both` silenced it
(`silenced_ms`). While native memory is on with notes, the agent gets a weekly line in the
needs-attention block with the count; the person gets one notice per folder on the machine,
whatever the Loom scope, again only after native memory is newly turned on. A note newer than
both the off time and the last such note raises the notice once even while settings say off.
The notice names the settings to change; where the project's shared `.claude/settings.json`
decides, it names the start directory's `.claude/settings.local.json`, which overrides that file
on this machine only.
`native_memory=both` (the plugin option, `LOOM_NATIVE_MEMORY` or `~/.loom/config.json`) drops
the agent's line, and the notice shows only for a turn-on or such a write after it was set;
unsetting it clears `silenced_ms`. The status script reads the plugin option as the last
session start saved it; the doctor, in a shell the option never reaches, reads the variable
and the config file. When the mark cannot be written, the item and the notice still show.

### The record's main root

A session record that `startSession` creates holds `main_root`: the main root git answered for
a Claude Code session, and `""` for another client or when git gave no answer. It is never a
guess, because an import of the folder's notes skips those an off-the-record span of a session
in that project covers, and `""` counts for every folder. A readable record keeps what it holds;
a record without the key reads as `""`, and one whose `main_root` is not a string is unreadable.

### Importing the notes

`loom import-native-memory` (`server/cli/import_native_memory.py`) writes the notes as
memories, one per Claude Code topic file and one per section of a Codex memory file
(`server/cli/native_entries.py`), into the namespace the plugin hooks write to from the
project (`scopeFor`, `LOOM_PROJECT_SCOPE=namespace` included). A key names the client, the
project scope, the file and the section, never the text, so a later run finds it again and
compares the live row's `content_sha256` with the note's. The scope is the main checkout's
folder name and 8 hex of the token's subject and the checkout's real path, as Claude Code
keeps one notes folder per main checkout: every linked worktree shares it, and a second
clone, a project of the same name or another person's checkout at the same path does
not. Codex's summary is keyed `global-` and 8 hex of the subject, and a Codex task group
is the project's when it applies under the main checkout or one of its linked worktrees
(`git worktree list`), numbered among those, so every checkout produces the same keys.
Nothing in a key names the machine, so one subject's machines share the summary's keys
and those of main checkouts at the same path. `memory.list` withholds a `high` row's
hash, so the import reads that key's with `memory.get`; a key whose hash it cannot read
is `failed`, never written without a precondition. Every op but the ledger's `run.list`
(which `ledger_mark` waits out the same way) goes through one caller (`OpCaller`) that
waits out a 429 by its `retry_after_s` and sends again; any other answer, a 5xx included,
is the entry's.

A note's text leaves the machine only after three local checks:

- **Parse and size.** An unreadable file, an unknown Codex format or a note over 16,000
  characters is skipped, and a skipped file keeps its imported sections from reading as
  removed.
- **Personal notes.** Claude Code's `user` notes and Codex's profile and preference
  sections go only into a namespace that is the caller's own, private and granted to
  nobody else (`namespace.get`, one `grants.list` page); a failed read counts as shared.
- **Off the record.** A note file says only when it last changed, so every session that
  could reach its folder counts: the ever-off session records and the offhold files of
  this user (`client_state.ever_off_records`), other than the other client's and, for a
  Claude Code folder, other than those whose `main_root` names another project's folder.
  A record without a root, a custom folder and every Codex folder count for all. Any such
  off span that began at or before the note's last change skips it; so does the note's
  origin session when its record, offhold file or run ledger says off (`off_view`), read
  once per session. A record or folder that cannot be read skips every note. Only the
  probe budget below bounds the sessions read: a skipped note stays queued, and the next
  run reads its session again.

The rest are probed with `memory.set` `dry_run`, at most 500 per run in four threads, and
with `--apply` written with `if_match_sha256` set to the live sha, or `absent` for a new
key, so a row changed meanwhile is never overwritten. A merge or a duplicate writes
nothing. A tombstoned key is not written again without `--include-deleted`, and a deletion
also makes Loom refuse the deleted text under any key (`memory.delete_version` records it),
which the import lists as `deleted` rather than failed.

Each run tags its writes `import-batch:imp_<16 hex>` and prints the undo command with the
namespace and agent (and the server and org when they are not the defaults), also on stderr
when a run with `--apply` stops after sending a write. `--undo` lists the batch's rows and
reads each key's history, page after page while the oldest version read carries the batch
tag: a key changed since the import is kept, one the import revised gets the version
before it back through `memory.set` with `if_match_sha256` (unless history serves no text
of that version: a redacted or withheld one), and one it created, or whose earlier text is
gone, is deleted with `memory.delete_version` at the version it read. A restore that
merges into another row writes nothing. The key is then deleted when the answer names the
other row's key and that key is not in the batch. It is kept when the other key is in the
batch, since that key's own undo takes the text away; when the answer names no key, since
the row is then outside the caller's read scope; and when Loom refuses the earlier text
(`422` `forgotten`), as it does once the batch's other key holding it is deleted. A pin
also keeps it: a write that does not pin never replaces a pinned key, and Loom refuses one
whose text is close to a pinned row's without being the same once case and punctuation
are ignored and whitespace is collapsed. Loom answers either refusal with
`conflict_verdict: rejected` to a `dry_run` and `409` `PINNED_CONFLICT` to the write.
Without `--apply` each restore is sent with `dry_run`, so the listing reads the answers
`--apply` reads, for Loom as it is before any key is undone.

## Transcript import

`loom ingest-transcript` imports the sessions coding tools keep on this machine
([import chat history](../guides/import-chat-history.md#sessions-on-this-machine)). It
reads the stores the clients write and the plugin's records, and writes only to the
server.

### The client registry

`server/cli/_transcripts/` holds one `TranscriptClient` per tool (`claude_code.py`,
`codex.py`, `gemini.py`, `opencode.py`, `vscode_copilot.py`, `copilot_cli.py`,
`cursor.py`), registered in `CLIENTS`; `vscode_layout.py` finds the user folder VS Code
and Cursor share and the folder a workspace storage folder belongs to. A client's `scan`
yields one `SessionInfo` per session (id, project, store path, size, first and last time)
and loads no turns from a database; `turns` reads one session's turns when it is listed or
imported, so one session's turns are in memory at a time. `scan_sessions` keeps one copy
of a `(client, session id)` (the later last turn, then the larger), and `select_sessions`
matches a project by path or last path component, or a checkout and its subfolders; a
Gemini CLI chat known only by its project hash matches the hash of the exact root. The
project of a remote window (Remote-SSH, WSL, a dev container) is its URI, which lies under
no checkout on this machine. A file or store that cannot be read or is in an unknown
format is reported by path and the scan goes on.

A parser keeps what the person and the assistant said: it leaves out subagent sessions and
events, requests the tool hides from its own transcript, tool calls and reasoning. The VS
Code and opencode parsers also leave out an answer still being written; every other parser
takes the text as stored, so an answer being written during the import is stored as it
stands. VS Code's `.jsonl` session is a mutation log replayed from its first line (set,
push after cutting an array, delete), and a line of another kind or whose path does not
resolve makes the file unknown. Copilot CLI's rewind events remove the events they name,
or the event they rewind to and every later one. Cursor's IDE store can be tens of
gigabytes: a scan reads the composer headers, one `ItemTable` row, and its `composerData:`
rows by a range of the unique key. It reads no message except, by its key, the first one
of a conversation the headers place in no folder, to find its project; a conversation's
`bubbleId:<composer id>:` rows are read by a range of the key only when it is listed or
imported. A cursor-agent store's root blob is a protobuf list of message blob ids, read
with a small varint reader; any wire type but 0, 1, 2 and 5 makes the store unknown.

### Reading a store without writing it

`_transcripts/sqlite_read.read_store` opens a SQLite store by URI, never in a mode that
writes the database, its log or a new side file:

- with a `-wal` and a `-shm` beside it, the tool holds it: read in place with `mode=ro`
  under one snapshot. The reader takes a read mark in the `-shm` index, as every reader of
  a store in write-ahead-log mode does; the database and the log are not written;
- with a `-journal`, or a `-wal` without its `-shm` (an exclusive lock), read from a copy;
- otherwise the store is closed: read with `immutable=1`, and the result is kept only when
  the file's size, modification time, change counter (header bytes 24 to 28) and side
  files are the same after the read as before. A store that changed, or a read that
  failed, is read again from a copy.

A copy goes to a private `loom-import-` temporary folder after a line naming the store and
its size, at most three times; a store over 2 GiB is refused with `StoreTooLarge`, which
the scan reports with the line that asks the person to close the tool. A store is copied
once per run (`StoreCopies` on `ScanContext`): every later read of it in that run reads
the same copy, and the run deletes the folder when it ends.

### Message ids

A turn's `msg_id` decides whether a re-import stores it again. Claude Code and Codex keep
`turn_msg_ids`, a hash of the role, the content and how many identical turns came before,
taken over the redacted turn list before switch lines or off turns are removed, so ids
match those of earlier imports. The other clients hash `client`, the tool's own message id
(VS Code's request id, Copilot CLI's message id, Cursor's bubble id) and the role, so a
message the tool edits in place keeps its id; cursor-agent messages carry no id and take
`turn_msg_ids`. The thread is the session id (Cursor's composer or agent id, never the
Cursor hook's `cursor-<id>`), and each turn keeps the time the tool recorded, made strictly
increasing and clamped to now. cursor-agent records no time per message: its turns start
at the chat's creation time, one millisecond apart.

### Off-the-record turns

For a Claude Code or Codex session, `_ingest_off_record.off_view` reads the session record
(`server/cli/client_state.py`, the Python reader of the record described above) and the
offhold file, then the run ledgers through `run.list`: the import's target namespace, and
the namespace the plugin records to when it differs (`ledger_scope`, resolved once per
command: `LOOM_NAMESPACE`, `~/.loom/config.json`, the token's `saves_to`, its first
concrete namespace, else `coding`; under `LOOM_PROJECT_SCOPE=namespace`, `LOOM_PROJECT_NAME`
as given, else each session's project folder as a namespace name takes it
(`_ingest_off_record.project_namespace`) and the folder's name as given when it differs,
where an older plugin recorded). It fails closed: an unreadable record, an offhold file, a
ledger that cannot be read (an HTTP error, a full page of 200 runs, a value of the wrong
type), or a ledger off mark with more spans than the record holds skips the session
whole. Otherwise `kept_turns` keeps what the plugin's `keptTurns` sends: it drops
the turns inside a span, before `inherited_before_ms`, and after an `off-record` line no
span accounts for up to the next `on-record` line (`switch_word`, which reads a line as
the plugin's `parseSwitch` does, refusals included; a span accounts for a line it covers or
starts within two minutes after, as the plugin's `lineRecorded` reads it). It keeps the
text typed after an `on-record` whose `closes` key matches the span it ended, and strips
the switch lines, the lines the plugin refuses and the switch skill's body. A 429 from
`run.list` is waited out, up to six times. `tests/unit/test_client_state.py` runs the
plugin's `parseSwitch`, `restKey` and `keptTurns` over the cases the Python twins are
tested with.

### Batch and undo

Every turn one run writes carries `metadata.import_batch` (`imp_` and 16 hex). The server's
`conversation.undo_import` (`server/knowledge/app/conversation_undo.py`) reads the caller's
live, unsaved turns of the batch (`my_writer_list`), takes the next page of at most 10
threads and the keys one 64 KiB bound parameter carries, holds each page thread's
saved-state lease in thread order, reconciles the page's embeddings, tombstones the page
with one `ALTER TABLE … UPDATE` it waits for, inserts a version of the
`loom.conversation_threads` row of each page thread left with no live turn with its title
and the titler's refusal mark removed, and reconciles again
(`server/knowledge/store/conversation_batches.py`). The row stays live, so the titler
titles turns that reach the thread later. No later page reaches a thread whose turns are
all gone, so the call that reads the batch's last page also blanks, ten per call, the
titles a call that stopped after its mutation left (`left_titled_threads`). It answers
`more` while turns or such titles remain. Under the Postgres authority it blanks the
thread's head instead (`pg_threads.untitle`), and that scan also takes the threads whose
head's publication is still pending, keeping those whose head shows the titler's work.
A batch of `t` turns in `n` threads takes at least max(⌈t/700⌉, ⌈n/10⌉) calls, one waited
mutation each; the CLI sends them one after another, so 2,000 short sessions take at least
200 calls, about 4 to 10 minutes. A dry run counts the batch's distinct turns and threads,
and up to ten threads whose titles a stopped call left.
The op is hidden from MCP: a person undoes an import from the CLI.
