// The Library's property filters, Hide replaced, and a replaced document's badge on its row
// and in its preview.
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { resetNamespaceRoleCache } from "../lib/namespaceRole";
import { useStore } from "../lib/state";
import { axeViolations } from "../test/axe";
import { act, cleanup, render, screen, waitFor, within } from "../test/rtl";
import { Documents } from "./Documents";

const api = vi.hoisted(() => ({
  listKnowledge: vi.fn(),
  getKnowledge: vi.fn(),
  fetchKnowledgePreview: vi.fn(),
  searchKnowledge: vi.fn(),
  documentRevisions: vi.fn(),
  getDatasets: vi.fn(),
}));
vi.mock("../api", async (importOriginal) => ({ ...(await importOriginal<typeof import("../api")>()), ...api }));
vi.mock("../api/stewardship", async (importOriginal) => ({
  ...(await importOriginal<typeof import("../api/stewardship")>()),
  listStewardship: vi.fn(async () => ({ items: [] })),
}));
// The document's panels read on their own: their own tests cover them.
vi.mock("../components/docs/DocumentPanels", () => ({ DocumentPanels: () => null }));

const ROW = {
  namespace: "team",
  source_uri: "adr/7.md",
  title: "ADR 7",
  description: "",
  tags: [],
  has_blob: false,
  ingested_at: "2026-12-01T10:00:00Z",
  chunk_count: 1,
  superseded: false,
  properties: { status: "accepted", owner: "dana" },
  replaced_by: { readable: true, namespace: "team", source_uri: "adr/12.md", title: "ADR 12" },
};
const NEXT = { ...ROW, source_uri: "adr/12.md", title: "ADR 12", replaced_by: null };

async function settle() {
  for (let i = 0; i < 3; i++)
    await act(async () => {
      await new Promise((r) => setTimeout(r, 30));
    });
}

const lastOpts = () => api.listKnowledge.mock.calls.at(-1)?.[1] as Record<string, unknown>;

async function library() {
  const view = render(<Documents />);
  await settle();
  return view;
}

async function pickKey(key: string) {
  await userEvent.click(screen.getByRole("button", { name: /^Property/ }));
  const item = await waitFor(() => {
    const el = document.querySelector<HTMLElement>(`[cui-select-item][data-value="${key}"]`);
    expect(el).not.toBeNull();
    return el as HTMLElement;
  });
  await userEvent.click(item);
}

/** The values the Value field suggests. */
function suggested(): string[] {
  const list = document.getElementById(screen.getByLabelText("Value").getAttribute("list") ?? "");
  return [...(list?.querySelectorAll("option") ?? [])].map((o) => o.value);
}

async function filterBy(key: string, value: string) {
  await pickKey(key);
  await userEvent.type(screen.getByLabelText("Value"), value);
  await userEvent.click(screen.getByRole("button", { name: "Filter by property" }));
  await settle();
}

describe("The Library's property filters", () => {
  beforeEach(() => {
    api.listKnowledge.mockResolvedValue({ rows: [ROW, NEXT], next_cursor: null });
    api.getKnowledge.mockResolvedValue({
      found: true,
      source_uri: ROW.source_uri,
      title: ROW.title,
      content: "# ADR 7",
      revision: 2,
      ingested_at: ROW.ingested_at,
      tags: [],
      replaced_by: ROW.replaced_by,
      replaces: [],
    });
    api.fetchKnowledgePreview.mockResolvedValue(null);
    api.documentRevisions.mockResolvedValue([]);
    resetNamespaceRoleCache();
    useStore.setState({
      authed: true,
      whoami: { authenticated: true, subject: "w", org: "acme", roles: ["WRITER"], namespaces: ["team"] },
      identity: { org: "acme", namespace: "team", agent: "loom-ui" },
      view: "knowledge",
      pendingDocSourceUri: null,
    });
  });
  afterEach(() => {
    cleanup();
    vi.clearAllMocks();
    history.replaceState(null, "", "/");
  });

  it("turns Hide replaced on with the first property filter and sends both, with no axe violation", async () => {
    const { container } = await library();
    expect(lastOpts()).not.toHaveProperty("propertyEquals.status");
    const hide = screen.getByRole("switch", { name: "Hide replaced" });
    expect(hide).not.toBeChecked();
    await filterBy("status", "accepted");
    expect(hide).toBeChecked();
    expect(lastOpts()).toMatchObject({ propertyEquals: { status: "accepted" }, excludeReplaced: true });
    expect(screen.getByText("status: accepted")).toBeInTheDocument();
    // It stays a switch the person turns off; a second filter leaves it as set.
    await userEvent.click(hide);
    await settle();
    expect(lastOpts()).toMatchObject({ propertyEquals: { status: "accepted" }, excludeReplaced: false });
    await filterBy("owner", "dana");
    expect(hide).not.toBeChecked();
    expect(lastOpts()).toMatchObject({ propertyEquals: { status: "accepted", owner: "dana" } });
    expect(await axeViolations(container)).toEqual([]);
  });

  it("suggests the values the loaded rows hold for the key picked, as long as the list takes", async () => {
    api.listKnowledge.mockResolvedValue({
      rows: [ROW, { ...NEXT, properties: { status: "proposed" } }, { ...NEXT, source_uri: "adr/13.md" }],
      next_cursor: null,
    });
    await library();
    expect(screen.getByLabelText("Value")).toHaveAttribute("maxlength", "256");
    expect(suggested()).toEqual([]);
    await pickKey("status");
    expect(suggested()).toEqual(["accepted", "proposed"]);
    await pickKey("owner");
    expect(suggested()).toEqual(["dana"]);
  });

  it("drops a filter by its chip and says when the server did not apply one", async () => {
    await library();
    await filterBy("status", "accepted");
    await userEvent.click(screen.getByRole("button", { name: "Remove status: accepted" }));
    await settle();
    expect(lastOpts()).toMatchObject({ propertyEquals: {}, excludeReplaced: true });
    api.listKnowledge.mockResolvedValue({ rows: [ROW], next_cursor: null, ignored_args: ["exclude_replaced"] });
    await userEvent.click(screen.getByRole("switch", { name: "Hide replaced" }));
    await userEvent.click(screen.getByRole("switch", { name: "Hide replaced" }));
    await settle();
    expect(screen.getByText("This server does not support exclude_replaced; nothing was listed.")).toBeInTheDocument();
  });

  it("adds no later page a server read without the filter, and says it does not support it", async () => {
    await library();
    api.listKnowledge.mockResolvedValue({ rows: [ROW], next_cursor: "c1" });
    await filterBy("status", "accepted");
    // A replica of the other build takes the cursor and reads past `property_equals`.
    api.listKnowledge.mockResolvedValue({ rows: [NEXT], next_cursor: null, ignored_args: ["property_equals"] });
    await userEvent.click(screen.getByRole("button", { name: "Load more" }));
    await settle();
    expect(lastOpts()).toMatchObject({ cursor: "c1", propertyEquals: { status: "accepted" } });
    expect(screen.getByText("This server does not support property_equals; nothing was listed.")).toBeInTheDocument();
    expect(screen.queryByText("ADR 7")).toBeNull();
    expect(screen.queryByText("ADR 12")).toBeNull();
    expect(screen.queryByRole("button", { name: "Load more" })).toBeNull();
  });

  it("names a row's replacement and opens it", async () => {
    await library();
    const row = screen.getByText("ADR 7").closest("[data-doc-row]") as HTMLElement;
    await userEvent.click(within(row).getByRole("button", { name: "Replaced by ADR 12" }));
    await settle();
    expect(screen.getByRole("dialog", { name: "ADR 12" })).toBeInTheDocument();
    expect(api.getKnowledge).toHaveBeenLastCalledWith(expect.objectContaining({ namespace: "team" }), "adr/12.md", {});
  });

  it("names the replacement in the preview, beside Replaces…", async () => {
    await library();
    await userEvent.click(screen.getByRole("button", { name: "Preview ADR 7" }));
    await settle();
    const dialog = screen.getByRole("dialog", { name: "ADR 7" });
    expect(within(dialog).getByRole("button", { name: "Replaced by ADR 12" })).toBeInTheDocument();
    await userEvent.click(within(dialog).getByRole("button", { name: "Replaces…" }));
    expect(await screen.findByRole("dialog", { name: "Documents this one replaces" })).toBeInTheDocument();
  });
});
