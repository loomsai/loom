import { render, screen, waitFor, within } from "../test/rtl";
import userEvent from "@testing-library/user-event";
import { afterEach, describe, expect, it, vi } from "vitest";
import { setCodePrDecisions, type CodeRepoPrDecisions, type CodeRepoSetPrDecisionsResult } from "../api";
import { toast } from "../components/Toast";
import { ApiError } from "../lib/errors";
import { axeViolations, unlabeledControls } from "../test/axe";
import { RepoPrDecisions, type StoredSwitches } from "./RepoPrDecisions";

vi.mock("../api", async (importOriginal) => ({
  ...(await importOriginal<typeof import("../api")>()),
  setCodePrDecisions: vi.fn(),
}));
vi.mock("../components/Toast", async (importOriginal) => ({
  ...(await importOriginal<typeof import("../components/Toast")>()),
  toast: vi.fn(),
  toastError: vi.fn(),
}));

// The maintainers' group in a repository card's Settings: the offers switch, its effect
// sentence, and the Review line to the trunk's undecided decisions from merged PRs.

// The sentence the server sends for a GitHub repository (`server.code.domain.pr_decisions`).
const EFFECT =
  "Coding agents with the Loom plugin are offered a decisions block for PRs opened in acme/shop, " +
  "and loom pr decisions prints one; a person or agent applies it with gh. Off: agents get no " +
  "offer and loom pr decisions prints no block for acme/shop's PRs.";
const SWITCH = "Decisions blocks in PR descriptions";
const SET_AT = "2026-09-16T17:27:00.000Z";

function entry(over: Partial<CodeRepoPrDecisions> = {}): CodeRepoPrDecisions {
  return { namespace: "code-shop", offers: true, effects: { offers: EFFECT }, undecided: 0, set_at: "", ...over };
}

function answer(offers: boolean): CodeRepoSetPrDecisionsResult {
  return {
    org: "acme",
    namespace: "code-shop",
    offers,
    previous_offers: !offers,
    effects: { offers: EFFECT },
    set_at: SET_AT,
  };
}

function mount(over: Partial<CodeRepoPrDecisions> = {}, busy = false) {
  const view = (next: Partial<CodeRepoPrDecisions>) => (
    <RepoPrDecisions org="acme" repo="acme/shop" entry={entry(next)} busy={busy} onSaved={onSaved} />
  );
  // As the card does, the switches a save stored come back in `entry`.
  const onSaved = vi.fn((stored: StoredSwitches) => utils.rerender(view({ ...over, ...stored })));
  const utils = render(view(over));
  const rerender = (next: Partial<CodeRepoPrDecisions>) => utils.rerender(view(next));
  return {
    ...utils,
    onSaved,
    rerender,
    group: () => screen.getByRole("group", { name: "Decisions and pull requests" }),
  };
}

describe("RepoPrDecisions", () => {
  afterEach(() => {
    vi.mocked(setCodePrDecisions).mockReset();
    vi.mocked(toast).mockReset();
  });

  it("renders the offers switch with its effect sentence", async () => {
    const { group } = mount();
    const toggle = within(group()).getByRole("switch", { name: SWITCH });
    expect(toggle).toBeChecked();
    expect(toggle).toBeEnabled();
    expect(within(group()).getByText(EFFECT)).toBeInTheDocument();
    expect(unlabeledControls(group())).toEqual([]);
    expect(await axeViolations(group())).toEqual([]);
  });

  it("the switch is described by its effect sentence", () => {
    mount({ offers: false });
    const toggle = screen.getByRole("switch", { name: SWITCH });
    expect(toggle).not.toBeChecked();
    expect(toggle).toHaveAccessibleDescription(EFFECT);
  });

  it("review line links to the trunk's memories with stage and tag", () => {
    mount({ undecided: 3 });
    const link = screen.getByRole("link", { name: "Review" });
    const href = new URL(link.getAttribute("href") ?? "", "http://localhost");
    expect(href.pathname).toBe("/memories");
    expect(href.searchParams.get("namespace")).toBe("code-shop");
    expect(href.searchParams.get("stage")).toBe("proposed");
    expect(href.searchParams.get("tag")).toBe("source-kind:pr_description");
  });

  it("review line counts one and many", () => {
    const { rerender } = mount({ undecided: 1 });
    expect(screen.getByText(/1 undecided decision from merged PRs —/)).toBeInTheDocument();
    rerender({ undecided: 12 });
    expect(screen.getByText(/12 undecided decisions from merged PRs —/)).toBeInTheDocument();
    rerender({ undecided: 1234 });
    expect(screen.getByText(/1,234 undecided decisions from merged PRs —/)).toBeInTheDocument();
  });

  it("no review line at zero", () => {
    mount({ undecided: 0 });
    expect(screen.queryByText(/undecided/)).toBeNull();
    expect(screen.queryByRole("link", { name: "Review" })).toBeNull();
  });

  it("an unread count keeps the Review link", () => {
    mount({ undecided: null });
    expect(screen.getByText(/Couldn't count the undecided decisions from merged PRs —/)).toBeInTheDocument();
    expect(screen.getByRole("link", { name: "Review" })).toBeInTheDocument();
  });

  it("toast names decisions blocks", async () => {
    const user = userEvent.setup();
    vi.mocked(setCodePrDecisions).mockResolvedValue(answer(false));
    const { group, onSaved } = mount();
    await user.click(within(group()).getByRole("switch", { name: SWITCH }));
    await waitFor(() => expect(onSaved).toHaveBeenCalledExactlyOnceWith({ offers: false, set_at: SET_AT }));
    expect(setCodePrDecisions).toHaveBeenCalledExactlyOnceWith("acme", "code-shop", { offers: false });
    expect(toast).toHaveBeenCalledExactlyOnceWith("Decisions blocks are off for acme/shop", "ok");
    expect(within(group()).getByRole("switch", { name: SWITCH })).not.toBeChecked();
  });

  it("failure restores the switch", async () => {
    const user = userEvent.setup();
    const refusal = "Requires admin on code-shop";
    vi.mocked(setCodePrDecisions).mockRejectedValue(
      new ApiError({ status: 403, code: "AUTH_INSUFFICIENT", message: refusal }),
    );
    const { group, onSaved } = mount();
    await user.click(within(group()).getByRole("switch", { name: SWITCH }));
    expect(await within(group()).findByRole("alert")).toBeInTheDocument();
    expect(within(group()).getByRole("switch", { name: SWITCH })).toBeChecked();
    expect(within(group()).getByRole("switch", { name: SWITCH })).toBeEnabled();
    expect(onSaved).not.toHaveBeenCalled();
    expect(toast).not.toHaveBeenCalled();
  });

  it("the switch keeps the focus through a save", async () => {
    const user = userEvent.setup();
    let settle: (out: CodeRepoSetPrDecisionsResult) => void = () => {};
    vi.mocked(setCodePrDecisions).mockReturnValue(
      new Promise((resolve) => {
        settle = resolve;
      }),
    );
    const { group, onSaved } = mount();
    const toggle = within(group()).getByRole("switch", { name: SWITCH });
    toggle.focus();
    await user.keyboard(" ");
    // Saving: the switch is disabled and the group is busy.
    expect(toggle).toBeDisabled();
    expect(group()).toHaveAttribute("aria-busy", "true");
    settle(answer(false));
    await waitFor(() => expect(onSaved).toHaveBeenCalledOnce());
    await waitFor(() => expect(group()).not.toHaveAttribute("aria-busy"));
    expect(toggle).toHaveFocus();

    // The same after a rejected save: the restored switch keeps the focus.
    vi.mocked(setCodePrDecisions).mockRejectedValue(new ApiError({ status: 500, code: "INTERNAL" }));
    await user.keyboard(" ");
    expect(await within(group()).findByRole("alert")).toBeInTheDocument();
    expect(toggle).not.toBeChecked();
    expect(toggle).toHaveFocus();
  });

  it("a focus moved while the save runs stays where it is", async () => {
    const user = userEvent.setup();
    let settle: (out: CodeRepoSetPrDecisionsResult) => void = () => {};
    vi.mocked(setCodePrDecisions).mockReturnValue(
      new Promise((resolve) => {
        settle = resolve;
      }),
    );
    const { group, onSaved } = mount({ undecided: 2 });
    await user.click(within(group()).getByRole("switch", { name: SWITCH }));
    const review = screen.getByRole("link", { name: "Review" });
    review.focus();
    settle(answer(false));
    await waitFor(() => expect(onSaved).toHaveBeenCalledOnce());
    await waitFor(() => expect(group()).not.toHaveAttribute("aria-busy"));
    expect(review).toHaveFocus();
  });

  it("another write of the card disables the switch", () => {
    mount({}, true);
    expect(screen.getByRole("switch", { name: SWITCH })).toBeDisabled();
  });
});
