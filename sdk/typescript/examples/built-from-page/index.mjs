// A summary page built from two documents, marked when one of them changes, then rebuilt.
// Run against a Loom with a model provider:  LOOM_BASE_URL=… LOOM_API_KEY=… node index.mjs
import { Datapack, LoomError } from "@clickhouse/loom";

const org = process.env.LOOM_ORG ?? "dev";
const namespace = process.env.LOOM_NAMESPACE ?? `ts-example-${Math.random().toString(16).slice(2, 8)}`;
const pack = new Datapack(org, namespace, { consumer: "ts-example" }); // LOOM_BASE_URL / LOOM_API_KEY from env
const bot = pack.agent("docs-assistant");

const sources = {
  "kb/refunds.md": ["Refund policy", "# Refund policy\n\nUnopened items can be returned within 30 days for a full refund.\n"],
  "kb/shipping.md": ["Shipping times", "# Shipping times\n\nDomestic orders arrive in 3 to 5 business days.\n"],
};
const page = "kb/customer-faq.md";
const task = "Write a short customer FAQ from these documents.";

// The revision of each source the summary read: from its cited chunks, or from the source
// itself when a chunk predates revisions (revision 0).
async function sourcesRead(cited) {
  const seen = Object.fromEntries(cited.map((c) => [c.source_uri, c.revision ?? 0]));
  const out = [];
  for (const uri of Object.keys(sources)) {
    let revision = seen[uri] ?? 0;
    if (!revision) revision = (await bot.call("knowledge.get", { source_uri: uri })).revision;
    out.push({ source_uri: uri, revision });
  }
  return out;
}

// Synthesize the page and store it over `expectedRevision` (0: only when none is live).
async function build(expectedRevision) {
  const summary = await bot.call("knowledge.synthesize", { source_uris: Object.keys(sources), task });
  if (summary.abstain) throw new Error(`synthesize abstained: ${summary.abstain_reason}`);
  return bot.call("knowledge.upsert", {
    source_uri: page,
    title: "Customer FAQ",
    content: summary.answer,
    expected_revision: expectedRevision,
    derived_from: await sourcesRead(summary.cited_chunks ?? []),
  });
}

await pack.client
  .callRaw("namespace.register", { org, namespace, owner_email: "example@loom.test", kind: "bench" })
  .catch((e) => {
    if (!(e instanceof LoomError)) throw e;
  });

try {
  for (const [uri, [title, content]] of Object.entries(sources)) await bot.call("knowledge.add", { source_uri: uri, title, content });
  console.log(`built: ${(await build(0)).outcome}`);

  // A source changes: the page is marked at once.
  await bot.call("knowledge.upsert", {
    source_uri: "kb/refunds.md",
    title: "Refund policy",
    content: "# Refund policy\n\nUnopened items can be returned within 14 days for a full refund.\n",
  });
  const stale = await bot.call("knowledge.get", { source_uri: page });
  for (const s of stale.derived_from ?? []) console.log(`  ${s.source_uri}: ${s.state}, was ${s.revision}, now ${s.revision_now}`);

  // Rebuild over the revision read, naming the new source revision: the mark clears.
  const rebuilt = await build(stale.revision);
  console.log(`rebuilt: ${rebuilt.outcome}, marks cleared ${rebuilt.marks_cleared.length}`);
} finally {
  await bot.call("knowledge.bulk_delete", { source_uris: [...Object.keys(sources), page] });
}
