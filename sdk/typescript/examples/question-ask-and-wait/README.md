# question-ask-and-wait

An agent asks a person a question on its run with `question.ask`, then waits for the answer
by calling the same op again. It writes one question task to the run namespace's question
inbox; a person answers it on the Tasks page or with `loom questions answer`
([questions](https://loom.clickhouse.com/docs/features/tasks-and-decisions/#questions)).

With `@clickhouse/loom` installed and an active run (a run id `run.begin` answered):

```bash
LOOM_BASE_URL=https://loom.example LOOM_API_KEY=… LOOM_ORG=acme \
  npx tsx index.ts my-team triage-1234
```

## What it shows

1. The ask: the question, two options each with a reason, and the recommended option with
   its reason. A question a person already decided comes back `settled_by_precedent`
   without asking anyone.
2. The wait: while the answer's `status` is `open`, the same op again with `question_id`,
   `to` set to the `inbox` the last answer named, and `wait_seconds` (at most 30). Each
   call holds until the question closes or the seconds run out, so the loop sends about
   two calls a minute.
3. The end: `answered` and `settled_by_precedent` carry `answer.label`; `expired` (the
   deadline passed, and an answer is still taken) and `dismissed` carry `next`, which says
   what to do.

`npm run check` type-checks `index.ts` against the SDK's source. No live output is
attached to this example.
