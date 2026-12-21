// The dashboard declares session protection on every request, and keeps the promise behind
// the declaration: once an answer carries the server's flag of private source text, this
// browser profile posts no page vitals, in any tab and for anyone who signs in.
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { forgetAssistantConversations } from "./lib/assistantStorage";
// Loaded once here so their first build is not charged to a test: `tab()` loads each again.
import "./api";
import "./api/assistantChat";
import "./lib/vitals";
import "./views/assistant/conversations";

const KEY = "loom_session_protection_marked_v1";
const HEADER = "X-Loom-Session-Protection";
const alice = { subject: "alice", org: "acme", scope: "-", user: "-" };

type Sent = { url: string; init?: RequestInit };

/** Every module again, as a newly opened tab loads them: no module state, the same storage. */
async function tab() {
  vi.resetModules();
  return {
    api: await import("./api"),
    vitals: await import("./lib/vitals"),
    protection: await import("./lib/sessionProtection"),
    chat: await import("./api/assistantChat"),
    conversations: await import("./views/assistant/conversations"),
  };
}

const json = (body: unknown, status = 200) => new Response(JSON.stringify(body), { status });

/** A chat answer's stream: one server-sent event per item, then `[DONE]`. */
function stream(events: unknown[]): Response {
  const text = [...events.map((e) => JSON.stringify(e)), "[DONE]"].map((d) => `data: ${d}\n\n`).join("");
  const body = new ReadableStream<Uint8Array>({
    start(controller) {
      controller.enqueue(new TextEncoder().encode(text));
      controller.close();
    },
  });
  return new Response(body, { status: 200, headers: { "Content-Type": "text/event-stream" } });
}

function stubFetch(answer: (url: string, init?: RequestInit) => Response | Promise<Response>): Sent[] {
  const sent: Sent[] = [];
  vi.stubGlobal(
    "fetch",
    vi.fn(async (url: string, init?: RequestInit) => {
      sent.push({ url, init });
      return answer(url, init);
    }),
  );
  return sent;
}

const declared = (s: Sent) => new Headers(s.init?.headers).get(HEADER);
const vitalsPosts = (sent: Sent[]) => sent.filter((s) => s.url === "/v1/ui.vitals");

/** One page view begun and ended: an unmarked browser posts one `ui.vitals` row for it. */
function view(vitals: Awaited<ReturnType<typeof tab>>["vitals"]): void {
  vitals.startView("memories");
  vitals.flushView({ org: "acme", namespace: "team" }, "b1");
}

function jwt(payload: Record<string, unknown>): string {
  const b64 = (s: string) => btoa(s).replace(/\+/g, "-").replace(/\//g, "_").replace(/=+$/, "");
  return `${b64(JSON.stringify({ alg: "HS256" }))}.${b64(JSON.stringify(payload))}.sig`;
}

beforeEach(() => {
  localStorage.clear();
});
afterEach(() => {
  vi.restoreAllMocks();
  vi.unstubAllGlobals();
  localStorage.clear();
});

describe("the declaration", () => {
  it("every request carries the declaration", async () => {
    const { api, vitals, chat } = await tab();
    const sent = stubFetch(() => json({ authenticated: true }));
    await api.post("/v1/memory.list", { org: "acme" }, undefined, { idempotencyKey: "k1" });
    await api.getJson("/v1/me/sharing-summary");
    await api.getResponse("/v1/knowledge.download?id=d1");
    await api.postFile("/v1/knowledge.upload?name=a.txt", new Blob(["a"]));
    await chat.postStreaming(
      "/v1/assistant/chat/completions",
      {},
      { Accept: "text/event-stream" },
      AbortSignal.abort(),
    );
    await api.whoami();
    await api.whoami("another.token.sig");
    view(vitals);
    expect(sent.map((s) => s.url)).toEqual([
      "/v1/memory.list",
      "/v1/me/sharing-summary",
      "/v1/knowledge.download?id=d1",
      "/v1/knowledge.upload?name=a.txt",
      "/v1/assistant/chat/completions",
      "/v1/whoami",
      "/v1/whoami",
      "/v1/ui.vitals",
    ]);
    expect(sent.map(declared)).toEqual(Array(8).fill("v1"));
    // The headers each call had before are still sent beside it.
    expect(new Headers(sent[0].init?.headers).get("Idempotency-Key")).toBe("k1");
    expect(new Headers(sent[3].init?.headers).get("Content-Type")).toBe("application/octet-stream");
    expect(new Headers(sent[4].init?.headers).get("Accept")).toBe("text/event-stream");
    expect(new Headers(sent[6].init?.headers).get("Authorization")).toBe("Bearer another.token.sig");
  });
});

describe("the mark", () => {
  it("a marked answer marks the browser", async () => {
    const { api, protection } = await tab();
    stubFetch(() => json({ mirrored: true, results: [] }));
    expect(protection.marked()).toBe(false);
    await api.post("/v1/knowledge.search", { org: "acme" });
    expect(protection.marked()).toBe(true);
    expect(localStorage.getItem(KEY)).toBe("1");
  });

  it("a marked refusal marks the browser", async () => {
    const { api, protection } = await tab();
    stubFetch(() => json({ mirrored: true, detail: { code: "RATE_LIMITED", message: "slow down" } }, 429));
    await expect(api.post("/v1/knowledge.search", { org: "acme" })).rejects.toMatchObject({ code: "RATE_LIMITED" });
    expect(protection.marked()).toBe(true);
    expect(localStorage.getItem(KEY)).toBe("1");
  });

  it("a marked stream event marks the browser", async () => {
    const { chat, protection } = await tab();
    stubFetch(() => stream([{ mirrored: true }, { choices: [{ delta: { content: "hello" } }] }]));
    const text: string[] = [];
    const seen: boolean[] = [];
    await chat.streamAssistantChat(
      "team",
      [{ role: "user", content: "q" }],
      {
        onText: (t) => {
          text.push(t);
          // The flag is read before the answer's first text reaches the page.
          seen.push(protection.marked());
        },
      },
      new AbortController().signal,
    );
    expect(text).toEqual(["hello"]);
    expect(seen).toEqual([true]);
    expect(localStorage.getItem(KEY)).toBe("1");
  });

  it.each([
    ["a string", "true"],
    ["a number", 1],
    ["null", null],
    ["an object", {}],
    ["a list", []],
  ])("a flag that is not a Boolean marks the browser: %s", async (_name, flag) => {
    const { api, protection } = await tab();
    stubFetch(() => json({ mirrored: flag, results: [] }));
    await api.post("/v1/knowledge.search", { org: "acme" });
    expect(protection.marked()).toBe(true);
  });

  it("an answer without the flag marks nothing", async () => {
    const { api, chat, protection } = await tab();
    const answers: Response[] = [
      json({ results: [{ mirrored: true, document: { mirrored: true } }] }), // a row's own field
      json({ mirrored: false, results: [] }),
      json([{ mirrored: true }]), // a list is not an answer's top level
      json({ detail: { code: "NOT_FOUND", message: "no such row", mirrored: true } }, 404),
      stream([{ choices: [{ delta: { content: "hello", mirrored: true } }] }]),
    ];
    stubFetch(() => answers.shift() ?? json({}));
    await api.post("/v1/knowledge.list", { org: "acme" });
    await api.post("/v1/knowledge.list", { org: "acme" });
    await api.post("/v1/knowledge.list", { org: "acme" });
    await expect(api.post("/v1/knowledge.get", { org: "acme" })).rejects.toMatchObject({ code: "NOT_FOUND" });
    await chat.streamAssistantChat("team", [], { onText: () => undefined }, new AbortController().signal);
    expect(protection.marked()).toBe(false);
    expect(localStorage.getItem(KEY)).toBeNull();
  });
});

describe("page vitals", () => {
  it("a marked browser posts no vitals", async () => {
    const { api, vitals } = await tab();
    const sent = stubFetch(() => json({ mirrored: true }));
    await api.post("/v1/knowledge.search", { org: "acme" });
    view(vitals);
    view(vitals);
    expect(vitalsPosts(sent)).toHaveLength(0);
  });

  it("an unmarked browser posts vitals with the declaration", async () => {
    const { api, vitals } = await tab();
    const sent = stubFetch(() => json({ results: [] }));
    await api.post("/v1/knowledge.search", { org: "acme" });
    view(vitals);
    const [post] = vitalsPosts(sent);
    expect(declared(post)).toBe("v1");
    expect(post.init?.keepalive).toBe(true);
    expect(JSON.parse(String(post.init?.body))).toMatchObject({ route: "memories", namespace: "team" });
  });

  it("a second tab reads the mark", async () => {
    const first = await tab();
    const sent = stubFetch((url) => json(url === "/v1/ui.vitals" ? {} : { mirrored: true }));
    await first.api.post("/v1/knowledge.search", { org: "acme" });
    const second = await tab();
    expect(second.protection.marked()).toBe(true);
    view(second.vitals);
    expect(vitalsPosts(sent)).toHaveLength(0);
    // Without the stored key the second tab would post: the mark is the key, not the tab.
    localStorage.removeItem(KEY);
    const third = await tab();
    view(third.vitals);
    expect(vitalsPosts(sent)).toHaveLength(1);
  });

  it("a restored marked chat is opened in a browser that posts no vitals", async () => {
    localStorage.setItem("loom_token_v1", jwt({ sub: "alice", org: "acme" }));
    const first = await tab();
    const sent = stubFetch((url) => json(url === "/v1/ui.vitals" ? {} : { mirrored: true }));
    await first.api.post("/v1/knowledge.search", { org: "acme" });
    first.conversations.adoptEpoch(null);
    const saved = first.conversations.saveConversation({
      id: "c1",
      owner: alice,
      namespace: "team",
      title: "q",
      turns: [{ id: "t1", question: "q", answer: "text of a private source", state: "done", at: 1 }],
      trimmed: false,
      updated: Date.now(),
    });
    expect(saved).toBe(true);
    const later = await tab();
    expect(later.conversations.readConversation("c1", alice)?.turns[0].answer).toBe("text of a private source");
    view(later.vitals);
    expect(vitalsPosts(sent)).toHaveLength(0);
  });

  it("sign-out keeps the mark", async () => {
    localStorage.setItem("loom_token_v1", jwt({ sub: "alice", org: "acme" }));
    const { api, vitals, protection } = await tab();
    const sent = stubFetch((url) => json(url === "/v1/ui.vitals" ? {} : { mirrored: true }));
    await api.post("/v1/knowledge.search", { org: "acme" });
    expect(api.signOut()).toBe(true);
    forgetAssistantConversations();
    expect(localStorage.getItem("loom_token_v1")).toBeNull();
    expect(localStorage.getItem(KEY)).toBe("1");
    // Another person signs in on the same browser, in a fresh page.
    localStorage.setItem("loom_token_v1", jwt({ sub: "bob", org: "acme" }));
    const next = await tab();
    expect(next.protection.marked()).toBe(true);
    view(next.vitals);
    view(vitals);
    expect(protection.marked()).toBe(true);
    expect(vitalsPosts(sent)).toHaveLength(0);
  });

  it("deleting every saved chat keeps the mark", async () => {
    localStorage.setItem("loom_token_v1", jwt({ sub: "alice", org: "acme" }));
    const { api, conversations } = await tab();
    const sent = stubFetch((url) => json(url === "/v1/ui.vitals" ? {} : { mirrored: true }));
    await api.post("/v1/knowledge.search", { org: "acme" });
    conversations.deleteAllConversations(alice);
    expect(localStorage.getItem(KEY)).toBe("1");
    const next = await tab();
    view(next.vitals);
    expect(vitalsPosts(sent)).toHaveLength(0);
  });

  it("an unreadable store counts as marked", async () => {
    const { vitals, protection } = await tab();
    const sent = stubFetch(() => json({}));
    vi.spyOn(Storage.prototype, "getItem").mockImplementation(() => {
      throw new DOMException("storage is disabled", "SecurityError");
    });
    expect(protection.marked()).toBe(true);
    view(vitals);
    expect(vitalsPosts(sent)).toHaveLength(0);
  });

  it("a store that cannot be written still marks the tab", async () => {
    const { api, vitals, protection } = await tab();
    const sent = stubFetch((url) => json(url === "/v1/ui.vitals" ? {} : { mirrored: true }));
    vi.spyOn(Storage.prototype, "setItem").mockImplementation(() => {
      throw new DOMException("the quota is spent", "QuotaExceededError");
    });
    await api.post("/v1/knowledge.search", { org: "acme" });
    expect(localStorage.getItem(KEY)).toBeNull();
    expect(protection.marked()).toBe(true);
    view(vitals);
    expect(vitalsPosts(sent)).toHaveLength(0);
  });

  const CALLS = 200;
  const MARKED = 117;
  const ascending = Array.from({ length: CALLS }, (_, i) => i);
  it.each([
    ["in the order sent", ascending],
    ["in reverse", [...ascending].reverse()],
  ])("two hundred parallel requests, one marked: the rest answered %s", async (_name, order) => {
    const { api, vitals } = await tab();
    const waiting = new Map<number, (r: Response) => void>();
    const sent = stubFetch((url, init) => {
      if (url === "/v1/ui.vitals") return json({});
      const { i } = JSON.parse(String(init?.body)) as { i: number };
      return new Promise<Response>((resolve) => waiting.set(i, resolve));
    });
    const calls = ascending.map((i) => api.post("/v1/knowledge.search", { org: "acme", i }));
    await vi.waitFor(() => expect(waiting.size).toBe(CALLS));
    // Nothing is marked while all two hundred are in flight: this view's row goes.
    view(vitals);
    expect(vitalsPosts(sent)).toHaveLength(1);
    waiting.get(MARKED)?.(json({ mirrored: true, results: [] }));
    await calls[MARKED];
    for (const i of order) {
      if (i === MARKED) continue;
      waiting.get(i)?.(json({ results: [] }));
      await calls[i];
      view(vitals);
    }
    expect(vitalsPosts(sent)).toHaveLength(1);
  });
});
