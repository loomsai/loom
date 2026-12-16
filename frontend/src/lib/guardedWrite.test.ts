import { describe, expect, it } from "vitest";
import { CREATE_ONLY, changedSinceListed, conflictOf, freeAddress, overRevision, writerLabel } from "./guardedWrite";

describe("guardedWrite", () => {
  it("an add creates only; a write over a document names its revision, but never 0", () => {
    expect(CREATE_ONLY).toEqual({ expected_revision: 0 });
    expect(overRevision(7)).toEqual({ expected_revision: 7 });
    // No write numbered it: sent unguarded.
    expect(overRevision(0)).toEqual({});
  });

  it("reads a conflict from the answer, and an answer without an outcome as stored", () => {
    const current = { revision: 4, content_sha256: "c", actor: "human:dana", written_at: "2026-12-12T10:04:00Z" };
    expect(conflictOf("a.md", { outcome: "conflict", current, note: "Not written." })).toEqual({
      sourceUri: "a.md",
      current: { revision: 4, actor: "human:dana", written_at: "2026-12-12T10:04:00Z" },
      note: "Not written.",
    });
    // Nothing live: a live revision always has its write time.
    const none = { revision: 0, content_sha256: "", actor: "", written_at: null };
    expect(conflictOf("a.md", { outcome: "conflict", current: none })).toEqual({
      sourceUri: "a.md",
      current: null,
      note: "",
    });
    // A conflict is never read as stored, even one that names nothing live.
    expect(conflictOf("a.md", { outcome: "conflict" })).toEqual({ sourceUri: "a.md", current: null, note: "" });
    expect(conflictOf("a.md", { outcome: "published", revision: 5 })).toBeNull();
    // A server a release behind ignores the guard and answers no outcome: the write stood.
    expect(conflictOf("a.md", {})).toBeNull();
  });

  it("offers the first free address, the suffix before the last segment's extension", () => {
    const taken = new Set(["guides/setup.md", "guides/setup-2.md"]);
    expect(freeAddress("guides/setup.md", taken)).toBe("guides/setup-3.md");
    expect(freeAddress("kb://runbook", new Set())).toBe("kb://runbook-2");
    expect(freeAddress("https://wiki.example.com/page", new Set())).toBe("https://wiki.example.com/page-2");
    expect(freeAddress("config/.env", new Set())).toBe("config/.env-2");
  });

  it("a list row is current while its text's write time (read as times), title and tags are the live ones", () => {
    const live = { revision: 4, ingested_at: "2026-12-12T10:04:00", title: "A", tags: ["x", "y"] };
    const row = { source_uri: "a.md", ingested_at: "2026-12-12 10:04:00", title: "A", tags: ["x", "y"] };
    expect(changedSinceListed(row, live)).toBeNull();
    expect(changedSinceListed({ ...row, ingested_at: "2026-12-12T10:04:00Z" }, live)).toBeNull();
    const changed = {
      sourceUri: "a.md",
      current: { revision: 4, actor: "", written_at: "2026-12-12T10:04:00" },
      note: "",
    };
    expect(changedSinceListed({ ...row, ingested_at: "2026-12-12T09:00:00Z" }, live)).toEqual(changed);
    // An edit of details keeps the revision and the text's write time.
    expect(changedSinceListed({ ...row, title: "B" }, live)).toEqual(changed);
    expect(changedSinceListed({ ...row, tags: ["x"] }, live)).toEqual(changed);
    expect(changedSinceListed({ ...row, tags: ["y", "x"] }, live)).toEqual(changed);
  });

  it("names a writer as the server's notes do", () => {
    expect(writerLabel("human:dana@example.com")).toBe("dana@example.com (person)");
    expect(writerLabel("process:ci-bot")).toBe("ci-bot (agent)");
    expect(writerLabel("process:sa:reporter-a1b2c3")).toBe("sa:reporter-a1b2c3 (agent)");
    expect(writerLabel("worker:knowledge-source-sync")).toBe("a document source's sync");
    expect(writerLabel("worker:code-repo-documents")).toBe("the code index, from a repository's Markdown file");
    expect(writerLabel("worker:structured-profile")).toBe("Loom (structured-profile)");
    expect(writerLabel("")).toBe("");
  });
});
