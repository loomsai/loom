import { describe, expect, it } from "vitest";
import type { AuditEntry } from "../../api";
import { utcDate } from "../../lib/format";
import { repositoryText } from "../../test/opNames";
import {
  actorText,
  dayGroups,
  documentVerdict,
  eventLabel,
  exclusionLabel,
  groupLabel,
  groupLine,
  groupRows,
  isPreview,
  isZoomLink,
  letsBackInOnly,
  mergeRows,
  rulesLabel,
  timeline,
  type AuditItem,
  type KnownHashes,
  type SourceKinds,
} from "./auditGroups";

// tests/fixtures/document_verdicts.json: audit rows in their writers' subject shapes, and
// the sentence `loom audit document` (sdk/python/loom/cli_audit.py) prints for them too.
type FixtureRow = Omit<AuditEntry, "subject" | "request_id"> & { subject: Record<string, unknown> };
type Line = { label: string; actor: string; cause: string; item_type: string; item_time: string };
type Case = {
  name: string;
  /** The hashes `audit.list` answers in `document_sha256s`. */
  matched?: string[];
  rows: FixtureRow[];
  kinds?: SourceKinds;
  sentence: string | null;
  /** The UTC day the verdict row's restore window ends, which `{until}` stands for. */
  until?: string;
  verdict_ts?: string;
  timeline: Line[];
};
type Fixture = {
  /** The time the verdicts are built at. */
  now: string;
  kinds: SourceKinds;
  cases: Case[];
  day: {
    rows: FixtureRow[];
    groups: { address_sha256: string; item_time: string; sentence: string; until?: string; timeline: Line[] }[];
  };
  zoom_links: [string, boolean][];
};
// null in a frontend-only checkout, which has no tests tree.
const text = await repositoryText("tests/fixtures", "document_verdicts.json");
const fixture = text === null ? null : (JSON.parse(text) as Fixture);

/** The rows as `audit.list` serves them: each subject as JSON text. */
const wire = (rows: FixtureRow[]): AuditEntry[] =>
  rows.map((r) => ({ ...r, subject: JSON.stringify(r.subject), request_id: "" }));
const lines = (rows: AuditEntry[], kinds: SourceKinds, known: KnownHashes): Line[] =>
  timeline(rows, kinds, known).map(({ label, actor, cause, item_type, item_time }) => ({
    label,
    actor,
    cause,
    item_type,
    item_time,
  }));
const WHEN = () => "{when}";
const NOW = fixture ? Date.parse(fixture.now) : 0;
/** A fixture sentence as the dashboard draws it: `{until}` is a day, "Mar 2, 2027". */
const drawn = (want: { sentence: string | null; until?: string }) =>
  want.sentence?.replace("{until}", utcDate(want.until)) ?? null;

describe("documentVerdict over the shared fixtures", () => {
  it("words each case as loom audit document does", () => {
    if (fixture === null) return;
    for (const c of fixture.cases) {
      const rows = wire(c.rows);
      const kinds = c.kinds ?? fixture.kinds;
      const known = new Set(c.matched ?? []);
      const verdict = documentVerdict(rows, kinds, known, WHEN, NOW);
      expect(verdict?.sentence ?? null, c.name).toBe(drawn(c));
      if (verdict) expect(verdict.row.ts, c.name).toBe(c.verdict_ts ?? rows[0].ts);
      expect(lines(rows, kinds, known), c.name).toEqual(c.timeline);
    }
  });

  it("groups a day's rows by transcript in meeting order", () => {
    if (fixture === null) return;
    const groups = dayGroups(wire(fixture.day.rows));
    expect(groups.map((g) => [g.address, g.itemTime])).toEqual(
      fixture.day.groups.map((g) => [g.address_sha256, g.item_time]),
    );
    groups.forEach((g, i) => {
      const known = new Set([g.address]);
      expect(documentVerdict(g.rows, fixture.kinds, known, WHEN, NOW)?.sentence).toBe(drawn(fixture.day.groups[i]));
      expect(lines(g.rows, fixture.kinds, known)).toEqual(fixture.day.groups[i].timeline);
    });
  });

  it("tells a Zoom link apart from the stored recording address", () => {
    if (fixture === null) return;
    for (const [link, zoom] of fixture.zoom_links) expect(isZoomLink(link), link).toBe(zoom);
  });
});

let at = 0;
const row = (event_type: string, subject: Record<string, unknown>, namespace = "ns1"): AuditEntry => ({
  // Newest first: each row a minute older than the one before.
  ts: new Date(Date.UTC(2026, 11, 3, 14, 0) - 60_000 * at++).toISOString(),
  event_type,
  actor: "worker:knowledge-source-retention",
  subject: JSON.stringify(subject),
  request_id: "",
  namespace,
});
const removed = (cause: string, pass_id = "p_1", source = "weekly-planning") =>
  row("knowledge.document.removed", {
    address_sha256: `h${at}`,
    item_time: "2026-11-04T15:00:00",
    item_type: "meeting_transcript",
    cause,
    pass_id,
    source,
  });
const labelText = (item: AuditItem, kinds: SourceKinds = {}) => {
  if (item.kind !== "group") throw new Error("not a group");
  const l = groupLabel(item, kinds);
  return `${l.lead}${l.source}${l.tail}`;
};

describe("groupRows", () => {
  it("makes one group per cause of a pass", () => {
    const rows = [removed("retention"), removed("rule"), removed("retention"), removed("rule"), removed("retention")];
    const items = groupRows(rows, false);
    expect(items.map((i) => labelText(i))).toEqual([
      "3 meeting transcripts deleted for good from weekly-planning by the source's retention",
      "2 meeting transcripts deleted for good from weekly-planning by an exclusion rule",
    ]);
  });

  it("merges a pass across loaded pages and marks the group that may hold more", () => {
    const first = [removed("retention"), row("namespace.register", { namespace: "x" })];
    const second = [removed("retention"), removed("retention")];
    const items = groupRows([...first, ...second], true);
    expect(items).toHaveLength(2);
    expect(labelText(items[0])).toBe(
      "3+ meeting transcripts deleted for good from weekly-planning by the source's retention",
    );
    expect(items[1]).toMatchObject({ kind: "row" });
  });

  it("names the store from the source's kind, else the source", () => {
    const items = groupRows([removed("store_deleted", "p_2", "board-calls")], false);
    expect(labelText(items[0], { "board-calls": "recording" })).toBe(
      "1 meeting transcript deleted for good from board-calls after deletion at Zoom",
    );
    expect(labelText(items[0])).toBe(
      "1 meeting transcript deleted for good from board-calls after deletion at the source",
    );
    const unknown = groupRows([removed("mystery", "p_3")], false);
    expect(labelText(unknown[0])).toBe("1 meeting transcript deleted for good from weekly-planning for privacy");
  });

  it("labels deferrals, purges and decision cascades", () => {
    const deferred = [1, 2, 3].map(() =>
      row("knowledge.document.deferred", { address_sha256: "h", cause: "retention", pass_id: "p_4", source: "a" }),
    );
    const purged = [1, 2].map(() =>
      row("knowledge.document.purged", { address_sha256: "h", purge_cause: "retention", pass_id: "p_5" }),
    );
    const cascade = [row("decision.cascade", { memory_id: "m", action: "retired", pass_id: "p_6" })];
    expect(groupRows([...deferred, ...purged, ...cascade], false).map((i) => labelText(i))).toEqual([
      "3 deletions deferred by a legal hold",
      "Purged 2 documents",
      "1 decision retired after their document was removed",
    ]);
  });

  // Fails when a retention pass's rewrites read as a speaker erasure, or a line drops the
  // count of messages removed.
  it("labels a retention pass's rewritten threads", () => {
    const rewritten = [4, 1].map((turns) =>
      row("knowledge.document.rewritten", {
        address_sha256: "h",
        cause: "retention",
        pass_id: "p_7",
        turns,
        participants: 0,
        retitled: false,
      }),
    );
    const [item] = groupRows(rewritten, false);
    expect(labelText(item)).toBe("Older messages removed from 2 threads for retention");
    expect(rewritten.map((r) => groupLine(r, rewritten, {}))).toEqual([
      "4 older messages removed",
      "1 older message removed",
    ]);
    expect(eventLabel("knowledge.document.rewritten")).toBe("Document rewritten");
  });

  // Fails when an attribution opt-out's rewrites read as a speaker erasure that removed
  // words, or a line drops the count of turns renamed or, for a participant who never
  // spoke, of participants removed.
  it("labels an attribution opt-out's rewritten meetings", () => {
    const rewritten = [3, 1, 0].map((turns) =>
      row("knowledge.document.rewritten", {
        address_sha256: "h",
        cause: "attribution_opt_out",
        pass_id: "oo_1",
        turns,
        participants: 1,
        retitled: false,
      }),
    );
    const [item] = groupRows(rewritten, false);
    expect(labelText(item)).toBe("Names removed from 3 meetings for the attribution opt-out");
    expect(rewritten.map((r) => groupLine(r, rewritten, {}))).toEqual([
      "3 turns renamed Participant",
      "1 turn renamed Participant",
      "1 participant removed",
    ]);
  });

  // Fails when a purge of older versions reads as purged documents, for any cause: every
  // document it touched stays. An opt-out row written before rows said so reads the same.
  it("labels a pass's purge of older versions by its cause", () => {
    const passes: [Record<string, unknown>, string][] = [
      [{ purge_cause: "erasure", pass_id: "e_1", older_versions: true }, "from 2 documents by an erasure"],
      [
        { purge_cause: "attribution_opt_out", pass_id: "oo_1", older_versions: true },
        "from 2 meetings for the attribution opt-out",
      ],
      [{ purge_cause: "attribution_opt_out", pass_id: "oo_2" }, "from 2 meetings for the attribution opt-out"],
    ];
    for (const [subject, want] of passes) {
      const purged = ["a", "b"].map((h) => row("knowledge.document.purged", { address_sha256: h, ...subject }));
      const [item] = groupRows(purged, false);
      expect(labelText(item)).toBe(`Older versions purged ${want}`);
    }
  });

  // Fails when one erasure's purges of kept documents' older versions and of deleted
  // documents whole share a line, which can name only one of them.
  it("splits an erasure's older-version purges from its whole purges", () => {
    const purged = [true, false, true].map((older, i) =>
      row("knowledge.document.purged", {
        address_sha256: `h${i}`,
        purge_cause: "erasure",
        pass_id: "e_2",
        mechanism: "erasure",
        ...(older ? { older_versions: true } : {}),
      }),
    );
    expect(groupRows(purged, false).map((i) => labelText(i))).toEqual([
      "Older versions purged from 2 documents by an erasure",
      "Purged 1 document",
    ]);
  });

  it("leaves a row of no pass as it is", () => {
    const items = groupRows([row("knowledge.delete", { source_uri: "docs://a.md" })], false);
    expect(items).toEqual([expect.objectContaining({ kind: "row" })]);
  });
});

describe("isPreview", () => {
  it("is true for a dry run and a preview action", () => {
    expect(isPreview(row("knowledge.legal_hold.place", { dry_run: true }))).toBe(true);
    expect(isPreview(row("knowledge.source.set_retention", { action: "preview" }))).toBe(true);
    expect(isPreview(row("knowledge.source.set_retention", { action: "set" }))).toBe(false);
  });

  it("keeps a preview newer than a removal out of the verdict", () => {
    const rows = [row("knowledge.source.set_retention", { action: "preview" }), removed("retention")];
    expect(documentVerdict(rows, {}, new Set(), WHEN)?.sentence).toBe(
      "Deleted for good by the source's retention on {when}, pass p_1.",
    );
  });
});

describe("rulesLabel", () => {
  // Fails when a rules row reads as another action, or a rules preview is not hidden with
  // the other previews.
  it("labels a rules row by its action, and a rules preview is a preview", () => {
    expect(rulesLabel({ action: "add" })).toBe("Exclusion rule added");
    expect(rulesLabel({ action: "remove" })).toBe("Exclusion rule removed");
    expect(rulesLabel({ action: "cancel" })).toBe("Exclusion rule removed, its deletion stopped");
    expect(rulesLabel({ action: "a_later_action" })).toBe("Exclusion rules changed");
    expect(isPreview(row("knowledge.source.set_rules", { action: "preview", dry_run: true }))).toBe(true);
  });
});

describe("exclusionLabel", () => {
  it("reads a let-back-in call from the counts, which a row an older build wrote has too", () => {
    expect(exclusionLabel({ name: "a", add: 0, remove: 2 })).toBe("Let back in");
    expect(exclusionLabel({ name: "a", add: 1, remove: 2 })).toBe("Excluded from its source");
    expect(exclusionLabel({ name: "a", add: 1, remove: 0 })).toBe("Excluded from its source");
    expect(letsBackInOnly({ name: "a", add: 0, remove: 2 })).toBe(true);
    expect(letsBackInOnly({ name: "a", add: 1, remove: 2 })).toBe(false);
  });
});

describe("actorText", () => {
  it("names an actor as loom.cli_text.actor_text does", () => {
    expect(actorText("human:ana@acme.com")).toBe("ana@acme.com");
    expect(actorText("process:ci-bot")).toBe("ci-bot (process)");
    expect(actorText("person:5a75")).toBe("the person (hashed)");
    expect(actorText("worker:knowledge-source-sync")).toBe("worker:knowledge-source-sync");
    expect(actorText("ana")).toBe("ana");
  });
});

describe("mergeRows", () => {
  it("keeps the loaded rows a read of the pass that stopped early did not reach", () => {
    const [newest, middle, oldest] = [removed("retention"), removed("retention"), removed("retention")];
    // One request writes a pass's rows: each still counts, told apart by its subject.
    const same = (r: AuditEntry) => ({ ...r, ts: newest.ts, request_id: "rid" });
    expect(mergeRows([same(newest)], [same(newest), same(middle), same(oldest)])).toHaveLength(3);
    expect(mergeRows([newest], [middle, oldest, newest])).toEqual([newest, middle, oldest]);
  });
});

describe("eventLabel", () => {
  it("names the document rows in words", () => {
    expect(eventLabel("knowledge.document.removed")).toBe("Deleted for good");
    expect(eventLabel("knowledge.document.purged")).toBe("Purged");
    expect(eventLabel("knowledge.restore")).toBe("Document restore");
  });
});
