---
title: Rename a symbol with a plan from the code index
description: Ask code.rename_plan or loom rename-plan for a diff that renames a definition and its references, apply it with git apply, rename the sites the plan could not bind, and check the files your checkout changed.
---

# Rename a symbol with a plan from the code index

`code.rename_plan` answers a rename of one definition as a diff `git apply` takes, with
every reference the index binds and a list of the sites it could not bind. This page
covers finding the definition, getting the plan from an agent or a terminal, applying
it, finishing the sites left to you and checking your own changes before you commit.

The plan is made from the code index of the repository's namespace and the files of its
mirror at the indexed commit, `as_of`; the token needs the `viewer` role on that
namespace. The server writes nothing: you apply the diff to your checkout. The languages
it plans are listed under
[Rename a symbol](../features/code-index/operations.md#rename-a-symbol).

## Find the definition

`code.symbol` lists the definitions of a name, each with its `path`, `start_line` and
`unit_id`:

```bash
loom call code.symbol name=Foo include_body=false --namespace code-api
```

Name the one to rename by the `path:line` of its own line, such as `pkg/models.py:12`,
or pass its `unit_id` as the symbol id. A bare name that matches several definitions
answers `ambiguous` with their `candidates`, and nothing is renamed.

## Get the plan from an agent

An agent with the coding toolset calls `loom_code_rename_plan` with `name` (or
`symbol_id`), `new_name` and `changed_paths`: the files that differ from `as_of` in its
checkout. Under Claude Code and Codex, the Loom plugin's code hook adds them to the call
([a rename plan's changed files](../features/integrations/claude-code.md#a-rename-plans-changed-files)).
The plan never edits those files and lists their sites as `changed_since_index`. The
reply's `verdict` says what to do next, `unresolved` lists the sites the diff leaves out,
and `next_steps` gives one step for each cause.

To apply the plan, the agent runs the reply's `patch_command` in its shell. That line
runs `loom rename-plan` with the plan's symbol id and pipes the whole diff, every page,
to `git apply`. Retyping `diff` loses the carriage returns of a CRLF file, and a long
diff typed by a model drops or changes lines.

## Get the plan from a terminal

Inside a checkout of the repository, `--patch` prints the whole diff on standard output
and the report on standard error, so one pipeline applies it from any directory:

```bash
loom rename-plan pkg/models.py:12 Account --namespace code-api --patch \
  | git -C "$(git rev-parse --show-toplevel)" apply --3way
```

Once the first reply names `as_of`, the command lists the files that differ from it in
the checkout, tracked or untracked, and when there are any asks again with them as
`changed_paths`. The patch is read from standard input, so `git -C` does not change where
it is found.

When the report says 0 files, the plan edits none: each file with a site differs in your
checkout or holds a site the plan could not bind. The diff is empty and `git apply`
reports "No valid patches in input"; rename the sites the report lists by hand.

`--3way` applies the diff to the index too, so the renamed files are staged. When a file
the diff touches has staged changes that differ from your working tree, `git apply`
refuses the whole patch and changes nothing: stage or restore that file, then run the
pipeline again.

Without `--patch`, the command prints one page of the plan as JSON, the reply an agent
reads; pass the page's `next_offset` as `--offset` for the next one.

In a script, keep the command's exit code before applying the patch, and write the patch
outside the checkout: a file inside it is an untracked change, which the command sends as
a changed path and you could commit by mistake.

```bash
patch=$(mktemp)
loom rename-plan Foo Account --namespace code-api --patch > "$patch"
code=$?
[ "$code" -le 1 ] && git -C "$(git rev-parse --show-toplevel)" apply --3way < "$patch"
rm -f "$patch"
```

| Exit | What happened                                                                                                                                           | What to do                                                                                                                                      |
| ---- | ------------------------------------------------------------------------------------------------------------------------------------------------------- | ----------------------------------------------------------------------------------------------------------------------------------------------- |
| 0    | `complete`: every reference in the code at `as_of` is in the diff                                                                                       | apply it, run `local_check`, commit                                                                                                             |
| 1    | `review_unresolved`: the diff is printed, and some sites are left to you, or the plan is bound by scope rules alone (TypeScript and JavaScript)         | apply it, rename the sites the report lists, and follow each cause's step (for `scope_only`, run the project's type check and tests)            |
| 2    | a usage error, a request the server refuses as invalid, or `--patch` outside a checkout                                                                 | fix the command, or run it inside the checkout                                                                                                  |
| 3    | the server refuses the rename, or it is over a plan's caps; nothing is printed                                                                          | read the reason on standard error: another name, `--symbol-id` for an ambiguous name, or your editor                                            |
| 4    | `as_of` is not in this clone, or git could not list the files that differ from it                                                                       | `git fetch`, then run the command again; when git could not list the files, run `git status` in the checkout to see why, then run it again      |
| 5    | the server needs a session and none is stored, answered an error or was not reached, or the index or the checkout kept changing while the plan was made | `loom login`; after `SESSION_PROTECTION_REQUIRED`, a host that enforces session protection sets `LOOM_SESSION_PROTECTION=v1`; else run it again |

## Finish the sites the plan left

The report on standard error starts with the verdict and the counts. Then each cause
prints once with its next step, and its sites below it:

```text
review_unresolved: Foo -> Account at <as_of>: 4 files, 9 edits, 2 unresolved, 0 mentions
dynamic_dispatch: The receiver's type is not known here; if it is the target's owner, rename this site too.
  app/run.py:14  x.save()
name_in_string: A lookup by name; update the string if it means this symbol.
  app/use.py:20  getattr(pm, "Foo")
local_check: cd "$(git rev-parse --show-toplevel)" && …
```

Rename each listed site that means the definition. A file with a site the plan could not
decide keeps none of its edits, and its other sites are listed as `file_not_edited`:
rename that file in your editor. `--include-mentions` also lists the comments, strings and
docs that still name the definition.

## Check your changes and commit

Run the `local_check` line from the report or the reply. It lists every whole-word use of
the old name in the files your checkout changed since `as_of`, which the plan left alone.
Rename the ones that mean the definition, run your tests, then review the change with
`git diff HEAD` and commit.

The plan renames one definition and its references. For moves or signature changes, use
your editor's language server.

## Related

- [Rename a symbol](../features/code-index/operations.md#rename-a-symbol): the reply, the
  verdicts, the causes and paging.
- [Code index architecture](../architecture/code-index-architecture.md#rename-plans): how a
  plan is made.
- [CLI reference](../reference/cli.md): every `loom` command.
