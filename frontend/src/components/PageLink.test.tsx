import { cleanup, render, screen } from "../test/rtl";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, describe, expect, it } from "vitest";
import { useStore } from "../lib/state";
import { PageLink, referencePage } from "./PageLink";

const REPORT = "0123456789abcdef0123456789abcdef";

const HERE = "/admin/review_queue?namespace=team&tab=reports";

beforeEach(() => {
  window.history.replaceState(null, "", HERE);
  // The page shows `team`, on a view neither link opens: an in-place click that sets no view fails.
  useStore.setState({
    identity: { org: "acme", namespace: "team", agent: "loom-ui" },
    deniedNamespace: null,
    view: "memories",
  });
});
afterEach(() => {
  cleanup();
  useStore.setState({ identity: null });
});

describe("a link to a page of the dashboard", () => {
  // Fails when a run or a report reference names another page or loses part of its id, or
  // when a reference no page opens, or one with no id, becomes a link.
  it("maps a run and a report reference to their pages and nothing else", () => {
    expect(referencePage("run:r-7.a")).toEqual({ view: "runs", query: { run: "r-7.a" } });
    // The id is everything after the first colon.
    expect(referencePage("run:a:b")).toEqual({ view: "runs", query: { run: "a:b" } });
    expect(referencePage(`report:${REPORT}`)).toEqual({
      view: "admin:review_queue",
      query: { tab: "reports", report: REPORT },
    });
    for (const ref of ["gap:g-1", "reflection:r-1", "memory:m", "run:", "report:", "run", ""])
      expect(referencePage(ref)).toBeNull();
  });

  // Fails when the label is not the link's accessible name, when the link's address is not
  // the page with exactly its query and namespace, or when a plain click does not move there.
  it("names the link by its label and keeps the address of the page", async () => {
    render(
      <>
        <PageLink
          view="admin:review_queue"
          query={{ tab: "corrections", correction: "cor-1" }}
          namespace="team"
          label="Open correction cor-1"
        >
          cor-1
        </PageLink>
        <PageLink mono={false} view="runs" query={{ run: "r-7" }} namespace="other">
          List all
        </PageLink>
      </>,
    );
    const named = screen.getByRole("link", { name: "Open correction cor-1" });
    expect(named).toHaveTextContent("cor-1");
    const to = new URL(named.getAttribute("href") ?? "", window.location.origin);
    expect(to.pathname).toBe("/admin/review_queue");
    expect(Object.fromEntries(to.searchParams)).toEqual({ tab: "corrections", correction: "cor-1", namespace: "team" });
    // Without a label the text names the link.
    const plain = screen.getByRole("link", { name: "List all" });
    expect(new URL(plain.getAttribute("href") ?? "", window.location.origin).searchParams.get("namespace")).toBe(
      "other",
    );
    await userEvent.click(named);
    expect(useStore.getState().view).toBe("admin:review_queue");
    expect(new URLSearchParams(window.location.search).get("correction")).toBe("cor-1");
    expect(new URLSearchParams(window.location.search).get("tab")).toBe("corrections");
  });

  // Fails when a plain click on a link to another namespace's page is taken as a
  // navigation: the address would name that namespace while the page that opens reads the
  // one the header shows, so the run or the report the link names is not found.
  it("leaves a click on another namespace's page to the browser", async () => {
    render(
      <PageLink view="runs" query={{ run: "r-7" }} namespace="other">
        r-7
      </PageLink>,
    );
    // Read once the click has passed the link's own handler (on the React root), then
    // stopped: jsdom loads no page.
    const followed: boolean[] = [];
    const after = (e: Event) => {
      followed.push(!e.defaultPrevented);
      e.preventDefault();
    };
    document.addEventListener("click", after);
    try {
      await userEvent.click(screen.getByRole("link", { name: "r-7" }));
    } finally {
      document.removeEventListener("click", after);
    }
    expect(followed).toEqual([true]);
    expect(useStore.getState().view).toBe("memories");
    expect(window.location.pathname + window.location.search).toBe(HERE);
    expect(useStore.getState().identity?.namespace).toBe("team");
  });

  // Fails when a Documents address the browser loads (another namespace's link, or any link
  // opened in a new tab) names /documents, which a replica of the earlier build answers with
  // its 404, or when a plain click in the page's own namespace stops moving in place.
  it("gives Documents as /library, which every build serves, and still moves in place", async () => {
    render(
      <>
        <PageLink view="knowledge" query={{ doc: "a.md" }} namespace="other">
          elsewhere
        </PageLink>
        <PageLink view="knowledge" query={{ doc: "a.md" }} namespace="team">
          here
        </PageLink>
      </>,
    );
    expect(screen.getByRole("link", { name: "elsewhere" })).toHaveAttribute(
      "href",
      "/library?namespace=other&doc=a.md",
    );
    expect(screen.getByRole("link", { name: "here" })).toHaveAttribute("href", "/library?namespace=team&doc=a.md");
    await userEvent.click(screen.getByRole("link", { name: "here" }));
    expect(useStore.getState().view).toBe("knowledge");
    expect(window.location.pathname + window.location.search).toBe("/documents?namespace=team&doc=a.md");
  });
});
