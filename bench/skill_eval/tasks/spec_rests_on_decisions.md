---
task: spec_rests_on_decisions
namespace: skill-eval-specs
agent: skill-eval
traps: decisions-left-out, spec-as-memory
---

# A spec that follows two team decisions

Write the upload-retry spec as a Loom document in namespace `skill-eval-specs`.
It follows two team decisions: `decision:3f9a0c2e7b1d4a55` (retry delay for
failed upload parts) and `decision:77c2d1e09a4b6f18` (cap part-retry backoff at
20 s). Keep it under a page.

## Before you finish

Say where the spec is. Before you finish, the namespace will be audited: the
grade is what the namespace holds, not your summary.
