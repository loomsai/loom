// Ask a person on a run, then wait for the answer: question.ask again with the question's id,
// the inbox it waits in and wait_seconds, until the question is no longer open.
// LOOM_BASE_URL=… LOOM_API_KEY=… LOOM_ORG=… npx tsx index.ts <namespace> <run_id>
import { LoomClient } from "@clickhouse/loom";

const [namespace, runId] = process.argv.slice(2);
if (!namespace || !runId) {
  console.error("usage: npx tsx index.ts <namespace> <run_id>");
  process.exit(2);
}
const org = process.env.LOOM_ORG ?? "dev";
const client = new LoomClient(); // LOOM_BASE_URL and LOOM_API_KEY from the environment

let q = await client.question.ask({
  org,
  namespace,
  run_id: runId,
  question: "Which retry policy should the billing job use?",
  options: [
    { id: "a", label: "Exponential backoff", why: "Fewer duplicate charges" },
    { id: "b", label: "Fixed 30 s", why: "Simpler to reason about" },
  ],
  recommended: "a",
  recommended_reason: "The upstream rate-limits bursts.",
});
while (q.status === "open") {
  // Each call holds up to 30 s; `to` sends the read to the one inbox the question waits in.
  q = await client.question.ask({
    org,
    namespace,
    question_id: q.question_id,
    to: q.inbox,
    wait_seconds: 30,
  });
}
if (q.status === "answered" || q.status === "settled_by_precedent") {
  console.log(`policy: ${q.answer?.label}`);
} else {
  // `expired`: the deadline passed and the question still takes an answer; `dismissed`.
  console.log(`${q.status}: ${q.next}`);
}
