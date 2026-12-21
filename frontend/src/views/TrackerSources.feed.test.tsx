import { cleanup, render, screen, within } from "../test/rtl";
import { afterEach, describe, expect, it } from "vitest";
import { FEED_ERROR_TEXT, type TrackerFeed, type TrackerSource } from "../lib/trackerSources";
import { axeViolations } from "../test/axe";
import { RecordSourceDetails } from "./TrackerSources";

// A maintainer's Settings say what fills the tracker: the provider, the last run, and the
// last error in words. A `feed` the server did not send adds no row.

function source(over: Partial<TrackerSource> = {}): TrackerSource {
  return {
    name: "qa",
    origin: "registry",
    host: "qa.example",
    port: 8443,
    database: "qa_intelligence",
    configured: true,
    contract: { ok: true, summary: "ok", checked_at: "", optional_present: [], features: {} },
    breaker: { state: "CLOSED", consecutive_failures: 0 },
    freshness: { issues: 12, prs: 30, last_refresh_at: "" },
    namespaces: [],
    ...over,
  };
}

const RUN: TrackerFeed = { provider: "github", last_run_at: "2026-09-16T17:27:00+00:00", ok: true, error: "" };

/** The value cell beside a label of the details list. */
function valueOf(group: HTMLElement, label: string): HTMLElement {
  const term = within(group).getByText(label, { selector: "dt" });
  return term.nextElementSibling as HTMLElement;
}

function mount(over: Partial<TrackerSource>) {
  render(
    <main>
      <RecordSourceDetails source={source(over)} />
    </main>,
  );
  return screen.getByRole("group", { name: "Tracker qa" });
}

describe("a tracker's Settings: what fills it", () => {
  afterEach(cleanup);

  it("a reported run names the provider and when it last filled the tracker", () => {
    const group = mount({ feed: RUN });
    expect(valueOf(group, "Filled by")).toHaveTextContent("GitHub");
    const time = within(valueOf(group, "Last filled")).getByRole("time");
    expect(time).toHaveAttribute("datetime", "2026-09-16T17:27:00.000Z");
    // Reached with Tab: its tooltip holds the absolute time.
    expect(time).toHaveAttribute("tabindex", "0");
    expect(within(group).queryByText("Last feed error")).toBeNull();
  });

  it("with no run reported says so, and shows no time and no error", () => {
    const group = mount({ feed: null });
    expect(valueOf(group, "Filled by")).toHaveTextContent("Not reported");
    expect(within(group).queryByText("Last filled")).toBeNull();
    expect(within(group).queryByText("Last feed error")).toBeNull();
    expect(within(group).queryByRole("time")).toBeNull();
  });

  it("a failed run says why and when, with no 'Last filled' row; axe-clean", async () => {
    const group = mount({ feed: { ...RUN, provider: "linear", ok: false, error: "credential" } });
    expect(valueOf(group, "Filled by")).toHaveTextContent("Linear");
    const error = valueOf(group, "Last feed error");
    expect(error).toHaveTextContent(FEED_ERROR_TEXT.credential);
    expect(error.className).toContain("text-danger");
    expect(within(error).getByRole("time")).toHaveAttribute("datetime", "2026-09-16T17:27:00.000Z");
    expect(within(group).queryByText("Last filled")).toBeNull();
    expect(await axeViolations(document.body)).toEqual([]);
  });

  it("a code this build has no words for is shown as sent, and a run with no provider says so", () => {
    const group = mount({ feed: { ...RUN, provider: "", ok: false, error: "quota" } });
    expect(valueOf(group, "Last feed error")).toHaveTextContent("The feed failed (quota).");
    expect(valueOf(group, "Filled by")).toHaveTextContent("Not reported");
  });

  it("a server that sends no report adds no row", () => {
    const group = mount({});
    for (const label of ["Filled by", "Last filled", "Last feed error"])
      expect(within(group).queryByText(label)).toBeNull();
    // The rows that were there stay.
    expect(valueOf(group, "database")).toHaveTextContent("qa_intelligence");
  });
});

describe("a tracker's Settings: the answer templates it provides", () => {
  afterEach(cleanup);

  it("counts them and opens to each one not provided with the inputs it needs", async () => {
    const group = mount({
      contract: {
        ok: true,
        summary: "ok",
        checked_at: "",
        optional_present: [],
        features: {},
        readiness: { ready: 18, not_provided: [{ template: "escalation_context", missing: ["support_cases"] }] },
      },
    });
    const cell = valueOf(group, "templates");
    expect(cell).toHaveTextContent("18 ready · 1 not provided");
    const list = within(cell).getByRole("list", { name: "Templates not provided", hidden: true });
    expect(list).toHaveTextContent("escalation_context needs support_cases");
    expect(await axeViolations(group)).toEqual([]);
  });

  it("adds no row while unchecked, or from a server that does not send it", () => {
    for (const readiness of [null, undefined]) {
      const group = mount({
        contract: { ok: null, summary: "unchecked", checked_at: "", optional_present: [], features: {}, readiness },
      });
      expect(within(group).queryByText("templates")).toBeNull();
      cleanup();
    }
  });
});
