// Preview a copy rule and, with --apply, run the revision the preview answered.
// LOOM_BASE_URL=… LOOM_API_KEY=… LOOM_ORG=… npx tsx index.ts <namespace> <rule_id> [--apply]
import type { MemoryCopyRuleRunInput, MemoryCopyRuleRunOutput } from "@clickhouse/loom";
import { LoomClient, LoomError } from "@clickhouse/loom";

const [namespace, ruleId] = process.argv.slice(2).filter((arg) => !arg.startsWith("--"));
const apply = process.argv.includes("--apply");
if (!namespace || !ruleId) {
  console.error("usage: npx tsx index.ts <namespace> <rule_id> [--apply]");
  process.exit(2);
}
const org = process.env.LOOM_ORG ?? "dev";
const client = new LoomClient(); // LOOM_BASE_URL and LOOM_API_KEY from the environment

function printCounts(answer: MemoryCopyRuleRunOutput): void {
  // The source is named only to a reader of it.
  const source = answer.from_namespace || "withheld";
  console.log(`rule ${answer.rule_id} revision ${answer.revision}, from ${source}`);
  if (answer.source_counts === "withheld") {
    // A null count is one this caller may not read, never zero.
    console.log("source counts withheld");
    return;
  }
  const { matched, would_apply, noop, refused, already_copied } = answer;
  console.log(`matched ${matched}: would_apply ${would_apply}, noop ${noop}, refused ${refused}`);
  console.log(`already copied ${already_copied}${answer.truncated ? " (first 1000 matches)" : ""}`);
  for (const row of answer.rows ?? []) {
    console.log(`  ${row.status}${row.reason ? ` (${row.reason})` : ""}: ${row.memory_key}`);
  }
}

// The preview: `dry_run` is true unless the request says otherwise.
const request: MemoryCopyRuleRunInput = { org, namespace, rule_id: ruleId };
try {
  const preview: MemoryCopyRuleRunOutput = await client.memory.copyRuleRun(request);
  printCounts(preview);
  const proposes = preview.would_apply !== null && preview.would_apply > 0;
  if (apply && proposes) {
    // The owner runs the conditions the preview showed: the same request, at its revision.
    const ran: MemoryCopyRuleRunOutput = await client.memory.copyRuleRun({
      ...request,
      dry_run: false,
      revision: preview.revision,
    });
    console.log(
      `applied ${ran.applied}, failed ${ran.failed}; ${ran.pending} undecided before this call`,
    );
  } else if (apply) {
    console.log("nothing new to propose");
  }
} catch (e) {
  if (!(e instanceof LoomError)) throw e;
  // A refusal: not the rule's owner, a revision that moved, a paused rule, a source you cannot read.
  console.error(`${e.code} (${e.status}): ${e.message}`);
  process.exitCode = 1;
}
