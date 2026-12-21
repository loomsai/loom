import { render, screen, waitFor, within } from "../test/rtl";
import userEvent from "@testing-library/user-event";
import { afterEach, describe, expect, it, vi } from "vitest";
import { setCodePrDecisions, type CodeRepoPrDecisions, type CodeRepoSetPrDecisionsResult } from "../api";
import { confirmAction } from "../components/ConfirmDialog";
import { toast } from "../components/Toast";
import { ApiError } from "../lib/errors";
import { axeViolations, unlabeledControls } from "../test/axe";
import { RepoPrDecisions, type StoredSwitches } from "./RepoPrDecisions";

vi.mock("../api", async (importOriginal) => ({
  ...(await importOriginal<typeof import("../api")>()),
  setCodePrDecisions: vi.fn(),
}));
vi.mock("../components/ConfirmDialog", () => ({ confirmAction: vi.fn(async () => true) }));
vi.mock("../components/Toast", async (importOriginal) => ({
  ...(await importOriginal<typeof import("../components/Toast")>()),
  toast: vi.fn(),
  toastError: vi.fn(),
}));

// The maintainers' group in a repository card's Settings: the offers and read-back switches,
// their effect sentences, why read-back cannot take effect, and the Review line to the
// trunk's undecided decisions from merged PRs.

// The sentence the server sends for a GitHub repository (`server.code.domain.pr_decisions`).
const EFFECT =
  "Coding agents with the Loom plugin are offered a decisions block for PRs opened in acme/shop, " +
  "and loom pr decisions prints one; a person or agent applies it with gh. Off: agents get no " +
  "offer and loom pr decisions prints no block for acme/shop's PRs.";
const READ_BACK_EFFECT =
  "Reads the description of each PR merged from now on with the namespace's model (at most 200 PRs " +
  "a day; acme/shop has no daily cost cap) and writes the decisions it finds as undecided decisions " +
  "on acme/shop, citing the PR; coding agents are shown them before editing the PR's files, " +
  "labelled undecided until a maintainer decides them; deleting one stops it; nothing is written " +
  "to the forge.";
const NOT_READING = "Not reading: Loom reads no pull requests from git.example.com.";
const SWITCH = "Decisions blocks in PR descriptions";
const READ_BACK = "Read decisions from merged PR descriptions";
const NOT_SAVED =
  "Not applied by this server: Read decisions from merged PR descriptions. Try again after the upgrade.";
const SET_AT = "2026-09-16T17:27:00.000Z";

function entry(over: Partial<CodeRepoPrDecisions> = {}): CodeRepoPrDecisions {
  return {
    namespace: "code-shop",
    offers: true,
    read_back: false,
    read_back_since: "",
    effects: { offers: EFFECT, read_back: READ_BACK_EFFECT },
    inactive_because: [],
    inactive_lines: [],
    undecided: 0,
    set_at: "",
    ...over,
  };
}

function answer(offers: boolean, readBack = false): CodeRepoSetPrDecisionsResult {
  return {
    org: "acme",
    namespace: "code-shop",
    offers,
    previous_offers: !offers,
    read_back: readBack,
    previous_read_back: false,
    read_back_since: readBack ? SET_AT : "",
    effects: { offers: EFFECT, read_back: READ_BACK_EFFECT },
    inactive_because: [],
    inactive_lines: [],
    set_at: SET_AT,
  };
}

/** An answer of a server a release behind, which names `read_back` as ignored when sent. */
function olderAnswer(sentReadBack: boolean): CodeRepoSetPrDecisionsResult {
  return {
    org: "acme",
    namespace: "code-shop",
    offers: true,
    previous_offers: true,
    effects: { offers: EFFECT },
    set_at: SET_AT,
    ...(sentReadBack ? { ignored_args: ["read_back"] } : {}),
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
    vi.mocked(confirmAction).mockReset();
    vi.mocked(confirmAction).mockResolvedValue(true);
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
    expect(screen.queryByText(/undecided decisions? from merged PRs/)).toBeNull();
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
    await waitFor(() =>
      expect(onSaved).toHaveBeenCalledExactlyOnceWith({
        offers: false,
        read_back: false,
        read_back_since: "",
        set_at: SET_AT,
      }),
    );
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

  it("turning read-back on asks with its sentence", async () => {
    const user = userEvent.setup();
    vi.mocked(setCodePrDecisions).mockResolvedValue(answer(true, true));
    const { group, onSaved } = mount();
    const toggle = within(group()).getByRole("switch", { name: READ_BACK });
    expect(toggle).not.toBeChecked();
    await user.click(toggle);
    expect(confirmAction).toHaveBeenCalledExactlyOnceWith({
      title: `${READ_BACK}?`,
      message: READ_BACK_EFFECT,
      confirmLabel: "Turn on",
    });
    await waitFor(() =>
      expect(onSaved).toHaveBeenCalledExactlyOnceWith({
        offers: true,
        read_back: true,
        read_back_since: SET_AT,
        set_at: SET_AT,
      }),
    );
    expect(setCodePrDecisions).toHaveBeenCalledExactlyOnceWith("acme", "code-shop", { read_back: true });
    expect(toast).toHaveBeenCalledExactlyOnceWith(
      "Read-back is on for acme/shop: PRs merged from now on are read",
      "ok",
    );
    expect(within(group()).getByRole("switch", { name: READ_BACK })).toBeChecked();
  });

  it("the confirm names why it cannot take effect", async () => {
    const user = userEvent.setup();
    vi.mocked(setCodePrDecisions).mockResolvedValue(answer(true, true));
    const { group } = mount({ inactive_because: ["forge_unsupported"], inactive_lines: [NOT_READING] });
    // Off, the switch shows no line: they say why it would not take effect.
    expect(within(group()).queryByText(NOT_READING)).toBeNull();
    await user.click(within(group()).getByRole("switch", { name: READ_BACK }));
    expect(confirmAction).toHaveBeenCalledExactlyOnceWith(
      expect.objectContaining({ message: `${READ_BACK_EFFECT} ${NOT_READING}` }),
    );
  });

  it("cancel keeps it off", async () => {
    const user = userEvent.setup();
    vi.mocked(confirmAction).mockResolvedValue(false);
    const { group, onSaved } = mount();
    await user.click(within(group()).getByRole("switch", { name: READ_BACK }));
    await waitFor(() => expect(confirmAction).toHaveBeenCalledOnce());
    expect(setCodePrDecisions).not.toHaveBeenCalled();
    expect(onSaved).not.toHaveBeenCalled();
    expect(within(group()).getByRole("switch", { name: READ_BACK })).not.toBeChecked();
  });

  it("turning read-back off asks nothing", async () => {
    const user = userEvent.setup();
    vi.mocked(setCodePrDecisions).mockResolvedValue(answer(true, false));
    const { group } = mount({ read_back: true, read_back_since: SET_AT });
    await user.click(within(group()).getByRole("switch", { name: READ_BACK }));
    await waitFor(() => expect(toast).toHaveBeenCalledExactlyOnceWith("Read-back is off for acme/shop", "ok"));
    expect(confirmAction).not.toHaveBeenCalled();
    expect(setCodePrDecisions).toHaveBeenCalledExactlyOnceWith("acme", "code-shop", { read_back: false });
  });

  it("shows the not-reading lines when on", async () => {
    const { group } = mount({
      read_back: true,
      inactive_because: ["forge_unsupported"],
      inactive_lines: [NOT_READING],
    });
    expect(within(group()).getByText(NOT_READING)).toBeInTheDocument();
    expect(await axeViolations(group())).toEqual([]);
  });

  it("a read-back failure restores the switch", async () => {
    const user = userEvent.setup();
    vi.mocked(setCodePrDecisions).mockRejectedValue(
      new ApiError({ status: 403, code: "AUTH_INSUFFICIENT", message: "Requires admin on code-shop" }),
    );
    const { group, onSaved } = mount();
    await user.click(within(group()).getByRole("switch", { name: READ_BACK }));
    expect(await within(group()).findByRole("alert")).toBeInTheDocument();
    expect(within(group()).getByRole("switch", { name: READ_BACK })).not.toBeChecked();
    expect(within(group()).getByRole("switch", { name: READ_BACK })).toBeEnabled();
    expect(onSaved).not.toHaveBeenCalled();
    expect(toast).not.toHaveBeenCalled();
  });

  it("both switches are disabled while one saves", async () => {
    const user = userEvent.setup();
    let settle: (out: CodeRepoSetPrDecisionsResult) => void = () => {};
    vi.mocked(setCodePrDecisions).mockReturnValue(
      new Promise((resolve) => {
        settle = resolve;
      }),
    );
    const { group, onSaved } = mount();
    await user.click(within(group()).getByRole("switch", { name: SWITCH }));
    expect(within(group()).getByRole("switch", { name: SWITCH })).toBeDisabled();
    expect(within(group()).getByRole("switch", { name: READ_BACK })).toBeDisabled();
    settle(answer(false));
    await waitFor(() => expect(onSaved).toHaveBeenCalledOnce());
    await waitFor(() => expect(within(group()).getByRole("switch", { name: READ_BACK })).toBeEnabled());
  });

  it("an older replica's 422 for read-back alone shows the not-applied line", async () => {
    const user = userEvent.setup();
    vi.mocked(setCodePrDecisions).mockRejectedValue(
      new ApiError({ status: 422, code: "NOTHING_TO_SET", message: "Send offers." }),
    );
    const { group, onSaved } = mount();
    await user.click(within(group()).getByRole("switch", { name: READ_BACK }));
    expect(await within(group()).findByText(NOT_SAVED)).toBeInTheDocument();
    expect(within(group()).getByRole("switch", { name: READ_BACK })).not.toBeChecked();
    expect(onSaved).not.toHaveBeenCalled();
    expect(toast).not.toHaveBeenCalled();
  });

  it("an answer naming read_back in ignored_args shows the same line", async () => {
    const user = userEvent.setup();
    vi.mocked(setCodePrDecisions).mockResolvedValue(olderAnswer(true));
    const { group, onSaved } = mount();
    await user.click(within(group()).getByRole("switch", { name: READ_BACK }));
    expect(await within(group()).findByText(NOT_SAVED)).toBeInTheDocument();
    expect(within(group()).getByRole("switch", { name: READ_BACK })).not.toBeChecked();
    expect(onSaved).not.toHaveBeenCalled();
    expect(toast).not.toHaveBeenCalled();
  });

  it("an older replica's offers answer keeps the read-back fields the card holds", async () => {
    const user = userEvent.setup();
    vi.mocked(setCodePrDecisions).mockResolvedValue({ ...olderAnswer(false), offers: false });
    const since = "2026-09-16T17:00:00.000Z";
    const { group, onSaved } = mount({ read_back: true, read_back_since: since });
    await user.click(within(group()).getByRole("switch", { name: SWITCH }));
    await waitFor(() =>
      expect(onSaved).toHaveBeenCalledExactlyOnceWith({
        offers: false,
        read_back: true,
        read_back_since: since,
        set_at: SET_AT,
      }),
    );
    expect(within(group()).getByRole("switch", { name: READ_BACK })).toBeChecked();
  });

  it("an older replica's offers answer to a card without read-back stores no read-back fields", async () => {
    const user = userEvent.setup();
    vi.mocked(setCodePrDecisions).mockResolvedValue({ ...olderAnswer(false), offers: false });
    const { read_back: _off, read_back_since: _since, ...older } = entry();
    const onSaved = vi.fn();
    render(<RepoPrDecisions org="acme" repo="acme/shop" entry={older} busy={false} onSaved={onSaved} />);
    await user.click(screen.getByRole("switch", { name: SWITCH }));
    await waitFor(() => expect(onSaved).toHaveBeenCalledExactlyOnceWith({ offers: false, set_at: SET_AT }));
  });

  it("a listing without the read-back fields shows no read-back switch", () => {
    const { read_back: _off, read_back_since: _since, ...older } = entry();
    render(<RepoPrDecisions org="acme" repo="acme/shop" entry={older} busy={false} onSaved={vi.fn()} />);
    expect(screen.getByRole("switch", { name: SWITCH })).toBeInTheDocument();
    expect(screen.queryByRole("switch", { name: READ_BACK })).toBeNull();
  });

  it("the read-back switch keeps the focus and is described by its sentence and the Not reading lines", async () => {
    const user = userEvent.setup();
    vi.mocked(setCodePrDecisions).mockResolvedValue(answer(true, false));
    const { group, onSaved } = mount({
      read_back: true,
      read_back_since: SET_AT,
      inactive_because: ["forge_unsupported"],
      inactive_lines: [NOT_READING],
    });
    const toggle = within(group()).getByRole("switch", { name: READ_BACK });
    expect(toggle).toHaveAccessibleDescription(`${READ_BACK_EFFECT} ${NOT_READING}`);
    toggle.focus();
    await user.keyboard(" ");
    await waitFor(() => expect(onSaved).toHaveBeenCalledOnce());
    await waitFor(() => expect(group()).not.toHaveAttribute("aria-busy"));
    expect(toggle).toHaveFocus();
    expect(toggle).not.toBeChecked();
    expect(toggle).toHaveAccessibleDescription(READ_BACK_EFFECT);
  });
});
