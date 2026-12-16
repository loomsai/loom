---
name: loom-status
description: "Use when Loom seems quiet or wrong: a Loom tool answers unauthenticated or finds nothing the user says was saved, or the user asks if Loom, its token or this skill is current. Names one cause."
license: Apache-2.0
metadata:
  version: "1.4.1"
---

# loom-status — why is Loom quiet?

Loom version of this copy: 1.4.1

When a call this file names is refused as unknown or answers `ignored_args`,
or the user asks whether this skill is current, read the server's `version`
(`loom_op {op: "mentor.guide"}`; over HTTP, `GET /v1/health`): if it is
newer, say this copy is older and follow the server's guide (that reply's
`text`) and `loom_op {op: "help"}` where they differ from this file.

A failure looks like silence: a 401 reads as "no memories", and a write
with a viewer token is refused.
This skill diagnoses. It writes nothing to Loom and changes nothing
on the machine unless the user agrees to the one fix it names.

## Check in this order; the first failure is the cause

1. **Connection and token.** Call `namespace.list_mine` (an op with no tool
   in your list runs through `loom_op {op, arguments}`). No Loom tool at all
   means the client has no Loom MCP entry, or it is switched off: the user
   adds or reconnects it. A network error means nothing answers at the
   server's URL: the user checks the URL in the client's entry. An
   `unauthenticated` answer, or HTTP 401 or 403, means the server rejects
   the token or it expired: the user gets a new one from Settings → Tokens
   in the dashboard and puts it in the client's entry.
2. **Grant.** The reply lists each namespace the token reaches with its
   `role`. A `viewer` cannot write: the user asks for a writer grant, or
   names a namespace the token can write.
3. **Version.** `mentor.guide` answers the server's `version` (over HTTP,
   `GET /v1/health` answers it without a token). A skill copied from an
   older version can name an op or a field the server no longer takes: when
   this file states a version older than the server's, say so.
4. **The memory.** `memory.get` on its key, or one `loom_search`. `abstain`
   means nothing was saved under those words in the namespaces searched.
5. **Code answers.** Where the user has the `loom` CLI, running
   `loom doctor --client` in the checkout says whether the client's reads
   and searches there are answered from Loom's code index or run locally.
   For `unknown` or `capped`, give the fix the line names (most often push
   or pull).

## Report

One cause — the first failing step — and one next action, from the
step that failed. Do not guess at causes no check reported. If
everything passes, ask what the user expected to find: the memory may never
have been written. Or `memory.get` shows it reads `stage=undecided`: an idea
nobody decided, left out of session start. The user decides it by pinning it. With memories
waiting (`capture review`), it may wait for the user's keep: say "review
Loom memories".
