/**
 * Adding a tracker connects (a pasted console URL fills the address), then maps the
 * team's own tables onto what Loom reads (Loom proposes, the person confirms; a database
 * with Loom's views needs no mapping), then checks — `tracker.source.add(dry_run)`,
 * nothing written — with each result beside the check it answers. Add sends exactly the
 * form that passed. The Trackers list says each tracker's state in plain words and gives
 * its admin Check / Rotate / Retire.
 */
import { cleanup, fireEvent, render, screen, waitFor, within } from "../test/rtl";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { ApiError } from "../lib/errors";
import {
  bindableRecords,
  contractRows,
  defaultNamespaceFor,
  FILLS_NOTE,
  parseClickHouseUrl,
  sourceAddBody,
  sourceFormProblems,
  templatesFile,
  trackerStatus,
  UNFILLED_NOTE,
  type InspectedTable,
  type SourceMapping,
  type TrackerContractCatalogue,
  type TrackerInspectResult,
  type TrackerSource,
  type TrackerSourceAddResult,
  type TrackerSourceForm,
} from "../lib/trackerSources";
import { axeViolations, unlabeledControls } from "../test/axe";
import {
  EditAudienceDialog,
  proposeName,
  RegisterTrackerSourceDialog,
  RetireSourceDialog,
} from "./TrackerSourceDialogs";
import { TrackersPanel } from "../views/TrackersPanel";
import { useStore } from "../lib/state";

vi.mock("../api", async (importOriginal) => {
  const actual = await importOriginal<typeof import("../api")>();
  return {
    ...actual,
    addTrackerSource: vi.fn(),
    inspectTrackerSource: vi.fn(),
    removeTrackerSource: vi.fn(),
    rotateTrackerSource: vi.fn(),
    checkTrackerSource: vi.fn(),
    getTrackerContract: vi.fn(),
    setTrackerAudience: vi.fn(),
  };
});
vi.mock("../components/Toast", () => ({ toast: vi.fn() }));
import {
  addTrackerSource,
  checkTrackerSource,
  getTrackerContract,
  inspectTrackerSource,
  removeTrackerSource,
  setTrackerAudience,
} from "../api";

const FORM: TrackerSourceForm = {
  name: "kj",
  host: "abc.clickhouse.cloud",
  port: 8443,
  secure: true,
  database: "loom_tracker",
  user: "loom_ro",
  password: "pw",
  namespace: "tracker-kj",
  repos: ["Acme/kj"],
  restricted: false,
  join_policy: "open",
  audience_containers: "",
  audience_values: "",
};

const CATALOGUE: TrackerContractCatalogue = {
  database: "loom_tracker",
  tables: [
    {
      table: "github_issues",
      required: true,
      note: "one row per issue",
      columns: [
        { name: "source_id", family: "String", type: "String", must_map: true, note: "'Org/repo#number'" },
        { name: "labels", family: "Array(String)", type: "Array(String)", must_map: false, note: "the item's labels" },
      ],
    },
    {
      table: "github_prs",
      required: true,
      note: "one row per pull request",
      columns: [{ name: "pr_number", family: "UInt", type: "UInt64", must_map: true, note: "the PR number" }],
    },
    {
      table: "edges",
      required: true,
      note: "the links between items",
      columns: [{ name: "rel_type", family: "String", type: "String", must_map: true, note: "fixes …" }],
    },
    {
      table: "core_incidents",
      required: false,
      note: "incidents",
      columns: [{ name: "title", family: "String", type: "String", must_map: true, note: "" }],
    },
  ],
  templates: {
    github_issues:
      "CREATE OR REPLACE VIEW loom_tracker.github_issues AS\nSELECT\n    '' AS source_id\nFROM <your_table>;",
    github_prs: "-- prs",
    edges: "-- edges",
    core_incidents: "-- inc",
  },
};

function result(over: Partial<TrackerSourceAddResult> = {}): TrackerSourceAddResult {
  return {
    name: "kj",
    host: "abc.clickhouse.cloud",
    database: "loom_tracker",
    namespaces: [{ namespace: "tracker-kj", repos: ["Acme/kj"], classification: "standard", join_policy: "open" }],
    contract: {
      ok: true,
      summary: "ok",
      database: "loom_tracker",
      missing_tables: [],
      missing_columns: {},
      optional_present: ["core_incidents"],
    },
    roles: [],
    my_role: "admin",
    dry_run: true,
    written: false,
    view_templates: {},
    ...over,
  };
}
const FAILING = result({
  contract: {
    ok: false,
    summary: "missing tables edges",
    database: "loom_tracker",
    missing_tables: ["edges"],
    missing_columns: { github_prs: ["pr_number"] },
    type_mismatches: { github_prs: { additions: ["UInt", "String"] } },
    aliased: { github_issues: { severity_level: "severity" } },
    optional_present: [],
  },
  view_templates: {
    github_prs:
      "CREATE OR REPLACE VIEW loom_tracker.github_prs AS\nSELECT\n    toUInt64(0) AS pr_number,  -- MUST map\n    id\nFROM <your_table>;",
    edges: "-- edges",
  },
});

function src(over: Partial<TrackerSource> = {}): TrackerSource {
  return {
    name: "kj",
    host: "abc.clickhouse.cloud",
    port: 8443,
    database: "loom_tracker",
    configured: true,
    origin: "registry",
    contract: { ok: true, summary: "ok", checked_at: "", optional_present: [], features: {} },
    breaker: { state: "CLOSED", consecutive_failures: 0 },
    freshness: { issues: 12, prs: 30, last_refresh_at: "" },
    namespaces: [
      {
        namespace: "tracker-kj",
        kind: "tracker",
        visibility: "private",
        repos: ["Acme/kj"],
        classification: "standard",
        join_policy: "open",
        registered: true,
        member_role: "admin",
        pending_role: "",
      },
    ],
    ...over,
  };
}

describe("the pure part", () => {
  it("reads a pasted ClickHouse address, whatever shape the console gave", () => {
    expect(parseClickHouseUrl("https://abc.us-east-1.aws.clickhouse.cloud:8443/?database=loom_tracker")).toEqual({
      host: "abc.us-east-1.aws.clickhouse.cloud",
      port: 8443,
      secure: true,
      database: "loom_tracker",
    });
    expect(parseClickHouseUrl("abc.clickhouse.cloud")).toEqual({
      host: "abc.clickhouse.cloud",
      port: 8443,
      secure: true,
    });
    expect(parseClickHouseUrl("http://ch.internal:8123/tracker")).toEqual({
      host: "ch.internal",
      port: 8123,
      secure: false,
      database: "tracker",
    });
    expect(parseClickHouseUrl("clickhouse://loom_ro@ch.example:9440")).toEqual({
      host: "ch.example",
      port: 9440,
      secure: true,
      user: "loom_ro",
    });
    expect(parseClickHouseUrl("")).toBeNull();
    expect(parseClickHouseUrl("not a host at all !")).toBeNull();
  });

  it("says a tracker's state in words that say what to do", () => {
    expect(trackerStatus(src())).toMatchObject({ tone: "ok", label: "ready" });
    expect(
      trackerStatus(
        src({
          contract: { ok: false, summary: "missing tables edges", checked_at: "", optional_present: [], features: {} },
        }),
      ),
    ).toEqual({
      tone: "danger",
      label: "schema failing",
      detail: "Reads are paused until the views match: missing tables edges.",
    });
    expect(trackerStatus(src({ breaker: { state: "OPEN", consecutive_failures: 5 } }))).toMatchObject({
      label: "paused",
    });
    expect(trackerStatus(src({ configured: false }))).toMatchObject({ label: "no credential" });
    expect(
      trackerStatus(src({ contract: { ok: null, summary: "", checked_at: "", optional_present: [], features: {} } })),
    ).toMatchObject({ label: "not checked" });
  });

  it("proposes a free name from the first repository, and validates like the server", () => {
    expect(proposeName(["Acme/kj"], new Set())).toBe("kj");
    expect(proposeName(["Acme/kj"], new Set(["kj", "kj-2"]))).toBe("kj-3");
    expect(proposeName([], new Set())).toBe("");
    expect(defaultNamespaceFor("kj_team")).toBe("tracker-kj-team");
    expect(sourceFormProblems(FORM)).toEqual([]);
    expect(sourceFormProblems({ ...FORM, repos: [] })).toContain(
      "Name at least one repository: a tracker reads only the repositories it lists.",
    );
    expect(sourceAddBody("dev", FORM, true)).toMatchObject({
      dry_run: true,
      namespaces: [{ namespace: "tracker-kj", repos: ["Acme/kj"], join_policy: "open" }],
    });
  });

  it("sends a private namespace's audience, one entry per line, and none for a public one", () => {
    const typed = { ...FORM, audience_containers: " Acme/kj\n\nAcme/cases\nAcme/kj ", audience_values: "fleet\n" };
    expect(sourceAddBody("dev", typed, true).namespaces).toEqual([
      expect.not.objectContaining({ audience: expect.anything() }),
    ]);
    expect(sourceAddBody("dev", { ...typed, restricted: true }, true).namespaces).toEqual([
      expect.objectContaining({ audience: { containers: ["Acme/kj", "Acme/cases"], values: ["fleet"] } }),
    ]);
    // A private namespace with none is added, and serves nothing until one is declared
    expect(sourceAddBody("dev", { ...FORM, restricted: true }, true).namespaces).toEqual([
      expect.objectContaining({ audience: null }),
    ]);
  });

  it("takes a repository whose parts are at most 100 characters each, and says the bound for a longer one", () => {
    expect(sourceFormProblems({ ...FORM, repos: [`${"a".repeat(100)}/${"b".repeat(100)}`] })).toEqual([]);
    for (const over of [`${"a".repeat(101)}/kj`, `Acme/${"a".repeat(101)}`])
      expect(sourceFormProblems({ ...FORM, repos: ["Acme/kj", over] })).toEqual([
        `Repositories are Org/repo, each part at most 100 characters, not “${over}”.`,
      ]);
  });

  it("reads the check table by table, and writes one .sql with what to do on top", () => {
    expect(contractRows(FAILING.contract).map((r) => [r.table, r.state])).toEqual([
      ["github_issues", "aliased"],
      ["github_prs", "incomplete"],
      ["edges", "missing"],
    ]);
    const file = templatesFile(CATALOGUE, ["github_issues", "edges"]);
    expect(file.split("\n")[0]).toBe(
      "-- Views Loom reads, in loom_tracker. Replace <your_table> with the table each record lives in,",
    );
    expect(file).toContain("CREATE OR REPLACE VIEW loom_tracker.github_issues AS");
    expect(file).toContain("-- edges");
    expect(file).not.toContain("-- prs");
  });

  it("labels a record by its tracker and scope, those listing the repository first", () => {
    const two = src({
      name: "qa",
      namespaces: [
        { ...src().namespaces[0], namespace: "tracker-b", repos: ["Acme/other"] },
        { ...src().namespaces[0], namespace: "tracker-a", repos: ["Acme/kj"], classification: "restricted" },
      ],
    });
    expect(bindableRecords([two], "Acme/kj").map((r) => [r.label, r.covers])).toEqual([
      ["qa · private", true],
      ["qa · public", false],
    ]);
  });
});

function connect() {
  fireEvent.change(screen.getByLabelText(/^ClickHouse address/), {
    target: { value: "https://abc.clickhouse.cloud:8443/?database=helpdesk" },
  });
  fireEvent.change(screen.getByLabelText(/^Read-only user/), { target: { value: "loom_ro" } });
  fireEvent.change(screen.getByLabelText(/^Password/), { target: { value: "pw" } });
}
async function toMap() {
  connect();
  fireEvent.click(screen.getByRole("button", { name: /Next: map your tables/ }));
  await screen.findByRole("button", { name: /Step 2 of 3: Map/ });
}

// a help desk of its own shape: tickets keyed 'HD-7', no views anywhere
const TICKETS: InspectedTable = {
  table: "tickets",
  engine: "ReplacingMergeTree",
  rows: 42,
  columns: [
    { name: "ticket_key", type: "String" },
    { name: "summary", type: "String" },
    { name: "details", type: "String" },
    { name: "created", type: "DateTime" },
    { name: "resolved", type: "Nullable(DateTime)" },
    { name: "priority", type: "LowCardinality(String)" },
  ],
};
const PROPOSED: SourceMapping = {
  version: 1,
  tables: {
    github_issues: {
      source: "helpdesk.tickets",
      final: true,
      columns: {
        source_id: { concat: [{ lit: "Acme/kj#" }, { digits: "ticket_key" }] },
        number: { digits: "ticket_key" },
        title: "summary",
        body: "details",
        created_at: "created",
        closed_at: "resolved",
      },
    },
  },
};
const INSPECTED: TrackerInspectResult = {
  host: "abc.clickhouse.cloud",
  database: "helpdesk",
  tables: [TICKETS],
  roles: [],
  proposal: {
    mode: "mapping",
    roles: { github_issues: "tickets" },
    mapping: PROPOSED,
    fields: {
      github_issues: {
        title: { from: "summary", confidence: "high" },
        closed_at: { from: "resolved", confidence: "medium" },
      },
    },
  },
};
const MAPPED = result({
  database: "helpdesk",
  contract: {
    ok: true,
    mode: "mapping",
    summary: "ok; mapped github_issues",
    database: "helpdesk",
    missing_tables: [],
    missing_columns: {},
    optional_present: [],
    capabilities: {
      items: true,
      duplicate_check: true,
      links: false,
      pull_requests: false,
      bisect: false,
      incidents: false,
      ci_checks: false,
    },
  },
});

describe("Add a tracker", () => {
  beforeEach(() => {
    for (const f of [
      addTrackerSource,
      getTrackerContract,
      removeTrackerSource,
      checkTrackerSource,
      inspectTrackerSource,
    ])
      vi.mocked(f).mockReset();
    vi.mocked(getTrackerContract).mockResolvedValue(CATALOGUE);
    vi.mocked(inspectTrackerSource).mockResolvedValue(INSPECTED);
  });
  afterEach(cleanup);

  it("connect: a pasted URL fills the address, the repository is a chip, the name defaults free — axe-clean", async () => {
    render(
      <RegisterTrackerSourceDialog
        open
        org="dev"
        repo="Acme/kj"
        takenNames={["kj"]}
        onOpenChange={() => {}}
        onRegistered={() => {}}
      />,
    );
    const d = await screen.findByRole("dialog");
    expect(within(d).getByRole("button", { name: /Step 1 of 3: Connect/ })).toHaveAttribute("aria-current", "step");
    expect(within(d).getByText(/in whatever schema you have/)).toBeInTheDocument();
    connect();
    expect(screen.getByText("abc.clickhouse.cloud", { exact: true })).toBeInTheDocument();
    expect(screen.getByLabelText("Port")).toHaveValue("8443");
    expect(screen.getByLabelText(/^Database/)).toHaveValue("helpdesk");
    expect(screen.getByRole("button", { name: "Remove Acme/kj" })).toBeInTheDocument();
    expect(screen.getByRole("button", { name: /Advanced/ })).toHaveTextContent("name kj-2, public, joins at once");
    expect(unlabeledControls(document.body)).toEqual([]);
    expect(await axeViolations(document.body)).toEqual([]);
  });

  it("connect: says what fills the database and links to the docs", async () => {
    render(
      <RegisterTrackerSourceDialog
        open
        org="dev"
        repo="Acme/kj"
        takenNames={[]}
        onOpenChange={() => {}}
        onRegistered={() => {}}
      />,
    );
    const d = await screen.findByRole("dialog");
    expect(within(d).getByText(FILLS_NOTE)).toBeInTheDocument();
    // The sentence describes the field; the link is its own stop after it.
    expect(within(d).getByLabelText(/^Database/)).toHaveAccessibleDescription(FILLS_NOTE);
    const link = within(d).getByRole("link", { name: "Set up a feed (opens in a new tab)" });
    expect(link).toHaveAttribute(
      "href",
      "https://loom.clickhouse.com/docs/features/tracker/overview#what-fills-a-tracker",
    );
    expect(link).toHaveAttribute("target", "_blank");
    expect(unlabeledControls(document.body)).toEqual([]);
    expect(await axeViolations(document.body)).toEqual([]);
  });

  it("connect: the proposed name follows the repository chips", async () => {
    render(
      <RegisterTrackerSourceDialog
        open
        org="dev"
        repo="Acme/kj"
        takenNames={["kj"]}
        onOpenChange={() => {}}
        onRegistered={() => {}}
      />,
    );
    await screen.findByRole("dialog");
    const advanced = () => screen.getByRole("button", { name: /Advanced/ });
    expect(advanced()).toHaveTextContent("name kj-2,");
    fireEvent.click(screen.getByRole("button", { name: "Remove Acme/kj" }));
    expect(advanced()).toHaveTextContent("name …,");
    fireEvent.change(screen.getByLabelText("Repositories it holds"), { target: { value: "Acme/helpdesk " } });
    expect(advanced()).toHaveTextContent("name helpdesk,");
  });

  it("map: loom reads the tables and proposes; the person sees each field, and nothing is SQL", async () => {
    render(
      <RegisterTrackerSourceDialog open org="dev" repo="Acme/kj" onOpenChange={() => {}} onRegistered={() => {}} />,
    );
    await toMap();
    expect(vi.mocked(inspectTrackerSource).mock.calls[0][0]).toMatchObject({
      host: "abc.clickhouse.cloud",
      database: "helpdesk",
      user: "loom_ro",
      repos: ["Acme/kj"],
    });
    expect(screen.getByText(/Your schema, not Loom's:/)).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Items: your table" })).toHaveTextContent("tickets · 42 rows");
    expect(screen.getByLabelText(/^Title/)).toHaveTextContent("summary · String");
    expect(screen.getByRole("button", { name: /Reference: number/ })).toHaveTextContent("number in ticket_key");
    expect(screen.getByLabelText(/Reference: fixed repository/)).toHaveValue("Acme/kj");
    expect(screen.getAllByText("matched").length).toBeGreaterThan(0);
    expect(screen.queryByText(/CREATE (OR REPLACE )?VIEW/)).toBeNull();
    expect(screen.queryByRole("textbox", { name: /SQL/ })).toBeNull();
    expect(unlabeledControls(document.body)).toEqual([]);
    expect(await axeViolations(document.body)).toEqual([]);
  });

  it("a database with loom's tables needs no mapping, and the check sends none", async () => {
    vi.mocked(inspectTrackerSource).mockResolvedValueOnce({
      ...INSPECTED,
      proposal: { mode: "views", roles: {}, fields: {}, mapping: null },
    });
    vi.mocked(addTrackerSource).mockResolvedValueOnce(result());
    render(
      <RegisterTrackerSourceDialog open org="dev" repo="Acme/kj" onOpenChange={() => {}} onRegistered={() => {}} />,
    );
    await toMap();
    expect(screen.getByText(/already exposes Loom's tables — nothing to map/)).toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: /^Check$/ }));
    expect(await screen.findByText("Ready to add. Nothing has been saved yet.")).toBeInTheDocument();
    expect(vi.mocked(addTrackerSource).mock.calls[0][0]).not.toHaveProperty("mapping");
  });

  it("the done step says the admins of a closed namespace add its readers, and a private namespace without an audience fails", async () => {
    vi.mocked(inspectTrackerSource).mockResolvedValueOnce({
      ...INSPECTED,
      proposal: { mode: "views", roles: {}, fields: {}, mapping: null },
    });
    const namespaces: TrackerSourceAddResult["namespaces"] = [
      { namespace: "tracker-kj", repos: ["Acme/kj"], classification: "restricted", join_policy: "closed" },
    ];
    const audiences = [
      {
        namespace: "tracker-kj",
        declared: false,
        ok: false,
        problem:
          "private namespace tracker-kj declares no audience; it serves nothing until a namespace admin declares one",
        containers: 0,
        values: 0,
        tables: {},
        unmatched_containers: [],
        unmatched_count: 0,
        notes: [],
      },
    ];
    vi.mocked(addTrackerSource)
      .mockResolvedValueOnce(result({ namespaces }))
      .mockResolvedValueOnce(result({ namespaces, audiences, dry_run: false, written: true }));
    render(
      <RegisterTrackerSourceDialog open org="dev" repo="Acme/kj" onOpenChange={() => {}} onRegistered={() => {}} />,
    );
    await toMap();
    fireEvent.click(screen.getByRole("button", { name: /^Check$/ }));
    expect(await screen.findByText("Ready to add. Nothing has been saved yet.")).toBeInTheDocument();
    await waitFor(() => expect(screen.getByRole("button", { name: "Add and link Acme/kj" })).toBeEnabled());
    fireEvent.click(screen.getByRole("button", { name: "Add and link Acme/kj" }));
    expect(await screen.findByText(/^Admins add readers to/)).toHaveTextContent(
      "Admins add readers to tracker-kj (private, closed). You are its admin.",
    );
    expect(screen.getByText(/private namespace tracker-kj declares no audience/)).toHaveClass("text-danger");
  });

  it("check writes nothing and says what loom can do; Add sends the checked mapping; a changed mapping must be checked again", async () => {
    const onRegistered = vi.fn();
    vi.mocked(addTrackerSource)
      .mockResolvedValueOnce(MAPPED)
      .mockResolvedValueOnce(MAPPED)
      .mockResolvedValueOnce(result({ ...MAPPED, dry_run: false, written: true }));
    render(
      <RegisterTrackerSourceDialog open org="dev" repo="Acme/kj" onOpenChange={() => {}} onRegistered={onRegistered} />,
    );
    await toMap();
    fireEvent.click(screen.getByRole("button", { name: /^Check$/ }));
    expect(await screen.findByText("Ready to add. Nothing has been saved yet.")).toBeInTheDocument();
    expect(vi.mocked(addTrackerSource).mock.calls[0][0]).toMatchObject({
      dry_run: true,
      database: "helpdesk",
      mapping: PROPOSED,
    });
    const caps = screen.getByRole("region", { name: "What Loom can do with this tracker" });
    expect(within(caps).getByText(/duplicate/i)).toBeInTheDocument();
    expect(screen.getByText(/Your mapping fits the tables in helpdesk/)).toBeInTheDocument();
    // back to the mapping, change a field: the check no longer covers it
    fireEvent.click(screen.getByRole("button", { name: "Edit mapping" }));
    // Title is a Click UI Select: open it, pick the column
    fireEvent.click(screen.getByLabelText(/^Title/));
    fireEvent.click(within(screen.getAllByRole("dialog").at(-1) as HTMLElement).getByText("details · String"));
    fireEvent.click(screen.getByRole("button", { name: /Step 3 of 3: Check/ }));
    expect(screen.getByText(/The connection or the mapping changed since this check/)).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Add and link Acme/kj" })).toBeDisabled();
    fireEvent.click(screen.getByRole("button", { name: "Check again" }));
    await waitFor(() => expect(screen.getByRole("button", { name: "Add and link Acme/kj" })).toBeEnabled());
    fireEvent.click(screen.getByRole("button", { name: "Add and link Acme/kj" }));
    expect(await screen.findByText("kj is connected")).toBeInTheDocument();
    expect(screen.getByText(/^Readers join/)).toHaveTextContent(
      "Readers join tracker-kj (public, joins at once). You are its admin.",
    );
    expect(onRegistered).toHaveBeenCalledWith("tracker-kj", expect.objectContaining({ written: true }));
    expect(vi.mocked(addTrackerSource).mock.calls[2][0]).toMatchObject({
      dry_run: false,
      mapping: { tables: { github_issues: { columns: { title: "details" } } } },
    });
  });

  it("a mapping with a required field unset cannot be checked, and says which", async () => {
    vi.mocked(inspectTrackerSource).mockResolvedValueOnce({
      ...INSPECTED,
      proposal: { ...INSPECTED.proposal, mapping: { version: 1, tables: {} } },
    });
    render(
      <RegisterTrackerSourceDialog open org="dev" repo="Acme/kj" onOpenChange={() => {}} onRegistered={() => {}} />,
    );
    await toMap();
    expect(
      within(screen.getByRole("list", { name: "Before the check" })).getByText("Pick the table that holds your items."),
    ).toBeInTheDocument();
    const check = screen.getByRole("button", { name: /^Check$/ });
    expect(check).toHaveAttribute("aria-disabled", "true");
    expect(check).toHaveAccessibleDescription("Pick the table that holds your items.");
  });

  it("a views database that fails the contract gets the fix per table", async () => {
    vi.mocked(inspectTrackerSource).mockResolvedValueOnce({
      ...INSPECTED,
      proposal: { mode: "views", roles: {}, fields: {}, mapping: null },
    });
    vi.mocked(addTrackerSource).mockResolvedValueOnce(FAILING);
    render(
      <RegisterTrackerSourceDialog open org="dev" repo="Acme/kj" onOpenChange={() => {}} onRegistered={() => {}} />,
    );
    await toMap();
    fireEvent.click(screen.getByRole("button", { name: /^Check$/ }));
    const checks = await screen.findByRole("list", { name: "Checks" });
    await waitFor(() =>
      expect(within(checks).getByText(/The views in helpdesk match what Loom reads/)).toHaveTextContent("failed"),
    );
    expect(within(checks).getByText(/Reach abc.clickhouse.cloud as loom_ro/)).toHaveTextContent("passed");
    expect(
      within(screen.getByRole("list", { name: "Views, table by table" })).getByText(/no such table or view/),
    ).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Copy the view draft for github_prs" })).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Add and link Acme/kj" })).toBeDisabled();
    expect(await axeViolations(document.body)).toEqual([]);
  });

  it("a refusal lands beside the check it belongs to", async () => {
    vi.mocked(addTrackerSource).mockRejectedValueOnce(
      new ApiError({
        status: 422,
        code: "CREDENTIAL_NOT_READONLY",
        message:
          "'loom_ro' holds more than read access (INSERT); loom takes a read-only user: create one with SELECT only, on the tables you map (or the views) and system.columns.",
      }),
    );
    render(
      <RegisterTrackerSourceDialog open org="dev" repo="Acme/kj" onOpenChange={() => {}} onRegistered={() => {}} />,
    );
    await toMap();
    fireEvent.click(screen.getByRole("button", { name: /^Check$/ }));
    const checks = await screen.findByRole("list", { name: "Checks" });
    await waitFor(() => expect(within(checks).getByText(/The user can only read/)).toHaveTextContent("failed"));
    expect(within(checks).getByText(/Reach abc.clickhouse.cloud/)).toHaveTextContent("passed");
    expect(
      within(checks).getByText(/holds more than read access \(INSERT\); loom takes a read-only user/),
    ).toBeInTheDocument();
    expect(within(checks).getByText(/Loom can read rows/)).toHaveTextContent("not checked");
  });

  it("a passing check names the roles the user holds, which the check found read-only", async () => {
    vi.mocked(addTrackerSource).mockResolvedValueOnce(result({ ...MAPPED, roles: ["analyst"] }));
    render(
      <RegisterTrackerSourceDialog open org="dev" repo="Acme/kj" onOpenChange={() => {}} onRegistered={() => {}} />,
    );
    await toMap();
    fireEvent.click(screen.getByRole("button", { name: /^Check$/ }));
    const checks = await screen.findByRole("list", { name: "Checks" });
    const roles = await within(checks).findByText(/It also holds the roles/);
    expect(roles).toHaveTextContent("It also holds the roles analyst, which grant read access only.");
  });

  it("a connection loom cannot read stays on Connect with the reason", async () => {
    vi.mocked(inspectTrackerSource)
      .mockReset()
      .mockRejectedValueOnce(
        new ApiError({ status: 422, code: "SOURCE_UNREACHABLE", message: "could not reach abc.clickhouse.cloud" }),
      );
    render(
      <RegisterTrackerSourceDialog open org="dev" repo="Acme/kj" onOpenChange={() => {}} onRegistered={() => {}} />,
    );
    connect();
    fireEvent.click(screen.getByRole("button", { name: /Next: map your tables/ }));
    expect(await screen.findByText(/could not reach abc.clickhouse.cloud/)).toBeInTheDocument();
    expect(screen.getByRole("button", { name: /Step 1 of 3: Connect/ })).toHaveAttribute("aria-current", "step");
  });
});

describe("the Trackers list", () => {
  afterEach(cleanup);

  it("says each tracker's state and what it lists; its admin checks it now and sees the fixes", async () => {
    vi.mocked(checkTrackerSource).mockResolvedValueOnce({
      name: "kj",
      database: "loom_tracker",
      reachable: true,
      contract: FAILING.contract,
      view_templates: FAILING.view_templates,
    });
    render(
      <main>
        <TrackersPanel
          org="dev"
          sources={[
            src(),
            src({
              name: "qa",
              origin: "config",
              namespaces: [{ ...src().namespaces[0], namespace: "tracker-clickhouse", member_role: "" }],
            }),
          ]}
          selfService
          loading={false}
          onAdd={() => {}}
          onChanged={() => {}}
        />
      </main>,
    );
    const rows = screen.getAllByRole("listitem").filter((li) => li.id.startsWith("tracker-"));
    expect(rows.map((r) => r.id)).toEqual(["tracker-kj", "tracker-qa"]);
    expect(within(rows[0]).getByText("ready")).toBeInTheDocument();
    expect(within(rows[0]).getByText("Acme/kj")).toBeInTheDocument();
    expect(within(rows[0]).getByText(/12 issues · 30 PRs/)).toBeInTheDocument();
    // an operator's tracker, or one the caller does not administer: no verbs
    expect(within(rows[1]).queryByRole("button", { name: "Check now" })).toBeNull();
    fireEvent.click(within(rows[0]).getByRole("button", { name: "Check now" }));
    expect(await within(rows[0]).findByRole("button", { name: "Copy the view draft for edges" })).toBeInTheDocument();
    expect(checkTrackerSource).toHaveBeenCalledWith("dev", "kj");
    expect(await axeViolations(document.body)).toEqual([]);
  });

  it("a check lists the templates and parts not provided and what each feature's sample held", async () => {
    vi.mocked(checkTrackerSource).mockResolvedValueOnce({
      name: "kj",
      database: "loom_tracker",
      reachable: true,
      contract: {
        ok: true,
        summary: "ok",
        features: { vector: false, bisect: true },
        feature_samples: { vector: { github_issues: "zero", github_prs: "empty" }, bisect: { github_prs: "real" } },
      },
      readiness: [
        {
          template: "escalation_context",
          access: "restricted",
          status: "not_provided",
          not_provided: ["support_cases"],
          parts_not_provided: {},
          when_not_provided: {},
          inputs: ["support_cases"],
        },
        {
          template: "incident_context",
          access: "restricted",
          status: "ready",
          not_provided: [],
          parts_not_provided: { lifecycle: ["slack_incidents"] },
          when_not_provided: {},
          inputs: ["slack_incidents"],
        },
      ],
    });
    render(
      <main>
        <TrackersPanel org="dev" sources={[src()]} selfService loading={false} onAdd={() => {}} onChanged={() => {}} />
      </main>,
    );
    fireEvent.click(screen.getByRole("button", { name: "Check now" }));
    const templates = await screen.findByRole("region", { name: "Answer templates" });
    expect(templates).toHaveTextContent("Answer templates: 1 ready · 1 not provided");
    const lacking = within(templates)
      .getAllByRole("listitem")
      .map((li) => li.textContent);
    expect(lacking).toEqual([
      "escalation_contextneeds support_cases",
      "incident_context · lifecycleneeds slack_incidents",
    ]);
    const features = screen.getByRole("list", { name: "Feature columns" });
    expect(features).toHaveTextContent("vectornot advertised(github_issues zero, github_prs empty)");
    expect(features).toHaveTextContent("bisectadvertised(github_prs real)");
    expect(await axeViolations(document.body)).toEqual([]);
  });

  it.each([
    ["a writer session", { roles: ["writer"] }],
    ["a token holding platform_admin without wielding it", { roles: ["PLATFORM_ADMIN"], wielded_roles: ["WRITER"] }],
  ])("disables the verbs %s cannot use on a private tracker, and says why", (_, claims) => {
    useStore.setState({ whoami: { authenticated: true, subject: "ann", org: "dev", ...claims } });
    const priv = { ...src().namespaces[0], namespace: "tracker-kj-private", classification: "restricted" as const };
    try {
      render(
        <main>
          <TrackersPanel
            org="dev"
            sources={[src({ namespaces: [src().namespaces[0], priv] })]}
            selfService
            loading={false}
            onAdd={() => {}}
            onChanged={() => {}}
          />
        </main>,
      );
      for (const name of ["Edit mapping", "Rotate credential", "Retire"]) {
        expect(screen.getByRole("button", { name })).toBeDisabled();
      }
      expect(screen.getByRole("button", { name: "Check now" })).toBeEnabled();
      expect(screen.getByText(/needs an admin-role token of this org/)).toBeInTheDocument();
    } finally {
      useStore.setState({ whoami: null });
    }
  });

  it("lets anyone check a tracker the dashboard manages, and offers the admin verbs only to its admin", async () => {
    const notAdmin = { ...src().namespaces[0], member_role: "viewer" as const };
    vi.mocked(checkTrackerSource).mockClear();
    render(
      <main>
        <TrackersPanel
          org="dev"
          sources={[src({ namespaces: [notAdmin] })]}
          selfService
          loading={false}
          onAdd={() => {}}
          onChanged={() => {}}
        />
      </main>,
    );
    for (const name of ["Edit mapping", "Rotate credential", "Retire"])
      expect(screen.queryByRole("button", { name })).toBeNull();
    fireEvent.click(screen.getByRole("button", { name: "Check now" }));
    await waitFor(() => expect(checkTrackerSource).toHaveBeenCalledWith("dev", "kj"));
  });

  const panel = (s: TrackerSource) =>
    render(
      <main>
        <TrackersPanel org="dev" sources={[s]} selfService loading={false} onAdd={() => {}} onChanged={() => {}} />
      </main>,
    );
  const EMPTY = { issues: 0, prs: 0, last_refresh_at: "" };

  it("a tracker with no rows and no reported feed run says nothing fills it yet; axe-clean", async () => {
    panel(src({ feed: null, freshness: EMPTY }));
    const row = screen.getByRole("listitem");
    expect(within(row).getByText("Nothing fills it yet")).toBeInTheDocument();
    expect(within(row).getByText(UNFILLED_NOTE)).toBeInTheDocument();
    // The state and the counts stay as they were.
    expect(within(row).getByText("ready")).toBeInTheDocument();
    expect(within(row).getByText(/0 issues · 0 PRs/)).toBeInTheDocument();
    expect(await axeViolations(document.body)).toEqual([]);
  });

  it.each([
    [
      "a reported run",
      { feed: { provider: "github", last_run_at: "2026-09-16T17:27:00+00:00", ok: true, error: "" }, freshness: EMPTY },
    ],
    ["rows", { feed: null }],
  ] as const)("a tracker with %s shows no warning", (_, over) => {
    panel(src(over));
    expect(screen.queryByText("Nothing fills it yet")).toBeNull();
    expect(screen.queryByText(UNFILLED_NOTE)).toBeNull();
  });

  it("a server that sends no feed report shows no warning on an empty tracker", () => {
    panel(src({ freshness: EMPTY }));
    expect(screen.getByText(/0 issues · 0 PRs/)).toBeInTheDocument();
    expect(screen.queryByText("Nothing fills it yet")).toBeNull();
    expect(screen.queryByText(UNFILLED_NOTE)).toBeNull();
  });

  it("the mapping editor sends inspect only the stored entries the server's rule accepts, and opens", async () => {
    vi.mocked(inspectTrackerSource).mockReset().mockResolvedValue(INSPECTED);
    const over = `Acme/${"a".repeat(101)}`;
    panel(src({ namespaces: [{ ...src().namespaces[0], repos: [over, "Acme/kj"] }] }));
    fireEvent.click(screen.getByRole("button", { name: "Edit mapping" }));
    expect(await screen.findByRole("button", { name: "Items: your table" })).toHaveTextContent("tickets · 42 rows");
    expect(vi.mocked(inspectTrackerSource).mock.calls.map(([sent]) => sent)).toEqual([
      { org: "dev", name: "kj", repos: ["Acme/kj"] },
    ]);
    expect(screen.getByRole("button", { name: "Check" })).toBeEnabled();
  });

  it("with none connected, says how and offers the one button", () => {
    const onAdd = vi.fn();
    render(
      <main>
        <TrackersPanel org="dev" sources={[]} selfService loading={false} onAdd={onAdd} onChanged={() => {}} />
      </main>,
    );
    expect(screen.getByText(/No tracker is connected yet/)).toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "Add a tracker" }));
    expect(onAdd).toHaveBeenCalled();
  });

  // The heading is a SectionHeading, and the empty state's button is secondary, so the
  // Repositories page keeps one primary.
  it("heads the section with a SectionHeading, and its empty state adds no second primary", () => {
    render(
      <main>
        <TrackersPanel org="dev" sources={[]} selfService loading={false} onAdd={() => {}} onChanged={() => {}} />
      </main>,
    );
    const heading = screen.getByRole("heading", { level: 2, name: "Trackers" });
    expect(heading.querySelector("svg")).toBeNull();
    expect(screen.getByRole("region", { name: "Trackers" })).toContainElement(heading);
    expect(screen.getByRole("button", { name: "Add a tracker" }).className).toMatch(/secondary/);
  });
});

describe("Retire a tracker", () => {
  afterEach(cleanup);
  it("needs the name typed, then retires", async () => {
    vi.mocked(removeTrackerSource).mockResolvedValueOnce({
      name: "kj",
      deactivated: true,
      namespaces_retired: ["tracker-kj"],
    });
    const onRetired = vi.fn();
    render(
      <RetireSourceDialog
        open
        org="dev"
        name="kj"
        namespaces={["tracker-kj"]}
        onOpenChange={() => {}}
        onRetired={onRetired}
      />,
    );
    const go = screen.getByRole("button", { name: "Retire tracker" });
    expect(go).toBeDisabled();
    fireEvent.change(screen.getByLabelText(/to confirm/), { target: { value: "kj" } });
    fireEvent.click(go);
    await waitFor(() => expect(onRetired).toHaveBeenCalledWith(["tracker-kj"]));
    expect(removeTrackerSource).toHaveBeenCalledWith("dev", "kj", "kj");
  });
});

describe("Edit a private namespace's audience", () => {
  afterEach(cleanup);
  beforeEach(() => vi.mocked(setTrackerAudience).mockReset());

  const NAMESPACES = [
    { ...src().namespaces[0], namespace: "tracker-kj" },
    {
      ...src().namespaces[0],
      namespace: "tracker-kj-ops",
      classification: "restricted" as const,
      audience_declared: true,
      audience: { containers: ["Acme/kj"], values: ["ops"] },
    },
    {
      ...src().namespaces[0],
      namespace: "tracker-kj-billing",
      classification: "restricted" as const,
      audience_declared: false,
    },
  ];
  const CHECK = {
    namespace: "tracker-kj-billing",
    declared: true,
    ok: true,
    problem: "",
    containers: 1,
    values: 0,
    tables: { support_cases: "containers" },
    unmatched_containers: ["Acme/gone"],
    unmatched_count: 1,
    notes: [],
  };
  const dialog = (onSaved = vi.fn()) =>
    render(
      <EditAudienceDialog
        open
        onOpenChange={() => {}}
        org="dev"
        name="kj"
        namespaces={NAMESPACES}
        choices={["tracker-kj-ops", "tracker-kj-billing"]}
        onSaved={onSaved}
      />,
    );

  it("picks among the private namespaces the caller administers, the one without an audience first", () => {
    dialog();
    const picker = screen.getByRole("radiogroup", { name: "Private namespace" });
    expect(
      within(picker)
        .getAllByRole("radio")
        .map((r) => r.getAttribute("value")),
    ).toEqual(["tracker-kj-ops", "tracker-kj-billing"]);
    expect(within(picker).getByRole("radio", { name: /tracker-kj-billing \(no audience\)/ })).toBeChecked();
    expect(screen.getByLabelText(/Repositories and containers \(one per line\)/)).toHaveValue("");
    expect(screen.getByLabelText("Audience values (one per line)")).toHaveValue("");
    expect(screen.getByText(/declares no audience and serves nothing/)).toBeInTheDocument();
    // Another namespace shows its own declared audience
    fireEvent.click(within(picker).getByRole("radio", { name: "tracker-kj-ops" }));
    expect(screen.getByLabelText(/Repositories and containers/)).toHaveValue("Acme/kj");
    expect(screen.getByLabelText("Audience values (one per line)")).toHaveValue("ops");
  });

  it("typing sends nothing; Check sends one dry run and shows the check; an edit clears it", async () => {
    vi.mocked(setTrackerAudience).mockResolvedValue({
      name: "kj",
      namespace: "tracker-kj-billing",
      audience: { containers: ["Acme/gone"], values: [] },
      check: CHECK,
      dry_run: true,
      written: false,
    });
    const onSaved = vi.fn();
    dialog(onSaved);
    fireEvent.change(screen.getByLabelText(/Repositories and containers/), { target: { value: "Acme/gone\n" } });
    expect(setTrackerAudience).not.toHaveBeenCalled();
    fireEvent.click(screen.getByRole("button", { name: "Check" }));
    expect(await screen.findByText("No row carries: Acme/gone")).toBeInTheDocument();
    expect(screen.getByText("support_cases: by container")).toBeInTheDocument();
    expect(setTrackerAudience).toHaveBeenCalledTimes(1);
    expect(setTrackerAudience).toHaveBeenCalledWith(
      "dev",
      "kj",
      "tracker-kj-billing",
      { containers: ["Acme/gone"], values: [] },
      true,
    );
    expect(onSaved).not.toHaveBeenCalled();
    fireEvent.change(screen.getByLabelText("Audience values (one per line)"), { target: { value: "billing" } });
    expect(screen.queryByText("No row carries: Acme/gone")).toBeNull();
    expect(setTrackerAudience).toHaveBeenCalledTimes(1);
  });

  it("Save writes, shows the returned check and re-reads the list; a failing check names the namespace", async () => {
    vi.mocked(setTrackerAudience).mockResolvedValue({
      name: "kj",
      namespace: "tracker-kj-billing",
      audience: null,
      check: {
        ...CHECK,
        declared: false,
        ok: false,
        problem:
          "private namespace tracker-kj-billing declares no audience; it serves nothing until a namespace admin declares one",
        containers: 0,
        tables: {},
        unmatched_containers: [],
        unmatched_count: 0,
      },
      dry_run: false,
      written: true,
    });
    const onSaved = vi.fn();
    dialog(onSaved);
    fireEvent.click(screen.getByRole("button", { name: "Save audience" }));
    expect(await screen.findByText(/private namespace tracker-kj-billing declares no audience/)).toHaveClass(
      "text-danger",
    );
    expect(setTrackerAudience).toHaveBeenCalledWith("dev", "kj", "tracker-kj-billing", null, false);
    expect(screen.getByText(/other servers at their next sources refresh/)).toBeInTheDocument();
    expect(onSaved).toHaveBeenCalledTimes(1);
    expect(await axeViolations(document.body)).toEqual([]);
  });
});
