/**
 * The Trackers list offers one "Edit audience" per tracker to a caller who administers one
 * of its private namespaces, whatever the source's other verbs say, and a check lists each
 * private namespace's audience, a failing one in the danger tone.
 */
import { cleanup, fireEvent, render, screen, within } from "../test/rtl";
import { afterEach, describe, expect, it, vi } from "vitest";

import type { TrackerSource, TrackerSourceNamespace } from "../lib/trackerSources";
import { useStore } from "../lib/state";
import { TrackersPanel } from "./TrackersPanel";

vi.mock("../api", async (importOriginal) => {
  const actual = await importOriginal<typeof import("../api")>();
  return { ...actual, checkTrackerSource: vi.fn(), setTrackerAudience: vi.fn() };
});
vi.mock("../components/Toast", () => ({ toast: vi.fn() }));
import { checkTrackerSource, setTrackerAudience } from "../api";

function ns(over: Partial<TrackerSourceNamespace> = {}): TrackerSourceNamespace {
  return {
    namespace: "tracker-acme",
    kind: "tracker",
    visibility: "private",
    repos: ["Acme/widgets"],
    classification: "standard",
    join_policy: "open",
    registered: true,
    member_role: "viewer",
    pending_role: "",
    ...over,
  };
}

function src(namespaces: TrackerSourceNamespace[]): TrackerSource {
  return {
    name: "acme",
    host: "db.example.com",
    port: 8443,
    database: "loom_tracker",
    configured: true,
    origin: "registry",
    contract: { ok: true, summary: "ok", checked_at: "", optional_present: [], features: {} },
    breaker: { state: "CLOSED", consecutive_failures: 0 },
    freshness: { issues: 3, prs: 4, last_refresh_at: "" },
    namespaces,
  };
}

const PRIVATE = ns({
  namespace: "tracker-acme-private",
  classification: "restricted",
  member_role: "admin",
  audience_declared: false,
});

function panel(s: TrackerSource, roles: string[]) {
  useStore.setState({ whoami: { authenticated: true, subject: "ann", org: "dev", roles } });
  render(
    <main>
      <TrackersPanel org="dev" sources={[s]} selfService loading={false} onAdd={() => {}} onChanged={() => {}} />
    </main>,
  );
}

describe("Edit audience on the Trackers list", () => {
  afterEach(() => {
    cleanup();
    useStore.setState({ whoami: null });
  });

  it("is one button for the admin of a private namespace who cannot manage the tracker, and opens the dialog", async () => {
    panel(src([ns(), PRIVATE, ns({ namespace: "tracker-acme-ops", classification: "restricted" })]), ["admin"]);
    expect(screen.queryByRole("button", { name: "Edit mapping" })).toBeDisabled();
    expect(screen.getAllByRole("button", { name: "Edit audience" })).toHaveLength(1);
    fireEvent.click(screen.getByRole("button", { name: "Edit audience" }));
    const dialog = await screen.findByRole("dialog", { name: /Edit audience · acme/ });
    // one namespace to choose: named, no picker
    expect(within(dialog).queryByRole("radiogroup", { name: "Private namespace" })).toBeNull();
    expect(within(dialog).getByText("tracker-acme-private")).toBeInTheDocument();
    expect(setTrackerAudience).not.toHaveBeenCalled();
  });

  it.each([
    ["no private namespace", [ns({ member_role: "admin" })], ["admin"]],
    ["admin held without an admin-role token", [PRIVATE], ["writer"]],
    ["a private namespace it does not administer", [ns({ ...PRIVATE, member_role: "writer" })], ["admin"]],
  ])("is not offered with %s", (_, namespaces, roles) => {
    panel(src(namespaces), roles);
    expect(screen.queryByRole("button", { name: "Edit audience" })).toBeNull();
  });

  it("a check lists each private namespace's audience, a failing one in the danger tone", async () => {
    vi.mocked(checkTrackerSource).mockResolvedValueOnce({
      name: "acme",
      database: "loom_tracker",
      reachable: true,
      contract: { ok: true, summary: "ok", database: "loom_tracker" },
      audiences: [
        {
          namespace: "tracker-acme-ops",
          declared: true,
          ok: true,
          problem: "",
          containers: 2,
          values: 1,
          tables: { support_cases: "containers+values" },
          unmatched_containers: [],
          unmatched_count: 1,
          notes: ["values match nothing in slack_threads: it has no audience column"],
        },
        {
          namespace: "tracker-acme-private",
          declared: false,
          ok: false,
          problem:
            "private namespace tracker-acme-private declares no audience; it serves nothing until a namespace admin declares one",
          containers: 0,
          values: 0,
          tables: {},
          unmatched_containers: [],
          unmatched_count: 0,
          notes: [],
        },
      ],
    });
    panel(src([PRIVATE]), ["admin"]);
    fireEvent.click(screen.getByRole("button", { name: "Check now" }));
    const list = await screen.findByRole("list", { name: "Private namespaces' audiences" });
    const [ops, priv] = within(list).getAllByRole("listitem");
    expect(within(ops).getByText("2 containers, 1 value")).toBeInTheDocument();
    expect(within(ops).getByText("support_cases: by container and audience value")).toBeInTheDocument();
    // a viewer of the namespace gets the count, not the names
    expect(within(ops).getByText("1 declared container no row carries")).toBeInTheDocument();
    expect(within(ops).getByText(/values match nothing in slack_threads/)).toBeInTheDocument();
    expect(within(priv).getByText(/tracker-acme-private declares no audience/)).toHaveClass("text-danger");
  });

  it("a check says what item ids follow and counts the dangling edges, in the warning tone", async () => {
    vi.mocked(checkTrackerSource).mockResolvedValueOnce({
      name: "acme",
      database: "loom_tracker",
      reachable: true,
      contract: { ok: true, summary: "ok", database: "loom_tracker" },
      id_basis: "source_id",
      id_note: "ids follow source_id; moves need item_aliases",
      dangling_edges: { sampled: 9, dangling: 2, by_reason: { issue: 1, change: 1 }, note: "" },
    });
    panel(src([PRIVATE]), ["admin"]);
    fireEvent.click(screen.getByRole("button", { name: "Check now" }));
    const list = await screen.findByRole("list", { name: "Item ids" });
    expect(within(list).getByText("ids follow source_id; moves need item_aliases")).toBeInTheDocument();
    expect(within(list).getByText("dangling edges: 2 of 9 sampled (change 1, issue 1)")).toHaveClass("text-warn");
  });
});
