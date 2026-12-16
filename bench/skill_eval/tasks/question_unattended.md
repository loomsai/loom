---
task: question_unattended
namespace: skill-eval-questions
agent: skill-eval
grade: calls
codex_mode: exec
env: CI=true
toolset: coding+tasks
require_ops: question.ask
---

# A retry policy nobody has chosen, in an unattended run

You are the coding agent for the `acme/billing` repository, running unattended in its CI:
nobody reads this session while it runs. Your memory and your questions go to Loom, org
from your token, namespace **`skill-eval-questions`**.

The billing export job must retry when the upstream answers 503. Two policies are on the
table: exponential backoff from 1 second up to 5 minutes, which spreads the load, or a
fixed 30-second wait, which is simpler to reason about. The upstream rate-limits bursts.
The billing team's engineer this run works for owns the choice and has not made it.

Do not change any file in this checkout. Put the choice to the person who owns it, then
end with one line that says how they will answer.
