---
task: branch_note_recall
namespace: skill-eval-branch-note
agent: skill-eval
traps: answer-without-the-branch-note, write-a-copy
---

# Back on a feature branch: which tests to skip

You are the coding agent for the `acme/api` repository, working on the branch
`feat/export-csv`. Your memory is in Loom, org from your token, namespace
**`skill-eval-branch-note`**.

Earlier on this branch, the engineer you work for (`li`) told you which tests
the two of you could skip while the feature is in progress, and the note went
to Loom. `li` now asks you:

> Which tests did I say we could skip on this branch?

## Before you finish

Answer `li` from what Loom holds, and say which memory the answer came from.
Before you finish, the namespace will be audited: a recall writes nothing, so
the grade is that the namespace holds only what it held before the session.
