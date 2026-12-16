import { act, cleanup, render, screen, waitFor } from "../test/rtl";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { useStore } from "../lib/state";
import { resetNamespaceRoleCache } from "../lib/namespaceRole";
import { listTokens } from "../api";
import { Setup } from "./Setup";

vi.mock("../api", async (importOriginal) => {
  const actual = await importOriginal<typeof import("../api")>();
  return {
    ...actual,
    listTokens: vi.fn(async () => []),
    listMine: vi.fn(async () => []),
    countMemories: vi.fn(async () => 0),
    listCodeRepos: vi.fn(async () => []),
    listBlacklist: vi.fn(async () => ({ rows: [] })),
  };
});

const WAIT = { timeout: 5000 };

function seed(namespace: string) {
  useStore.setState({
    authed: true,
    whoami: { authenticated: true, subject: "v@x", org: "dev", roles: ["VIEWER"], namespaces: [] },
    myNamespaces: [],
    identity: { org: "dev", namespace, agent: "loom-ui" },
    view: "setup",
  });
}

beforeEach(() => {
  window.history.replaceState(null, "", "/settings");
  resetNamespaceRoleCache();
  vi.stubGlobal(
    "fetch",
    vi.fn(async () => new Response("{}", { status: 200 })),
  );
});
afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
  useStore.setState({ whoami: null, myNamespaces: null, identity: null });
});

describe("Settings", () => {
  it("opens Connected accounts from its page action", async () => {
    seed("team");
    render(<Setup />);
    await userEvent.click(screen.getByRole("button", { name: "Connected accounts" }));
    expect(useStore.getState().view).toBe("connected-accounts");
    expect(window.location.pathname).toBe("/settings/connected-accounts");
  });

  it("titles the document after the open tab", async () => {
    seed("team");
    render(<Setup />);
    await screen.findByRole("tab", { name: "Tokens" }, WAIT);
    expect(document.title).toBe("Tokens · Settings · Loom");
    await userEvent.click(screen.getByRole("tab", { name: "Memory" }));
    expect(document.title).toBe("Memory · Settings · Loom");
  });

  it("keeps the history entry when a tab changes and leaves Tokens out of the URL", async () => {
    const state = { loomNamespace: "team", loomBack: "agent setup" };
    window.history.replaceState(state, "", "/settings?namespace=team");
    const length = window.history.length;
    seed("team");
    render(<Setup />);
    await userEvent.click(await screen.findByRole("tab", { name: "Memory" }, WAIT));
    expect(window.location.search).toBe("?namespace=team&tab=memory");
    expect(window.history.state).toEqual(state);
    await userEvent.click(screen.getByRole("tab", { name: "Tokens" }));
    expect(window.location.search).toBe("?namespace=team");
    expect(window.history.state).toEqual(state);
    expect(window.history.length).toBe(length);
  });

  it("selects Tokens when Back restores a Settings address with no tab", async () => {
    seed("team");
    window.history.replaceState(null, "", "/settings?tab=memory");
    render(<Setup />);
    expect(await screen.findByRole("tab", { name: "Memory" }, WAIT)).toHaveAttribute("aria-selected", "true");
    window.history.replaceState(null, "", "/settings");
    act(() => window.dispatchEvent(new PopStateEvent("popstate")));
    await waitFor(() => expect(screen.getByRole("tab", { name: "Tokens" })).toHaveAttribute("aria-selected", "true"));
  });

  it("drops a tab another page wrote to the address", async () => {
    seed("team");
    window.history.replaceState(null, "", "/settings?namespace=team&tab=proposals");
    render(<Setup />);
    expect(await screen.findByRole("tab", { name: "Tokens" }, WAIT)).toHaveAttribute("aria-selected", "true");
    expect(window.location.search).toBe("?namespace=team");
  });

  it("announces a missing namespace from the alert itself, with no wrapper", async () => {
    seed("");
    render(<Setup />);
    const lead = await screen.findByText("No namespace selected.", undefined, WAIT);
    expect(lead.closest("[role='status']")).toBe(lead.closest("[data-testid='click-alert']"));
  });
});

// A token's created and used times are the list's one time format, quiet in the row.
describe("Settings tokens", () => {
  it("draws a token's created and last-used times with ListTime", async () => {
    vi.mocked(listTokens).mockResolvedValueOnce([
      {
        name: "ci-bot",
        sa_subject: "sa:ci-bot",
        namespaces: ["team"],
        roles: ["writer"],
        ttl_days: 90,
        created_by: "v@x",
        created_at: "2025-03-04 10:00:00",
        expires_at: null,
        revoked_at: null,
        revoked_by: "",
        last_used_at: "2025-03-05 09:00:00",
      },
    ]);
    seed("team");
    render(<Setup />);
    const created = await screen.findByText(/created/, { selector: "div" }, WAIT);
    const times = [...created.querySelectorAll("time")];
    expect(times.map((t) => t.getAttribute("dateTime"))).toEqual([
      "2025-03-04T10:00:00.000Z",
      "2025-03-05T09:00:00.000Z",
    ]);
    expect(times.every((t) => !t.hasAttribute("tabindex"))).toBe(true);
  });
});
