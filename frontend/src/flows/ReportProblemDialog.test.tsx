// The report dialog: it files one report of the revision on screen, in the namespace that
// holds the item, and says what the server answered. Every call goes through a stubbed
// `fetch`, so a test sees each op the dialog sends, with its body and its headers.
import { cleanup, render, screen, waitFor, within } from "../test/rtl";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import type { MyNamespaceEntry, WhoAmI } from "../api";
import { resetNamespaceRoleCache } from "../lib/namespaceRole";
import { useStore } from "../lib/state";
import { axeViolations } from "../test/axe";
import { must } from "../test/must";
import type { NewReportSearch } from "../api/reports";
import { ReportMissingButton, ReportProblemButton } from "./ReportProblemButton";
import { ReportProblemDialog, type ReportProblemProps } from "./ReportProblemDialog";

const FIRST_LINE = "Asks the namespace's administrators to correct this. Nothing changes now.";
const CLOSED =
  "Nothing was filed: a report you filed in these words before is closed. Describe the problem in other words to file a new one.";
const CHANGED =
  "This item changed since it was read. Nothing was filed: close this, read the item again, then report what is wrong with it.";

// A memory version is a nanosecond timestamp, above 2^53: as a number it reads ...456800.
const VERSION = "1796308329123456789";
const SHA = "c".repeat(64);
const PLACE = { org: "dev", namespace: "team" };
const MEMORY: Omit<ReportProblemProps, "onClose"> = {
  place: PLACE,
  target: { kind: "memory", key: "deploy_window", agent: "ops" },
  read: { write: { kind: "memory", version: VERSION, sha256: SHA } },
};
/** A search that abstained, as a report of missing knowledge names it. */
const SEARCH: NewReportSearch = {
  request_id: "5f0c2a1e-7b3d-4e9a-8c61-0d2f4a6b8c1e",
  op: "memory.search",
  abstain_code: "below_threshold",
  term_leg: "empty",
  retrieval_risk: "abstain",
  degraded: [],
  hits: [{ kind: "memory", key: "refunds/monthly", version: VERSION }],
};
const URI = "repo://handbook/retention.md";
/** A passage hit of revision 3: it carries no `doc_id`. */
const passage = (namespace: string): Omit<ReportProblemProps, "onClose"> => ({
  place: { org: "dev", namespace },
  target: { kind: "document", uri: URI },
  read: { write: { kind: "document", docId: "", revision: 3 } },
});

interface Call {
  op: string;
  body: Record<string, unknown>;
  key: string | null;
}
let calls: Call[] = [];
const opsSent = () => calls.map((c) => c.op);
const submits = () => calls.filter((c) => c.op === "knowledge.reports.submit");

const filed = (state = "open") => Response.json({ report_id: "rep-1", state, version: 1 });
const refused = (status: number, code: string, message: string) =>
  Response.json({ detail: { code, message } }, { status });

/** Answer each op from `routes`; an op with no route fails the test that sent it. */
function serve(routes: Record<string, () => Response>) {
  vi.stubGlobal(
    "fetch",
    vi.fn(async (url: string, init?: RequestInit) => {
      const op = String(url).split("/v1/")[1];
      const { consumer: _every, ...body } = JSON.parse(String(init?.body));
      calls.push({ op, body, key: new Headers(init?.headers).get("Idempotency-Key") });
      const route = routes[op];
      if (!route) throw new Error(`the dialog sent ${op}`);
      return route();
    }),
  );
}

const whoami = (role: string): WhoAmI => ({
  authenticated: true,
  subject: "ada@example.com",
  org: "dev",
  roles: [role],
  namespaces: ["team", "handbook"],
});
const member = (namespace: string, role: MyNamespaceEntry["role"]): MyNamespaceEntry => ({
  namespace,
  role,
  status: "active",
  visibility: "private",
  description: "",
  joined_at: null,
  is_new: false,
});

function open(props: Omit<ReportProblemProps, "onClose"> = MEMORY) {
  const onClose = vi.fn();
  render(<ReportProblemDialog {...props} onClose={onClose} />);
  return { onClose, user: userEvent.setup() };
}

const dialog = () => screen.findByRole("dialog", { name: /^Report a problem/ });
const fileButton = () => screen.findByRole("button", { name: "File report" });

/** Put `text` in the field `label` names, as one paste: a keystroke at a time draws the
 *  dialog once a character. */
async function put(user: ReturnType<typeof userEvent.setup>, label: string, text: string) {
  await user.click(await screen.findByLabelText(label));
  await user.paste(text);
}

/** Pick a kind, say what is wrong, and press File report. */
async function fill(user: ReturnType<typeof userEvent.setup>, problem = "The window moved to Tuesday.") {
  await user.click(await screen.findByRole("radio", { name: "Out of date" }));
  await put(user, "What is wrong (required)", problem);
}
async function file(user: ReturnType<typeof userEvent.setup>, problem?: string) {
  await fill(user, problem);
  await user.click(await fileButton());
}

describe("ReportProblemDialog", () => {
  beforeEach(() => {
    calls = [];
    resetNamespaceRoleCache();
    // The page reads `docs`: an item of another namespace is not reported there.
    useStore.setState({
      authed: true,
      whoami: whoami("WRITER"),
      identity: { org: "dev", namespace: "docs", agent: "loom-ui" },
      myNamespaces: [member("team", "writer"), member("handbook", "writer"), member("docs", "writer")],
    });
  });
  afterEach(() => {
    cleanup();
    vi.unstubAllGlobals();
    useStore.setState({ whoami: null, identity: null, myNamespaces: null });
  });

  // Fails when the version passes through a number: 1796308329123456789 would be sent as
  // 1796308329123456800, or as a JSON number.
  it("files a memory with the version text and hash on screen", async () => {
    serve({ "knowledge.reports.submit": () => filed() });
    const { user } = open({ ...MEMORY, owner: { user_id: "u-7", session_id: "-" } });
    expect(await dialog()).toHaveAccessibleDescription(FIRST_LINE);
    await put(user, "What it should say (optional)", "Tuesday 10:00 UTC.");
    await file(user);
    expect(await screen.findByText("Problem report filed")).toBeVisible();
    expect(calls).toHaveLength(1);
    expect(calls[0].body).toEqual({
      ...PLACE,
      kind: "outdated",
      target_kind: "memory",
      target_key: "deploy_window",
      agent: "ops",
      user_id: "u-7",
      session_id: "-",
      target_version: VERSION,
      target_sha256: SHA,
      problem: "The window moved to Tuesday.",
      suggested_correction: "Tuesday 10:00 UTC.",
    });
  });

  // Fails when `target_doc_id` is empty: the server refuses a document report without it.
  it("reads the document id before it files a passage", async () => {
    serve({
      "knowledge.get": () => Response.json({ found: true, source_uri: URI, doc_id: "doc-9", revision: 3 }),
      "knowledge.reports.submit": () => filed(),
    });
    const { user } = open(passage("team"));
    await file(user);
    expect(await screen.findByText("Problem report filed")).toBeVisible();
    expect(opsSent()).toEqual(["knowledge.get", "knowledge.reports.submit"]);
    expect(calls[1].body).toEqual({
      ...PLACE,
      kind: "outdated",
      target_kind: "document",
      target_key: URI,
      target_doc_id: "doc-9",
      target_version: 3,
      problem: "The window moved to Tuesday.",
    });
  });

  // Fails when the page's namespace is sent, or when the link opens the page's queue.
  it("files a passage in the namespace that holds it", async () => {
    serve({
      "knowledge.get": () => Response.json({ found: true, source_uri: URI, doc_id: "doc-9", revision: 3 }),
      "knowledge.reports.submit": () => filed(),
    });
    const { user } = open(passage("handbook"));
    await file(user);
    const link = await screen.findByRole("link", { name: "Open the report" });
    expect(calls.map((c) => c.body.namespace)).toEqual(["handbook", "handbook"]);
    const address = new URL(must(link.getAttribute("href"), "the link's address"), "http://loom.test");
    expect(address.searchParams.get("namespace")).toBe("handbook");
  });

  // Fails when the dialog makes any other write: a report changes nothing but itself.
  it("calls only the submit", async () => {
    serve({ "knowledge.reports.submit": () => filed() });
    const { user } = open();
    await file(user);
    await screen.findByText("Problem report filed");
    expect(opsSent()).toEqual(["knowledge.reports.submit"]);
  });

  // Fails when the key changes between presses, or when a press during a submit sends.
  it("files once when the button is pressed twice", async () => {
    let failing = true;
    let release: (answer: Response) => void = () => {};
    serve({
      "knowledge.reports.submit": () => {
        if (failing) return refused(503, "BACKEND_UNAVAILABLE", "try again");
        throw new Error("answered by hand");
      },
    });
    const { user } = open();
    await file(user);
    await screen.findByRole("alert");
    // The second press sends the same report under the same key.
    failing = false;
    vi.stubGlobal(
      "fetch",
      vi.fn((_url: string, init?: RequestInit) => {
        calls.push({
          op: "knowledge.reports.submit",
          body: JSON.parse(String(init?.body)),
          key: new Headers(init?.headers).get("Idempotency-Key"),
        });
        return new Promise<Response>((resolve) => {
          release = resolve;
        });
      }),
    );
    const button = await fileButton();
    await user.click(button);
    await user.click(button);
    await waitFor(() => expect(submits()).toHaveLength(2));
    release(filed());
    expect(await screen.findByText("Problem report filed")).toBeVisible();
    expect(submits()).toHaveLength(2);
    expect(submits()[0].key).toMatch(/^[0-9a-f]{32}$/);
    expect(submits()[1].key).toBe(submits()[0].key);
  });

  // Fails when other words go out under the key of the first: the server refuses a key
  // sent again with another body.
  it("sends other words under another key", async () => {
    let first = true;
    serve({
      "knowledge.reports.submit": () => {
        if (!first) return filed();
        first = false;
        return refused(503, "BACKEND_UNAVAILABLE", "try again");
      },
    });
    const { user } = open();
    await file(user);
    await screen.findByRole("alert");
    await user.type(screen.getByLabelText("What is wrong (required)"), " Since March.");
    await user.click(await fileButton());
    await screen.findByText("Problem report filed");
    expect(submits()[1].body.problem).toBe("The window moved to Tuesday. Since March.");
    expect(submits()[1].key).not.toBe(submits()[0].key);
  });

  // Fails when a `dismissed` or `resolved` answer is shown as a filed report.
  it.each(["dismissed", "resolved"])(
    "says nothing was filed when the same words were filed before and closed (%s)",
    async (state) => {
      serve({ "knowledge.reports.submit": () => filed(state) });
      const { user } = open();
      await file(user);
      expect(await screen.findByRole("alert")).toHaveTextContent(CLOSED);
      expect(screen.queryByText("Problem report filed")).toBeNull();
      expect(screen.queryByRole("link", { name: "Open the report" })).toBeNull();
      // The words stay, to be changed.
      expect(screen.getByLabelText("What is wrong (required)")).toHaveValue("The window moved to Tuesday.");
    },
  );

  // Fails when a report that is still open is announced as newly filed.
  it.each(["taken", "needs_evidence"])("says the person already reported this (%s)", async (state) => {
    serve({ "knowledge.reports.submit": () => filed(state) });
    const { user } = open();
    await file(user);
    expect(await screen.findByText("You already reported this")).toBeVisible();
    expect(screen.queryByText("Problem report filed")).toBeNull();
    expect(screen.getByRole("link", { name: "Open the report" })).toBeInTheDocument();
  });

  // Fails when a viewer is offered a form the server would refuse, or is told no reason.
  it("is disabled without the writer role and says why", async () => {
    serve({});
    useStore.setState({ whoami: whoami("VIEWER"), myNamespaces: [member("team", "viewer")] });
    render(<ReportProblemButton {...MEMORY} />);
    const button = screen.getByRole("button", { name: "Report a problem…: deploy_window" });
    expect(button).toHaveAttribute("aria-disabled", "true");
    expect(button).toHaveAccessibleDescription("Needs writer on team. An admin of it can grant that.");
    await userEvent.click(button);
    expect(screen.queryByRole("dialog")).toBeNull();
    expect(calls).toEqual([]);
  });

  // Fails when the reason names a collection by its address beside the title the page shows.
  it("names a collection by its title in the role it needs", async () => {
    serve({});
    useStore.setState({ whoami: whoami("VIEWER"), myNamespaces: [member("col-database", "viewer")] });
    render(
      <ReportProblemButton
        place={{ org: PLACE.org, namespace: "col-database" }}
        placeName="Database"
        target={{ kind: "document", uri: "doc://deploy.md" }}
        name="Deploy runbook"
        read={{ write: { kind: "document", docId: "", revision: 0 } }}
      />,
    );
    expect(screen.getByRole("button", { name: "Report a problem…: Deploy runbook" })).toHaveAccessibleDescription(
      "Needs writer on Database. An admin of it can grant that.",
    );
  });

  it("opens from its button for a writer", async () => {
    serve({});
    render(<ReportProblemButton {...MEMORY} />);
    const button = screen.getByRole("button", { name: "Report a problem…: deploy_window" });
    expect(button).not.toHaveAttribute("aria-disabled");
    await userEvent.click(button);
    const box = await dialog();
    expect(within(box).getByRole("radiogroup", { name: "What kind of problem" })).toBeInTheDocument();
    // Nothing is sent, and File report waits, until a kind and the problem are given.
    expect(await fileButton()).toBeDisabled();
    expect(calls).toEqual([]);
    expect(await axeViolations(box)).toEqual([]);
  });

  // Fails when a report sends a reference its filer was not shown, when the reference is
  // not the result's, or when a report with no result gains an `evidence` key.
  it("cites a schema check result and says so", async () => {
    const resultId = "0b6f3d52-9a41-4c1e-8f27-5d3c9e7a1b04";
    serve({ "knowledge.reports.submit": () => filed() });
    const { user } = open({
      place: PLACE,
      target: { kind: "document", uri: URI },
      read: { write: { kind: "document", docId: "doc-7", revision: 3 } },
      checkResult: resultId,
    });
    const box = await dialog();
    expect(within(box).getByText("This report cites the schema check result on screen.")).toBeVisible();
    await file(user);
    expect(await screen.findByText("Problem report filed")).toBeVisible();
    expect(submits()).toHaveLength(1);
    expect(submits()[0].body).toEqual({
      ...PLACE,
      kind: "outdated",
      target_kind: "document",
      target_key: URI,
      target_doc_id: "doc-7",
      target_version: 3,
      problem: "The window moved to Tuesday.",
      evidence: [`schema_check:${resultId}`],
    });
    cleanup();
    calls = [];
    // Without a result the form says nothing of one and the report cites none.
    const plain = open();
    expect(await dialog()).not.toHaveTextContent("cites the schema check result");
    await file(plain.user);
    await waitFor(() => expect(submits()).toHaveLength(1));
    expect("evidence" in submits()[0].body).toBe(false);
  });

  // Fails when the host's label is not the button's text, or replaces the item's name in
  // its accessible name.
  it("names its button by the label it is given", async () => {
    serve({});
    render(<ReportProblemButton {...MEMORY} label="Report this result…" />);
    const button = screen.getByRole("button", { name: "Report this result…: deploy_window" });
    expect(screen.queryByRole("button", { name: /^Report a problem/ })).toBeNull();
    await userEvent.click(button);
    expect(await dialog()).toHaveAccessibleName("Report a problem · deploy_window");
  });

  // Chaos: the item holds another write now. Fails when the dialog reads the item again
  // and files the newer revision, or says the report was filed.
  it("shows that the item changed and files nothing", async () => {
    serve({
      "knowledge.reports.submit": () =>
        refused(409, "PRECONDITION_FAILED", "memory 'deploy_window' is not the version you read; read it again"),
    });
    const { user } = open();
    await file(user);
    expect(await screen.findByRole("alert")).toHaveTextContent(CHANGED);
    expect(screen.queryByText("Problem report filed")).toBeNull();
    // The revision on screen is not sent again.
    const button = await fileButton();
    expect(button).toHaveAttribute("aria-disabled", "true");
    expect(button).toHaveAccessibleDescription(CHANGED);
    await user.click(button);
    expect(opsSent()).toEqual(["knowledge.reports.submit"]);
  });

  // A host that shows a memory's text without its exact version names the hash alone.
  // Fails when the report names a rounded version, or when the hash is not compared.
  it("reads the exact version of a memory its host names by hash, and files it", async () => {
    const row = {
      found: true,
      agent: "ops",
      user_id: "-",
      session_id: "-",
      version_text: VERSION,
      content_sha256: SHA,
    };
    serve({ "memory.get": () => Response.json(row), "knowledge.reports.submit": () => filed() });
    const { user } = open({ ...MEMORY, read: { write: { kind: "memory", sha256: SHA } } });
    await file(user);
    expect(await screen.findByText("Problem report filed")).toBeVisible();
    expect(opsSent()).toEqual(["memory.get", "knowledge.reports.submit"]);
    expect(submits()[0].body).toMatchObject({ target_version: VERSION, target_sha256: SHA });
  });

  // Chaos: the row holds another text than its host shows. Fails when the dialog files the
  // newer text, which its reader did not see.
  it("files nothing when the row holds another text than its host shows", async () => {
    const row = { found: true, agent: "ops", version_text: VERSION, content_sha256: "d".repeat(64) };
    serve({ "memory.get": () => Response.json(row) });
    const { user } = open({ ...MEMORY, read: { write: { kind: "memory", sha256: SHA } } });
    expect(await screen.findByRole("alert")).toHaveTextContent(CHANGED);
    await fill(user);
    const button = await fileButton();
    expect(button).toHaveAttribute("aria-disabled", "true");
    expect(button).toHaveAccessibleDescription(CHANGED);
    await user.click(button);
    expect(opsSent()).toEqual(["memory.get"]);
  });

  // Chaos: the server cannot answer. Fails when the dialog closes or clears the form.
  it("keeps the text when the submit fails", async () => {
    serve({ "knowledge.reports.submit": () => refused(503, "BACKEND_UNAVAILABLE", "the store did not answer") });
    const { user, onClose } = open();
    await put(user, "What it should say (optional)", "Tuesday.");
    await file(user);
    expect(await screen.findByRole("alert")).toBeVisible();
    expect(onClose).not.toHaveBeenCalled();
    expect(screen.getByLabelText("What is wrong (required)")).toHaveValue("The window moved to Tuesday.");
    expect(screen.getByLabelText("What it should say (optional)")).toHaveValue("Tuesday.");
    expect(screen.getByRole("radio", { name: "Out of date" })).toBeChecked();
    expect(await fileButton()).toBeEnabled();
  });

  // Fails when the link names another report, another tab or the page's namespace, or when
  // following it leaves the dialog open.
  it("links to the filed report", async () => {
    serve({ "knowledge.reports.submit": () => filed() });
    const { user, onClose } = open();
    await file(user);
    const link = await screen.findByRole("link", { name: "Open the report" });
    const address = new URL(must(link.getAttribute("href"), "the link's address"), "http://loom.test");
    expect(Object.fromEntries(address.searchParams)).toEqual({ namespace: "team", tab: "reports", report: "rep-1" });
    expect(link).toHaveFocus();
    const navigate = vi.fn();
    useStore.setState({ navigate });
    await user.click(link);
    expect(navigate).toHaveBeenCalledWith("admin:review_queue", {
      query: { tab: "reports", report: "rep-1" },
      namespace: "team",
    });
    expect(onClose).toHaveBeenCalledTimes(1);
  });

  // Fails when a server that serves no reports reads as a failure to retry.
  it("says reports are not available on a server without the op", async () => {
    serve({ "knowledge.reports.submit": () => new Response("Not Found", { status: 404 }) });
    const { user } = open();
    await file(user);
    expect(await screen.findByText("Reports are not available on this deployment yet.")).toBeVisible();
    expect(screen.queryByRole("button", { name: "File report" })).toBeNull();
    expect(screen.queryByRole("alert")).toBeNull();
  });

  // Fails when a report of missing knowledge asks for a kind, reads an item, names a target
  // or leaves out the search it was opened with.
  it("files missing knowledge with the search and no item", async () => {
    serve({ "knowledge.reports.submit": () => filed() });
    const user = userEvent.setup();
    render(<ReportProblemDialog place={PLACE} search={SEARCH} onClose={vi.fn()} />);
    const box = await screen.findByRole("dialog", { name: "Report missing knowledge" });
    expect(box).toHaveAccessibleDescription("Asks the namespace's administrators to add this. Nothing changes now.");
    expect(within(box).queryByRole("radiogroup")).toBeNull();
    expect(await fileButton()).toBeDisabled();
    await put(user, "What is missing (required)", "No page on the refund policy of the annual plan.");
    expect(await axeViolations(box)).toEqual([]);
    await user.click(await fileButton());
    expect(await screen.findByText("Problem report filed")).toBeVisible();
    expect(calls).toHaveLength(1);
    expect(calls[0].body).toEqual({
      ...PLACE,
      kind: "missing",
      problem: "No page on the refund policy of the annual plan.",
      search: SEARCH,
    });
    expect(calls[0].key).toBeTruthy();
  });

  // Fails when the entry under a search opens for a person who cannot file there.
  it("offers missing knowledge to a writer only", async () => {
    serve({});
    useStore.setState({ whoami: whoami("VIEWER"), myNamespaces: [member("team", "viewer")] });
    render(<ReportMissingButton place={PLACE} search={SEARCH} />);
    const button = screen.getByRole("button", { name: "Report missing knowledge…" });
    expect(button).toHaveAttribute("aria-disabled", "true");
    expect(button).toHaveAccessibleDescription("Needs writer on team. An admin of it can grant that.");
    await userEvent.click(button);
    expect(screen.queryByRole("dialog")).toBeNull();
    expect(calls).toEqual([]);
  });
});
