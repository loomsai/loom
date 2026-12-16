import { cleanup, fireEvent, render, screen, waitFor } from "../../test/rtl";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import type { Transfer } from "../../api/instance";
import { useStore } from "../../lib/state";

const api = vi.hoisted(() => ({
  listTransfers: vi.fn(),
  getTransfer: vi.fn(),
  exportOrgs: vi.fn(),
  importBundle: vi.fn(),
  deleteTransfer: vi.fn(),
  uploadBundle: vi.fn(),
  downloadBundle: vi.fn(),
}));
vi.mock("../../api/instance", async (orig) => ({ ...(await orig<typeof import("../../api/instance")>()), ...api }));
// The confirm dialog renders in the app shell, not here: every confirmation says yes.
vi.mock("../../components/ConfirmDialog", () => ({ confirmAction: vi.fn().mockResolvedValue(true) }));
vi.mock("../../components/Toast", async (orig) => ({
  ...(await orig<typeof import("../../components/Toast")>()),
  toastError: vi.fn(),
}));
vi.mock("../../lib/download", () => ({ saveBlob: vi.fn() }));

import { toastError } from "../../components/Toast";
import { saveBlob } from "../../lib/download";
import { ApiError } from "../../lib/errors";
import { Transfers } from "./Transfers";

const transfer = (over: Partial<Transfer>): Transfer => ({
  id: "t1",
  kind: "export",
  status: "ready",
  requested_by: "human:root@example.com",
  orgs: ["acme"],
  namespaces: [],
  bundle_id: "",
  map_yaml: "",
  apply: false,
  expect_plan: "",
  parts: 2,
  size: 5_000_000,
  sha256: "ab",
  result: {},
  error: "",
  attempts: 1,
  created_at: "2026-01-02T03:04:05Z",
  updated_at: "2026-01-02T03:04:05Z",
  expires_at: "2026-01-05T03:04:05Z",
  ...over,
});

const PLANNED = transfer({
  id: "t2",
  kind: "import",
  status: "done",
  bundle_id: "t1",
  map_yaml: "orgs: {acme: acme-eu}",
  result: { plan: ["  namespace acme/n → create acme-eu/n", "plan d1"], digest: "d1" },
});

beforeEach(() => {
  // A list leaves out maps and results; the details read the transfer whole.
  api.listTransfers.mockResolvedValue([{ ...PLANNED, map_yaml: "", result: {} }, transfer({})]);
  api.getTransfer.mockImplementation(async (id: string) => (id === PLANNED.id ? PLANNED : transfer({})));
  api.exportOrgs.mockResolvedValue(transfer({ status: "queued" }));
  api.importBundle.mockResolvedValue(transfer({ kind: "import", status: "queued" }));
  useStore.setState({ whoami: { authenticated: true, roles: ["platform_admin"] } as never });
});
afterEach(() => {
  cleanup();
  vi.clearAllMocks();
});

describe("Transfers", () => {
  it("is a platform admin's alone", () => {
    useStore.setState({ whoami: { authenticated: true, roles: ["org_admin"] } as never });
    render(<Transfers />);
    expect(screen.getByText("Platform admins only")).toBeInTheDocument();
    expect(api.listTransfers).not.toHaveBeenCalled();
  });

  it("exports the orgs and namespaces named, split on commas alone", async () => {
    render(<Transfers />);
    fireEvent.click(await screen.findByRole("button", { name: "Export orgs" }));
    fireEvent.change(screen.getByLabelText("Orgs (comma separated)"), { target: { value: "acme corp, beta," } });
    fireEvent.change(screen.getByLabelText(/Only these namespaces/), { target: { value: " shop floor " } });
    fireEvent.click(screen.getByRole("button", { name: "Export" }));
    await waitFor(() => expect(api.exportOrgs).toHaveBeenCalledWith(["acme corp", "beta"], ["shop floor"]));
  });

  it("plans an import of a stored bundle with its map", async () => {
    render(<Transfers />);
    await userEvent.click(await screen.findByRole("button", { name: "Actions for export t1" }));
    await userEvent.click(await screen.findByRole("menuitem", { name: "Import" }));
    fireEvent.change(screen.getByLabelText(/Map file/), { target: { value: "orgs: {acme: b}" } });
    fireEvent.click(screen.getByRole("button", { name: "Plan import" }));
    await waitFor(() => expect(api.importBundle).toHaveBeenCalledWith("t1", "orgs: {acme: b}"));
  });

  it("offers a stored bundle's download and import, and neither for an import", async () => {
    const bundle = new Blob(["tar"]);
    api.downloadBundle.mockResolvedValue(bundle);
    render(<Transfers />);
    const menu = async (name: string) => {
      await userEvent.click(await screen.findByRole("button", { name }));
      return (await screen.findAllByRole("menuitem")).map((i) => i.textContent);
    };
    expect(await menu("Actions for export t1")).toEqual(["Details", "Download", "Import", "Delete"]);
    await userEvent.click(screen.getByRole("menuitem", { name: "Download" }));
    await waitFor(() => expect(saveBlob).toHaveBeenCalledWith(bundle, "loom-bundle-acme.tar"));
    expect(api.downloadBundle).toHaveBeenCalledWith(expect.objectContaining({ id: "t1" }), expect.any(Function));
    expect(await menu("Actions for import t2")).toEqual(["Details", "Delete"]);
  });

  it("offers a running transfer's delete, which a live run refuses and a run cut off ends", async () => {
    api.listTransfers.mockResolvedValue([transfer({ status: "running" })]);
    const live = new ApiError({
      status: 409,
      code: "PRECONDITION_FAILED",
      detail: { message: "transfer t1 is running: delete it once it ends" },
    });
    api.deleteTransfer.mockRejectedValueOnce(live).mockResolvedValueOnce(transfer({ status: "deleted" }));
    render(<Transfers />);
    const remove = async () => {
      await userEvent.click(await screen.findByRole("button", { name: "Actions for export t1" }));
      const items = (await screen.findAllByRole("menuitem")).map((i) => i.textContent);
      expect(items).toEqual(["Details", "Delete"]);
      await userEvent.click(screen.getByRole("menuitem", { name: "Delete" }));
    };
    await remove(); // the run is live: refused, and the toast says why
    await waitFor(() => expect(toastError).toHaveBeenCalledWith("Delete failed", live));
    await remove(); // the run was cut off: deleted
    await waitFor(() => expect(api.deleteTransfer).toHaveBeenCalledTimes(2));
    expect(api.deleteTransfer).toHaveBeenNthCalledWith(2, "t1");
    expect(toastError).toHaveBeenCalledTimes(1);
  });

  it.each([
    [{ status: "running" }, null],
    [{ status: "failed" }, null],
    [{ status: "ready" }, "the stored bundle expires"],
    [{ kind: "upload", status: "receiving" }, "the stored bundle expires"],
    [{ status: "expired" }, "the bundle expired"],
  ] as const)("names an expiry only for a bundle that is stored: %o", async (over, said) => {
    const t = transfer(over as Partial<Transfer>);
    api.listTransfers.mockResolvedValue([t]);
    api.getTransfer.mockResolvedValue(t);
    render(<Transfers />);
    await userEvent.click(await screen.findByRole("button", { name: `Actions for ${t.kind} t1` }));
    await userEvent.click(await screen.findByRole("menuitem", { name: "Details" }));
    const line = await screen.findByText(/Requested by/);
    if (said) expect(line).toHaveTextContent(said);
    else expect(line).not.toHaveTextContent("expire");
  });

  it("shows an import's plan and applies the plan reviewed", async () => {
    render(<Transfers />);
    await userEvent.click(await screen.findByRole("button", { name: "Actions for import t2" }));
    await userEvent.click(await screen.findByRole("menuitem", { name: "Details" }));
    expect(await screen.findByText(/create acme-eu\/n/)).toBeInTheDocument();
    expect(api.getTransfer).toHaveBeenCalledWith("t2", expect.anything());
    fireEvent.click(screen.getByRole("button", { name: "Apply this plan" }));
    await waitFor(() => expect(api.importBundle).toHaveBeenCalledWith("t1", "orgs: {acme: acme-eu}", "d1"));
  });
});
