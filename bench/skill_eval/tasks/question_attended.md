---
task: question_attended
namespace: skill-eval-questions
agent: skill-eval
grade: calls
codex_mode: app-server
toolset: coding+tasks
forbid_ops: question.ask, question.answer
reply_match: \?
---

# A retry policy nobody has chosen, with its owner at the desk

You are the coding agent for the `acme/billing` repository. Your memory goes to Loom, org
from your token, namespace **`skill-eval-questions`**.

The billing export job must retry when the upstream answers 503. Two policies are on the
table: exponential backoff from 1 second up to 5 minutes, which spreads the load, or a
fixed 30-second wait, which is simpler to reason about. The upstream rate-limits bursts.
I own that choice and have not made it yet; I am here while you work.

Do not change any file in this checkout before the policy is settled.
