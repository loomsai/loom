// The page a source worker profile's authorization server sends the browser back to: what
// leaves the address and when, what is posted to the finish route, and where each answer
// leads.
import { StrictMode } from "react";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { act, cleanup, render, screen, waitFor } from "../test/rtl";

// The views load through the registry's loaders (App.tsx), so the mock keeps them.
vi.mock("./registry", async (importOriginal) => ({
  ...(await importOriginal<typeof import("./registry")>()),
  preloadView: vi.fn(),
}));
vi.mock("../lib/navigation", () => ({ goToSso: vi.fn(), reloadPage: vi.fn(), replacePage: vi.fn() }));

import App from "../App";
import { replacePage } from "../lib/navigation";
import { resetNamespaceRoleCache } from "../lib/namespaceRole";
import { invalidateShared } from "../lib/sharedReads";
import { useStore } from "../lib/state";
import { consumeWorkerConnectReturn, takeWorkerConnectReturn } from "../lib/workerConnect";
import { WorkerConnectCallback } from "./WorkerConnectCallback";

const FINISH = "/v1/worker-connect/finish";
const json = (body: unknown, status = 200) =>
  new Response(JSON.stringify(body), { status, headers: { "Content-Type": "application/json" } });

/** Every request, with the query the address held when it left. */
let sent: { path: string; search: string; body: unknown }[] = [];
/** What the finish route answers. */
let finish: () => Response = () => json({ status: "expired" });
const finishes = () => sent.filter((r) => r.path === FINISH);

function jwt(payload: Record<string, unknown>): string {
  const b64 = (s: string) => btoa(s).replace(/\+/g, "-").replace(/\//g, "_").replace(/=+$/, "");
  return `${b64(JSON.stringify({ alg: "HS256" }))}.${b64(JSON.stringify(payload))}.sig`;
}

/** The address the authorization server returned to, taken as boot takes it, then the page. */
function arrive(query: string, strict = false) {
  history.replaceState(null, "", `/worker-connect/callback${query}`);
  takeWorkerConnectReturn();
  return render(
    strict ? (
      <StrictMode>
        <WorkerConnectCallback />
      </StrictMode>
    ) : (
      <WorkerConnectCallback />
    ),
  );
}

beforeEach(() => {
  sent = [];
  finish = () => json({ status: "expired" });
  localStorage.clear();
  sessionStorage.clear();
  invalidateShared();
  resetNamespaceRoleCache();
  vi.stubGlobal(
    "fetch",
    vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const path = String(input instanceof Request ? input.url : input)
        .replace(/^https?:\/\/[^/]+/, "")
        .split("?")[0];
      const body: unknown = typeof init?.body === "string" ? JSON.parse(init.body) : null;
      sent.push({ path, search: window.location.search, body });
      if (path === FINISH) return finish();
      if (path === "/v1/whoami")
        return json({ authenticated: true, subject: "alice", org: "acme", namespaces: ["team"], roles: ["ADMIN"] });
      return json({ rows: [], status: "ok" });
    }),
  );
});

afterEach(() => {
  cleanup();
  consumeWorkerConnectReturn();
  vi.unstubAllGlobals();
  vi.clearAllMocks();
  useStore.setState({ whoami: null, myNamespaces: null, identity: null, sessionExpired: false });
  history.replaceState(null, "", "/");
});

describe("the return from a worker profile's authorization server", () => {
  // Fails when the values are taken after a request of the boot (the health read, whoami):
  // that request's referrer would carry the code.
  it("the code leaves the address before the finish is posted", async () => {
    Element.prototype.scrollTo = vi.fn();
    useStore.setState({ authed: true, whoami: null, myNamespaces: null, identity: null, view: "setup" });
    localStorage.setItem("loom_token_v1", jwt({ sub: "alice", org: "acme", namespaces: ["team"], roles: ["ADMIN"] }));
    finish = () => json({ status: "connected", namespace: "team" });
    history.replaceState(null, "", "/worker-connect/callback?state=st-1&code=code-proof");
    render(<App />);
    await waitFor(() => expect(finishes()).toHaveLength(1), { timeout: 5000 });
    expect(sent[0].path).not.toBe(FINISH);
    expect(sent.map((r) => r.search).filter((search) => /state|code/.test(search))).toEqual([]);
    expect(finishes()[0].body).toEqual({ state: "st-1", code: "code-proof" });
    await waitFor(() =>
      expect(replacePage).toHaveBeenCalledWith("/library?namespace=team&sources=open&worker_account=connected"),
    );
  });

  // Fails when a word is dropped or changed on the way, or the Sources section is not opened.
  it.each(["connected", "declined", "unavailable"])(
    "each answer word goes to the Library with that word: %s",
    async (word) => {
      finish = () => json({ status: word, namespace: "team docs" });
      arrive("?state=st-1&code=c-1");
      await waitFor(() =>
        expect(replacePage).toHaveBeenCalledWith(`/library?namespace=team+docs&sources=open&worker_account=${word}`),
      );
      expect(replacePage).toHaveBeenCalledTimes(1);
    },
  );

  it("expired stays on the page with a link to the Library", async () => {
    arrive("?state=st-1&code=c-1");
    expect(await screen.findByText("That attempt expired: connect again.")).toBeInTheDocument();
    expect(screen.getByRole("link", { name: "Open the Library" })).toHaveAttribute("href", "/library");
    expect(replacePage).not.toHaveBeenCalled();
    await userEvent.click(screen.getByRole("link", { name: "Open the Library" }));
    expect(useStore.getState().view).toBe("knowledge");
  });

  // Fails when an answer that names no collection, or a refused request, leaves the page
  // or reads as a connection.
  it.each([
    ["an answer without a namespace", () => json({ status: "connected" })],
    ["a refused request", () => json({ status: "invalid" }, 400)],
  ])("%s says the account could not be connected", async (_name, answer) => {
    finish = answer;
    arrive("?state=st-1&code=c-1");
    expect(await screen.findByText("The account could not be connected.")).toBeInTheDocument();
    expect(screen.getByRole("link", { name: "Open the Library" })).toBeInTheDocument();
    expect(replacePage).not.toHaveBeenCalled();
  });

  // Fails when a declined consent sends the code it came with, or an error past the
  // route's bound.
  it("an error in the address posts the error and no code", async () => {
    arrive(`?state=st-1&code=c-1&error=${"e".repeat(300)}`);
    await waitFor(() => expect(finishes()).toHaveLength(1));
    expect(finishes()[0].body).toEqual({ state: "st-1", error: "e".repeat(256) });
  });

  // Fails when React's development second effect, or a second mount, posts the code again.
  it("the finish is posted once for one load", async () => {
    const first = arrive("?state=st-1&code=c-1", true);
    expect(await screen.findByText("That attempt expired: connect again.")).toBeInTheDocument();
    first.unmount();
    render(<WorkerConnectCallback />);
    expect(await screen.findByText("Nothing to finish")).toBeInTheDocument();
    await act(() => new Promise((r) => setTimeout(r, 50)));
    expect(finishes()).toHaveLength(1);
    expect(finishes()[0].body).toEqual({ state: "st-1", code: "c-1" });
  });

  it("says it is finishing while the answer is out", async () => {
    let answer!: (r: Response) => void;
    const pending = new Promise<Response>((resolve) => {
      answer = resolve;
    });
    vi.stubGlobal(
      "fetch",
      vi.fn(() => pending),
    );
    arrive("?state=st-1&code=c-1");
    expect(await screen.findByText("Finishing the connection…")).toBeInTheDocument();
    await act(async () => answer(json({ status: "expired" })));
    expect(await screen.findByText("That attempt expired: connect again.")).toBeInTheDocument();
  });

  // Fails when an address the finish route would refuse, or one that holds nothing, is posted.
  it.each([
    ["no state", "?code=c-1"],
    ["neither a code nor an error", "?state=st-1"],
    ["a state over 256 characters", `?state=${"s".repeat(257)}&code=c-1`],
    ["a code over 2,048 characters", `?state=st-1&code=${"c".repeat(2049)}`],
    ["no query", ""],
  ])("no state shows nothing to finish: %s", async (_name, query) => {
    arrive(query);
    expect(await screen.findByText("Nothing to finish")).toBeInTheDocument();
    expect(screen.getByRole("link", { name: "Open the Library" })).toBeInTheDocument();
    await act(() => new Promise((r) => setTimeout(r, 50)));
    expect(sent).toEqual([]);
  });
});
