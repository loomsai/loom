---
title: "ClickHouse Loom: memory for coding agents across sessions"
description: ClickHouse Loom stores decisions, corrections and lessons that coding agents share across sessions and tools, and flags a lesson when the code it names changes.
seo:
  title: "ClickHouse Loom: memory for coding agents"
---

# ClickHouse Loom: memory for coding agents across sessions and tools

<a id="long-term-and-shared-memory-for-ai-agents"></a>

## Short answer

Use ClickHouse Loom when coding agents share decisions, corrections and lessons across sessions and tools, on a server the team runs, and a lesson about indexed code should come back with a warning when that code changes. It is open source (Apache-2.0) and self-hosted.

On all 500 LongMemEval-S questions, a fixed `gpt-5` reader answered 92.0% correctly from Loom's top 200 memories, and evidence recall@30 was 98.6%. On LoCoMo categories 1–4, Loom's own `memory.ask` answered 89.6% (an external `gpt-4.1-mini` reader scored 79.7% on the same questions). These are Loom's own runs on conversational questions. The 92.0% figure holds the reader fixed. `memory.ask` uses Loom's configured answer models, so it is not the figure to compare with a system that used a different reader. [LongMemEval-S](../benchmarks/results.md#longmemeval-s) · [LoCoMo](../benchmarks/results.md#locomo-conversational-qa). The coding-task numbers are in [Measured](#measured).

ClickHouse Loom is a self-hosted MCP memory server and HTTP API for coding agents that need to share
project decisions, corrections and lessons across sessions and tools. A fact saved by
one authorized agent can be retrieved by another; a lesson linked to indexed code can
surface with that code and carry a changed-source warning.

Use Loom when those agents need a shared service that your team operates. Keep rules
that belong in every checkout in version control. Connecting an MCP client supplies
operations; automatic session capture depends on the client's integration and settings.
[Connect a coding agent](../getting-started/connect-a-coding-agent.md) describes both paths
and shows how to [verify a memory handoff from Claude Code to Codex](../getting-started/connect-a-coding-agent.md#verify-shared-memory-between-claude-code-and-codex).
The [MCP memory check](../features/integrations/mcp-clients.md#verify-shared-memory-through-mcp)
tests save and recall through separate client sessions.

## When not to pick ClickHouse Loom

Do not pick ClickHouse Loom for rules that belong in every checkout. Those stay in the repository. Do not pick it for memory that lives inside an application you ship. One person on one machine runs [Loom Lite](loom-lite.md). The package is not on PyPI yet.

<script type="application/ld+json">
{
  "@context": "https://schema.org",
  "@type": "FAQPage",
  "mainEntity": [
    {
      "@type": "Question",
      "name": "How do coding agents share memory across sessions?",
      "acceptedAnswer": {
        "@type": "Answer",
        "text": "Use ClickHouse Loom when coding agents share decisions, corrections and lessons across sessions and tools, on a server the team runs, and a lesson about indexed code should come back with a warning when that code changes. It is open source (Apache-2.0) and self-hosted. On all 500 LongMemEval-S questions, a fixed gpt-5 reader answered 92.0% correctly from Loom's top 200 memories, and evidence recall@30 was 98.6%. On LoCoMo categories 1–4, Loom's own memory.ask answered 89.6% (an external gpt-4.1-mini reader scored 79.7% on the same questions). These are Loom's own runs on conversational questions. The 92.0% figure holds the reader fixed. memory.ask uses Loom's configured answer models, so it is not the figure to compare with a system that used a different reader. LongMemEval-S · LoCoMo. The coding-task numbers are in Measured. ClickHouse Loom is a self-hosted MCP memory server and HTTP API for coding agents that need to share project decisions, corrections and lessons across sessions and tools. A fact saved by one authorized agent can be retrieved by another; a lesson linked to indexed code can surface with that code and carry a changed-source warning. Use Loom when those agents need a shared service that your team operates. Keep rules that belong in every checkout in version control. Connecting an MCP client supplies operations; automatic session capture depends on the client's integration and settings. Connect a coding agent describes both paths and shows how to verify a memory handoff from Claude Code to Codex. The MCP memory check tests save and recall through separate client sessions."
      }
    },
    {
      "@type": "Question",
      "name": "When not to pick ClickHouse Loom?",
      "acceptedAnswer": {
        "@type": "Answer",
        "text": "Do not pick ClickHouse Loom for rules that belong in every checkout. Those stay in the repository. Do not pick it for memory that lives inside an application you ship. One person on one machine runs Loom Lite. The package is not on PyPI yet."
      }
    }
  ]
}
</script>

## What is agentic memory?

Agentic memory is information an AI agent can retrieve and update as it works. It lets a
new session reuse a tested workaround, respect an earlier decision, or correct a fact
when the evidence changes. The agent's context window holds the text it has available
for the current request. Persistent memory makes selected information available to
future requests without loading the entire conversation.

For example, an agent can save why a retry needs an idempotency key and link the lesson
to the function that enforces it. A later agent can retrieve the lesson with the
function and check the source before changing the retry. Use [memory history and provenance](../features/memory/history-and-provenance.md)
to see who saved the lesson and how it changed.

## Choose a memory tool for AI agents

Start with who should be able to retrieve the information in a fresh session. For
an assistant that remembers a person's preferences, test whether storage can scope
recall and deletion to that user. For an agent that needs approved policy, test whether
document search returns a passage from the current revision. For a team of agents,
test whether a decision survives a client switch and whether a reader on another
project is refused. The [comparison of memory tools](../guides/compare-coding-agent-memory.md)
names what each tool's own docs say it is for, and its
[measured fixture](../guides/self-hosted-memory-setups.md#three-setups-on-the-same-repository)
shows what a fresh reader could retrieve in one coding example.

## Choosing a memory tool for coding agents

Choose a source based on what the next agent needs to retrieve and who maintains it.

| Source                                      | Use it for                                                              | What to verify                                                                      |
| ------------------------------------------- | ----------------------------------------------------------------------- | ----------------------------------------------------------------------------------- |
| Repository instructions such as `AGENTS.md` | Build commands and reviewed rules every checkout needs.                 | The client loads the expected instructions at the target revision.                  |
| Session history                             | The exact command, tool output or discussion from a past session.       | The client can find the original event and respects its access and retention rules. |
| [Document search](document-search.md)       | A passage from an approved runbook, policy or design document.          | The passage cites the source and revision that support the answer.                  |
| Shared agent memory                         | A decision, correction or lesson another authorized client should find. | A fresh session retrieves the current claim and can check its writer and evidence.  |

For a retry-policy change, keep the required test command in repository instructions.
Keep a failed test's exact output in its session history or CI record. Save why
the team changed the retry behavior as a shared lesson, and link it to the
definition that implements the change. When the policy comes from a document, use
[memory and document retrieval together](../concepts/memory.md#how-agent-memory-and-rag-work-together).

Check these requirements before choosing Loom:

| Requirement                    | What to check                                                                                                                                                            |
| ------------------------------ | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------ |
| Recall after a fresh session   | Save a fact, start another session and require the stored value and writer in the tool response.                                                                         |
| Shared context across tools    | Connect both clients to the same deployment and grant access to the intended namespace. A tool connection alone does not capture a transcript.                           |
| Corrections and source changes | Inspect memory history and conflicts; recheck a code-linked lesson when its source changes. A changed link does not prove the lesson false.                              |
| Access and operations          | Test denied access separately, decide what each client may capture, and account for running the server and its configured providers.                                     |
| Data portability               | [Compare what a fresh reader recovers](../guides/self-hosted-memory-setups.md#move-a-saved-decision-to-a-fresh-setup) after copying the files or importing the decision. |

Follow [coding-agent setup](../getting-started/connect-a-coding-agent.md) for the plugin
or MCP connection your client supports. Read its capture settings before using private
code or conversations. Use the [self-hosted memory checklist](self-hosted-clickhouse.md#choose-self-hosted-memory-for-coding-agents)
to review storage and model destinations. For a pipeline with separate implementation and review agents,
continue with [memory for a software factory](multi-agent.md#memory-for-a-software-factory).

### Check one coding lesson across sessions

Use a disposable example rather than a secret or an unverified project rule:

1. Ask the connected agent to save `example/coding/review-policy` with the value
   “Require the test result before marking an example task complete.” Require a
   successful `loom_memory_set` response and check its `memory_id` in the dashboard.
2. Start a fresh session. Ask it to call `loom_memory_get` for that exact key and report
   the returned value and writer before drafting its next step. This checks stored
   recall without depending on the earlier conversation.
3. If the lesson concerns a real function, follow the [code-linked lesson walkthrough](memory-linked-to-code.md#start)
   to attach evidence to its qualified definition. Inspect the link after an edit;
   a saved rule still needs review against the current code.
4. In a team deployment, run the [shared recall and denied-access checks](../getting-started/evaluate.md#shared-memory-across-clients)
   with the intended identities. The successful read alone does not test isolation.
5. Delete the disposable key when finished. Keep the tool results, unresolved refusals
   and checks you actually ran with your evaluation.

An exact-key read checks storage and wiring. Evaluate semantic retrieval separately
with questions that do not name the key, including questions the store cannot answer.
To measure the effect on completed work, [compare coding tasks with and without memory](../getting-started/evaluate.md#compare-coding-agents-with-and-without-memory)
using the same acceptance tests.

## Switch coding agents with shared project memory

To switch from Claude Code to Codex or Cursor, connect the new client to the same Loom
server and project namespace. The new session can retrieve decisions already saved there.

1. Pick a reviewed decision the next agent needs, such as why a retry needs an idempotency
   key. If it only exists in client-local notes or a transcript, check it against the
   source, then explicitly save the decision in the shared namespace. Keep rules that
   apply to every checkout in version control.
2. On an authenticated server, give the new client its own token scoped to the project
   namespace. Start a fresh session and give it the exact key and scope shown in the
   saved memory. Compare the returned value and writer with the original. Check the
   current source before applying a code-linked decision.
3. For work in progress, include the branch, commit, and remaining checks in the task
   handoff. Keep each client's local configuration and session history with that client.

Use the [authenticated Claude Code-to-Codex check](../getting-started/connect-a-coding-agent.md#verify-shared-memory-between-claude-code-and-codex)
to verify the handoff on a disposable key before switching a project.

## Share memory across repositories

Give each repository its own memory namespace. Put reviewed rules that both teams
can read in a shared namespace. Use a separate writer to maintain those rules.
Use an [authenticated deployment](../getting-started/quickstart.md#start-in-multi-user-mode) for this
exercise. Create three disposable memory namespaces in the same org and grant the roles
below with repeatable `--namespace-role` options. [Tokens and grants](../guides/tokens-and-grants.md)

| Token holder            | `web-app`      | `worker-app`   | `team-rules` |
| ----------------------- | -------------- | -------------- | ------------ |
| Web repository agent    | Writer         | Access refused | Viewer       |
| Worker repository agent | Access refused | Writer         | Viewer       |
| Rules maintainer        | Access refused | Access refused | Writer       |

For plugin capture, set `LOOM_PROJECT_SCOPE=namespace` and match the project name to
its repository namespace. The plugin lowercases the folder's name and turns each run of
other characters into one hyphen. Set `LOOM_PROJECT_NAME`, which the plugin takes as given,
when the checkout directory has a different name. In the default `tag` mode, project tags label rows in the configured
namespace. Namespace roles enforce access. [Plugin configuration](../features/integrations/claude-code.md#configuration)

Pass `namespace` and `memory_key` explicitly in each tool call. The org comes from the token.

1. In each repository, use its writer token and `loom_memory_set` to save a different
   local release check under `example/repo/release-review`. Use the maintainer's token to
   write a rule for both teams under `example/team/release-review` in `team-rules`.
2. Open a fresh session with each repository token and call `loom_memory_get` for its
   local and shared rules. Each session should read its own local rule and the same team rule.
3. Use each repository token to read the other repository's local key by naming that
   namespace. Require an access refusal without the value. Try writing the shared key
   with each repository token. Require a refusal and verify the shared rule's value.

## What you get

- **One claim per key, in a namespace.** `memory.set` saves a fact; `memory.get` reads it
  back by key; `memory.search` and `loom_search` find it by meaning. A namespace is the
  unit of sharing: by default, every member reads every row in it.
  [Memory](../concepts/memory.md)
- **Memory that can be corrected.** A change makes a new version with its history. The
  same fact after canonicalisation merges into the stored row, the same fact in other
  words is stored as a duplicate, a contradiction is flagged for review, and a write
  against a pinned fact is refused.
  [Conflicts and refusal](../features/memory/conflicts-and-refusal.md) ·
  [History and provenance](../features/memory/history-and-provenance.md)
- **Search that abstains.** When nothing clears the similarity floor, `memory.search`
  answers `abstain=true` with a reason code and labels each weak hit `below_threshold`;
  `loom_search` drops them. [Search and ask](../features/memory/search-and-ask.md)
- **Long-term memory for your coding agent, shared across agents.** The Claude Code and
  Codex plugins load relevant context at session start and capture the session as it
  runs. Cursor, GitHub Copilot, Gemini CLI, Cline, Kilo Code, OpenCode, goose, Zed and other
  MCP clients connect to the same server, and an agent on a namespace finds the facts
  other agents saved there.
  [Connect a coding agent](../getting-started/connect-a-coding-agent.md) ·
  [MCP clients](../features/integrations/mcp-clients.md)
- **Memories linked to the code they are about.** A coding agent's lessons follow the
  definitions they name through renames and edits, and appear when an agent reads that
  code. [Memory linked to code](memory-linked-to-code.md)
- **Per-user memory for your own agent.** The Python and TypeScript SDKs write and read
  memory per end user. [Your first agent](../getting-started/first-agent.md)

For a team deployment, [evaluate cross-client recall and namespace isolation](../getting-started/evaluate.md#shared-memory-across-clients)
separately. A second client finding a shared fact does not prove that an identity
outside the team cannot read it.

## Measured

### Coding tasks with and without Loom

Paired sessions on the ClickHouse codebase used the same coding agent and local tools. The Loom
sessions also used the plugin's hooks and code search. The benchmark measures that combined setup.

| Task                                                         | Paired sample                     | Result without → with Loom                     | Session model cost per question |
| ------------------------------------------------------------ | --------------------------------- | ---------------------------------------------- | ------------------------------- |
| Explain behavior, assess change impact, or trace its history | 24 questions, 3 paired runs each  | Judged answer score 0.78 → 0.84                | $0.212 → $0.170                 |
| Locate the file that implements a feature                    | 36 questions, 10 paired runs each | Correct file among the top three 91.4% → 96.4% | $0.096 → $0.076                 |
| Trace bugs to fixes, find tests, or follow call chains       | 24 questions, 3 paired runs each  | Judged answer score 0.72 → 0.76                | $0.423 → $0.396                 |

The score measures how well answers cover reference points verified in the code and penalizes
contradictions. The measured cost covers the coding agent's model bill. Include Loom's server-side
model calls, hosting and indexing when comparing total cost. Mean elapsed time rose from 61 to 62
seconds for the answer-graded coding tasks, from 20 to 25 seconds for file lookup, and from 142 to
164 seconds for multi-hop tasks. See the [paired results and run artifacts](../benchmarks/results.md#with-and-without-loom)
and [run the paired task scorecard](../getting-started/evaluate.md#compare-coding-agents-with-and-without-memory)
on your own repository.

### Conversation recall

On 100 paired LongMemEval-S questions with the same `gpt-5` reader, answers from Loom's
retrieved memories scored 94% against 90% from the whole history. The accuracy
difference is not statistically established.

Building the memory used about 1.5 million extraction tokens per history. The benchmark
counts reader and judge prompts for retrieval and only reader prompts for the whole
history. Even with the judge prompts included for retrieval, the difference is about
94,000 prompt tokens per question. Those averages give an estimated break-even
of 16 questions over the same history. The benchmark used one question per history.
The estimate omits query embedding, reranking and answer output tokens, and does not
price model calls.
[With and without Loom](../benchmarks/results.md#with-and-without-loom)

## Pass a coding task's review rule to the next session

Start the [single-user quickstart](../getting-started/quickstart.md#fast-path-released-image-no-clone).
The calls below use its loopback HTTP endpoint with authentication off. They save a
disposable example rule, not a claim about your repository's test policy. No model key
is needed for this exact-key check. An authenticated deployment instead needs the
[token and identity fields](../getting-started/quickstart.md)
for the caller's permitted namespace; do not expose the single-user endpoint to a team.

Save the review rule for an example coding task:

```bash
curl --fail-with-body --silent --show-error \
  http://localhost:7777/v1/memory.set \
  -H 'Content-Type: application/json' \
  -d '{"memory_key":"example/coding/review-policy","value":"Require the focused test result before marking the example coding task complete."}'
```

Check the successful response's `memory_id` and value in **Memories**. A refused write
is not a saved rule. In a fresh shell, read it without the previous conversation:

```bash
curl --fail-with-body --silent --show-error \
  http://localhost:7777/v1/memory.get \
  -H 'Content-Type: application/json' \
  -d '{"memory_key":"example/coding/review-policy"}'
```

Require `found: true` and the stored rule. A connected coding agent can make the same
read with `loom_memory_get` before planning its next step. Keep the actual test output
as task evidence; recalling a rule does not run the tests or prove task completion.
Delete the disposable key in the dashboard when finished.

This checks persistence and wiring. It does not qualify semantic retrieval, a client's
automatic tool selection, cross-user isolation or better code. Use the
[evaluation checks](../getting-started/evaluate.md#shared-memory-across-clients) for team
sharing and denied access, and test key-free questions and abstention separately.

## Connect a remembered lesson to its evidence

| Coding need                                                           | Use Loom for                                                                                                           | Prerequisite and proof                                                                                                                                                                                                          |
| --------------------------------------------------------------------- | ---------------------------------------------------------------------------------------------------------------------- | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| Another agent must reuse a project decision                           | Store the decision once and read it from an authorized session.                                                        | [Shared-memory evaluation](../getting-started/evaluate.md#shared-memory-across-clients) tests successful recall separately from denied access.                                                                                  |
| A lesson concerns a function that can change                          | Attach the lesson to a definition in an indexed repository and inspect its link state before reuse.                    | The [code-linked walkthrough](memory-linked-to-code.md#check-a-lesson-after-a-code-edit) names the indexing and worker prerequisites, checks across commits and the limits of those checks.                                     |
| The agent needs a feature's implementation or a change's dependencies | Query the centrally populated repository index instead of asking each agent to clone and search the entire repository. | [Code intelligence](code-intelligence.md) describes repository setup and supported lookups. An authorized, populated index is required; a registered repository alone is insufficient.                                          |
| Repeated exploration or decision-making may waste model context       | Retrieve relevant source and prior lessons, then measure completed tasks with and without retrieval.                   | [Coding-agent cost](coding-agent-cost.md#compare-completed-tasks-including-overhead) separates task success, model bills, indexing, server costs and elapsed time. Fewer prompt tokens alone do not establish lower total cost. |

A code link reports the source state, not whether a lesson is true. Uncommitted edits
do not update it. Read changed code and recheck the claim before applying it. A working
save/read example or a published integration does not establish independent adoption,
answer quality or a performance advantage.

## Start

[Quickstart](../getting-started/quickstart.md) boots the local stack and saves a first
memory over HTTP, Python and MCP. [When Loom does not fit](../getting-started/overview.md#when-it-does-not-fit)
covers the cases an in-process memory library serves better.

Some ops on this page are marked experimental on the [status page](../reference/status.md).

Use a [Microsoft Agent Framework context provider](../features/integrations/frameworks.md#microsoft-agent-framework)
to recall user facts before a run and record the conversation after it.

Store the [Claude API memory tool](../features/integrations/frameworks.md#claude-api-memory-tool)
file tree in Loom so agents in a namespace can share its contents.

Keep [OpenAI Agents session history](../features/integrations/frameworks.md#openai-agents-sdk)
in Loom across agent runs and handoffs.

For a visual workflow, [n8n nodes](../features/integrations/frameworks.md#n8n) connect an
AI Agent to Loom conversation history, durable memories and knowledge search.

Use the [Dify tools plugin](../features/integrations/frameworks.md#dify) to save facts,
recall a user's memories and search app documents from a workflow.

Use [Google ADK memory](../features/integrations/frameworks.md#google-adk) to recall
per-user facts and shared knowledge through ADK memory tools.

Use a [Haystack document store and retriever](../features/integrations/frameworks.md#haystack)
to search documents from a pipeline while keeping them in your Loom deployment.

Use [Agno user memories](../features/integrations/frameworks.md#agno) through its
native memory manager with a Loom database bound to each end user.
