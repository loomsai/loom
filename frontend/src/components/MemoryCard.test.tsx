import { act, cleanup, render, screen } from "../test/rtl";
import userEvent from "@testing-library/user-event";
import { afterEach, describe, expect, it, vi } from "vitest";
import type { MemoryListEntry } from "../api";
import { axeViolations } from "../test/axe";
import { MemoryCard, valuePairs } from "./MemoryCard";

const getMemory = vi.hoisted(() => vi.fn());
vi.mock("../api", async (orig) => ({ ...(await orig<typeof import("../api")>()), getMemory }));

const entry: MemoryListEntry = {
  memory_key: "prefs/coffee",
  memory_type: "semantic",
  confidence: 1,
  version: 1,
  created_at: "2026-09-19T00:00:00Z",
  expires_at: null,
  pinned: true,
  tags: ["coffee", "morning"],
  agent: "bot",
};
const identity = { org: "acme", namespace: "team", agent: "loom-ui" };

describe("MemoryCard", () => {
  afterEach(() => {
    cleanup();
    getMemory.mockReset();
  });

  it("opens on the card and filters on a tag, with no control inside another", async () => {
    const onSelect = vi.fn();
    const onTagClick = vi.fn();
    const { container } = render(
      <MemoryCard
        identity={identity}
        entry={entry}
        onSelect={onSelect}
        onTagClick={onTagClick}
        active={false}
        value="oat milk"
      />,
    );
    await userEvent.click(screen.getByRole("button", { name: "Filter by tag coffee" }));
    expect(onTagClick).toHaveBeenCalledWith("coffee");
    expect(onSelect).not.toHaveBeenCalled();

    const open = screen.getByRole("button", { name: /prefs\/coffee/ });
    expect(open.querySelector("button")).toBeNull();
    open.focus();
    await userEvent.keyboard("{Enter}");
    expect(onSelect).toHaveBeenCalledWith(entry);
    expect(await axeViolations(container)).toEqual([]);
  });

  // The open button is named by the key alone; the agent, the time and the value describe it.
  it("is named by its key and described by its state, writer, time and value", () => {
    render(<MemoryCard identity={identity} entry={entry} onSelect={() => {}} active={false} value="oat milk" />);
    const open = screen.getByRole("button", { name: "prefs/coffee" });
    expect(open).toHaveAccessibleDescription(/pinned.*bot.*UTC.*oat milk/);
    expect(open).not.toHaveAccessibleDescription(/prefs\/coffee/);
  });

  // A card that opens nothing stays a focusable button, so the list's arrow keys reach it and
  // a screen reader hears why; its click and Enter select nothing.
  it("opens nothing when it is read-only, and says why", async () => {
    const onSelect = vi.fn();
    const why = "Preview only: this passage has no memory of its own to open.";
    const { container } = render(
      <MemoryCard
        identity={identity}
        entry={entry}
        onSelect={onSelect}
        readOnly={why}
        active={false}
        value="oat milk"
      />,
    );
    const open = screen.getByRole("button", { name: "prefs/coffee" });
    expect(open).toHaveAttribute("aria-disabled", "true");
    expect(open).not.toBeDisabled();
    expect(open).toHaveAccessibleDescription(/oat milk.*Preview only: this passage has no memory of its own to open\./);
    expect(screen.getByText(why)).toBeVisible();
    await userEvent.click(open);
    open.focus();
    await userEvent.keyboard("{Enter}");
    expect(onSelect).not.toHaveBeenCalled();
    expect(await axeViolations(container)).toEqual([]);
  });

  // A row that opens in place has no chevron, and its time is the list
  // time ("3d ago", "Sep 20") with the UTC time behind it, not a clock time without a day.
  it("shows the list time and no chevron", () => {
    vi.useFakeTimers({ now: Date.parse("2026-09-28T15:00:00Z"), toFake: ["Date"] });
    try {
      const { container } = render(
        <MemoryCard identity={identity} entry={entry} onSelect={() => {}} active={false} value="oat milk" />,
      );
      const time = container.querySelector("time");
      expect(time).toHaveTextContent("Sep 19");
      expect(time).toHaveAttribute("dateTime", "2026-09-19T00:00:00.000Z");
      // The pinned star is the row's one icon.
      expect(screen.getByRole("button", { name: /prefs\/coffee/ }).querySelectorAll("svg")).toHaveLength(1);
    } finally {
      vi.useRealTimers();
    }
  });

  // A JSON value reads as one code line of `k: v` pairs.
  it("draws a JSON value as its key: value pairs", () => {
    const value = JSON.stringify({ steps: ["drain", "re-point", "replay"], owner: "oncall", sla_minutes: 30 });
    render(<MemoryCard identity={identity} entry={entry} onSelect={() => {}} active={false} value={value} />);
    const line = screen.getByText("steps: drain, re-point, replay · owner: oncall · sla_minutes: 30");
    expect(line.tagName).toBe("CODE");
    expect(screen.queryByText(/"steps"/)).toBeNull();
  });

  it("puts the row's aside after the meta, outside the open button", () => {
    render(
      <MemoryCard
        identity={identity}
        entry={entry}
        onSelect={() => {}}
        active={false}
        value="oat milk"
        aside={<button type="button">Why this result</button>}
      />,
    );
    const open = screen.getByRole("button", { name: /prefs\/coffee/ });
    expect(open).not.toContainElement(screen.getByRole("button", { name: "Why this result" }));
  });

  it("reads a missing preview under the row's user and session", async () => {
    const row = { ...entry, user_id: "u1", session_id: "s1" };
    getMemory.mockResolvedValueOnce({ ...row, found: true, value: "oat milk" });
    render(<MemoryCard identity={identity} entry={row} onSelect={vi.fn()} active={false} />);
    await screen.findByText("oat milk");
    expect(getMemory.mock.calls[0]?.[0]).toEqual({ ...identity, agent: "bot", user_id: "u1", session_id: "s1" });
  });

  it("leaves the preview empty when the lookup returns another session's row", async () => {
    const row = { ...entry, user_id: "u1", session_id: "s1" };
    getMemory.mockResolvedValueOnce({ ...row, found: true, session_id: "s2", value: "other session" });
    await act(async () => {
      render(<MemoryCard identity={identity} entry={row} onSelect={vi.fn()} active={false} />);
    });
    expect(getMemory).toHaveBeenCalledTimes(1);
    expect(screen.queryByText("other session")).toBeNull();
  });

  it("says a high row is sensitive and leaves its read to the inspector", () => {
    render(
      <MemoryCard
        identity={identity}
        entry={{ ...entry, sensitivity: "high", value_truncated: true }}
        onSelect={vi.fn()}
        active={false}
      />,
    );
    expect(screen.getByText("Sensitive: open it to read")).toBeTruthy();
    expect(getMemory).not.toHaveBeenCalled();
  });
});

describe("MemoryCard stage", () => {
  afterEach(() => cleanup());

  // An assistant-only preference from a coding session: undecided by the server's stage,
  // with no decision:proposed tag at all.
  const idea: MemoryListEntry = {
    ...entry,
    memory_key: "ci/caching",
    memory_type: "preference",
    pinned: false,
    tags: ["source:claude-code", "source_role:assistant"],
    stage: "undecided",
  };
  const card = (e: MemoryListEntry, onStageClick?: () => void) => (
    <MemoryCard
      identity={identity}
      entry={e}
      onSelect={() => {}}
      onStageClick={onStageClick}
      active={false}
      value="x"
    />
  );

  it("undecided badge from stage: the badge, its words and a chip that says how to decide it", async () => {
    const onStageClick = vi.fn();
    const { container } = render(card(idea, onStageClick));
    expect(screen.getByText("Undecided")).toBeInTheDocument();
    const open = screen.getByRole("button", { name: "ci/caching" });
    expect(open).toHaveAccessibleDescription(/undecided: put forward in a session, never decided/);
    // The badge sits in the open button; the control is the chip beside it.
    const chip = screen.getByRole("button", { name: "Filter by Undecided" });
    expect(open).not.toContainElement(chip);
    chip.focus();
    await screen.findByRole("tooltip");
    expect(chip).toHaveAccessibleDescription(/pin it/);
    expect(chip).toHaveAccessibleDescription(/edit it/);
    await userEvent.click(chip);
    expect(onStageClick).toHaveBeenCalledTimes(1);
    expect(container.querySelector("[title]")).toBeNull();
    expect(await axeViolations(container)).toEqual([]);
  });

  it("no badge on a pinned proposed row: a pin decided it", () => {
    render(card({ ...idea, pinned: true, tags: [...idea.tags, "decision:proposed"], stage: "decided" }, vi.fn()));
    expect(screen.queryByText("Undecided")).toBeNull();
    expect(screen.queryByRole("button", { name: "Filter by Undecided" })).toBeNull();
    expect(screen.queryByText(/proposed/)).toBeNull();
  });

  it("shows no badge from a server a release behind, which sends no stage", () => {
    const { stage: _, ...older } = idea;
    render(card(older, vi.fn()));
    expect(screen.queryByText("Undecided")).toBeNull();
    expect(screen.queryByRole("button", { name: "Filter by Undecided" })).toBeNull();
  });
});

// A refuted or set-aside row is labelled in the list, a search's hits included: a person
// browsing never reads it as current.
describe("MemoryCard kind label", () => {
  afterEach(() => cleanup());
  const card = (e: MemoryListEntry) => (
    <MemoryCard identity={identity} entry={e} onSelect={() => {}} active={false} value="x" />
  );
  const refuted = {
    kind: "hypothesis",
    status: "refuted",
    status_by: "exp:latency-run",
    status_on: "2026-12-14",
  } as const;
  const hypothesis: MemoryListEntry = {
    ...entry,
    memory_key: "hyp:ledger-latency",
    memory_type: "hypothesis",
    kind_state: refuted,
  };

  it("a refuted hit shows its label in the list", async () => {
    const { container } = render(card(hypothesis));
    expect(screen.getByText("refuted by exp:latency-run, 14 Dec")).toBeVisible();
    expect(screen.getByRole("button", { name: "hyp:ledger-latency" })).toHaveAccessibleDescription(
      /\(refuted by exp:latency-run, 14 Dec\)/,
    );
    expect(await axeViolations(container)).toEqual([]);
    cleanup();
    render(
      card({
        ...hypothesis,
        memory_type: "decision",
        kind_state: {
          kind: "decision",
          status: "decided",
          status_by: "",
          status_on: "",
          set_aside: { reason: "constraint", note: "infra budget cut", on: "2026-12-15" },
        },
      }),
    );
    expect(screen.getByText('set aside: a constraint, "infra budget cut", 15 Dec')).toBeVisible();
  });

  it("no badge for a plain fact or a decision not set aside", () => {
    const { container } = render(card(entry));
    const meta = () => container.querySelector("[data-memory-open] > span") as HTMLElement;
    const plain = meta().textContent;
    cleanup();
    // The server serves no kind state for a decision that is not set aside, nor for a
    // hypothesis from a replica a release behind.
    const { container: decision } = render(card({ ...entry, memory_type: "decision" }));
    expect(decision.querySelector("[data-memory-open] > span")?.textContent).toBe(plain);
    cleanup();
    render(card({ ...hypothesis, kind_state: { ...refuted, status: "supported" } }));
    expect(screen.queryByText(/refuted|set aside/)).toBeNull();
  });
});

// One badge per ref: what the repository's file holds of the memory, said on the card and
// in the open button's description (the tooltip opens on hover only, inside the button).
describe("MemoryCard instruction-file badges", () => {
  afterEach(() => cleanup());
  const ref = {
    repo: "repo:0123456789",
    repo_name: "acme/app",
    path: "AGENTS.md",
    commit: "0123456789abcdef0123456789abcdef01234567",
    state: "present" as const,
    current: true,
  };
  const card = (refs: MemoryListEntry["instruction_refs"]) =>
    render(
      <MemoryCard
        identity={identity}
        entry={{ ...entry, instruction_refs: refs }}
        onSelect={() => {}}
        active={false}
        value="oat milk"
      />,
    );
  const open = () => screen.getByRole("button", { name: "prefs/coffee" });

  it("says the file and repository of a line at the current wording, a kept line too", () => {
    const { container } = card([ref, { ...ref, repo: "repo:9876543210", repo_name: "acme/web", state: "kept" }]);
    expect(screen.getByText("In AGENTS.md · acme/app")).toBeInTheDocument();
    expect(screen.getByText("In AGENTS.md · acme/web")).toBeInTheDocument();
    expect(open()).toHaveAccessibleDescription(/In AGENTS\.md · acme\/app \(commit 0123456789ab\)/);
    expect(container.textContent).not.toContain("0123456789abcdef");
  });

  it("says a line at an older wording is still served, and a declined rewrite", () => {
    card([{ ...ref, current: false, rewrite_declined: true }]);
    expect(screen.getByText("AGENTS.md has an older wording · acme/app")).toBeInTheDocument();
    expect(open()).toHaveAccessibleDescription(
      /Loom serves this memory there until the line is updated; a rewrite was declined in review · commit 0123456789ab/,
    );
  });

  it("says a declined line, and names no commit for a ref without one", () => {
    card([{ ...ref, state: "declined", current: false, commit: "" }]);
    expect(screen.getByText("Declined in review · acme/app")).toBeInTheDocument();
    expect(open()).not.toHaveAccessibleDescription(/commit/);
  });

  it("cuts a long path to 40 characters from its end, and names a repository it has no name for", () => {
    const path = ".claude/rules/backend/services/payments/ledger/AGENTS.md";
    card([{ ...ref, path, repo_name: "" }]);
    const shown = `…${path.slice(-39)}`;
    expect(shown).toHaveLength(40);
    expect(screen.getByText(`In ${shown} · a repository`)).toBeInTheDocument();
  });

  it("shows no badge for a memory without refs", () => {
    card(undefined);
    expect(screen.queryByText(/ · /)).toBeNull();
  });
});

describe("valuePairs", () => {
  it("reads an object or a JSON object string, and nothing else", () => {
    expect(valuePairs({ a: 1, b: [1, 2], c: { d: true }, e: null })).toBe('a: 1 · b: 1, 2 · c: {"d":true} · e: null');
    expect(valuePairs('{"owner":"oncall"}')).toBe("owner: oncall");
    expect(valuePairs("plain text")).toBeNull();
    expect(valuePairs('{"cut": "off')).toBeNull();
    expect(valuePairs("[1,2]")).toBeNull();
    expect(valuePairs({})).toBeNull();
  });
});

describe("MemoryCard scope", () => {
  afterEach(() => cleanup());

  const card = (over: Partial<MemoryListEntry>) => (
    <MemoryCard identity={identity} entry={{ ...entry, ...over }} onSelect={() => {}} active={false} value="x" />
  );

  it.each([
    [{ tags: ["scope:session"], fact_scope: "session" as const }, "session only"],
    [
      { tags: ["scope:branch", "branch:feat/x"], fact_scope: "branch" as const, fact_branch: "feat/x" },
      "branch feat/x only",
    ],
    [{ tags: ["scope:person"], fact_scope: "person" as const, fact_scope_label: "(applies to you)" }, "applies to you"],
    [
      { tags: ["scope:person"], fact_scope: "person" as const, fact_scope_label: "(applies to dana)" },
      "applies to dana",
    ],
    // The list marks a session that idled or a branch that merged.
    [{ tags: ["scope:session"], fact_scope: "session" as const, fact_scope_ended: true }, "session ended"],
    [
      {
        tags: ["scope:branch", "branch:feat/x"],
        fact_scope: "branch" as const,
        fact_branch: "feat/x",
        fact_scope_ended: true,
      },
      "branch feat/x merged",
    ],
    // A server a release behind sends no scope fields: the card reads the tags.
    [{ tags: ["scope:branch", "branch:feat/y"] }, "branch feat/y only"],
    [{ tags: ["scope:person"] }, "applies to one person"],
  ])("badges a scoped row (%o) and says it in the description", async (over, badge) => {
    const { container } = render(card(over));
    expect(screen.getByText(badge)).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "prefs/coffee" })).toHaveAccessibleDescription(new RegExp(badge));
    expect(await axeViolations(container)).toEqual([]);
  });

  it("shows no scope badge on a row that applies everywhere", () => {
    render(card({}));
    expect(screen.queryByText(/ only$|^applies to/)).toBeNull();
  });
});
