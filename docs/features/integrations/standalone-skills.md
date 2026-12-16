# Skills without the plugin

Loom's memory, code and status skills install on their own in a client that has no Loom
plugin: an agent that reads a skills folder on disk, or a chat client that takes an
uploaded zip. This page says which route fits which client, how to install the skills,
what they cannot do without the plugin's hooks, and how a copy that has fallen behind the
server is noticed and replaced.

## Which route

| You use Loom from                                                                                                      | Route                                                                                                   | What you get                                                                                                                           | How it updates                              |
| ---------------------------------------------------------------------------------------------------------------------- | ------------------------------------------------------------------------------------------------------- | -------------------------------------------------------------------------------------------------------------------------------------- | ------------------------------------------- |
| Claude Code or Codex                                                                                                   | the plugin: [Claude Code](claude-code.md), [Codex](codex.md)                                            | the skills, and hooks that capture the session and put memories in front of the model at session start, on a prompt and before an edit | the client's plugin manager                 |
| Any client connected to the MCP server, an SDK or HTTP                                                                 | the server's guide: the experimental [`mentor.guide`](../../reference/operations/mentor.md#mentorguide) | the `loom` guide as text in a reply, always the server's own version; nothing is installed and nothing loads it for the model          | with the server                             |
| A client that loads skills served over MCP                                                                             | the server's skills ([MCP clients](mcp-clients.md#skills-from-the-server))                              | `loom-memory` and `loom-code`, listed under the server's name; no file is installed                                                    | with the server                             |
| An agent that reads a skills folder and has no Loom plugin, run interactively, through an SDK or as a headless command | a skills folder ([below](#install-in-a-skills-folder))                                                  | `loom-memory`, `loom-code` and `loom-status` as files the agent loads by their descriptions                                            | by hand, [below](#a-copy-that-falls-behind) |
| A chat client that takes uploaded skills                                                                               | a zip per skill ([below](#upload-to-a-chat-client))                                                     | the same three skills                                                                                                                  | by hand, [below](#a-copy-that-falls-behind) |

An agent run through an SDK or a headless command reads skills from the folders its
settings load. It does not read a guide the server serves unless its prompt calls
`mentor.guide`, so the skills folder is the route that puts Loom's guidance in such a run.

Use one route per client. The plugin, the skills folder and the server carry skills of
the same names, and a client with two of them lists each shared one twice.

These routes carry the skills built into Loom. A skill a namespace published reaches a
skills folder another way:
[`loom skill pull`](../skills.md#pull-a-skill-to-a-folder) writes it there with a lock
file, and `loom skill status` says when that copy is behind the published revision.

## The skills

The repository's `skills/` folder holds them, and each release attaches them as zips.
The zip names carry no version, so these links download the latest release's:

| File                                                                                             | Holds                                                                                                         |
| ------------------------------------------------------------------------------------------------ | ------------------------------------------------------------------------------------------------------------- |
| [`loom-skills.zip`](https://github.com/ClickHouse/loom/releases/latest/download/loom-skills.zip) | all three skill directories, to unpack into a skills folder                                                   |
| [`loom-memory.zip`](https://github.com/ClickHouse/loom/releases/latest/download/loom-memory.zip) | `loom-memory`: what to save, the shape of a write, how to read Loom's answer, the review at the end of a task |
| [`loom-code.zip`](https://github.com/ClickHouse/loom/releases/latest/download/loom-code.zip)     | `loom-code`: which code-index tool answers which question, and when to work locally instead                   |
| [`loom-status.zip`](https://github.com/ClickHouse/loom/releases/latest/download/loom-status.zip) | `loom-status`: why Loom is quiet (connection, token, grant, version), checked through ops alone               |

A skill is a directory in the Agent Skills format: `SKILL.md` with `name`, `description`,
`license` and `metadata.version` in its frontmatter and nothing else, and a `reference.md`
beside it where the skill has one. A zip adds the license. A client sends each installed
skill's description with every request, so each is at most 200 characters, which is also
the longest a chat client's upload accepts; the body is read only when the model uses the
skill. The skills name ops and MCP tools only; they run no script.

The skills need Loom connected in the same client: [MCP clients](mcp-clients.md) for an
agent, [hosted builders and chat apps](mcp-clients.md#hosted-builders-and-chat-apps) for a
chat client's custom connector.

## Install in a skills folder

An agent reads skills from a per-user folder, for every project on the machine, and from
a per-project folder inside the repository, for everyone who works in it. Each skill is
one directory, named after the skill, directly under that folder.

| Agent                       | Per-user folder                    | Per-project folder       |
| --------------------------- | ---------------------------------- | ------------------------ |
| Claude Code                 | `~/.claude/skills/`                | `<repo>/.claude/skills/` |
| Codex                       | `~/.agents/skills/`                | `<repo>/.agents/skills/` |
| Another Agent Skills client | the folder its documentation names | the same                 |

Per user:

```bash
SKILLS_DIR=~/.claude/skills   # the per-user folder of your agent
curl -fLO https://github.com/ClickHouse/loom/releases/latest/download/loom-skills.zip
mkdir -p "$SKILLS_DIR" && unzip -o loom-skills.zip -d "$SKILLS_DIR"
```

Per project, from the repository's root, committed so every user of the repository gets
the same copy:

```bash
SKILLS_DIR=.claude/skills     # the per-project folder of your agent
curl -fLO https://github.com/ClickHouse/loom/releases/latest/download/loom-skills.zip
mkdir -p "$SKILLS_DIR" && unzip -o loom-skills.zip -d "$SKILLS_DIR" && rm loom-skills.zip
git add "$SKILLS_DIR/loom-memory" "$SKILLS_DIR/loom-code" "$SKILLS_DIR/loom-status"
```

Start a new session and ask which skills are available: `loom-memory`, `loom-code` and
`loom-status` are listed. A run through an SDK or a headless command lists them when it
loads the user or project settings that folder belongs to.

`npx skills add ClickHouse/loom --skill loom-memory loom-code loom-status` installs the
same directories from the repository's default branch instead of a release; add `loom`
for the guide as a skill.

Where the client reads a rule file, add the [agent instructions](agent-instructions.md)
block too: it tells the model to load Loom's context at the start of a task, which no
skill does.

## Upload to a chat client

A chat client that accepts custom skills takes one zip per skill, with the skill's
directory at the root of the zip. `loom-memory.zip`, `loom-code.zip` and `loom-status.zip`
have that layout: upload each one where the client manages its skills, and switch it on.
Leave `loom-code.zip` out when no repository is indexed.

A skill uploaded to one client is not reliably available in another, and an upload never
reaches a skills folder on disk: install in each client you use.

## What a standalone skill cannot do

The plugin's hooks do these, and a skill is text the model reads:

- **No session capture.** Nothing records the session's tool calls, its summary or its
  conversation turns. A fact the model does not write with `memory.set` is not kept.
- **No prompt-time pointers.** Nothing puts memories, a file's team rules or code-index
  evidence in front of the model at session start, on a prompt or before an edit. The
  model has to call `loom_context_pack` or `loom_search` itself.
- **No gates.** Nothing redirects a whole-file read to the code index, runs
  `namespace.validate` when the model stops, or names the tests of a change.
- **No client checks.** `loom-status` reads what the server answers; it cannot inspect the
  client's configuration.

[What the hooks do](claude-code.md#what-the-hooks-do) lists each one.

## A copy that falls behind

An installed skill is a copy: when an op or a field changes in a later release, the copy
keeps the old text. The server already reports its version, in the `mentor.guide` reply
and in `GET /v1/health`, and the copy is compared with it:

- **The copy states its version.** `metadata.version` in the frontmatter, and the line
  `Loom version of this copy: X.Y.Z` under the title, name the Loom version the skill was
  generated from.
- **The model compares it with the server's.** Each skill tells the model to read the
  server's `version` when a call the skill names is refused as unknown or answers
  `ignored_args`, or when you ask whether the skill is current. When the server's is
  newer, the model says the copy is older and follows the server's guide and
  `loom_op {"op": "help"}` where they differ from the copy.
- **`loom-status` compares on every run.** Its version step is part of the diagnosis.

A change that no refusal signals, such as better guidance for the same op, is noticed only
when you ask or run `loom-status`. So replace the copies when the server is upgraded:

```bash
grep -m1 "Loom version of this copy" "$SKILLS_DIR/loom-memory/SKILL.md"
curl -fLO https://github.com/ClickHouse/loom/releases/latest/download/loom-skills.zip
unzip -o loom-skills.zip -d "$SKILLS_DIR"
```

In a chat client, delete the uploaded skill and upload the new zip. A pinned version is at
`https://github.com/ClickHouse/loom/releases/download/vX.Y.Z/loom-skills.zip`.

## How the skills are made

`scripts/codegen/standalone_skills.py` writes `skills/loom-memory/`, `skills/loom-code/`
and `skills/loom-status/` from the plugin's skills, and `make lint` fails when one differs
from what it would write, so a change to a plugin skill changes its standalone copy in the
same pull request. The text that differs outside the plugin is one table in
`scripts/codegen/portable_skills.py`; the generator refuses output that still names a
hook, a slash command, a script or a skill the folder does not carry
([code generation](../../development/code-generation.md#standalone_skills)). `skills/loom/`
is the guide `mentor.guide` serves and is written by hand.

## Related

- [Agent instructions](agent-instructions.md): the rule-file block for a client without the plugin.
- [MCP clients](mcp-clients.md): connecting a client to the server.
- [Release process](../../development/release-process.md#installing-from-a-github-release): the files a release attaches.
