import { cleanup, render, screen, waitFor } from "../test/rtl";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { axeViolations } from "../test/axe";
import * as api from "../api/knowledgeSources";
import type { KnowledgeSourceDetail } from "../lib/knowledgeSources";
import { RateBudgetDialog } from "./RateBudgetDialog";

vi.mock("../api/knowledgeSources", () => ({
  inspectKnowledgeSource: vi.fn(),
  updateKnowledgeSource: vi.fn(),
}));

const where = { org: "acme", namespace: "docs" };
const inspected = (rate_budget: KnowledgeSourceDetail["rate_budget"]) =>
  ({ name: "chat", kind: "slack", rate_budget }) as unknown as KnowledgeSourceDetail;

function open(onSaved = vi.fn(), onOpenChange = vi.fn()) {
  render(<RateBudgetDialog open {...where} name="chat" onSaved={onSaved} onOpenChange={onOpenChange} />);
  return { onSaved, onOpenChange };
}

beforeEach(() => {
  vi.resetAllMocks();
  vi.mocked(api.updateKnowledgeSource).mockResolvedValue({} as never);
});
afterEach(cleanup);

describe("RateBudgetDialog", () => {
  it("saves the declared rate with the stored per-class rates kept", async () => {
    const user = userEvent.setup();
    vi.mocked(api.inspectKnowledgeSource).mockResolvedValue(
      inspected({ declared_rps: 1, burst: null, classes: { "users.info": 2 } }),
    );
    const { onSaved, onOpenChange } = open();
    const field = await screen.findByLabelText("Declared rate (requests a second)");
    expect(field).toHaveValue(1);
    expect(screen.getByText(/Rates per method class stay as stored: users.info 2/)).toBeInTheDocument();
    expect(await axeViolations(document.body)).toEqual([]);
    await user.clear(field);
    await user.type(field, "0.5");
    await user.click(screen.getByRole("button", { name: "Save" }));
    expect(api.updateKnowledgeSource).toHaveBeenCalledWith(where, "chat", {
      rate_budget: { declared_rps: 0.5, classes: { "users.info": 2 } },
    });
    await waitFor(() => expect(onSaved).toHaveBeenCalled());
    expect(onOpenChange).toHaveBeenCalledWith(false);
  });

  it("clears the rate when both fields are emptied", async () => {
    const user = userEvent.setup();
    vi.mocked(api.inspectKnowledgeSource).mockResolvedValue(inspected({ declared_rps: 2, burst: 4, classes: {} }));
    open();
    await user.clear(await screen.findByLabelText("Declared rate (requests a second)"));
    await user.clear(screen.getByLabelText("Burst"));
    await user.click(screen.getByRole("button", { name: "Save" }));
    expect(api.updateKnowledgeSource).toHaveBeenCalledWith(where, "chat", { rate_budget: {} });
  });

  it("refuses a rate the server does not take before any call", async () => {
    const user = userEvent.setup();
    vi.mocked(api.inspectKnowledgeSource).mockResolvedValue(
      inspected({ declared_rps: null, burst: null, classes: {} }),
    );
    open();
    await user.type(await screen.findByLabelText("Declared rate (requests a second)"), "0.001");
    expect(await screen.findByText("A rate of at least 0.01 and at most 10,000.")).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Save" })).toBeDisabled();
  });

  it("refuses a burst with no rate to shape, and takes it beside per-class rates", async () => {
    const user = userEvent.setup();
    vi.mocked(api.inspectKnowledgeSource).mockResolvedValue(
      inspected({ declared_rps: null, burst: null, classes: {} }),
    );
    open();
    await user.type(await screen.findByLabelText("Burst"), "4");
    expect(await screen.findByText("A burst goes with a declared rate.")).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Save" })).toBeDisabled();
    cleanup();
    vi.mocked(api.inspectKnowledgeSource).mockResolvedValue(
      inspected({ declared_rps: null, burst: null, classes: { "users.info": 2 } }),
    );
    open();
    await user.type(await screen.findByLabelText("Burst"), "4");
    await user.click(screen.getByRole("button", { name: "Save" }));
    expect(api.updateKnowledgeSource).toHaveBeenCalledWith(where, "chat", {
      rate_budget: { burst: 4, classes: { "users.info": 2 } },
    });
  });

  // Fails when a burst past 100 seconds at the lowest rate it shapes, per-class rates
  // among them, can be saved.
  it("refuses a burst past 100 seconds at the lowest rate it shapes", async () => {
    const user = userEvent.setup();
    vi.mocked(api.inspectKnowledgeSource).mockResolvedValue(
      inspected({ declared_rps: 1, burst: null, classes: { "users.info": 0.02 } }),
    );
    open();
    await user.type(await screen.findByLabelText("Burst"), "3");
    expect(
      await screen.findByText("At most 2 at this rate, so a later change of the rate waits 100 seconds at most."),
    ).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Save" })).toBeDisabled();
    await user.clear(screen.getByLabelText("Burst"));
    await user.type(screen.getByLabelText("Burst"), "2");
    await user.click(screen.getByRole("button", { name: "Save" }));
    expect(api.updateKnowledgeSource).toHaveBeenCalledWith(where, "chat", {
      rate_budget: { declared_rps: 1, burst: 2, classes: { "users.info": 0.02 } },
    });
  });

  it("says a server that answers no rate_budget takes none, and offers no field", async () => {
    vi.mocked(api.inspectKnowledgeSource).mockResolvedValue(inspected(undefined));
    open();
    expect(await screen.findByText("This server does not take a declared rate for this source.")).toBeInTheDocument();
    expect(screen.queryByLabelText("Declared rate (requests a second)")).toBeNull();
    expect(screen.getByRole("button", { name: "Save" })).toBeDisabled();
  });
});
