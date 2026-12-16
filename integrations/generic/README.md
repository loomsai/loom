# Generic transcript ingest

`ingest.sh` hands one exported chat transcript to `loom ingest-transcript`,
which posts each turn to `conversation.append` as one thread. Use it for any
tool that can export a chat to a file (Aider, Continue, OpenCode, JetBrains AI),
after the session or from that tool's own hook. Continue is no longer actively
maintained.

```bash
LOOM_NAMESPACE=my-namespace integrations/generic/ingest.sh --dry-run session.md
LOOM_NAMESPACE=my-namespace integrations/generic/ingest.sh session.md
```

## Input

| Format            | Shape                                                                                                   |
| ----------------- | ------------------------------------------------------------------------------------------------------- |
| `.json`           | a top-level array of `{"role": ..., "content": ...}` objects                                            |
| `.md`/`.markdown` | `# user` / `# assistant` (also `# system`, `# tool`) H1 headers; a turn is the text between two headers |

Anything else is refused before the CLI runs, as is a file over
`LOOM_INGEST_MAX_BYTES` (default 16 MiB). The CLI parses the whole file before
it sends the first turn, so a malformed item sends nothing.

## Environment

| Variable                | Default                 | Meaning                                                                                                                                                                                |
| ----------------------- | ----------------------- | -------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `LOOM_NAMESPACE`        | required                | namespace the thread is written to                                                                                                                                                     |
| `LOOM_API_KEY`          | resolved by the command | the token, which `loom ingest-transcript` reads from this variable first, never from argv; unset, the command resolves it ([where it runs](../../docs/reference/cli.md#where-it-runs)) |
| `LOOM_BASE_URL`         | resolved by the command | the Loom server, which `loom ingest-transcript` reads from this variable first; unset, the command resolves it (the same section)                                                      |
| `LOOM_AGENT`            | `generic`               | `agent` on the conversation rows                                                                                                                                                       |
| `LOOM_BIN`              | `loom`                  | the CLI to run                                                                                                                                                                         |
| `LOOM_INGEST_MAX_BYTES` | `16777216`              | size limit                                                                                                                                                                             |

`loom` first loads the `.env` of the working directory (or the file
`LOOM_ENV_FILE` names; empty for none) into its environment, without replacing
a variable the shell already holds. A `LOOM_BASE_URL`, `LOOM_API_KEY` or
`LOOM_API_KEY_FILE` in that file therefore counts as set for the command, ahead
of a stored `loom login` session, while the dry run still reads
`chosen by loom ingest-transcript`: the script reads no such file.

The writer is whoever the token names. Turns are stored only when the
namespace has conversation logging on (`conversation.set_logging`), and are
not mined for memories.

## Behaviour

- `--dry-run` prints five lines and sends nothing: `server:`, `namespace:`,
  `token:`, `file:` with its size, and the CLI's turn count. The server line
  is the address followed by `(LOOM_BASE_URL)` when that variable gives it, or
  the variable's name and a note that the address is not shown, for an address
  that holds `@`, `?` or `#`. The token line is `LOOM_API_KEY` when that
  variable gives it, never the token. A variable that is unset or holds only
  spaces, tabs or line breaks gives nothing, and its line reads
  `chosen by loom ingest-transcript`: the script hands the command no server
  and no token, so it names no other source. The command also reads a value of
  other Unicode white space, such as a no-break space, as unset, and for such
  a value the dry run can still name the variable. The dry run does not check
  that a token exists. It never prints transcript text; a parse error names
  the item index or JSON position only.
- `--thread-id ID` sets the thread. The default is a hash of the file's
  resolved path, so running the same file again, edited or not, appends to the
  same thread, and turns that already landed are skipped by `msg_id` (a hash
  of the turn's role, its text and how many identical turns come before it).
- A failure part-way (network, HTTP error) stops at that turn; the turns
  before it stay written. Run the same command again to finish: the landed
  turns are skipped. If the file moved in between, pass the same
  `--thread-id` both times.

| Exit | Meaning                                                                                                                                                                       |
| ---- | ----------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| 0    | ingested (or the dry run parsed)                                                                                                                                              |
| 2    | usage, a missing namespace or CLI, or the command's refusal of a run it finds no token for: the script takes no `--token`, so sign in with `loom login` or set `LOOM_API_KEY` |
| 3    | the file is missing or unreadable                                                                                                                                             |
| 4    | unsupported format, over the size limit, or a malformed transcript                                                                                                            |
| 5    | no turns parsed                                                                                                                                                               |
| 6, 7 | an HTTP error or a network error from the server at some turn                                                                                                                 |
| 1    | the server stopped answering part-way, or a stored `loom login` session could not give a token                                                                                |

## Test

`integrations/generic/test.sh` checks the argument, identity, format and size
gates and the dry run's `server:` and `token:` lines against a fake CLI, and,
with `PYTHON` set to a Loom virtualenv's Python, the dry run through the real
CLI.
