---
description: Connect Gemini CLI to one Loom server so it shares the team's memories and code index over MCP.
seo:
  title: "Gemini CLI memory extension: shared memory and a code index with ClickHouse Loom"
---

# Gemini CLI

Gemini CLI shares a team's memories and code index by connecting to the same Loom server
over MCP. A memory another client saved in a namespace this token can read is searchable
here. A lesson saved from Gemini CLI is readable by a client whose token can read the
namespace it was saved in.

Gemini CLI has no capture hooks. A memory is written when the agent calls a save tool.
To store a finished transcript, wire a
[transcript template](index.md#transcript-capture-hooks) yourself.

## Install the extension

```bash
gemini extensions install https://github.com/ClickHouse/loom --ref v1.4.1
```

The command pins a release that contains the extension manifest (`gemini-extension.json`).
An unpinned install follows the repository's latest release. `--ref <tag-or-branch>`
selects another revision. Restart Gemini CLI afterwards. An install does not apply to
the session that is already open.

The install asks for two values:

| Setting      | Value                                                                                                                                             |
| ------------ | ------------------------------------------------------------------------------------------------------------------------------------------------- |
| Loom MCP URL | `http://localhost:7777/mcp?toolset=coding` on a single-user server on this machine. On a team server, `https://<your server>/mcp?toolset=coding`. |
| Loom token   | Empty on a single-user server on this machine. On a team server, a token from **Settings → Tokens**.                                              |

The install prompt's example for a team server has no query string. Add
`?toolset=coding`. The default toolset lists no code tools unless the server sets
`LOOM_MCP_CODE_TOOLS=true` ([toolsets](../../reference/mcp.md#toolsets)).

`gemini extensions config clickhouse-loom` changes the two values later. A scripted
install passes `--skip-settings` and writes `LOOM_MCP_URL` and `LOOM_API_KEY` to
`~/.gemini/extensions/clickhouse-loom/.env`.

Gemini CLI loads every skill in the repository's `skills/` folder: `loom`,
`loom-memory`, `loom-code` and `loom-status`
([extension skills](https://geminicli.com/docs/extensions/reference/)).

## Or add a plain MCP entry

```bash
gemini mcp add --transport http loom "http://localhost:7777/mcp?toolset=coding"
```

Add `--header "Authorization: Bearer <JWT>"` for a team server.
`loom install --client gemini` writes `httpUrl`, an `Authorization` header and an
`X-Loom-Client: gemini` header into `~/.gemini/settings.json`
([`loom install`](mcp-clients.md#wire-a-client-with-loom-install)). It requires a token.
Gemini CLI is a coding client, so the URL includes `?toolset=coding` unless you pass
another `--toolset`. If that file contains comments, `loom install` writes nothing and
prints the entry to add by hand.

On a single-user server, prefer `gemini mcp add` without a header. The extension with an
empty token still sends `Authorization: Bearer`. Open mode accepts that header and logs
a warning for each request. A team server answers 401.

## Add the code hook

`loom install --client gemini` also installs Loom's code hook, unless you pass
`--no-hook`. Before `read_file`, `grep_search`, `search_file_content` or
`run_shell_command` runs, the hook checks the call, and answers a whole-file read of a
large file or a one-file symbol search from the code index when the file is unchanged since
the indexed commit; Gemini CLI gives the model the answer as the call's refusal reason.
Support is experimental; the version it was checked with is in the
[client table](../code-index/agent-use.md#clients-with-a-code-hook).

The command copies the hook to `~/.loom/code-hook/<version>/` and adds `BeforeTool` and
`SessionEnd` entries named `loom-code-hook` under `hooks` in `~/.gemini/settings.json`.
They run that copy with the Node binary on `PATH`, which must be Node 18 or newer, on macOS
or Linux. `loom install --remove --client gemini` takes out those entries and the MCP entry
it wrote. [Code hook in other clients](../../guides/code-hook-in-other-clients.md) covers
what the hook records and how to turn it off.

## Tell the agent when to call Loom

Put the [agent instructions](agent-instructions.md#where-each-client-reads-it) block in
`GEMINI.md` at the repository root. Gemini CLI loads that file by default. Set
`context.fileName` in `settings.json` to a list that includes `AGENTS.md` when the block
lives there
([context files](https://github.com/google-gemini/gemini-cli/blob/main/docs/cli/gemini-md.md)).

## Check it

`gemini mcp list` shows `loom` as connected once the URL and token are right. Gemini
lists a server as disabled in a folder it does not trust. To check save and recall
across clients, follow
[verify shared memory through MCP](mcp-clients.md#verify-shared-memory-through-mcp).

## Related

- [MCP clients](mcp-clients.md#other-editors-and-agents): the client table, including which
  Gemini CLI build was checked.
- [Code index](../code-index/overview.md).
- [Code hook in other clients](../../guides/code-hook-in-other-clients.md).
- [Memory linked to code](../../use-cases/memory-linked-to-code.md).
