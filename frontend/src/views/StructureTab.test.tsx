import { cleanup, fireEvent, render, screen, waitFor, within } from "../test/rtl";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import * as api from "../api/structure";
import type { MyNamespaceEntry, WhoAmI } from "../api";
import { useStore } from "../lib/state";
import { resetNamespaceRoleCache } from "../lib/namespaceRole";
import { NO_STATED_DATE, RECORDED } from "../lib/pastTimeWords";
import { must } from "../test/must";
import { StructureTab } from "./StructureTab";

const listMine = vi.hoisted(() => vi.fn());
vi.mock("../api", async (importOriginal) => ({
  ...(await importOriginal<typeof import("../api")>()),
  listMine: (org: string) => listMine(org),
}));
vi.mock("../components/ConfirmDialog", () => ({ confirmAction: vi.fn(async () => true) }));
import { confirmAction } from "../components/ConfirmDialog";
import { toast, toastError } from "../components/Toast";
import { ApiError } from "../lib/errors";
vi.mock("../components/Toast", () => ({ toast: vi.fn(), toastError: vi.fn(), ToastViewport: () => null }));
vi.mock("../api/structure", async (importOriginal) => {
  const actual = await importOriginal<typeof import("../api/structure")>();
  return {
    ...actual,
    listRecordSchemas: vi.fn(async () => ({
      schemas: [
        {
          schema_id: "s1",
          name: "invoice",
          description: "",
          status: "active",
          fields: [{ name: "number", type: "string", required: true, identity: true }],
        },
        { schema_id: "s2", name: "lead", description: "", status: "proposed", fields: [] },
      ],
    })),
    registerRecordSchema: vi.fn(async () => ({ name: "ticket", status: "active" })),
    decideRecordSchema: vi.fn(async () => ({ status: "active", updated: true })),
    queryRecords: vi.fn(async () => ({
      truncated: false,
      rows: [
        {
          record_id: "r1",
          memory_key: "inv-1",
          record: { number: "A-1" },
          status: "active",
          valid_at: null,
          valid_to: null,
        },
      ],
    })),
    recordHistory: vi.fn(async () => ({ rows: [] })),
    recordConflicts: vi.fn(async () => ({ rows: [] })),
    getProfileSchema: vi.fn(async () => ({ found: false, json_schema: {}, updated_by: "", updated_at: null })),
    setProfileSchema: vi.fn(async () => ({ found: true, json_schema: {}, updated_by: "a", updated_at: null })),
    clearProfileSchema: vi.fn(async () => ({
      found: true,
      json_schema: { type: "object" },
      updated_by: "a",
      updated_at: null,
    })),
    listOntology: vi.fn(async () => [
      { kind: "relation_verb", name: "works_at", status: "pending", description: "employer", cardinality: "one" },
    ]),
    registerOntologyTerm: vi.fn(async () => ({ registered: true })),
    listCategories: vi.fn(async () => [{ category_id: "c1", name: "Billing", description: "", item_count: 4 }]),
    registerCategory: vi.fn(async () => ({ category_id: "c2", embedded: true })),
  };
});

const scope = { org: "acme", namespace: "team" };
function signIn(role: MyNamespaceEntry["role"]) {
  const whoami: WhoAmI = { authenticated: true, subject: "a@x", org: "acme", roles: ["writer"], namespaces: ["team"] };
  useStore.setState({
    whoami,
    myNamespaces: [{ namespace: "team", role, status: "active" } as MyNamespaceEntry],
    identity: { ...scope, agent: "loom-ui" },
  });
}

beforeEach(() => resetNamespaceRoleCache());
afterEach(() => {
  cleanup();
  vi.clearAllMocks();
  useStore.setState({ whoami: null, myNamespaces: null, identity: null });
  window.history.replaceState(null, "", "/");
});

describe("StructureTab", () => {
  it("shows a viewer the schemas, records, ontology and categories, each change unavailable with the role it needs", async () => {
    signIn("viewer");
    render(<StructureTab />);
    expect(await screen.findByText("invoice")).toBeInTheDocument();
    expect(screen.getByText("Billing")).toBeInTheDocument();
    expect(screen.getByText("works_at")).toBeInTheDocument();
    // A term's description shows under its name.
    expect(screen.getByText("employer")).toBeInTheDocument();
    const admin = "Needs admin on team. An admin of it can grant that.";
    const writer = "Needs writer on team. An admin of it can grant that.";
    for (const [name, reason] of [
      ["New schema", admin],
      ["Approve", admin],
      ["Reject", admin],
      ["Save schema", admin],
      ["Accept works_at", admin],
      ["Add term", admin],
      ["Add category", writer],
    ]) {
      const control = await screen.findByRole("button", { name });
      expect(control).toHaveAttribute("aria-disabled", "true");
      expect(control).toHaveAccessibleDescription(reason);
    }
    // The forms are for whoever can register.
    expect(screen.queryByLabelText("Name")).toBeNull();
    await userEvent.click(screen.getByRole("button", { name: "Approve" }));
    await userEvent.click(screen.getByRole("button", { name: "New schema" }));
    expect(api.decideRecordSchema).not.toHaveBeenCalled();
    expect(screen.queryByRole("dialog", { name: /schema/i })).toBeNull();
    await userEvent.click(screen.getByRole("button", { name: "Records" }));
    const dialog = await screen.findByRole("dialog", { name: "Records of invoice" });
    expect(await within(dialog).findByText("A-1")).toBeInTheDocument();
  });

  it("says why a role not known yet is missing, in place of the role a change needs", async () => {
    const reasonOf = async () =>
      (await screen.findByRole("button", { name: "New schema" })).getAttribute("aria-describedby");
    const describedBy = async (text: string) =>
      waitFor(async () => expect(document.getElementById((await reasonOf()) ?? "")).toHaveTextContent(text));

    // A request to join, waiting.
    signIn("viewer");
    useStore.setState({ myNamespaces: [{ namespace: "team", role: "viewer", status: "pending" } as MyNamespaceEntry] });
    render(<StructureTab />);
    await describedBy("Your request to join team is waiting for an admin.");
    cleanup();

    // list_mine still being read.
    resetNamespaceRoleCache();
    listMine.mockReturnValueOnce(new Promise(() => {}));
    useStore.setState({ myNamespaces: null });
    render(<StructureTab />);
    await describedBy("Your role on this namespace is still loading.");
    cleanup();

    // list_mine could not be read.
    resetNamespaceRoleCache();
    listMine.mockRejectedValueOnce(new Error("down"));
    render(<StructureTab />);
    await describedBy("Couldn't check your access to team.");
    expect(screen.getByRole("button", { name: "New schema" })).toHaveAttribute("aria-disabled", "true");
  });

  it("lets an admin approve a proposed schema, accept a pending term and register a schema", async () => {
    signIn("admin");
    render(<StructureTab />);
    await userEvent.click(await screen.findByRole("button", { name: "Approve" }));
    await waitFor(() =>
      expect(api.decideRecordSchema).toHaveBeenCalledWith(expect.objectContaining(scope), "lead", "approve"),
    );
    await userEvent.click(screen.getByRole("button", { name: "Accept works_at" }));
    await waitFor(() =>
      // Accepting sends its description and cardinality back, so they are kept.
      expect(api.registerOntologyTerm).toHaveBeenCalledWith(
        expect.objectContaining(scope),
        expect.objectContaining({
          kind: "relation_verb",
          name: "works_at",
          description: "employer",
          cardinality: "one",
        }),
      ),
    );
    await userEvent.click(screen.getByRole("button", { name: "New schema" }));
    const dialog = await screen.findByRole("dialog", { name: "New record schema" });
    await userEvent.type(within(dialog).getByLabelText("Name"), "ticket");
    await userEvent.type(within(dialog).getByLabelText("Field 1"), "id");
    await userEvent.click(within(dialog).getByRole("checkbox", { name: "Identity" }));
    await userEvent.click(within(dialog).getByRole("button", { name: "Register" }));
    await waitFor(() =>
      expect(api.registerRecordSchema).toHaveBeenCalledWith(expect.objectContaining(scope), "ticket", "", [
        { name: "id", type: "string", required: false, identity: true },
      ]),
    );
  });

  it("saves a profile schema only as valid JSON", async () => {
    signIn("admin");
    render(<StructureTab />);
    const field = await screen.findByLabelText("JSON Schema");
    await userEvent.type(field, "{{not json");
    expect(screen.getByText("Not valid JSON")).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Save schema" })).toBeDisabled();
    await userEvent.clear(field);
    const valid = { type: "object", properties: { timezone: { type: "string", description: "IANA zone" } } };
    await userEvent.click(field);
    await userEvent.paste(JSON.stringify(valid));
    await userEvent.click(screen.getByRole("button", { name: "Save schema" }));
    await waitFor(() => expect(api.setProfileSchema).toHaveBeenCalledWith(expect.objectContaining(scope), valid));
  });

  it("says an empty section's next step to whoever can take it, and only its emptiness to a viewer", async () => {
    // Once per render below: the other tests read the listed rows.
    for (let i = 0; i < 2; i++) {
      vi.mocked(api.listRecordSchemas).mockResolvedValueOnce({ schemas: [] });
      vi.mocked(api.listOntology).mockResolvedValueOnce([]);
      vi.mocked(api.listCategories).mockResolvedValueOnce([]);
    }
    signIn("admin");
    render(<StructureTab />);
    expect(await screen.findByText("No record schema yet. Add one with New schema.")).toBeInTheDocument();
    expect(await screen.findByText("No term registered. Add one below.")).toBeInTheDocument();
    expect(await screen.findByText("No category yet. Add one below.")).toBeInTheDocument();
    cleanup();
    resetNamespaceRoleCache();
    signIn("viewer");
    render(<StructureTab />);
    expect(await screen.findByText("No record schema yet.")).toBeInTheDocument();
    expect(await screen.findByText("No term registered.")).toBeInTheDocument();
    expect(await screen.findByText("No category yet.")).toBeInTheDocument();
  });

  it("lets a writer add a category", async () => {
    signIn("writer");
    render(<StructureTab />);
    await userEvent.type(await screen.findByLabelText("Name"), "Legal");
    await userEvent.click(screen.getByRole("button", { name: "Add category" }));
    await waitFor(() =>
      expect(api.registerCategory).toHaveBeenCalledWith(expect.objectContaining(scope), "Legal", "", "absent"),
    );
  });

  it("says a category of the name was registered and reads the list again", async () => {
    signIn("writer");
    vi.mocked(api.registerCategory).mockRejectedValueOnce(
      new ApiError({ status: 409, code: "PRECONDITION_FAILED", message: "category 'Legal' is already registered" }),
    );
    render(<StructureTab />);
    const name = await screen.findByLabelText("Name", { selector: "#category-name" });
    await userEvent.type(name, "Legal");
    await userEvent.type(screen.getByLabelText("Description", { selector: "#category-description" }), "contracts");
    await waitFor(() => expect(api.listCategories).toHaveBeenCalledTimes(1));
    await userEvent.click(screen.getByRole("button", { name: "Add category" }));
    await waitFor(() =>
      expect(toast).toHaveBeenCalledWith("A category of this name was registered since this list was read.", "info"),
    );
    expect(toastError).not.toHaveBeenCalled();
    await waitFor(() => expect(api.listCategories).toHaveBeenCalledTimes(2));
    // What was typed is kept.
    expect(name).toHaveValue("Legal");
    expect(screen.getByLabelText("Description", { selector: "#category-description" })).toHaveValue("contracts");
  });

  it("says an older server did not check", async () => {
    signIn("writer");
    vi.mocked(api.registerCategory).mockResolvedValueOnce({
      category_id: "c3",
      embedded: true,
      ignored_args: ["if_match_sha256"],
    });
    render(<StructureTab />);
    await userEvent.type(await screen.findByLabelText("Name", { selector: "#category-name" }), "Legal");
    await userEvent.click(screen.getByRole("button", { name: "Add category" }));
    await waitFor(() =>
      expect(toast).toHaveBeenCalledWith(
        "Saved. The server that answered is older and did not check for an existing category.",
        "info",
      ),
    );
  });

  it("says a category already registered with the same description", async () => {
    signIn("writer");
    vi.mocked(api.registerCategory).mockResolvedValueOnce({ category_id: "c3", embedded: true, written: false });
    render(<StructureTab />);
    await userEvent.type(await screen.findByLabelText("Name", { selector: "#category-name" }), "Legal");
    await waitFor(() => expect(api.listCategories).toHaveBeenCalledTimes(1));
    await userEvent.click(screen.getByRole("button", { name: "Add category" }));
    await waitFor(() => expect(toast).toHaveBeenCalledWith("Already registered with this description: Legal", "info"));
    await waitFor(() => expect(api.listCategories).toHaveBeenCalledTimes(2));
  });

  it("opens the prior record a disagreement superseded", async () => {
    signIn("viewer");
    vi.mocked(api.recordConflicts).mockResolvedValueOnce({
      truncated: false,
      rows: [
        {
          memory_key: "inv/A-1",
          field_name: "amount",
          prior_value: 10,
          incoming_value: 12,
          prior_record_id: "r-old",
          incoming_record_id: "r-new",
          detected_at: null,
        },
      ],
    });
    vi.mocked(api.recordHistory).mockResolvedValueOnce({
      rows: [
        {
          record_id: "r-old",
          memory_key: "inv/A-1",
          record: { amount: 10 },
          status: "superseded",
          valid_at: null,
          valid_to: null,
        },
      ],
    });
    render(<StructureTab />);
    await userEvent.click(await screen.findByRole("button", { name: "Records" }));
    await userEvent.click(await screen.findByRole("button", { name: "Prior record of inv/A-1" }));
    await waitFor(() =>
      expect(api.recordHistory).toHaveBeenCalledWith(expect.objectContaining(scope), "r-old", expect.anything()),
    );
    expect(await screen.findByText(/superseded · \{"amount":10\}/)).toBeInTheDocument();
  });

  it("refuses to add a term already listed, and holds Approve while it runs", async () => {
    signIn("admin");
    vi.mocked(api.decideRecordSchema).mockImplementationOnce(() => new Promise(() => {}));
    render(<StructureTab />);
    await userEvent.click(await screen.findByRole("button", { name: "Approve" }));
    expect(screen.getByRole("button", { name: "Approve" })).toBeDisabled();
    expect(screen.getByRole("button", { name: "Reject" })).toBeDisabled();
    fireEvent.click(screen.getByLabelText("Kind of term"));
    fireEvent.click(within(screen.getAllByRole("dialog").at(-1) as HTMLElement).getByText("Relation"));
    await userEvent.type(screen.getByLabelText("Name", { selector: "#ontology-name" }), "works_at");
    expect(screen.getByText("Already listed")).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Add term" })).toBeDisabled();
  });

  it("does not register a listed category again, since that would blank its description", async () => {
    signIn("writer");
    render(<StructureTab />);
    await userEvent.type(await screen.findByLabelText("Name", { selector: "#category-name" }), "Billing");
    expect(screen.getAllByText("Already listed").length).toBeGreaterThan(0);
    expect(screen.getByRole("button", { name: "Add category" })).toBeDisabled();
  });

  it("warns before a new schema replaces one of the same name, and drops a field row", async () => {
    signIn("admin");
    render(<StructureTab />);
    await userEvent.click(await screen.findByRole("button", { name: "New schema" }));
    const dialog = await screen.findByRole("dialog", { name: "New record schema" });
    await userEvent.type(within(dialog).getByLabelText("Name"), "invoice");
    expect(within(dialog).getByText("invoice exists: registering replaces its fields.")).toBeInTheDocument();
    await userEvent.click(within(dialog).getByRole("button", { name: "Add a field" }));
    expect(within(dialog).getByLabelText("Field 2")).toBeInTheDocument();
    await userEvent.click(within(dialog).getByRole("button", { name: "Remove field 2" }));
    expect(within(dialog).queryByLabelText("Field 2")).toBeNull();
  });

  it("adds an unlisted term with no description or cardinality, and clears the field", async () => {
    signIn("admin");
    render(<StructureTab />);
    const field = await screen.findByLabelText("Name", { selector: "#ontology-name" });
    await userEvent.type(field, "Vendor");
    await userEvent.click(screen.getByRole("button", { name: "Add term" }));
    await waitFor(() =>
      expect(api.registerOntologyTerm).toHaveBeenCalledWith(expect.objectContaining(scope), {
        kind: "entity_type",
        name: "Vendor",
        description: "",
        cardinality: "",
      }),
    );
    await waitFor(() => expect(field).toHaveValue(""));
  });

  it("asks before replacing a profile schema that exists, and refuses JSON that is not an object", async () => {
    signIn("admin");
    vi.mocked(api.getProfileSchema).mockResolvedValueOnce({
      found: true,
      json_schema: { type: "object", properties: {} },
      updated_by: "a",
      updated_at: null,
    });
    render(<StructureTab />);
    const field = await screen.findByLabelText("JSON Schema");
    await userEvent.clear(field);
    await userEvent.click(field);
    await userEvent.paste("[]");
    expect(screen.getByText("Must be a JSON object")).toBeInTheDocument();
    await userEvent.clear(field);
    await userEvent.click(field);
    await userEvent.paste('{"type": "object", "properties": {"a": {"type": "string", "description": "x"}}}');
    await userEvent.click(screen.getByRole("button", { name: "Save schema" }));
    await waitFor(() =>
      expect(confirmAction).toHaveBeenCalledWith(expect.objectContaining({ title: "Replace the profile schema?" })),
    );
  });

  it("holds the other prior records while one is read", async () => {
    signIn("viewer");
    const conflict = (key: string, prior: string) => ({
      memory_key: key,
      field_name: "amount",
      prior_value: 1,
      incoming_value: 2,
      prior_record_id: prior,
      incoming_record_id: `${prior}-new`,
      detected_at: null,
    });
    vi.mocked(api.recordConflicts).mockResolvedValueOnce({
      truncated: false,
      rows: [conflict("inv/A-1", "r-a"), conflict("inv/B-2", "r-b")],
    });
    vi.mocked(api.recordHistory).mockImplementationOnce(() => new Promise(() => {}));
    render(<StructureTab />);
    await userEvent.click(await screen.findByRole("button", { name: "Records" }));
    await userEvent.click(await screen.findByRole("button", { name: "Prior record of inv/A-1" }));
    expect(screen.getByRole("button", { name: "Prior record of inv/B-2" })).toBeDisabled();
  });

  it("keeps the records when the disagreements fail, with a Retry of their own", async () => {
    signIn("viewer");
    vi.mocked(api.recordConflicts).mockRejectedValueOnce(new Error("down"));
    render(<StructureTab />);
    await userEvent.click(await screen.findByRole("button", { name: "Records" }));
    const dialog = await screen.findByRole("dialog", { name: "Records of invoice" });
    expect(await within(dialog).findByText("A-1")).toBeInTheDocument();
    vi.mocked(api.recordConflicts).mockResolvedValueOnce({
      truncated: false,
      rows: [
        {
          memory_key: "inv/A-1",
          field_name: "amount",
          prior_value: 1,
          incoming_value: 2,
          prior_record_id: "r-a",
          incoming_record_id: "r-a2",
          detected_at: null,
        },
      ],
    });
    await userEvent.click(await within(dialog).findByRole("button", { name: "Retry" }));
    expect(await within(dialog).findByText("inv/A-1")).toBeInTheDocument();
    expect(within(dialog).getByText("A-1")).toBeInTheDocument();
  });

  it("lists records by key in the schema's field order, then keys an older field set left", async () => {
    signIn("viewer");
    vi.mocked(api.queryRecords).mockResolvedValueOnce({
      truncated: false,
      rows: [
        {
          record_id: "r1",
          memory_key: "inv/1",
          record: { legacy: "x", number: "A-1" },
          status: "active",
          valid_at: null,
          valid_to: null,
        },
      ],
    });
    render(<StructureTab />);
    await userEvent.click(await screen.findByRole("button", { name: "Records" }));
    const table = await screen.findByRole("table", { name: "Records of invoice" });
    const headers = within(table)
      .getAllByRole("columnheader")
      .map((h) => h.textContent);
    expect(headers).toEqual(["Key", "number", "legacy"]);
    expect(within(table).getByText("inv/1")).toBeInTheDocument();
  });

  it("aborts the prior record's read when the dialog closes", async () => {
    signIn("viewer");
    vi.mocked(api.recordConflicts).mockResolvedValueOnce({
      truncated: false,
      rows: [
        {
          memory_key: "inv/A-1",
          field_name: "amount",
          prior_value: 1,
          incoming_value: 2,
          prior_record_id: "r-a",
          incoming_record_id: "r-a2",
          detected_at: null,
        },
      ],
    });
    let signal: AbortSignal | undefined;
    vi.mocked(api.recordHistory).mockImplementationOnce((_id, _record, opts) => {
      signal = opts?.signal;
      return new Promise(() => {});
    });
    render(<StructureTab />);
    await userEvent.click(await screen.findByRole("button", { name: "Records" }));
    const dialog = await screen.findByRole("dialog", { name: "Records of invoice" });
    await userEvent.click(await within(dialog).findByRole("button", { name: "Prior record of inv/A-1" }));
    await userEvent.keyboard("{Escape}");
    await waitFor(() => expect(signal?.aborted).toBe(true));
  });

  it("says when a category was stored but not embedded", async () => {
    signIn("writer");
    vi.mocked(api.registerCategory).mockResolvedValueOnce({ category_id: "c3", embedded: false });
    render(<StructureTab />);
    await userEvent.type(await screen.findByLabelText("Name", { selector: "#category-name" }), "Legal");
    await userEvent.click(screen.getByRole("button", { name: "Add category" }));
    await waitFor(() =>
      expect(toast).toHaveBeenCalledWith(
        "Added Legal, but category search cannot find it: it could not be indexed",
        "info",
      ),
    );
  });

  it("shows a saved profile schema at once, and an empty panel once one is removed", async () => {
    signIn("admin");
    const saved = { type: "object", properties: { tz: { type: "string", description: "zone" } } };
    vi.mocked(api.getProfileSchema).mockResolvedValueOnce({
      found: true,
      json_schema: { type: "object", properties: {} },
      updated_by: "a",
      updated_at: null,
    });
    vi.mocked(api.setProfileSchema).mockResolvedValueOnce({
      found: true,
      json_schema: saved,
      updated_by: "b",
      updated_at: null,
    });
    render(<StructureTab />);
    const field = await screen.findByLabelText("JSON Schema");
    await userEvent.clear(field);
    await userEvent.click(field);
    await userEvent.paste(JSON.stringify(saved));
    await userEvent.click(screen.getByRole("button", { name: "Save schema" }));
    await waitFor(() => expect(screen.getByText(/Set by b/)).toBeInTheDocument());
    expect((field as HTMLTextAreaElement).value).toBe(JSON.stringify(saved, null, 2));
    expect(api.getProfileSchema).toHaveBeenCalledTimes(1);
    await userEvent.click(screen.getByRole("button", { name: "Remove" }));
    await waitFor(() => expect(screen.queryByRole("button", { name: "Remove" })).toBeNull());
    expect(api.clearProfileSchema).toHaveBeenCalledWith(expect.objectContaining(scope));
    expect(api.getProfileSchema).toHaveBeenCalledTimes(1);
    expect((field as HTMLTextAreaElement).value).toBe("");
    expect(screen.queryByText(/Set by/)).toBeNull();
  });

  const THEN = "2030-01-01T09:00:00Z";
  const COVERAGE = {
    clock: "record",
    known_as_of: THEN,
    namespace: "team",
    complete: true,
    gaps: [],
    summary: "Memory as recorded at 2030-01-01T09:00:00Z in team: complete.",
  };

  // Fails if the time chosen is not sent with the query or not kept in the address, if a
  // record of then carries no mark of what happened to it since, or if Today leaves the
  // time in place.
  it("reads the records of a time chosen in the control, keeps it in the address and marks each record", async () => {
    signIn("viewer");
    render(<StructureTab />);
    await userEvent.click(await screen.findByRole("button", { name: "Records" }));
    const table = await screen.findByRole("table", { name: "Records of invoice" });
    expect(within(table).queryByRole("columnheader", { name: "Since then" })).toBeNull();
    // With no time chosen there is no Recorded column, and no mark.
    expect(within(table).queryByRole("columnheader", { name: RECORDED })).toBeNull();
    expect(within(table).queryByText(NO_STATED_DATE)).toBeNull();
    expect(vi.mocked(api.queryRecords).mock.lastCall?.[2]).toMatchObject({ known_as_of: null, as_of: null });

    vi.mocked(api.queryRecords).mockResolvedValueOnce({
      truncated: false,
      coverage: COVERAGE,
      rows: [
        {
          record_id: "r0",
          memory_key: "inv-0",
          record: { number: "A-0" },
          status: "active",
          valid_at: null,
          valid_to: null,
          recorded_at: "2029-12-30T10:00:00Z",
          since: "changed",
        },
      ],
    });
    fireEvent.change(screen.getByLabelText("As recorded at"), { target: { value: THEN } });
    fireEvent.click(screen.getByRole("button", { name: "Show" }));

    await waitFor(() =>
      expect(vi.mocked(api.queryRecords).mock.lastCall?.[2]).toMatchObject({ known_as_of: THEN, as_of: null }),
    );
    expect(new URLSearchParams(window.location.search).get("known_as_of")).toBe(THEN);
    await waitFor(() => expect(screen.getByText("inv-0")).toBeInTheDocument());
    const then = screen.getByRole("table", { name: "Records of invoice" });
    expect(within(then).getByRole("columnheader", { name: "Since then" })).toBeInTheDocument();
    expect(within(then).getByText("changed since")).toBeInTheDocument();
    expect(screen.getByTestId("past-time-coverage")).toHaveTextContent(COVERAGE.summary);

    fireEvent.click(screen.getByRole("button", { name: "Today" }));
    await waitFor(() => expect(new URLSearchParams(window.location.search).get("known_as_of")).toBeNull());
    await waitFor(() => expect(screen.queryByText("changed since")).toBeNull());
  });

  // Fails if a record of then does not say when its version was recorded, or if a record
  // whose period is counted from its first write reads like one that states its date.
  it("with a time chosen the records show when each was recorded, and mark one with no stated date", async () => {
    signIn("viewer");
    window.history.replaceState(null, "", `/?known_as_of=${THEN}&as_of=2029-12-31`);
    const row = (key: string, recordedAt: string, basis: string) => ({
      record_id: `r-${key}`,
      memory_key: key,
      record: { number: key },
      status: "active",
      valid_at: null,
      valid_to: null,
      recorded_at: recordedAt,
      since: "current",
      valid_basis: basis,
    });
    vi.mocked(api.queryRecords).mockResolvedValueOnce({
      truncated: false,
      coverage: COVERAGE,
      rows: [
        row("inv-stated", "2029-12-30T10:00:00Z", "stated"),
        row("inv-counted", "2029-12-29T10:00:00Z", "first_write"),
      ],
    });
    render(<StructureTab />);
    await userEvent.click(await screen.findByRole("button", { name: "Records" }));
    const table = await screen.findByRole("table", { name: "Records of invoice" });
    // Key, Recorded, Since then, then the schema's fields.
    expect(
      within(table)
        .getAllByRole("columnheader")
        .map((header) => header.textContent),
    ).toEqual(["Key", RECORDED, "Since then", "number"]);
    const rowOf = (key: string) => must(within(table).getByText(key, { selector: ".font-mono" }).closest("tr"), key);
    const counted = rowOf("inv-counted");
    const stated = rowOf("inv-stated");
    for (const [line, at] of [
      [counted, "2029-12-29T10:00:00Z"],
      [stated, "2029-12-30T10:00:00Z"],
    ] as const) {
      expect(must(line.querySelector("time"), "the recorded time")).toHaveAttribute(
        "datetime",
        new Date(at).toISOString(),
      );
    }
    expect(within(counted).getByText(NO_STATED_DATE)).toBeInTheDocument();
    expect(within(stated).queryByText(NO_STATED_DATE)).toBeNull();
    // On a phone's card the key and the recorded time each take a whole line.
    const cells = counted.querySelectorAll("td");
    for (const cell of [cells[0], cells[1]]) expect(cell.className).toContain("basis-full");
    expect(cells[2].className).not.toContain("basis-full");
  });

  // Fails if today's records, answered by a server that did not read the time, are shown
  // as the records of the time in the address.
  it("shows no record when the answer for a time carries no coverage", async () => {
    signIn("viewer");
    window.history.replaceState(null, "", "/?known_as_of=" + THEN);
    render(<StructureTab />);
    await userEvent.click(await screen.findByRole("button", { name: "Records" }));
    expect(await screen.findByText(/its answer carries no coverage/)).toBeInTheDocument();
    expect(screen.queryByRole("table", { name: "Records of invoice" })).toBeNull();
    expect(screen.queryByText("inv-1")).toBeNull();
  });
});
