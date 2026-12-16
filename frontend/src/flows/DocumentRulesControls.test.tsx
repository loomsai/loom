/** The Agent drafts and protected-prefix controls: what a pick and an edit send, what they
 *  refuse before the server does, and who may use them. */
import { afterEach, describe, expect, it, vi } from "vitest";
import userEvent from "@testing-library/user-event";
import { act, cleanup, fireEvent, render, screen, within } from "../test/rtl";
import { axeViolations } from "../test/axe";
import { useStore } from "../lib/state";
import type { ProtectedPrefix, WhoAmI } from "../api";
import { AgentDraftsControl, PREFIXES_MAX, ProtectedPrefixesControl, rulesLockedReason } from "./DocumentRulesControls";

const WAIT = { timeout: 5000 };
const DRAFTS = "Agent drafts (documents)";
const PERSON: WhoAmI = { authenticated: true, subject: "dana", org: "o", is_service_account: false };
const AGENT: WhoAmI = { authenticated: true, subject: "ci-bot", org: "o", is_service_account: true };

afterEach(() => {
  cleanup();
  useStore.setState({ whoami: null });
});

const settle = () => act(async () => void (await new Promise((resolve) => setTimeout(resolve, 0))));

async function pick(label: string, option: string) {
  await userEvent.click(screen.getByLabelText(label));
  const options = (await screen.findAllByRole("dialog", undefined, WAIT)).at(-1) as HTMLElement;
  await userEvent.click(await within(options).findByText(option, undefined, WAIT));
  await settle();
}

describe("rulesLockedReason", () => {
  it("locks a token that is not a person's and a server without sign-in", () => {
    expect(rulesLockedReason(PERSON)).toBeNull();
    expect(rulesLockedReason(null)).toBeNull();
    expect(rulesLockedReason(AGENT)).toMatch(/Only a person/);
    expect(rulesLockedReason({ authenticated: false })).toMatch(/Sign-in is off/);
  });
});

describe("AgentDraftsControl", () => {
  it("says what Agent drafts changes before it saves, and Cancel saves nothing", async () => {
    useStore.setState({ whoami: PERSON });
    const save = vi.fn(async () => null);
    const { container } = render(
      <AgentDraftsControl stored="off" locked={false} lockedReason={null} save={save} idPrefix="t" />,
    );
    await pick(DRAFTS, "Agent drafts");
    const box = screen.getByTestId("agent-drafts-on");
    expect(box).toHaveTextContent("With Agent drafts on:");
    expect(await axeViolations(container)).toEqual([]);
    await userEvent.click(within(box).getByRole("button", { name: "Cancel" }));
    expect(save).not.toHaveBeenCalled();
    expect(screen.queryByTestId("agent-drafts-on")).toBeNull();
    await pick(DRAFTS, "Agent drafts");
    await act(async () => fireEvent.click(within(screen.getByTestId("agent-drafts-on")).getByText("Save")));
    expect(save).toHaveBeenCalledWith("agent_drafts");
  });

  it("turns drafts off at once and shows the server's refusal", async () => {
    useStore.setState({ whoami: PERSON });
    const save = vi.fn(async () => "Only a person can change a collection's document rules.");
    render(<AgentDraftsControl stored="agent_drafts" locked={false} lockedReason={null} save={save} idPrefix="t" />);
    await pick(DRAFTS, "Off");
    expect(save).toHaveBeenCalledWith("off");
    expect(screen.getByRole("alert")).toHaveTextContent("Only a person");
  });

  it("is disabled with the reason for an agent's token", async () => {
    useStore.setState({ whoami: AGENT });
    render(<AgentDraftsControl stored="off" locked={false} lockedReason={null} save={vi.fn()} idPrefix="t" />);
    expect(screen.getByLabelText(DRAFTS)).toBeDisabled();
    expect(screen.getByText(/Only a person changes document rules/)).toBeInTheDocument();
  });
});

describe("ProtectedPrefixesControl", () => {
  const stored: ProtectedPrefix[] = [
    { prefix: "rfc/", set_by: "human:dana", set_at: `${new Date().getFullYear()}-12-03T10:00:00Z` },
    { prefix: "", set_by: "human:lee", set_at: null },
  ];

  it("lists each prefix with its setter, removes one and adds one, sending each as one edit", async () => {
    useStore.setState({ whoami: PERSON });
    const save = vi.fn(async () => null);
    const { container } = render(
      <ProtectedPrefixesControl stored={stored} locked={false} lockedReason={null} save={save} idPrefix="t" />,
    );
    expect(screen.getByText("rfc/")).toBeInTheDocument();
    expect(screen.getByText(/^set by dana \(person\), (3 Dec|Dec 3)$/)).toBeInTheDocument();
    expect(screen.getByText("every document here")).toBeInTheDocument();
    // "" is stored: the shortcut that adds it is gone.
    expect(screen.queryByRole("button", { name: "Protect every document here" })).toBeNull();
    expect(await axeViolations(container)).toEqual([]);
    await act(async () => fireEvent.click(screen.getByRole("button", { name: "Remove rfc/" })));
    expect(save).toHaveBeenLastCalledWith({ remove: "rfc/" });
    fireEvent.change(screen.getByLabelText("Add a prefix"), { target: { value: "adr/" } });
    await act(async () => fireEvent.click(screen.getByRole("button", { name: "Add" })));
    expect(save).toHaveBeenLastCalledWith({ add: "adr/" });
  });

  it("refuses a prefix stored already and one past the limit before any call", () => {
    useStore.setState({ whoami: PERSON });
    const save = vi.fn(async () => null);
    const many = Array.from({ length: PREFIXES_MAX }, (_, i) => ({ prefix: `p${i}/`, set_by: "", set_at: null }));
    const { rerender } = render(
      <ProtectedPrefixesControl stored={stored} locked={false} lockedReason={null} save={save} idPrefix="t" />,
    );
    fireEvent.change(screen.getByLabelText("Add a prefix"), { target: { value: "rfc/" } });
    expect(screen.getByText("That prefix is protected already.")).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Add" })).toBeDisabled();
    rerender(<ProtectedPrefixesControl stored={many} locked={false} lockedReason={null} save={save} idPrefix="t" />);
    fireEvent.change(screen.getByLabelText("Add a prefix"), { target: { value: "x/" } });
    expect(screen.getByText(`At most ${PREFIXES_MAX} prefixes.`)).toBeInTheDocument();
    expect(save).not.toHaveBeenCalled();
  });

  it("offers Protect every document here, and nothing to a caller the dialog locks", async () => {
    useStore.setState({ whoami: PERSON });
    const save = vi.fn(async () => null);
    const { rerender } = render(
      <ProtectedPrefixesControl stored={[]} locked={false} lockedReason={null} save={save} idPrefix="t" />,
    );
    expect(screen.getByText("No protected prefixes.")).toBeInTheDocument();
    await act(async () => fireEvent.click(screen.getByRole("button", { name: "Protect every document here" })));
    expect(save).toHaveBeenCalledWith({ add: "" });
    rerender(
      <ProtectedPrefixesControl stored={stored} locked lockedReason="Needs admin on plans." save={save} idPrefix="t" />,
    );
    expect(screen.getByRole("button", { name: "Remove rfc/" })).toBeDisabled();
    expect(screen.getByLabelText("Add a prefix")).toBeDisabled();
  });
});
