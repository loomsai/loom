# Import chat history

`loom ingest-transcript` copies an account export, a transcript file, or the sessions
coding tools keep on this machine onto the conversation plane, one thread per
conversation, so a later search can read those turns. With `--extract`, a session import
also has the server extract memories from Claude Code, Codex and Cursor sessions, as the
coding-agent plugins do for a session they capture.

An export or a session stays on disk until you import it. The import writes nothing
while the namespace has conversation logging off. Turn logging on first, import, then
read the thread back.

The examples use the stock single-user namespace `local` in org `dev`. A writer token
can import. Turning logging on takes an admin token.
[Tokens and grants](tokens-and-grants.md) covers both.

## Turn recording on

Conversation logging is off by default, and a namespace with no row is not recorded.
`conversation.import` and `conversation.append` share that check: both accept the call
and store nothing.

```console
$ loom call conversation.set_logging org=dev namespace=local enabled=true
{
  "namespace": "local",
  "enabled": true
}
```

While the switch is off, an append answers `stored: false` and `reason: "logging_disabled"`.
The dashboard's Conversations page has the same switch. See
[recording is the owner's choice](../features/conversations-and-sessions.md#recording-is-the-owners-choice).

## An account export

A `.zip` is a Claude or ChatGPT account export. Listing and a dry run read the archive
on the client and do not need logging to be on.

```console
$ loom ingest-transcript --file export.zip --list
Detected claude export: 2 conversation(s)
    1. 2026-06-01     2 msg(s)  Cache decision
    2. 2026-05-01     1 msg(s)  Deploy notes
$ loom ingest-transcript --file export.zip --namespace local --title Cache --dry-run
would ingest 2 turns across 1 claude conversation(s)
  conv-cache (2 turns): Cache decision
```

`--title`, `--since`, `--until` and `--select` apply to a zip only. `--select` takes a
listed index or a conversation id. `--list` does not need a token.

```console
$ loom ingest-transcript --file export.zip --namespace local --title Cache
✓ ingested 2 turns across 1 claude conversation(s) on local (0 skipped)
undo: loom ingest-transcript --undo imp_5e81f2c04a9d7b36 --namespace local --server-url http://localhost:7777
```

Each selected conversation is its own thread. The thread id is the export's conversation
id (`conv-cache` above) unless you pass `--thread-id`, and `--thread-id` applies only
when one conversation is selected. The turn keeps the timestamp from the export, and
its metadata carries `source_class` `imported`. A second run of the same archive writes
nothing new:

```console
$ loom ingest-transcript --file export.zip --namespace local --title Cache
✓ ingested 0 turns across 1 claude conversation(s) on local (2 skipped)
```

## Sessions on this machine

Without `--file`, the command reads the sessions these coding tools keep on this machine.
It opens every file and database read only and writes nothing beside them.

| `--client`    | Where the sessions are                                                                                                                                               |
| ------------- | -------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `claude-code` | `projects/*/*.jsonl` under `$CLAUDE_CONFIG_DIR`, default `~/.claude`                                                                                                 |
| `codex`       | `sessions/**/*.jsonl` under `$CODEX_HOME`, default `~/.codex`                                                                                                        |
| `gemini`      | `tmp/<project>/chats/session-*.json` and `.jsonl` under `~/.gemini` (`$GEMINI_CLI_HOME` replaces `~`) and `~/.cache/.gemini`                                         |
| `opencode`    | the `opencode*.db` store (or `$OPENCODE_DB`) and the older `storage/` folder under `$XDG_DATA_HOME/opencode`, default `~/.local/share/opencode`                      |
| `vscode`      | GitHub Copilot chat in VS Code: `workspaceStorage/*/chatSessions/` and `globalStorage/emptyWindowChatSessions/` in the user folder of `Code` and `Code - Insiders`   |
| `copilot-cli` | `session-state/*/events.jsonl` and the older flat `session-state/*.jsonl` under `$COPILOT_HOME`, default `~/.copilot`                                                |
| `cursor`      | the Cursor IDE's `globalStorage/state.vscdb` in the user folder of `Cursor`, and cursor-agent's `chats/*/*/store.db` under `$CURSOR_CONFIG_DIR`, default `~/.cursor` |

A user folder is `<config>/<product>/User`, where `<config>` is `$XDG_CONFIG_HOME` (default
`~/.config`) on Linux, `~/Library/Application Support` on macOS and `%APPDATA%` on Windows.

A session import is a dry run unless you pass `--apply`. With no other flag it takes the
sessions of the current checkout: the nearest folder at or above the current directory
that holds `.git` (the current directory itself outside a checkout), and its subfolders.
The project of a VS Code or Cursor session in a remote window (Remote-SSH, WSL, a dev
container) is the window's URI, which is in no local checkout: `--discover` takes it, and
so does `--project` with the URI or its last path component.

- `--project` names another project, by path or by its last path component, and can be
  repeated. `--discover` takes every project.
- `--client` keeps the sessions of one client and can be repeated.
- `--since` keeps sessions whose last turn is on or after a day, `--until` those whose
  first turn is on or before one (`YYYY-MM-DD`), and `--newest N` the N newest.
- `--retention-days N` drops sessions whose last turn is older than N days. The tighter of
  it and the namespace's conversation retention wins; `0` uses the namespace's alone.

```console
$ loom ingest-transcript --namespace local
importing sessions of /home/me/src/my-app (--project chooses another, --discover lists every project)
target: namespace local: your own namespace: only you read these sessions
off-the-record marks: run ledgers of local and coding (where the coding-agent plugin records)
/home/me/src/my-app  (2 sessions)
  gemini  0c5e3f2a-9d41-4b7e-a2f6-1d8b7c3e5a90  2026-11-30  6 turns  9.1 KiB
  claude-code  5d1c2b8e-3a6f-4e21-9b0d-7f4c8a2e6d13  2026-11-28  14 turns  48.2 KiB  (2 kept off the record)
would import 2 session(s) (20 turns; 2 kept off the record; 0 skipped; 0 past retention) into local
would queue no extraction: --extract has the server extract memories from the 1 claude-code session(s) (memory.set_from_messages, which calls the server's model); a later run does not extract the turns this one stores
dry run: nothing was written; re-run with --apply to write
```

The `target` line says who reads what you import: only you in your own namespace,
otherwise how many people and agents hold a grant on it. With logging off the command
prints `Record conversations is off for <namespace>, so nothing is stored.` and who turns
it on, and exits 0. `--apply` needs a token and `--namespace`, and prints a line per
session:

```console
$ loom ingest-transcript --namespace local --apply
...
importing 2 session(s) into local (0 past retention)
[1/2] claude-code 5d1c2b8e-3a6f-4e21-9b0d-7f4c8a2e6d13: 14 new, 0 already stored, 0 skipped, 2 kept off the record
[2/2] gemini 0c5e3f2a-9d41-4b7e-a2f6-1d8b7c3e5a90: 6 new, 0 already stored, 0 skipped
✓ imported 2 session(s) (20 new turns) into local
undo: loom ingest-transcript --undo imp_3c0d9a71e25b4f86 --namespace local --server-url http://localhost:7777
```

Sessions are imported oldest first, by their last turn. Each session is one thread, whose
id is the session id. Each turn keeps the time the tool
recorded and carries `source_class` `imported`, the client id in `metadata.source` and the
run's batch id in `metadata.import_batch`. A second run writes only the turns that are
new. While a scan or the off-the-record check runs longer than two seconds, a terminal
shows one status line on standard error, cleared before any other line; a pipe or a file
gets none. A run or a dry run whose answers name fields the server did not apply, or a
part it could not read, prints after its output, on standard error, one line for each
distinct list of fields and one for each part, with the number of calls that carried it:
`not applied by the server: <field>, ... (in <n> calls)` or
`degraded: <entry> (in <n> calls)`. A dry run's `dry run:` line follows them.

A Claude Code or Codex session that the plugin already recorded in the target namespace
is skipped whole, with `skipped: already recorded in <namespace> by another agent, such
as the coding-agent plugin` on its line: its thread there holds more turns from other
agents than from the import's own `--agent`. A Cursor conversation's thread is its
composer or agent id, so one the
[Cursor hook](../features/integrations/cursor.md#transcript-capture) captured into
`cursor-<id>` is imported as a second thread.

The import knows a session the plugin captured only by the plugin's turns in its thread.
The plugins extract a session whether or not conversation logging is on, and logging is
off by default, so a session the plugin captured before you turned logging on has no
turns there: the import stores it, and with `--extract` queues its extraction again, one
more model call per window. To leave those sessions out of the extraction, run the import
with `--extract` and `--until` set to the day before the plugin was installed, then again
without `--extract` and with `--since` set to that day.

`--agent` names the one agent the import writes as. It refuses `*` and `-`, and the agent
the plugin records a Claude Code or Codex session as (`LOOM_AGENT`, `agent` in
`~/.loom/config.json`, else `claude-code` or `codex`) while the run reads that client's
sessions: under it the thread would hold no other agent's turns, so the import could not
tell a session the plugin recorded.

A session whose last turn is less than five minutes old, or whose file changed in the
last five minutes when the file holds that session alone, is taken for one its tool is
still writing: it is left out and named on a `left out N session(s) still being written`
line, unless `--since` or `--until` leaves it out anyway. A cursor-agent chat's
`store.db` holds that chat alone, so its time counts, and so does the time of its
`store.db-wal` beside it. Cursor's `state.vscdb` and an opencode database hold every
session of their tool and change whenever it writes any of them, so for their sessions
only the last turn's time counts. Run the import again once the session is closed.

### Memories from the imported sessions

With `--extract`, `--apply` also queues, for each Claude Code, Codex or Cursor session, a
`memory.set_from_messages` call per window of turns, as the plugins do: up to 200 turns
and 120,000 characters a window, each message cut to 6,000 characters, with up to 20
earlier turns of the session as context, none of them older than the namespace's
conversation retention. A window shorter than two turns, without a user turn, or under 40
bytes of text is not sent. When the last window of a long session would be one of those
(its 201st turn alone, or the turns after its last prompt), the window before it gives up
as few turns as make it one the plugins send. Turns a session gained since an earlier run
that make no such window alone, such as a prompt or a reply alone, are still sent as one
when they hold 40 bytes of text and would make one with the stored turns before them,
which ride as its context only. Left out, the gained turns would never be extracted,
since a later run finds them stored. A gain under 40 bytes, such as a short instruction
(`use pnpm, not npm`), and the prompt of a session imported before its reply existed are
written without extraction, and a later window carries them only as context, so they
are never extracted; the plugins hold such a turn and send it with the turns after it.
The other clients' sessions import their turns only.

```console
$ loom ingest-transcript --namespace local --extract --apply
...
importing 2 session(s) into local (0 past retention)
[1/2] claude-code 5d1c2b8e-3a6f-4e21-9b0d-7f4c8a2e6d13: 14 new, 0 already stored, 0 skipped, 2 kept off the record, 1 queued for extraction
[2/2] gemini 0c5e3f2a-9d41-4b7e-a2f6-1d8b7c3e5a90: 6 new, 0 already stored, 0 skipped
✓ imported 2 session(s) (20 new turns) into local
queued 1 extraction call(s): the server extracts memories from them in the background, tagged import-batch:imp_3c0d9a71e25b4f86
undo: loom ingest-transcript --undo imp_3c0d9a71e25b4f86 --namespace local --server-url http://localhost:7777
```

A session's windows are queued in order, each carrying the date of its last turn, and the
server takes a namespace's queued calls in the order queued, so it reads each session in
the order it was said. Sessions are taken in the order of their last turns and are not
interleaved: of two sessions that overlap in time, the server reads the one that ended
first in full, then the other, whose first turns may be older. The dry run with
`--extract` says how many calls `--apply --extract` would queue: each one calls the
server's model. With a token and `--namespace` it first checks, as `--apply` does, that
the server's build takes the declared class, and names the sessions `--apply` would hold
back when it does not (below). Whether the server has the setting below on, no call of a
dry run reads, so its count assumes it is.

Every memory the server stores from them carries `source_class` `imported` and the tags
`source:<client>` and `import-batch:<batch id>`. While the session's folder is still on
this machine, they also carry the tags the plugins stamp in their default project scope:
`project:<name>`, the name of the folder's checkout (or of the folder outside one), and,
when the checkout's remote has a repository identity
([how Loom reads a repository reference](../features/code-index/repositories.md#how-loom-reads-a-repository-reference)),
`repo:<id>` from that remote: the id the plugins stamp from it. The plugins name no
repository for a remote of more than 1,024 characters once read (its user info is not
counted), a bound the import does not have.
`LOOM_PROJECT_NAME` and
`LOOM_REPO_REMOTE` in the shell that runs the import apply to the checkout it runs in
alone, not to a repository nested in it, as the plugin applies them to the session it runs
in. The import does not know the branch a session ran on or its line of work, so it sends
no `branch:` or `lineage:` tag and no run id. It sends no capture review fields either: a
memory it stores is served without waiting for your review, even with capture review on
(`LOOM_CAPTURE_REVIEW`, or `capture_review` in `~/.loom/config.json`), so that an import
of many windows does not push your plugin captures out of the review queue. A request to
forget in an imported session retires what the same session's earlier windows stored,
which was said before it, and no memory another session or agent stored, which may hold
what you said after it. A window the server fails to extract is retried after the
session's later windows, so a request to forget in a later window does not retire what
that window stores on its retry. A decision in an imported session is stored as a new
memory rather than a new version of a stored idea.

The server must take the declared class, and have
[`LOOM_MEMORY_EXTRACT_DECLARED_SOURCE_CLASS`](../reference/configuration.md#extraction)
on. A later run does not extract turns it finds stored, so `--apply --extract` writes no
turn it would extract while the server cannot store its memories `imported`. It learns
that from the capability check before the first session, when the server's build does not
take the field (`this server does not take source_class on memory.set_from_messages`), or
from the answer to a window: the setting's refusal (`extraction is off on this server`),
or a replica that ignored the field (below). From then on it skips each session that has
a window to extract as `not imported: <cause>`, and the rest of the session it was
importing. It imports the other clients' sessions, and the sessions with nothing to
extract, such as one whose turns the namespace holds already, and exits with code 4 after
a line that names the cause, the operator's step and the run without `--extract`. Run it
again once the server takes the field with the setting on, or without `--extract` to
import the turns only. A rerun extracts only the turns the session gained since.

A run that queued an extraction call and then stopped, after an error or Ctrl-C, still
prints its `queued` line with the batch's tag: the server extracts those calls whatever
ended the run.

During a rolling upgrade, the replica that answers the import's capability check may take
the field while the one that takes a call does not. That replica queues the call, and the
memories from it are stored `extracted`. The import names that call's queue id, writes
that window's turns, so a rerun does not queue it again, and holds back the rest as above,
with the cause `a server replica that does not take source_class on
memory.set_from_messages queued a call`. It exits with code 4 even when that was the last
window, or when recording then turned out to be off, after a line that names the queue ids
of those calls and the batch's tag, which their memories carry. A run that stops on an
error or on Ctrl-C keeps its own exit code and prints the same line.

### Undo an import

An import that wrote a turn ends with its `undo:` line, and so does one that stops on a
turn the server may have stored (no answer, an error, or an answer that ignored `ts` or
`source_class`) or that Ctrl-C stops after it sent a turn. A run that stops because no
request could be built from the server's address prints no `undo:` line. The line names
the server the import wrote to, the `--profile` it was given and the `--org`, when it is
not the token's or when the import was given a `--token` that names an org, so the
command reaches the batch from any shell. It carries no token: run it
signed in as you were for the import. `--undo` with the batch id removes the turns that
run wrote. Alone it counts them and the sessions it changes, which include up to 10 that
a stopped `--apply` emptied but left titled; `--apply` removes them and blanks every such
title:

```console
$ loom ingest-transcript --undo imp_3c0d9a71e25b4f86 --namespace local --server-url http://localhost:7777
would remove 20 turns of batch imp_3c0d9a71e25b4f86 from local and change 2 threads (turns or titles); turns removed this way are not imported again by a later run
$ loom ingest-transcript --undo imp_3c0d9a71e25b4f86 --namespace local --server-url http://localhost:7777 --apply
removed 20 turns…
✓ removed 20 turns of batch imp_3c0d9a71e25b4f86 from local
```

It removes turns, not the memories extracted from them. Those carry the batch's tag and
are stored under the import's agent and the session's id: `memory.list` with `agent`
`ingest-cli` (or the run's `--agent`, or `*`), `session_id` `*` and `tags`
`import-batch:<batch id>` lists them, and `memory.delete` removes one. A later import
that takes the same session neither stores nor extracts the removed turns: it sends them
again, since it reads them as turns not stored yet, and the server leaves a removed turn
out of the extraction, so a window of removed turns alone is not queued.

It removes only turns you wrote and nobody saved. A session left with no turn loses
its title too, and the titler can title it again once new turns of it are imported. One
request removes the turns of at most 10 sessions and about 700 turns, so a batch takes as
many requests as the larger count needs. After an error or Ctrl-C, run the same command
again to remove the rest and the titles of the sessions the stopped run emptied. A removed
turn stays as a tombstone, and the server stores no turn its tombstone holds, so
importing the same session again counts those turns as skipped.

### Turns kept off the record

A Claude Code or Codex session can hold turns its person kept
[off the record](../features/integrations/claude-code.md#off-the-record). The import
leaves out every turn inside a span of the session's record under
`~/.loom/state/sessions/`, every turn from before the time its copied history ends, and
every turn after a `loom: off-record` line that no span records, up to the next
`loom: on-record` line, as the plugin leaves them out of what it sends. Text typed after
`loom: on-record` in the prompt that ended a span is imported. It removes the switch
lines. The listing and the progress lines count the turns left out.

A session is skipped whole, with its reason on its line, when:

- its record cannot be read (`its off-the-record record under ~/.loom/state cannot be read (<reason>)`);
- the plugin could not write a span durably (`Loom could not record its off-the-record span durably`);
- a run ledger marks it off and this machine holds no span record for it;
- a run ledger cannot be read (`the run ledger of namespace '<namespace>' could not be read to check for off-the-record marks`), naming the first one that could not be read;
- the plugin names its ledger after the session's project folder and the session records no folder (`the plugin names its run ledger after the session's project folder, which the session does not record, so its off-the-record marks could not be checked`).

The ledgers read are those of the target namespace and of the namespace the plugin records
to; where the plugin names that namespace after the project folder, also the one of the
folder's name as given, where an older plugin recorded. Without a token, a dry run checks the local record only and its summary ends
`; run ledger not checked without a token`.

### How a store is read

A JSON or JSONL file is read as it is. A SQLite store is opened read only: in place while
the tool holds it in write-ahead-log mode (taking a read mark in the store's `-shm`
index, as any reader does), and as immutable while it is closed, kept only when the file
did not change during the read. Otherwise, or when the file changed, the
store is copied to a private temporary folder and read there, after
`copying <path> (<size>) to read it while <tool> holds it`. A store over 2 GiB is not
copied: the line says to close the tool and run again. A file or store in a format the
command does not know is listed on standard error (`skipped <path>: <reason>`) and the
rest are read.

### What a session's turns hold

A Claude Code or Codex session's turns are the person's prompts and the assistant's text.
They also hold the rows Claude Code writes as user turns: the body of a slash command or
of a skill, whether the person ran it or the model loaded it, and the notes of an active
goal (`Goal check-in: …`).

In a Claude Code session, a pasted image is an `[image: <media type>]` line, with its URL
after the type when it was given by URL. The images a tool returned are one `tool` turn,
`[image: <N> image results returned by a tool]` (for one image,
`[image: 1 image result returned by a tool]`). A `loom:` switch is read from a prompt's
text, so an image pasted before it does not hide it. An image in a Codex session leaves
no line, and a Codex message of images alone is not a turn.

A session's turns leave out:

- tool calls and their other results;
- a subagent's turns and the summary a compaction writes;
- hook feedback, and the caveat Claude Code writes before a local command's output;
- the rows older Claude Code builds wrote for an @-mentioned file
  (`Called the Read tool with the following input: …`, then
  `Result of calling the Read tool: …` with the file's text);
- any other row Claude Code writes that opens with a tag or with a `loom:` switch, since
  only the person's own prompt turns the record off or on;
- the blocks the client wraps around a prompt (`<system-reminder>`, `<command-name>`,
  bash mode's `<bash-input>` and `<bash-stdout>`);
- the `AGENTS.md` instructions Codex sends as a user message.

## One file

A `.md` file is alternating `# user` and `# assistant` sections (also `# system` and
`# tool`). A `.json` file is an array of `{role, content}`. A `.jsonl` file is a Claude
Code or Codex session, imported as a session import imports it: with the times the tool
recorded, and without the turns kept off the record. `--file` writes without `--apply`;
`--dry-run` counts turns and names the thread. Without `--thread-id` the thread id is
`ingest-` plus the first 16 hex characters of a hash of the resolved file path, so moving
the file starts a new thread. A file import does not queue extraction.

```console
$ loom ingest-transcript --file notes.md --namespace local --dry-run
would ingest 2 turns into thread ingest-6b36fd0e6c333f63
  [0] 44 bytes
  [1] 72 bytes
$ loom ingest-transcript --file notes.md --namespace local --thread-id notes-demo
✓ ingested 2 turns into thread notes-demo on local
undo: loom ingest-transcript --undo imp_9b2e4c61d07a3f58 --namespace local --server-url http://localhost:7777
$ loom ingest-transcript --file notes.md --namespace local --thread-id notes-demo
✓ ingested 0 turns into thread notes-demo on local
```

The CLI writes as `--agent` (default `ingest-cli`), and every turn carries the run's batch
id, so `--undo` removes a file's import too. A `.jsonl` file records `source_class`
`imported`. A markdown file and a JSON array do not, and their turns are stamped at import
time.

## Check the import

`conversation.threads` lists recent threads. Its `window_days` defaults to 30 and cannot
exceed 365. An export, a session or a `.jsonl` file keeps the times its turns were
written, so one older than that window is stored and still absent from the default list
until `window_days` is widened; a session import says how many of its sessions that
holds. A markdown file or a JSON array is stamped at import time and is in the default
list at once.

```console
$ loom call conversation.threads org=dev namespace=local agent='*' window_days=365
```

The thread you imported is in `threads`, with `agent` `ingest-cli` unless you passed
another `--agent`. Read it back with `conversation.get` (`include_messages` true) or
`conversation.list`. Search it with `conversation.search`, or from a coding agent with
`loom_search`, whose conversations section is that search. A hit carries `ref`,
`thread_id`, `msg_id`, `said`, `content_excerpt`, `ts` and `title`, and `namespace` when it
is not the one searched. Pass `agent` `*` when the turns were written as `ingest-cli` and
the caller is another agent.

Ranking and the excerpt length are in
[searching past sessions](../features/conversations-and-sessions.md#searching-past-sessions).
`conversation.get` is not on the default MCP tool list; call it by name through `loom_op`
(`{"op": "conversation.get", "arguments": {...}}`). See
[`conversation.get`](../reference/operations/conversation.md#conversationget).

## Limits

- **Logging off stores nothing.** A session import reads the switch first; a zip or a
  file import stops at the first turn the server does not store and prints
  `stopped after 0 turn(s)`. Both print
  `Record conversations is off for <namespace>, so nothing is stored.` with who turns it
  on, and exit 0. Turn logging on and run the same command again: the turns were never
  stored, so the second run writes them. Logging turned off during a session import
  stops it at the first turn refused, the same way, and exits 4 when a replica that
  ignores `source_class` had queued a call (above). With `--extract` the server refuses
  a window's extraction while logging is off, and the run stops before it writes that
  window's turns. A window queued as logging was turned off, before the server saw the
  change, is extracted whole, and the second run extracts its refused turns again.
- **A zip turn is redacted and cut on the client** before the request. The client
  redacts private keys, tokens, secret assignments, and the caller's own token, then
  cuts the text to
  [`LOOM_TRANSCRIPT_EXPORT_MAX_CONTENT_CHARS`](../reference/configuration.md#transcript-export-import)
  (8000). A `.jsonl` file and a session import run the same redaction and are not cut
  to that cap. A markdown file and a JSON array are sent as parsed: no redaction
  and no cap.
- **The default thread list is 30 days.** Widen `window_days` to see an older export.
  `conversation.get` and `conversation.search` still find those turns.
- **Conversation retention drops a turn that is already too old.** The default is no
  limit: [`LOOM_RETENTION_CONVERSATIONS_DAYS`](../reference/configuration.md#retention)
  is 0, and a namespace `retention_days` of 0 inherits it. When either is positive, a
  turn whose timestamp is older than that many days is not stored. A zip import uses
  `conversation.import`, which answers `stored: false`, `reason: "deleted"`, and counts
  that turn in its skipped number. A session import drops those sessions first and
  prints how many were past retention.
- **A repeated import skips turns it already stored.** It does not refresh a turn whose
  text you edited in the file. Delete the session first
  ([`conversation.delete`](../reference/operations/conversation.md#conversationdelete),
  as the writer who imported it or an admin) if you need to load a corrected copy. A
  deleted session, or one an erasure removed, leaves no turn behind, so a later session
  import stores it again, and with `--extract` extracts it again.
- **A turn whose embed failed is found by its words only.** The import still stores it,
  and prints `N turn(s) not searchable by meaning (embed failed)` after its summary (and
  in the line of each session). A session or zip import, or a `.jsonl` file, embeds those
  turns when you run the same command again within the namespace's retention. A markdown
  or JSON file goes through `conversation.append`, which does not embed a turn it
  already stored.
- **Codex archived sessions are not read.** Codex moves an archived session out of
  `sessions/`; import one with `--file`.
- **cursor-agent records no time per message.** Its turns start at the time the chat was
  created, one millisecond apart, in their order.
- **A session changed in the last five minutes is left out.** VS Code chat and opencode
  also leave out an answer still being written. A session whose tool keeps writing past
  that time without a new turn, such as a long tool call, can still be stored cut short,
  and a later run does not replace a stored turn. Let the answer finish first, or delete
  the thread and import it again.
- **A Cursor conversation's size is its record's.** A listing shows the size of its
  `composerData` row, not of its messages. A scan reads no message except the first one of
  a conversation the composer headers place in no folder, to find its project.
- **Turns an earlier build imported keep their import time.** A later import finds them
  stored and leaves them as they are. Delete the thread and import it again to give its
  turns the times the tool recorded.
- **The plugin's namespace is resolved in this shell.** The import reads `LOOM_NAMESPACE`,
  `~/.loom/config.json` and its own token, as the plugin does. A session the plugin
  recorded under another namespace is checked against its local span record only.
- **Extraction runs on the server's model** for every window `--apply --extract` queues.
  A turn older than the namespace's conversation retention is neither stored nor sent for
  extraction. See [extraction](../features/memory/extraction.md).
- **Stored turns are not extracted later.** `--extract` cuts its windows from the turns
  the namespace does not hold yet, so it does not extract a session whose turns a run
  without `--extract` stored, or an earlier build of the command. To extract one, delete
  the session with
  [`conversation.delete`](../reference/operations/conversation.md#conversationdelete) and
  import it again with `--extract`.
- **`--extract` reads every stored turn of the sessions it takes.** To find the turns not
  stored yet, it reads each session's thread in full, the text of every turn included,
  in the dry run as in `--apply`. A rerun over months of imported sessions downloads
  each of them again; narrow it with `--since`, `--project` or `--client`.
- **What the session's own Loom calls wrote can be stored again.** The plugins send the
  text a session's Loom tool calls wrote or were served with each window, and the server
  drops a fact that restates it. The import reads turns, not tool calls, so it sends
  none: a fact a session wrote with `memory.set`, or read back from Loom, can be stored
  again as `imported`. Find it by the batch's tag and delete it with `memory.delete`.
- **A retried window is extracted after the later ones.** When the server's extraction
  of a window fails, it tries again after a wait, and meanwhile extracts the session's
  later windows. A request to forget in one of those finds nothing of the failed window
  yet, so what the retry stores stays. Find it by the batch's tag and delete it with
  `memory.delete`.

## Related

- [Conversations and sessions](../features/conversations-and-sessions.md)
- [Search your past sessions](../features/integrations/claude-code.md#search-your-past-sessions)
  in the coding-agent plugins
- [CLI reference](../reference/cli.md) for the `ingest-transcript` command
