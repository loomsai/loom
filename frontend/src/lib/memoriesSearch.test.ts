import { beforeEach, describe, expect, it, vi } from "vitest";
import type { SearchHit } from "../api";

// The store this module imports reads the client's token helpers as it is created.
vi.mock("../api", async (importOriginal) => ({
  ...(await importOriginal<typeof import("../api")>()),
  listMemories: vi.fn(),
  storedToken: vi.fn(),
}));
import { listMemories, storedToken } from "../api";
import { hitIdentity, removeQueryToken, resolveSearchWriter, rowIdOf } from "./memoriesSearch";

const jwt = (claims: Record<string, unknown>) => `h.${btoa(JSON.stringify(claims))}.s`;
const identity = { org: "dev", namespace: "alice", agent: "loom-ui" };
const hit = { memory_key: "deploy_note", agent: "claude-desktop", version_text: "1" } as SearchHit;
const ABORT = new AbortController().signal;

describe("resolveSearchWriter under a narrowed token", () => {
  beforeEach(() => {
    vi.clearAllMocks();
    vi.mocked(listMemories).mockResolvedValue({
      entries: [
        { memory_key: "deploy_note", agent: "claude-desktop", user_id: "u1", session_id: "s1", version_text: "1" },
      ],
      total: 1,
      truncated: false,
      namespace_version: "1",
    } as never);
  });

  it("names no writer from a single complete page that carries no namespace version", async () => {
    vi.mocked(storedToken).mockReturnValue(jwt({}));
    vi.mocked(listMemories).mockResolvedValue({
      entries: [
        { memory_key: "deploy_note", agent: "claude-desktop", user_id: "u1", session_id: "s1", version_text: "1" },
      ],
      total: 1,
      truncated: false,
      namespace_version: "",
    } as never);
    expect(await resolveSearchWriter(identity, hit, ABORT)).toBeUndefined();
  });

  it("sends the pinned user and no user wildcard", async () => {
    vi.mocked(storedToken).mockReturnValue(jwt({ read_user_id: "u1" }));
    expect(await resolveSearchWriter(identity, hit, ABORT)).toMatchObject({ user_id: "u1", session_id: "s1" });
    // the session wildcard is still allowed under own_user
    expect(vi.mocked(listMemories).mock.calls[0][0]).toMatchObject({ user_id: "u1", session_id: "*" });
  });

  it("does not ask when the token narrows reads and no user is known", async () => {
    vi.mocked(storedToken).mockReturnValue(jwt({ read_scope: "own_user" }));
    expect(await resolveSearchWriter(identity, hit, ABORT)).toBeUndefined();
    expect(listMemories).not.toHaveBeenCalled();
  });

  it("does not send a session wildcard under an own-session token", async () => {
    vi.mocked(storedToken).mockReturnValue(jwt({ read_scope: "own_session", read_user_id: "u1" }));
    expect(await resolveSearchWriter(identity, hit, ABORT)).toBeUndefined();
    expect(listMemories).not.toHaveBeenCalled();
  });

  it("leaves the user out for an end-user token, which the server pins itself", async () => {
    vi.mocked(storedToken).mockReturnValue(jwt({ sub: "user:u1", iss: "idp" }));
    expect(await resolveSearchWriter(identity, hit, ABORT)).toMatchObject({ user_id: "u1" });
    const sent = vi.mocked(listMemories).mock.calls[0][0];
    expect(sent.user_id).toBeUndefined();
    expect(sent.session_id).toBe("*");
  });

  it("reads later pages for a unique key and names its writer", async () => {
    vi.mocked(storedToken).mockReturnValue(jwt({}));
    const other = { memory_key: "deploy_note_2", agent: "claude-desktop", user_id: "u2", session_id: "s2" };
    vi.mocked(listMemories)
      .mockResolvedValueOnce({
        entries: [other],
        rows_read: 1,
        total: 2,
        truncated: true,
        namespace_version: "1",
      } as never)
      .mockResolvedValueOnce({
        entries: [
          { memory_key: "deploy_note", agent: "claude-desktop", user_id: "u1", session_id: "s1", version_text: "1" },
        ],
        rows_read: 1,
        total: 2,
        truncated: false,
        namespace_version: "1",
      } as never);
    expect(await resolveSearchWriter(identity, hit, ABORT)).toMatchObject({ user_id: "u1", session_id: "s1" });
    expect(vi.mocked(listMemories).mock.calls.map((c) => c[2]?.offset)).toEqual([0, 1]);
  });

  it("advances by the entries when the server reports no rows read", async () => {
    vi.mocked(storedToken).mockReturnValue(jwt({}));
    const row = (k: string) => ({
      memory_key: k,
      agent: "claude-desktop",
      user_id: "u1",
      session_id: "s1",
      version_text: "1",
    });
    vi.mocked(listMemories)
      .mockResolvedValueOnce({
        entries: [row("x")],
        rows_read: 0,
        total: 2,
        truncated: true,
        namespace_version: "1",
      } as never)
      .mockResolvedValueOnce({
        entries: [row("deploy_note")],
        rows_read: 0,
        total: 2,
        truncated: false,
        namespace_version: "1",
      } as never);
    expect(await resolveSearchWriter(identity, hit, ABORT)).toMatchObject({ user_id: "u1" });
    expect(vi.mocked(listMemories).mock.calls.map((c) => c[2]?.offset)).toEqual([0, 1]);
  });

  it("names no writer when the list is not read to its end", async () => {
    vi.mocked(storedToken).mockReturnValue(jwt({}));
    vi.mocked(listMemories).mockResolvedValue({ entries: [], rows_read: 0, total: 5, truncated: true } as never);
    expect(await resolveSearchWriter(identity, hit, ABORT)).toBeUndefined();
    expect(listMemories).toHaveBeenCalledTimes(1);
  });

  it("names no writer when an empty truncated page follows one match", async () => {
    vi.mocked(storedToken).mockReturnValue(jwt({}));
    const row = {
      memory_key: "deploy_note",
      agent: "claude-desktop",
      user_id: "u1",
      session_id: "s1",
      version_text: "1",
    };
    vi.mocked(listMemories)
      .mockResolvedValueOnce({
        entries: [row],
        rows_read: 1,
        total: 3,
        truncated: true,
        namespace_version: "1",
      } as never)
      .mockResolvedValueOnce({ entries: [], rows_read: 0, total: 3, truncated: true, namespace_version: "1" } as never);
    expect(await resolveSearchWriter(identity, hit, ABORT)).toBeUndefined();
  });

  it("keeps paging past a stale total while the page is truncated and finds a second writer", async () => {
    vi.mocked(storedToken).mockReturnValue(jwt({}));
    const row = (u: string) => ({
      memory_key: "deploy_note",
      agent: "claude-desktop",
      user_id: u,
      session_id: "s1",
      version_text: "1",
    });
    vi.mocked(listMemories)
      .mockResolvedValueOnce({
        entries: [row("u1")],
        rows_read: 1,
        total: 1,
        truncated: true,
        namespace_version: "1",
      } as never)
      .mockResolvedValueOnce({
        entries: [row("u2")],
        rows_read: 1,
        total: 2,
        truncated: false,
        namespace_version: "1",
      } as never);
    expect(await resolveSearchWriter(identity, hit, ABORT)).toBeUndefined();
    expect(vi.mocked(listMemories).mock.calls.map((c) => c[2]?.offset)).toEqual([0, 1]);
  });

  it("names no writer when the total is reached on a truncated page with nothing after it", async () => {
    vi.mocked(storedToken).mockReturnValue(jwt({}));
    const row = {
      memory_key: "deploy_note",
      agent: "claude-desktop",
      user_id: "u1",
      session_id: "s1",
      version_text: "1",
    };
    vi.mocked(listMemories)
      .mockResolvedValueOnce({
        entries: [row],
        rows_read: 1,
        total: 1,
        truncated: true,
        namespace_version: "1",
      } as never)
      .mockResolvedValueOnce({ entries: [], rows_read: 0, total: 1, truncated: true, namespace_version: "1" } as never);
    expect(await resolveSearchWriter(identity, hit, ABORT)).toBeUndefined();
    expect(listMemories).toHaveBeenCalledTimes(2);
  });

  it("names no writer when the namespace version changes between pages", async () => {
    vi.mocked(storedToken).mockReturnValue(jwt({}));
    const row = {
      memory_key: "deploy_note",
      agent: "claude-desktop",
      user_id: "u1",
      session_id: "s1",
      version_text: "1",
    };
    const fill = Array.from({ length: 99 }, (_, i) => ({ ...row, memory_key: `deploy_note_${i}` }));
    vi.mocked(listMemories)
      .mockResolvedValueOnce({
        entries: [row, ...fill],
        rows_read: 100,
        total: 101,
        truncated: false,
        namespace_version: "1",
      } as never)
      .mockResolvedValueOnce({
        entries: [],
        rows_read: 0,
        total: 100,
        truncated: false,
        namespace_version: "2",
      } as never);
    expect(await resolveSearchWriter(identity, hit, ABORT)).toBeUndefined();
  });

  it("names no writer when neither page carries a namespace version", async () => {
    vi.mocked(storedToken).mockReturnValue(jwt({}));
    const row = {
      memory_key: "deploy_note",
      agent: "claude-desktop",
      user_id: "u1",
      session_id: "s1",
      version_text: "1",
    };
    const fill = Array.from({ length: 99 }, (_, i) => ({ ...row, memory_key: `deploy_note_${i}` }));
    vi.mocked(listMemories)
      .mockResolvedValueOnce({
        entries: [row, ...fill],
        rows_read: 100,
        total: 101,
        truncated: false,
        namespace_version: "",
      } as never)
      .mockResolvedValueOnce({
        entries: [],
        rows_read: 0,
        total: 100,
        truncated: false,
        namespace_version: "",
      } as never);
    expect(await resolveSearchWriter(identity, hit, ABORT)).toBeUndefined();
  });

  it("keeps the wildcards for a namespace-wide token", async () => {
    vi.mocked(storedToken).mockReturnValue(jwt({}));
    await resolveSearchWriter(identity, hit, ABORT);
    expect(vi.mocked(listMemories).mock.calls[0][0]).toMatchObject({ user_id: "*", session_id: "*" });
  });

  it("names no writer from a row at another revision than the hit", async () => {
    vi.mocked(storedToken).mockReturnValue(jwt({}));
    vi.mocked(listMemories).mockResolvedValue({
      entries: [
        { memory_key: "deploy_note", agent: "claude-desktop", user_id: "u2", session_id: "s2", version_text: "2" },
      ],
      total: 1,
      truncated: false,
      namespace_version: "1",
    } as never);
    expect(await resolveSearchWriter(identity, hit, ABORT)).toBeUndefined();
  });

  it("names no writer for a hit that carries no revision", async () => {
    vi.mocked(storedToken).mockReturnValue(jwt({}));
    const bare = { memory_key: "deploy_note", agent: "claude-desktop" } as SearchHit;
    expect(await resolveSearchWriter(identity, bare, ABORT)).toBeUndefined();
  });
});

describe("hit identity", () => {
  const full = { memory_key: "k", agent: "a", user_id: "u", session_id: "s" };

  it("is a row's own identity when the hit names its writer in full", () => {
    expect(hitIdentity("alice", full)).toBe(rowIdOf("alice", full));
  });

  it("matches no row when the hit leaves a writer field out", () => {
    const ids = [
      { memory_key: "k", agent: "a", user_id: "other" },
      { memory_key: "k", agent: "a" },
      { memory_key: "k" },
    ].map((h) => hitIdentity("alice", h));
    for (const id of ids) {
      expect(id).not.toBe(rowIdOf("alice", full));
      expect(id).not.toBe(rowIdOf("alice", { memory_key: "k" }));
    }
    expect(new Set(ids).size).toBe(3);
  });

  it("keeps a foreign namespace's hit apart from the home row", () => {
    const foreign = { ...full, namespace: "bob" };
    expect(hitIdentity("alice", foreign)).not.toBe(rowIdOf("alice", full));
  });
});

describe("removeQueryToken", () => {
  // Fails if a link's tag that leaves the address is put back, or another token goes with it.
  it("takes the token out in any case and never adds it", () => {
    expect(removeQueryToken("retries tag:Ops agent:a", "tag:ops")).toBe("retries agent:a");
    expect(removeQueryToken("retries ", "tag:ops")).toBe("retries ");
    expect(removeQueryToken("", "tag:ops")).toBe("");
  });
});
