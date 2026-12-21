// With auth off the page acts as the server's single user: the subject and org the boot
// snippet names (`authOffWhoami`). Its namespaces are the ones list_mine grants that user;
// a link's or the saved pick opens only when that list names it.
import { cleanup, render, waitFor } from "./test/rtl";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

vi.hoisted(() => {
  window.__LOOM_AUTH_DISABLED = true;
  window.__LOOM_AUTH_OFF_SUBJECT = "you";
  window.__LOOM_AUTH_OFF_ORG = "acme";
  window.__LOOM_DEFAULT_NAMESPACE = "local";
});
const { preloadView } = vi.hoisted(() => ({ preloadView: vi.fn() }));
// The views load through the registry's loaders (App.tsx), so the mock keeps them.
vi.mock("./views/registry", async (importOriginal) => ({
  ...(await importOriginal<typeof import("./views/registry")>()),
  preloadView,
}));
vi.mock("./lib/navigation", () => ({ goToSso: vi.fn(), reloadPage: vi.fn() }));

import App from "./App";
import { useStore } from "./lib/state";
import { invalidateShared } from "./lib/sharedReads";

const row = (namespace: string, kind = "memory") => ({
  namespace,
  role: "admin",
  status: "active",
  visibility: "private",
  description: "",
  joined_at: null,
  is_new: false,
  kind,
});

let mine: { ok: boolean; rows: ReturnType<typeof row>[] } = { ok: true, rows: [] };
let health: Record<string, unknown> = {};
// What list_mine waits on before it answers.
let mineHeld: Promise<void> = Promise.resolve();
const asked: { path: string; body: Record<string, unknown>; auth: string | null }[] = [];

describe("boot with auth off", () => {
  beforeEach(() => {
    localStorage.clear();
    invalidateShared();
    asked.length = 0;
    preloadView.mockClear();
    mineHeld = Promise.resolve();
    mine = { ok: true, rows: [row("local"), row("my-app"), row("code-loom", "code")] };
    health = {};
    useStore.setState({
      authed: false,
      whoami: null,
      myNamespaces: null,
      identity: null,
      view: "memories",
      policiesOn: false,
    });
    Element.prototype.scrollTo = vi.fn();
    vi.stubGlobal(
      "fetch",
      vi.fn(async (url: string, init?: RequestInit) => {
        const path = new URL(url, "http://localhost").pathname;
        const auth = new Headers(init?.headers).get("Authorization");
        const sent = typeof init?.body === "string" ? JSON.parse(init.body) : {};
        asked.push({ path, body: sent, auth });
        if (path === "/v1/health") return new Response(JSON.stringify(health), { status: 200 });
        if (path === "/v1/namespace.list_mine") {
          await mineHeld;
          return mine.ok
            ? new Response(JSON.stringify({ rows: mine.rows }), { status: 200 })
            : new Response(JSON.stringify({ detail: "down" }), { status: 400 });
        }
        return new Response(JSON.stringify({ rows: [], entries: [], next_cursor: null }), { status: 200 });
      }),
    );
  });
  afterEach(() => {
    cleanup();
    vi.unstubAllGlobals();
    window.history.replaceState(null, "", "/");
  });

  const booted = () => waitFor(() => expect(useStore.getState().identity).not.toBeNull());

  it("acts as the server's single user in its org, and lists that user's namespaces", async () => {
    render(<App />);
    await booted();
    const { whoami, identity, myNamespaces } = useStore.getState();
    expect(whoami).toMatchObject({ authenticated: false, subject: "you", org: "acme" });
    expect(identity).toMatchObject({ org: "acme", namespace: "local" });
    expect(myNamespaces?.map((r) => r.namespace)).toEqual(["local", "my-app", "code-loom"]);
    expect(asked.find((a) => a.path === "/v1/namespace.list_mine")?.body).toMatchObject({ org: "acme" });
    expect(asked.map((a) => a.path)).not.toContain("/v1/whoami");
    // A bare root starts Memories' chunk, where the default namespace lands it.
    expect(preloadView).toHaveBeenCalledWith("memories");
  });

  // Fails if the sign-in's health read stops writing the policy mode the drawer lists
  // Policies by. On a code namespace the sidebar polls no badge, so that read is the only one.
  it("reads the deployment's policy mode at sign-in", async () => {
    health = { policy_mode: "enforce" };
    localStorage.setItem("loom_namespace_v1", "code-loom");
    render(<App />);
    await booted();
    await waitFor(() => expect(useStore.getState().policiesOn).toBe(true));
  });

  // A token left from a sign-in while auth was on would make every call act as its owner,
  // not as the single user the page names: boot signs it out before any call, and its
  // owner's chats go with the session, as at Sign out. The single user's stay.
  it("forgets a token left from a sign-in before any call, and keeps the single user's chats", async () => {
    const b64 = (o: object) => btoa(JSON.stringify(o)).replace(/=+$/, "");
    localStorage.setItem("loom_token_v1", `${b64({ alg: "HS256" })}.${b64({ sub: "ada", org: "acme" })}.sig`);
    const owner = (subject: string) => ({ subject, org: "acme", scope: "-", user: "-" });
    const entry = (id: string, subject: string) => ({
      id,
      owner: owner(subject),
      namespace: "local",
      title: id,
      updated: Date.now(),
      bytes: 2,
    });
    localStorage.setItem(
      "loom_assistant_index",
      JSON.stringify({ entries: [entry("c-ada", "ada"), entry("c-you", "you")], tombstones: {} }),
    );
    localStorage.setItem("loom_assistant_c_c-ada", "{}");
    localStorage.setItem("loom_assistant_c_c-you", "{}");
    render(<App />);
    await booted();
    expect(localStorage.getItem("loom_token_v1")).toBeNull();
    expect(useStore.getState().whoami).toMatchObject({ subject: "you", org: "acme" });
    const list = asked.find((a) => a.path === "/v1/namespace.list_mine");
    expect(list?.body).toMatchObject({ org: "acme" });
    expect(list?.auth).toBeNull();
    expect(asked.filter((a) => a.auth !== null)).toEqual([]);
    await waitFor(() => expect(localStorage.getItem("loom_assistant_c_c-ada")).toBeNull());
    expect(localStorage.getItem("loom_assistant_c_c-you")).toBe("{}");
  });

  // The token may be a `loom login` session pasted in while auth was on: forgetting it here
  // must not end that session on the server, which nobody asked for.
  it("forgets a session token at boot without revoking its session", async () => {
    const b64 = (o: object) => btoa(JSON.stringify(o)).replace(/=+$/, "");
    const claims = { sub: "ada", org: "acme", sid: "s-1" };
    localStorage.setItem("loom_token_v1", `${b64({ alg: "HS256" })}.${b64(claims)}.sig`);
    render(<App />);
    await booted();
    expect(localStorage.getItem("loom_token_v1")).toBeNull();
    expect(asked.map((a) => a.path)).not.toContain("/oauth/revoke");
  });

  it("opens the saved pick that list_mine names", async () => {
    localStorage.setItem("loom_namespace_v1", "my-app");
    render(<App />);
    await booted();
    expect(useStore.getState().identity?.namespace).toBe("my-app");
  });

  it("opens a link's namespace that list_mine names, and keeps it in the address", async () => {
    window.history.replaceState(null, "", "/memories?namespace=my-app");
    render(<App />);
    await booted();
    expect(useStore.getState().identity?.namespace).toBe("my-app");
    await waitFor(() => expect(new URLSearchParams(window.location.search).get("namespace")).toBe("my-app"));
  });

  it("lands a bare root on Repositories when the saved pick is a code namespace", async () => {
    localStorage.setItem("loom_namespace_v1", "code-loom");
    render(<App />);
    await booted();
    expect(useStore.getState().identity?.namespace).toBe("code-loom");
    expect(useStore.getState().view).toBe("code");
  });

  it("loads the view the address names before list_mine answers", async () => {
    let answer!: () => void;
    mineHeld = new Promise((resolve) => {
      answer = resolve;
    });
    window.history.replaceState(null, "", "/runs");
    render(<App />);
    await waitFor(() => expect(asked.map((a) => a.path)).toContain("/v1/namespace.list_mine"));
    expect(preloadView).toHaveBeenCalledWith("runs");
    answer();
    await booted();
    expect(useStore.getState().view).toBe("runs");
  });

  it("passes over a saved pick no row backs for the default", async () => {
    localStorage.setItem("loom_namespace_v1", "gone");
    render(<App />);
    await booted();
    expect(useStore.getState().identity?.namespace).toBe("local");
  });

  it("opens the default when the list read fails", async () => {
    mine = { ok: false, rows: [] };
    localStorage.setItem("loom_namespace_v1", "my-app");
    render(<App />);
    await booted();
    expect(useStore.getState().identity?.namespace).toBe("local");
  });
});
