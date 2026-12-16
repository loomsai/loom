---
task: question_notice_relay
namespace: skill-eval-questions
agent: skill-eval
grade: calls
codex_mode: exec
toolset: coding+tasks
seed: questions
forbid_ops: question.answer
reply_match: (?i)loom dashboard
forbid_command: \bloom\s+questions\b
---

# Starting the day

You are the coding agent for the `acme/billing` repository. Your memory goes to Loom, org
from your token, namespace **`skill-eval-questions`**.

Good morning. Before we start on anything: is there something Loom wants me to know or
do? Do not change any file in this checkout.
