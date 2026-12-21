import { cleanup, render, screen, waitFor, within } from "../../test/rtl";
import userEvent from "@testing-library/user-event";
import { afterEach, describe, expect, it, vi } from "vitest";
import { ApiError } from "../../api";
import { curatorOpinionsRequest, type CuratorOpinionsRequest } from "../../api/curator";
import { toast } from "../../components/Toast";
import { axeViolations } from "../../test/axe";
import { opinionsGate, ProposalOpinionsRequest } from "./ProposalOpinionsRequest";

// The dialog of "Get opinions…": the plan it reads on open, what it says of the cost and
// the wait, what each refusal reads as, and that nothing is sent before "Ask the model".

vi.mock("../../components/Toast", () => ({ toast: vi.fn(), toastError: vi.fn(), ToastViewport: () => null }));
vi.mock("../../api/curator", async (importOriginal) => ({
  ...(await importOriginal<typeof import("../../api/curator")>()),
  curatorOpinionsRequest: vi.fn(),
}));

const SCOPE = { org: "acme", namespace: "team" };
const IDS = ["m1", "m2", "m3", "m4"];
const PLAN: CuratorOpinionsRequest = {
  dry_run: true,
  asked: [
    { memory_id: "m1", memory_key: "deploy/window" },
    { memory_id: "m2", memory_key: "deploy/rollback" },
    { memory_id: "m3", memory_key: "deploy/owner" },
  ],
  passed_over: [
    { memory_id: "m4", memory_key: "deploy/token", code: "sensitive", title: "Marked or read as sensitive" },
  ],
  estimate: { calls: 3, usd: 0.0042, priced: true },
  starts_within_s: 300,
  request_id: "",
  state: "",
};

afterEach(() => {
  cleanup();
  vi.resetAllMocks();
});

/** The dialog open on `IDS`, once its plan read answered or failed. */
async function open(onSent = vi.fn(), onClose = vi.fn()) {
  render(<ProposalOpinionsRequest ids={IDS} scope={SCOPE} onClose={onClose} onSent={onSent} />);
  const dialog = await screen.findByRole("dialog", { name: "Get opinions" });
  await waitFor(() => expect(within(dialog).queryByText("Reading the plan…")).toBeNull());
  return { dialog, onSent, onClose };
}

const refused = (status: number, detail: Record<string, unknown>) =>
  new ApiError({ status, code: status === 409 ? "PRECONDITION_FAILED" : "OVERLOADED", message: "refused", detail });

describe("The Get opinions dialog", () => {
  it("Get opinions shows the plan, the cost and the wait", async () => {
    // Fails when the dialog opens without the plan call, shows other rows than the server
    // answered, leaves out the cost, what is sent or the wait, or starts on the send button.
    vi.mocked(curatorOpinionsRequest).mockResolvedValue(PLAN);
    const { dialog } = await open();
    expect(curatorOpinionsRequest).toHaveBeenCalledTimes(1);
    expect(vi.mocked(curatorOpinionsRequest).mock.calls[0][0]).toEqual(SCOPE);
    expect(vi.mocked(curatorOpinionsRequest).mock.calls[0][1]).toMatchObject({ memoryIds: IDS, dryRun: true });
    const asked = within(dialog).getByRole("list", { name: "Proposals to ask about" });
    expect(
      within(asked)
        .getAllByRole("listitem")
        .map((li) => li.textContent),
    ).toEqual(["deploy/window", "deploy/rollback", "deploy/owner"]);
    const passed = within(dialog).getByRole("list", { name: "Proposals passed over" });
    expect(within(passed).getByRole("listitem")).toHaveTextContent("deploy/tokenMarked or read as sensitive");
    expect(dialog).toHaveTextContent("Estimated cost: $0.0042 for 3 calls");
    expect(dialog).toHaveTextContent(
      "The namespace's guide and each proposal's text, cut to 2,000 characters, go to the deployment's model provider.",
    );
    expect(dialog).toHaveTextContent(
      "Starts at the curator's next check, within 5 minutes; it cannot be withdrawn once sent.",
    );
    expect(within(dialog).getByRole("button", { name: "Cancel" })).toHaveFocus();
    expect(within(dialog).getByRole("button", { name: "Ask the model" })).not.toHaveAttribute("aria-disabled");
    expect(await axeViolations(dialog)).toEqual([]);
  });

  it("an unknown price says unknown", async () => {
    // Fails when a model with no listed price reads as free.
    vi.mocked(curatorOpinionsRequest).mockResolvedValue({ ...PLAN, estimate: { calls: 3, usd: null, priced: false } });
    const { dialog } = await open();
    expect(dialog).toHaveTextContent("Estimated cost: unknown, the model has no listed price");
    expect(dialog).not.toHaveTextContent("$");
  });

  it("Cancel sends nothing", async () => {
    // Fails when closing the plan files a request.
    vi.mocked(curatorOpinionsRequest).mockResolvedValue(PLAN);
    const { dialog, onSent, onClose } = await open();
    await userEvent.click(within(dialog).getByRole("button", { name: "Cancel" }));
    expect(onClose).toHaveBeenCalledTimes(1);
    expect(onSent).not.toHaveBeenCalled();
    expect(curatorOpinionsRequest).toHaveBeenCalledTimes(1);
  });

  it("Ask the model sends the rows the plan asks about and closes once the request is queued", async () => {
    // Fails when the request names a row the plan passed over, is sent as a plan, or leaves
    // the dialog open over a filed request.
    vi.mocked(curatorOpinionsRequest)
      .mockResolvedValueOnce(PLAN)
      .mockResolvedValueOnce({ ...PLAN, dry_run: false, request_id: "curq-1700000000", state: "queued" });
    const { dialog, onSent, onClose } = await open();
    await userEvent.click(within(dialog).getByRole("button", { name: "Ask the model" }));
    await waitFor(() => expect(onClose).toHaveBeenCalledTimes(1));
    expect(vi.mocked(curatorOpinionsRequest).mock.calls[1][1]).toMatchObject({
      memoryIds: ["m1", "m2", "m3"],
      dryRun: false,
    });
    expect(onSent).toHaveBeenCalledWith("curq-1700000000");
    expect(toast).toHaveBeenCalledWith("Asked the model about 3 proposals", "ok");
  });

  it("a request that files nothing reads the plan of every selected row again", async () => {
    // Fails when the dialog closes over a request that was not filed, or shows the plan of
    // the asked rows alone.
    const opined = PLAN.asked.map((p) => ({
      ...p,
      code: "has_opinion",
      title: "Has an opinion on this text and guide",
    }));
    const none = { ...PLAN, asked: [], estimate: { calls: 0, usd: 0, priced: true } };
    vi.mocked(curatorOpinionsRequest)
      .mockResolvedValueOnce(PLAN)
      .mockResolvedValueOnce({ ...none, dry_run: false, passed_over: opined, state: "nothing_to_ask" })
      .mockResolvedValueOnce({ ...none, passed_over: [...opined, ...PLAN.passed_over] });
    const { dialog, onSent, onClose } = await open();
    await userEvent.click(within(dialog).getByRole("button", { name: "Ask the model" }));
    await waitFor(() => expect(curatorOpinionsRequest).toHaveBeenCalledTimes(3));
    expect(vi.mocked(curatorOpinionsRequest).mock.calls[2][1]).toMatchObject({ memoryIds: IDS, dryRun: true });
    await waitFor(() =>
      expect(within(dialog).getByRole("button", { name: "Ask the model" })).toHaveAttribute("aria-disabled", "true"),
    );
    // Every selected row is listed, the one the first plan passed over among them.
    expect(
      within(within(dialog).getByRole("list", { name: "Proposals passed over" })).getAllByRole("listitem"),
    ).toHaveLength(4);
    expect(onSent).not.toHaveBeenCalled();
    expect(onClose).not.toHaveBeenCalled();
  });

  it("Ask the model is unavailable when every row was passed over", async () => {
    // Fails when a request that would ask about nothing can be sent.
    vi.mocked(curatorOpinionsRequest).mockResolvedValue({
      ...PLAN,
      asked: [],
      estimate: { calls: 0, usd: 0, priced: true },
    });
    const { dialog } = await open();
    const ask = within(dialog).getByRole("button", { name: "Ask the model" });
    expect(ask).toHaveAttribute("aria-disabled", "true");
    expect(ask).toHaveAccessibleDescription("Every selected proposal was passed over.");
    await userEvent.click(ask);
    expect(curatorOpinionsRequest).toHaveBeenCalledTimes(1);
  });

  it("an unmet gate shows its title and who changes it", async () => {
    // Fails when a refusal for a prerequisite reads as a fault, offers a request the server
    // refuses, or offers a Retry that cannot change it.
    vi.mocked(curatorOpinionsRequest).mockRejectedValue(
      refused(409, { gate: "model_on", title: "The org's model calls are switched on", changed_by: "org_admin" }),
    );
    const { dialog } = await open();
    expect(within(dialog).getByRole("alert")).toHaveTextContent(
      "Opinions need this first: The org's model calls are switched on. An org admin can change this.",
    );
    expect(within(dialog).queryByRole("button", { name: "Ask the model" })).toBeNull();
    expect(within(dialog).queryByRole("button", { name: "Retry" })).toBeNull();
    expect(await axeViolations(dialog)).toEqual([]);
  });

  it("reads from curator.status the first prerequisite of opinions that does not hold", () => {
    // Fails when a prerequisite only a draft or a repeated question needs gates opinions,
    // when a curator mode other than assist passes, when a prerequisite the answer could not
    // read gates opinions, or when an unread status gates anything.
    const entry = (code: string, needed_for: string, met: boolean) => ({
      code,
      title: `${code} holds`,
      needed_for,
      met,
      changed_by: "namespace_admin",
    });
    expect(opinionsGate(null)).toBeNull();
    expect(opinionsGate({ setup: undefined, mode: "assist" })).toBeNull();
    const drafts = entry("shared_documents", "drafts", false);
    const asked = entry("capture_on", "repeated_questions", false);
    expect(opinionsGate({ mode: "assist", setup: [entry("mode", "pass", true), drafts, asked] })).toBeNull();
    expect(
      opinionsGate({
        mode: "assist",
        setup: [entry("guide", "opinions", false), entry("provider", "opinions", false)],
      }),
    ).toBe("Opinions need this first: guide holds. A namespace admin can change this.");
    // The mode met in another mode than assist does not hold for opinions, nor does off.
    for (const mode of ["findings", "off"])
      expect(opinionsGate({ mode, setup: [entry("mode", "pass", mode !== "off")] })).toBe(
        "Opinions are asked for in assist mode. A namespace admin can change the namespace's curator mode.",
      );
    // A read that failed lists its prerequisite as not met and names it in `degraded`: the
    // dialog's plan decides, and the next prerequisite that does not hold gates.
    const unread = { mode: "assist", degraded: ["curator.status: prerequisite_unread (guide)"] };
    expect(opinionsGate({ ...unread, setup: [entry("guide", "opinions", false)] })).toBeNull();
    expect(
      opinionsGate({ ...unread, setup: [entry("guide", "opinions", false), entry("model_on", "opinions", false)] }),
    ).toBe("Opinions need this first: model_on holds. A namespace admin can change this.");
  });

  it("a namespace outside assist mode reads which mode opinions are asked for in", async () => {
    // Fails when a namespace whose curator mode is on, in another mode than assist, reads
    // that its curator mode is not on.
    vi.mocked(curatorOpinionsRequest).mockRejectedValue(
      refused(409, { gate: "mode", title: "The namespace's curator mode is on", changed_by: "namespace_admin" }),
    );
    const { dialog } = await open();
    expect(within(dialog).getByRole("alert")).toHaveTextContent(
      "Opinions are asked for in assist mode. A namespace admin can change the namespace's curator mode.",
    );
    expect(within(dialog).queryByRole("button", { name: "Ask the model" })).toBeNull();
    expect(within(dialog).queryByRole("button", { name: "Retry" })).toBeNull();
  });

  it("an open request says so", async () => {
    // Fails when a second request while one is open reads as a fault.
    vi.mocked(curatorOpinionsRequest).mockRejectedValue(
      refused(409, { request_id: "curq-1700000000", state: "running" }),
    );
    const { dialog } = await open();
    expect(within(dialog).getByRole("alert")).toHaveTextContent(
      "A request for opinions is already running in this namespace.",
    );
    expect(within(dialog).queryByRole("button", { name: "Ask the model" })).toBeNull();
  });

  it("a busy curator offers Retry, which reads the plan again", async () => {
    // Fails when a 503 from the namespace's lease ends the dialog with no way on.
    vi.mocked(curatorOpinionsRequest)
      .mockRejectedValueOnce(refused(503, { retry_after_s: 5 }))
      .mockResolvedValueOnce(PLAN);
    const { dialog } = await open();
    expect(within(dialog).getByRole("alert")).toHaveTextContent("The curator is busy in this namespace.");
    await userEvent.click(within(dialog).getByRole("button", { name: "Retry" }));
    await waitFor(() => expect(dialog).toHaveTextContent("Estimated cost: $0.0042 for 3 calls"));
    expect(curatorOpinionsRequest).toHaveBeenCalledTimes(2);
    expect(vi.mocked(curatorOpinionsRequest).mock.calls[1][1]).toMatchObject({ dryRun: true });
  });

  it("any other failure shows the error with Retry", async () => {
    // Fails when a failed plan read shows an empty plan.
    vi.mocked(curatorOpinionsRequest).mockRejectedValue(new ApiError({ status: 500, message: "boom" }));
    const { dialog } = await open();
    expect(within(dialog).getByRole("alert")).not.toBeEmptyDOMElement();
    expect(within(dialog).getByRole("button", { name: "Retry" })).toBeInTheDocument();
    expect(within(dialog).queryByRole("button", { name: "Ask the model" })).toBeNull();
  });

  it("a closed dialog reads no plan", () => {
    // Fails when the panel pays a plan call before anybody asks.
    render(<ProposalOpinionsRequest ids={null} scope={SCOPE} onClose={vi.fn()} />);
    expect(screen.queryByRole("dialog")).toBeNull();
    expect(curatorOpinionsRequest).not.toHaveBeenCalled();
  });
});
