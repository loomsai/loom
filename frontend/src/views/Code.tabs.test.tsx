/**
 * A repository's tabs: six, the open one in the address (`?tab=`), so a reload and Back
 * return to it. Another branch of the repository keeps the tab; going back to the list drops it.
 * A session's timeline is the page's object at `?session=`, drawn in place of the list.
 */
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { invalidateShared } from "../lib/sharedReads";
import { useStore } from "../lib/state";
import { report, reportRow, sessionRow, sessionsPage, timeline, timelineStep } from "../test/agentUse";
import { codeRepoFixture, stubCodeFetch } from "../test/codeRepos";
import { cleanup, render, screen, waitFor, within } from "../test/rtl";
import { CodeView } from "./Code";

const MAIN = { ...codeRepoFixture, my_role: "viewer" as const };
const DEV = { ...MAIN, namespace: "code-app-dev", branch: "dev" };
const claude = reportRow({ checked: 3, eligible: 1, answered: 1, answered_of_eligible: { num: 1, den: 1 } });

const tabs = () => within(screen.getByRole("tablist")).getAllByRole("tab");
const selected = () => tabs().find((t) => t.getAttribute("aria-selected") === "true")?.textContent;

describe("a repository's tabs", () => {
  beforeEach(() => {
    invalidateShared();
    useStore.setState({ authed: true, identity: { org: "dev", namespace: "default", agent: "loom-ui" }, view: "code" });
    stubCodeFetch(() => [MAIN, DEV], {
      "/v1/code.index_status": null,
      "/v1/code.agent_use": report({ rows: [claude], totals: [claude] }),
      "/v1/code.agent_sessions": sessionsPage([sessionRow({ session_id: "s1", own: true })]),
      "/v1/code.session_timeline": timeline([timelineStep({ path: "src/cart.py" })]),
    });
  });
  afterEach(() => {
    cleanup();
    vi.unstubAllGlobals();
    window.history.replaceState(null, "", "/");
  });

  it("are Health, Explore, PR packs, Catch up, Access and Agent use, and choosing one rewrites the entry", async () => {
    const user = userEvent.setup();
    window.history.replaceState({ loomNamespace: "default" }, "", "/repositories?namespace=default&repo=code-app");
    const length = window.history.length;
    render(<CodeView />);
    await waitFor(() =>
      expect(tabs().map((t) => t.textContent)).toEqual([
        "Health",
        "Explore",
        "PR packs",
        "Catch up",
        "Access",
        "Agent use",
      ]),
    );
    expect(selected()).toBe("Health");
    await user.click(screen.getByRole("tab", { name: "Agent use" }));
    expect(await screen.findByRole("table", { name: "By client" })).toBeInTheDocument();
    expect(window.location.search).toBe("?namespace=default&repo=code-app&tab=agent-use");
    expect(window.history.length).toBe(length);
    // Health is the page's first tab, so it leaves no key behind.
    await user.click(screen.getByRole("tab", { name: "Health" }));
    expect(window.location.search).toBe("?namespace=default&repo=code-app");
  });

  it("opens the tab the address names", async () => {
    window.history.replaceState(null, "", "/repositories?repo=code-app&tab=agent-use");
    render(<CodeView />);
    expect(await screen.findByRole("table", { name: "By client" })).toBeInTheDocument();
    expect(selected()).toBe("Agent use");
  });

  it("opens Health for a tab name it does not know", async () => {
    window.history.replaceState(null, "", "/repositories?repo=code-app&tab=nope");
    render(<CodeView />);
    await waitFor(() => expect(selected()).toBe("Health"));
  });

  it("keeps the tab on another branch and drops it on the way back to the list", async () => {
    const user = userEvent.setup();
    window.history.replaceState(null, "", "/repositories?repo=code-app&tab=agent-use");
    render(<CodeView />);
    await screen.findByRole("table", { name: "By client" });
    await user.click(screen.getByRole("button", { name: /^dev/ }));
    await waitFor(() => expect(window.location.search).toBe("?repo=code-app-dev&tab=agent-use"));
    expect(selected()).toBe("Agent use");
    await user.click(screen.getByRole("button", { name: "Repositories" }));
    await waitFor(() => expect(window.location.search).toBe(""));
    await user.click((await screen.findAllByRole("button", { name: /^Open$/ }))[0]);
    await waitFor(() => expect(selected()).toBe("Health"));
  });

  it("opens a session's timeline from the Agent use tab, and Back lands on the tab", async () => {
    const user = userEvent.setup();
    window.history.replaceState(null, "", "/repositories?repo=code-app&tab=agent-use");
    render(<CodeView />);
    await user.click(await screen.findByRole("button", { name: /^Open the session of you, Claude Code/ }));
    expect(await screen.findByRole("heading", { name: "Session timeline" })).toBeInTheDocument();
    expect(window.location.search).toMatch(/^\?namespace=default&session=s1&hours=\d+$/);
    expect(screen.queryByRole("tablist")).toBeNull();
    window.history.back();
    await waitFor(() => expect(selected()).toBe("Agent use"));
    expect(window.location.search).toBe("?repo=code-app&tab=agent-use");
  });

  it("lands on the tab on Back from a timeline drawn fresh, as after a reload", async () => {
    const user = userEvent.setup();
    window.history.replaceState(null, "", "/repositories?repo=code-app&tab=agent-use");
    window.history.pushState({ loomBack: "Agent use of acme/app" }, "", "/repositories?session=s1&hours=48");
    render(<CodeView />);
    await user.click(await screen.findByRole("button", { name: "Back to Agent use of acme/app" }));
    await waitFor(() => expect(selected()).toBe("Agent use"));
    expect(window.location.search).toBe("?repo=code-app&tab=agent-use");
  });

  it("draws the timeline the address names, and no list", async () => {
    window.history.replaceState(null, "", "/repositories?session=s1");
    render(<CodeView />);
    expect(await screen.findByRole("heading", { name: "Session timeline" })).toBeInTheDocument();
    expect(await screen.findByText("src/cart.py")).toBeInTheDocument();
    expect(screen.queryByRole("heading", { name: "Repositories" })).toBeNull();
  });

  it("drops a session the timeline would refuse, with its compare and window, and draws the list", async () => {
    window.history.replaceState(null, "", "/repositories?session=not%20an%20id&compare=s2&hours=48");
    render(<CodeView />);
    expect(await screen.findByRole("heading", { name: "Repositories" })).toBeInTheDocument();
    expect(window.location.search).toBe("");
    expect(screen.queryByRole("heading", { name: "Session timeline" })).toBeNull();
  });
});
