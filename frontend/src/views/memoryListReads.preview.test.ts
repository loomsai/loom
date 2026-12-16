import { beforeEach, describe, expect, it, vi } from "vitest";
import type { SearchHit } from "../api";

// The store the search helpers import reads the client's token helpers as it is created.
vi.mock("../api", async (importOriginal) => ({
  ...(await importOriginal<typeof import("../api")>()),
  listMemories: vi.fn(),
  storedToken: vi.fn(),
}));
import { listMemories, storedToken } from "../api";
import { rowIdOf } from "../lib/memoriesSearch";
import { readSearchPreview } from "./memoryListReads";

const identity = { org: "dev", namespace: "alice", agent: "loom-ui" };
const hit = { memory_key: "deploy_note", agent: "claude-desktop", version_text: "1" } as SearchHit;
const row = (user_id: string) => ({
  memory_key: "deploy_note",
  agent: "claude-desktop",
  user_id,
  session_id: "s1",
  version_text: "1",
});
const ABORT = new AbortController().signal;

describe("readSearchPreview for a hit that names no user or session", () => {
  beforeEach(() => {
    vi.clearAllMocks();
    vi.mocked(storedToken).mockReturnValue(`h.${btoa("{}")}.s`);
  });

  it("returns no preview when two writers share the key", async () => {
    vi.mocked(listMemories).mockResolvedValue({
      entries: [row("u1"), row("u2")],
      total: 2,
      truncated: false,
      namespace_version: "1",
    } as never);
    expect(await readSearchPreview(identity, hit, ABORT)).toBeNull();
  });

  it("returns the preview when one writer holds the key", async () => {
    vi.mocked(listMemories).mockResolvedValue({
      entries: [row("u1")],
      total: 1,
      truncated: false,
      namespace_version: "1",
    } as never);
    expect(await readSearchPreview(identity, hit, ABORT)).toMatchObject({ user_id: "u1" });
  });

  it("matches the row in the writer's namespace when it differs from the page's", async () => {
    vi.mocked(listMemories).mockResolvedValue({
      entries: [row("u1")],
      total: 1,
      truncated: false,
      namespace_version: "1",
    } as never);
    const named = { ...hit, namespace: "bob", user_id: "u1", session_id: "s1" } as SearchHit;
    expect(await readSearchPreview(identity, named, ABORT)).toMatchObject({ user_id: "u1" });
  });

  it("keeps a ranked chunk as a read-only preview of its excerpt", async () => {
    const chunk = {
      ...hit,
      memory_key: "chunk:abc",
      source: "chunk",
      content_excerpt: "the deploy runs at noon",
    } as SearchHit;
    const entry = await readSearchPreview(identity, chunk, ABORT);
    expect(entry).toMatchObject({ memory_key: "chunk:abc", value: "the deploy runs at noon", namespace: "alice" });
    expect(entry?.agent).toBeUndefined();
    expect(listMemories).not.toHaveBeenCalled();
  });

  it("carries the namespace the list was read in on the entry", async () => {
    vi.mocked(listMemories).mockResolvedValue({
      entries: [row("u1")],
      total: 1,
      truncated: false,
      namespace_version: "1",
    } as never);
    const named = { ...hit, namespace: "bob", user_id: "u1", session_id: "s1" } as SearchHit;
    const entry = await readSearchPreview(identity, named, ABORT);
    expect(entry).toMatchObject({ namespace: "bob" });
    // The page keys the preview as it keys the hit, so the two join.
    expect(rowIdOf(identity.namespace, entry as never)).toBe(rowIdOf(identity.namespace, named));
  });
});
