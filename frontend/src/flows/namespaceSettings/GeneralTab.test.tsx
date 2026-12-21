/** The archive rows of a namespace's and a collection's General tab: the date it is
 *  archived since and the namespaces to use instead, saved together in one call with only
 *  what changed, read-only on a server that does not serve them, and a field the server
 *  did not apply, or a save whose settings could not be read again, kept typed. */
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import userEvent from "@testing-library/user-event";
import type { NamespaceInfo } from "../../api";
import { toast } from "../../components/Toast";
import { useStore } from "../../lib/state";
import { ROLE_NAMESPACE, roleState } from "../../test/renderAsRoles";
import { act, fireEvent, render, screen } from "../../test/rtl";
import { CollectionSettingsDialog } from "../CollectionSettingsDialog";
import { NamespaceSettingsDialog } from "../NamespaceSettingsDialog";

vi.mock("../../components/Toast", async (importOriginal) => ({
  ...(await importOriginal<typeof import("../../components/Toast")>()),
  toast: vi.fn(),
}));

const NOT_SERVED = "This server does not serve this setting yet.";
const INFO: NamespaceInfo = {
  namespace: ROLE_NAMESPACE,
  owner_email: "owner@example.com",
  description: "",
  tags: [],
  active: true,
  consolidation_enabled: false,
  conflict_threshold: null,
  visibility: "private",
  archived_on: "2026-01-31",
  preferred_namespaces: ["docs"],
  archived_down_rank_factor: null,
  attribution_opt_out: [],
  created_at: "",
  updated_at: "",
};

// namespace.get answers `stored`, or a 503 when `unreadable`; a settings call stores what
// it sent but the fields in `ignoring`, which its answer names in `ignored_args`, or 404s
// when `absent`. A settings call waits for `gate` when one is set.
let stored: Partial<NamespaceInfo>;
let ignoring: string[];
let absent: boolean;
let unreadable: boolean;
let gate: Promise<void> | null;
const fetchMock = vi.fn(async (path: string, init: { body: string }) => {
  const json = (body: unknown, status = 200) => new Response(JSON.stringify(body), { status });
  if (path === "/v1/namespace.get")
    return unreadable
      ? json({ detail: { code: "BACKEND_UNAVAILABLE", message: "Loom couldn't read the namespace." } }, 503)
      : json({ found: true, ...stored });
  if (path !== "/v1/namespace.register" && path !== "/v1/collection.settings_set")
    return json({ detail: { code: "NOT_FOUND", message: "unknown" } }, 404);
  if (absent) return json({ detail: { code: "UNKNOWN_OP", message: "unknown operation" } }, 404);
  await gate;
  const body = JSON.parse(init.body) as Record<string, unknown>;
  const ignored = ignoring.filter((field) => field in body);
  const kept = Object.fromEntries(
    ["archived_on", "preferred_namespaces"].filter((f) => f in body && !ignored.includes(f)).map((f) => [f, body[f]]),
  );
  stored = { ...stored, ...kept };
  return json({ registered: true, namespace: stored.namespace, ignored_args: ignored });
});
const posted = () =>
  fetchMock.mock.calls
    .filter(([path]) => path === "/v1/namespace.register" || path === "/v1/collection.settings_set")
    .map(([path, init]) => [path, JSON.parse(init.body) as Record<string, unknown>] as const);
const settle = () => act(async () => void (await new Promise((resolve) => setTimeout(resolve, 0))));

const date = () => screen.getByLabelText("Archived since");
const useInstead = () => screen.getByLabelText("Use instead");
const save = () => screen.getByRole("button", { name: "Save changes" });

async function namespace(info: Partial<NamespaceInfo> = INFO) {
  stored = info;
  const view = render(<NamespaceSettingsDialog open onOpenChange={() => {}} org="dev" namespace={ROLE_NAMESPACE} />);
  await settle();
  return view;
}

async function collection(info: Partial<NamespaceInfo> = INFO) {
  stored = { ...info, namespace: "col-plans" };
  const entry = { namespace: "col-plans", parent: "", personal: false, role: "admin" as const };
  render(<CollectionSettingsDialog org="dev" collection={entry} open onOpenChange={() => {}} />);
  await settle();
}

beforeEach(() => {
  vi.clearAllMocks();
  ignoring = [];
  absent = false;
  unreadable = false;
  gate = null;
  useStore.setState(roleState("admin"));
  vi.stubGlobal("fetch", fetchMock);
});
afterEach(() => vi.unstubAllGlobals());

describe("the General tab's archive rows", () => {
  // Fails when a row does not show what is stored, Save changes sends a field that did not
  // change or one call per field, or the row keeps the draft after the save.
  it("show the stored archive and save what changed in one call", async () => {
    await namespace();
    expect(date()).toHaveValue("2026-01-31");
    expect(useInstead()).toHaveValue("docs");
    expect(screen.queryByRole("button", { name: "Save changes" })).toBeNull();
    fireEvent.change(useInstead(), { target: { value: "docs, wiki" } });
    await userEvent.click(save());
    await settle();
    const [[path, body]] = posted() as [readonly [string, Record<string, unknown>]];
    expect(path).toBe("/v1/namespace.register");
    expect(body["preferred_namespaces"]).toEqual(["docs", "wiki"]);
    expect(body).not.toHaveProperty("archived_on");
    expect(useInstead()).toHaveValue("docs, wiki");
    expect(screen.queryByRole("button", { name: "Save changes" })).toBeNull();

    fireEvent.change(date(), { target: { value: "" } });
    await userEvent.click(save());
    await settle();
    expect(posted()[1]![1]).toMatchObject({ archived_on: null });
  });

  // Fails when a server a release behind gets a control that sends the fields, or the rows
  // are hidden rather than read-only.
  it("are read-only on a server that does not serve them, on both subjects", async () => {
    const { archived_on: _date, preferred_namespaces: _list, ...older } = INFO;
    const view = await namespace(older);
    expect(date()).toBeDisabled();
    expect(useInstead()).toBeDisabled();
    for (const row of [date(), useInstead()])
      expect(row.closest("div:has(> p)")?.parentElement).toHaveTextContent(NOT_SERVED);
    view.unmount();
    await collection(older);
    expect(date()).toBeDisabled();
    expect(useInstead()).toBeDisabled();
    expect(screen.getAllByText(NOT_SERVED)).toHaveLength(2);
    expect(posted()).toEqual([]);
  });

  // Fails when a field the server ignored passes as saved or loses its draft, or one it
  // applied keeps its draft.
  it("keep the draft of a field the server did not apply, with a warning in its words", async () => {
    await namespace();
    ignoring = ["archived_on"];
    fireEvent.change(date(), { target: { value: "2026-05-01" } });
    fireEvent.change(useInstead(), { target: { value: "wiki" } });
    await userEvent.click(save());
    await settle();
    expect(screen.getByRole("status")).toHaveTextContent(
      "Not applied by this server: Archived since. Try again after the upgrade.",
    );
    expect(date()).toHaveValue("2026-05-01");
    expect(useInstead()).toHaveValue("wiki");
    ignoring = [];
    await userEvent.click(save());
    await settle();
    expect(posted()[1]![1]).toMatchObject({ archived_on: "2026-05-01" });
    expect(posted()[1]![1]).not.toHaveProperty("preferred_namespaces");
  });

  // Fails when a save of the archive leaves the dialog's other controls able to save while
  // it is out: the namespace.register each sends would put back what the other changed.
  it("hold the dialog's lock while a save is out", async () => {
    await namespace();
    let release!: () => void;
    gate = new Promise((resolve) => (release = resolve));
    fireEvent.change(date(), { target: { value: "2026-05-01" } });
    await userEvent.click(save());
    const others = [
      screen.getByLabelText("Description"),
      screen.getByLabelText("Add people"),
      screen.getByRole("button", { name: "Delete namespace" }),
    ];
    for (const control of others) expect(control).toBeDisabled();
    release();
    await settle();
    expect(posted()).toHaveLength(1);
    for (const control of others) expect(control).toBeEnabled();
  });

  // Fails when Save changes can send while another of the dialog's saves is out: its
  // namespace.register would put back the description the other is storing.
  it("lock Save changes while another save of the dialog is out", async () => {
    await namespace();
    fireEvent.change(date(), { target: { value: "2026-05-01" } });
    let release!: () => void;
    gate = new Promise((resolve) => (release = resolve));
    fireEvent.change(screen.getByLabelText("Description"), { target: { value: "Plans" } });
    await userEvent.click(screen.getByRole("button", { name: "Save" }));
    expect(save()).toHaveAttribute("aria-disabled", "true");
    await userEvent.click(save());
    release();
    await settle();
    expect(posted().map(([, body]) => body["description"])).toEqual(["Plans"]);
    expect(save()).not.toHaveAttribute("aria-disabled");
    expect(date()).toHaveValue("2026-05-01");
  });

  // Fails when a save the server refused outright reads the settings again, or loses the
  // draft it did not store.
  it("keep the drafts of a save the server refused, and read nothing again", async () => {
    await namespace();
    absent = true;
    fireEvent.change(date(), { target: { value: "2026-05-01" } });
    fetchMock.mockClear();
    await userEvent.click(save());
    await settle();
    expect(screen.getAllByRole("alert").map((alert) => alert.textContent)).toContain("unknown operation.");
    expect(fetchMock.mock.calls.map(([path]) => path)).toEqual(["/v1/namespace.get", "/v1/namespace.register"]);
    expect(date()).toHaveValue("2026-05-01");
  });

  // Fails when a collection's archive goes anywhere but collection.settings_set, or an
  // older server without the op reads as a generic failure.
  it("save a collection's archive through collection.settings_set, and say when the server lacks it", async () => {
    await collection();
    fireEvent.change(date(), { target: { value: "2026-04-01" } });
    await userEvent.click(save());
    await settle();
    expect(posted()).toEqual([
      [
        "/v1/collection.settings_set",
        { consumer: "loom-ui", org: "dev", namespace: "col-plans", archived_on: "2026-04-01" },
      ],
    ]);
    expect(date()).toHaveValue("2026-04-01");
    absent = true;
    fireEvent.change(date(), { target: { value: "2026-06-01" } });
    await userEvent.click(save());
    await settle();
    expect(screen.getByRole("alert")).toHaveTextContent("This server does not serve collection settings yet.");
    expect(date()).toHaveValue("2026-06-01");
  });

  // Fails when a save says nothing when it succeeds, or a stored save whose settings cannot
  // be read again shows the values read before it, or says nothing.
  it("say a save succeeded, and keep what was typed when the settings cannot be read again", async () => {
    await collection();
    fireEvent.change(date(), { target: { value: "2026-04-01" } });
    await userEvent.click(save());
    await settle();
    expect(toast).toHaveBeenCalledWith("Settings saved", "ok");
    vi.mocked(toast).mockClear();
    unreadable = true;
    fireEvent.change(date(), { target: { value: "2026-05-01" } });
    await userEvent.click(save());
    await settle();
    expect(posted()[1]![1]).toMatchObject({ archived_on: "2026-05-01" });
    expect(screen.getByRole("status")).toHaveTextContent(
      "Saved; couldn't read the settings again: Loom couldn't read the namespace.",
    );
    expect(date()).toHaveValue("2026-05-01");
    expect(toast).not.toHaveBeenCalled();
  });

  // Fails when a caller below admin can change the archive.
  it("are locked for a viewer", async () => {
    useStore.setState(roleState("viewer"));
    await namespace();
    expect(date()).toBeDisabled();
    expect(useInstead()).toBeDisabled();
  });
});
