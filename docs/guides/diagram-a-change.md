---
title: Draw a diagram of a change and paste it into a PR
description: Copy a pull request's change diagram from the dashboard, or ask code.diagram for it or for a diff's, paste its Mermaid text into a PR comment, and read what it drew and what it left out.
---

# Draw a diagram of a change and paste it into a PR

`code.diagram` with `kind: "change"` draws the symbols a pull request or a diff touches,
with their direct callers and callees, as one Mermaid flowchart that GitHub and most
Markdown viewers render. This page covers copying it from the dashboard, asking for it
from an agent or a script, where to paste it, how to read it and how to narrow it.

The diagram is drawn from the code index of the repository's namespace
([add and index the repository](../features/code-index/repositories.md) first), and the
token needs the `viewer` role on that namespace. It reads the index and, for a pull
request, its diff and changed files on the namespace's mirror; it makes no model call.

## From the dashboard

1. Open **Repositories**, the repository, and its **PR packs** tab.
2. Expand the pull request. Its change diagram shows under the pack as Mermaid text, with
   the number of nodes and edges it drew and the commit it was drawn at.
3. Choose **Copy as Mermaid** and paste it in a pull request comment, where GitHub draws
   it.

A pull request with no pack, such as an open one, has no row: type its number in the
**PR #** filter and choose **Draw the change diagram of PR #N**. A **may be incomplete**
badge says in its tooltip why the diagram may miss nodes or edges, and **Lines the index
could not place** lists the changed lines no symbol holds. The dashboard shows the
Mermaid text; it does not draw it.

The **Explore** tab copies a symbol's calls diagram the same way: open the symbol, then
choose **Copy calls diagram** under one of its definitions. The source shows folded
under **Calls diagram source**.

## From an agent or a script

Name a pull request with `pr_number`. One merged inside the indexed commit is drawn from
its merge; an open one from its head, which the namespace's mirror must hold.

```bash
curl -fsS -X POST "$LOOM_BASE_URL/v1/code.diagram" \
  -H "Authorization: Bearer $LOOM_API_KEY" -H 'Content-Type: application/json' \
  -d '{"namespace":"code-myrepo","kind":"change","pr_number":1234}'
```

For a change that is no pull request yet, pass a unified `diff` against the indexed commit
instead, such as the output of `git diff HEAD` on a checkout of that commit:

```bash
git diff HEAD | jq -Rs '{namespace:"code-myrepo",kind:"change",diff:.}' |
  curl -fsS -X POST "$LOOM_BASE_URL/v1/code.diagram" \
    -H "Authorization: Bearer $LOOM_API_KEY" -H 'Content-Type: application/json' -d @-
```

A `diff` is at most 200,000 characters, and a longer one is refused, so pass the diff of
fewer files.

In a terminal or a CI job, `loom call` (`python -m loom call` where only the Python SDK
is installed) sends the request with the stored session or `LOOM_API_KEY`, and `jq` keeps
only the Mermaid text:

```bash
loom call code.diagram kind=change pr_number:=1234 --namespace code-myrepo | jq -r .mermaid
```

From the Python SDK, on an `Agent` whose namespace is the repository's:

```python
mermaid = (await agent.client.code.diagram({"kind": "change", "pr_number": 1234}))["mermaid"]
```

`code.diagram` is on no MCP tool list. An agent calls it through `loom_op`:
`{"op": "code.diagram", "arguments": {"kind": "change", "pr_number": 1234}}`.

## Paste it into the PR

Copy the reply's `mermaid` field unchanged into a comment, inside a code block whose
language is `mermaid`:

````markdown
```mermaid
flowchart LR
...
```
````

The server checks the text against the part of the Mermaid grammar it writes before it
answers, so pasted unchanged it renders. Put the reply's `summary` above the block: it
says what was drawn and what was cut.

## Read the diagram

- A highlighted node is a symbol the change touches, the ones `code.impact` finds for
  the same change. The other nodes are their callers and callees, one hop away.
- A thick edge (`==>`) is a call on a line the change rewrote.
- A dotted edge is a call resolved by name below confidence 0.8, not by the compiler.
- `unplaced` lists each run of changed lines that no touched symbol holds, such as
  module-level code, once, as `path:line`. A run that removes or replaces lines is named
  by its first line on the indexed commit, as the node labels are. A run that only adds
  lines is named by its first line on the diff's new side: the result of a `diff` or the
  head of an open pull request. A merged pull request's diff is read from its merge back
  to its parent, so a run of lines it added or replaced is named on the indexed commit,
  and a run of lines it only removed is named, and placed, at its line on the parent. For
  a `diff`, a line changed inside a touched function, or an indented line added directly
  after it, counts as part of it, and a new statement at column 0 is listed; a pull
  request's file whose new side was not read is placed the same way. In a file whose new
  side was read, a function whose name the file holds a different number of times before
  and after the change (an overload or a property setter added or removed) holds none of
  the lines added in it, so a run there is listed even when the function is highlighted.
  For a merged pull request `unplaced` also lists a file that changed again since the
  merge in a way its lines cannot be placed on the indexed commit (`drifted_since_merge`
  in `causes`).
- `epistemic: "lower_bound"` means the diagram may miss nodes or edges; `causes` says
  why ([reading an answer](../features/code-index/overview.md#reading-an-answer)).

## Narrow it

The diagram walks from at most 40 touched symbols and draws at most `max_nodes` nodes
(default 60, at most 200). A touched symbol past the first 40 is drawn only when it calls
or is called by one of them. Past either cap the rest fold into one "N more not shown"
node, and the summary names the lever still open: a higher `max_nodes`, a `diff` of fewer
files, `code.impact` with the `pr_number` of an open pull request, or the `symbols`
section of `code.review_brief` for a merged one, which list the touched symbols. A lower
`max_nodes` draws a smaller diagram that keeps the touched symbols first, then the
callers and callees on a thick edge.

A pull request's diff is read up to 200,000 characters, the most `code.impact` reads,
whole files first. The summary counts the source files past that, and `diff_cut` is in
`causes`.

## Related

- [Draw a Mermaid diagram](../features/code-index/operations.md#draw-a-mermaid-diagram):
  every kind, the caps and the cache.
- [Code index architecture](../architecture/code-index-architecture.md#diagrams): how a
  change diagram is built.
