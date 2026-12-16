import { cleanup, render, screen, within } from "../test/rtl";
import userEvent from "@testing-library/user-event";
import { afterEach, describe, expect, it } from "vitest";
import type { DefinitionDisputeDetail, OtherClaim, SearchHit } from "../api";
import { axeViolations } from "../test/axe";
import { DisputeChip, SuggestedUse } from "./DisputeChip";
import { GuidanceLabel } from "./GuidanceLabel";

// A definition hit whose guidance carries the other definitions of its name: the label
// shows the state as a badge and, where it lists its reasons, the other definitions behind
// a toggle, each as data with its own writer, and the way to the Review queue.

const other = (over: Partial<OtherClaim> = {}): OtherClaim => ({
  memory_key: "definition/active-user-finance",
  memory_id: "m-2",
  content_sha256: "b".repeat(64),
  actor: "human:dana@example.com",
  term: "Active User",
  applies_to: {},
  body: "Signed in during the last 90 days.",
  ...over,
});

const detail = (over: Partial<DefinitionDisputeDetail> = {}): DefinitionDisputeDetail => ({
  state: "suspected",
  names: ["active user", "au"],
  applies_to: {},
  others: [other()],
  incomplete: false,
  ...over,
});

const hit = (dispute: DefinitionDisputeDetail | null, state = "unresolved"): SearchHit => ({
  memory_key: "definition/active-user",
  memory_type: "definition",
  content_excerpt: "Signed in during the last 30 days.",
  distance: 0.2,
  similarity: 0.8,
  rank_score: 0.7,
  confidence: 0.9,
  use_guidance: {
    next_step: state === "unresolved" ? "clarify_dispute" : "validate_lead",
    reasons: ["dispute_unresolved"],
    dispute: state,
    definition_dispute: dispute,
  },
});

const toggle = () => screen.getByRole("button", { name: /^Other definitions/ });
const open = async () => {
  await userEvent.click(toggle());
  return screen.getByRole("list");
};

describe("GuidanceLabel", () => {
  afterEach(() => {
    cleanup();
    history.replaceState(null, "", "/");
  });

  it("shows Disputed and the other claim with its writer", async () => {
    render(<GuidanceLabel hit={hit(detail())} />);
    expect(screen.getByText("Disputed")).toBeInTheDocument();
    expect(toggle()).toHaveTextContent("Other definitions (1)");
    expect(toggle()).toHaveAttribute("aria-expanded", "false");
    const [item] = within(await open()).getAllByRole("listitem");
    expect(item).toHaveTextContent("definition/active-user-finance");
    expect(item).toHaveTextContent("human:dana@example.com");
    expect(item).toHaveTextContent("Applies to: not declared");
    expect(item).toHaveTextContent("Signed in during the last 90 days.");
    expect(screen.getByText("This definition applies to: not declared")).toBeVisible();
    expect(screen.getByText("None is preferred: show both, or ask which applies.")).toBeVisible();
    expect(
      screen.queryByText("This list may not be complete: a definition or part of its text is left out."),
    ).toBeNull();
  });

  it("shows Alternatives with both scopes and no Disputed word", async () => {
    const scoped = detail({
      state: "alternatives",
      applies_to: { team: "Growth", period: "2026" },
      others: [
        other({
          applies_to: { team: "Finance", product: "billing", effective_from: "2025-01-01", effective_to: "2025-12-31" },
        }),
      ],
    });
    const { container } = render(<GuidanceLabel hit={hit(scoped, "none")} />);
    expect(screen.getByText("Alternatives")).toBeInTheDocument();
    const [item] = within(await open()).getAllByRole("listitem");
    // A key this build does not know (`period`) is not shown.
    expect(screen.getByText("This definition applies to: team Growth")).toBeVisible();
    expect(item).toHaveTextContent("Applies to: team Finance · product billing · from 2025-01-01 · to 2025-12-31");
    expect(screen.getByText("These apply to different teams, products or periods.")).toBeVisible();
    expect(container.textContent?.toLowerCase()).not.toContain("disputed");
  });

  it("shows Disagreement confirmed for a confirmed state", async () => {
    render(<GuidanceLabel hit={hit(detail({ state: "confirmed" }))} />);
    expect(screen.getByText("Disagreement confirmed")).toBeInTheDocument();
    await open();
    expect(screen.getByText("None is preferred: show both, or ask which applies.")).toBeVisible();
  });

  it("shows Both apply for an allowed pair", async () => {
    const { container } = render(<GuidanceLabel hit={hit(detail({ state: "allowed" }), "none")} />);
    expect(screen.getByText("Both apply")).toBeInTheDocument();
    await open();
    expect(screen.getByText("An admin recorded that both apply.")).toBeVisible();
    expect(container.textContent?.toLowerCase()).not.toContain("disputed");
  });

  it("shows no chip for unknown", () => {
    // The label's reason already says the dispute was not read.
    render(<GuidanceLabel hit={hit(detail(), "unknown")} />);
    expect(screen.getByText(/Suggested use: validate lead/)).toBeInTheDocument();
    expect(screen.queryByText("Disputed")).toBeNull();
    expect(screen.queryByRole("button")).toBeNull();
    cleanup();
    const { container } = render(<DisputeChip hit={hit(detail(), "unknown")} />);
    expect(container).toBeEmptyDOMElement();
    cleanup();
    render(<DisputeChip hit={hit(detail())} />);
    expect(screen.getByText("Disputed")).toBeInTheDocument();
  });

  it("shows no chip for a definition no other claim shares", () => {
    render(<GuidanceLabel hit={hit(null, "none")} />);
    expect(screen.queryByText("Disputed")).toBeNull();
    expect(screen.queryByRole("button")).toBeNull();
    cleanup();
    // An object with no other definition and nothing left out says nothing either.
    render(<GuidanceLabel hit={hit(detail({ others: [] }))} />);
    expect(screen.queryByText("Disputed")).toBeNull();
    expect(screen.queryByRole("button")).toBeNull();
  });

  it("reads a state it does not know as Disputed only when the dispute is unresolved", async () => {
    render(<GuidanceLabel hit={hit(detail({ state: "escalated" }))} />);
    expect(screen.getByText("Disputed")).toBeInTheDocument();
    await open();
    expect(screen.getByText("None is preferred: show both, or ask which applies.")).toBeVisible();
    cleanup();
    render(<GuidanceLabel hit={hit(detail({ state: "escalated" }), "none")} />);
    expect(screen.queryByText("Disputed")).toBeNull();
    expect(screen.queryByRole("button")).toBeNull();
  });

  it("the other definitions open and close by keyboard", async () => {
    render(<GuidanceLabel hit={hit(detail())} />);
    const panel = document.getElementById(toggle().getAttribute("aria-controls") ?? "");
    expect(panel).not.toBeNull();
    expect(panel).not.toBeVisible();
    await userEvent.tab();
    expect(toggle()).toHaveFocus();
    await userEvent.keyboard("{Enter}");
    expect(toggle()).toHaveAttribute("aria-expanded", "true");
    expect(panel).toBeVisible();
    await userEvent.keyboard(" ");
    expect(toggle()).toHaveAttribute("aria-expanded", "false");
    expect(panel).not.toBeVisible();
    expect(toggle()).toHaveFocus();
  });

  it("says the list may not be complete when the object is incomplete", async () => {
    render(<GuidanceLabel hit={hit(detail({ incomplete: true }))} />);
    await open();
    expect(
      screen.getByText("This list may not be complete: a definition or part of its text is left out."),
    ).toBeVisible();
    // `incomplete` is also set when only a listed text was cut or withheld, so the line
    // never says that more definitions exist.
    expect(screen.queryByText(/more definitions/i)).toBeNull();
    cleanup();
    // Nothing listed and something left out: the chip and the note, with no item.
    render(<GuidanceLabel hit={hit(detail({ others: [], incomplete: true }))} />);
    expect(screen.getByText("Disputed")).toBeInTheDocument();
    expect(toggle()).toHaveTextContent("Other definitions (0)");
  });

  it("a claim without text says its text is not shown", async () => {
    render(<GuidanceLabel hit={hit(detail({ others: [other({ body: null })] }))} />);
    const [item] = within(await open()).getAllByRole("listitem");
    expect(item).toHaveTextContent("Its text is not shown.");
  });

  it("renders markup in a claim's text as text", async () => {
    const markup = '<img src=x onerror="alert(1)"><b>bold</b>';
    const claims = [other({ body: markup, memory_key: "definition/<i>k</i>", actor: "human:<u>dana</u>" })];
    const { container } = render(<GuidanceLabel hit={hit(detail({ others: claims, names: ["<s>n</s>"] }))} />);
    const [item] = within(await open()).getAllByRole("listitem");
    expect(item).toHaveTextContent(markup);
    expect(item).toHaveTextContent("definition/<i>k</i>");
    expect(container.querySelector("img, b, i, u, s")).toBeNull();
  });

  it("the suggested use alone renders the chip and no control", () => {
    render(<SuggestedUse hit={hit(detail())} />);
    expect(screen.getByText(/Suggested use: clarify dispute/)).toBeInTheDocument();
    expect(screen.getByText("Disputed")).toBeInTheDocument();
    expect(screen.queryByRole("button")).toBeNull();
    expect(screen.queryByRole("link")).toBeNull();
    expect(screen.queryByText("Signed in during the last 90 days.")).toBeNull();
  });

  it("links to the Definitions tab with the first name as term", async () => {
    render(<GuidanceLabel hit={hit(detail())} />);
    await open();
    const link = screen.getByRole("link", { name: "Open in the Review queue" });
    expect(link).toHaveAttribute("href", "/admin/review_queue?tab=definitions&term=active+user");
    await userEvent.click(link);
    expect(location.pathname + location.search).toBe("/admin/review_queue?tab=definitions&term=active+user");
  });

  it("has no axe violation", async () => {
    const { container } = render(<GuidanceLabel hit={hit(detail({ incomplete: true }))} />);
    expect(await axeViolations(container)).toEqual([]);
    await open();
    expect(await axeViolations(container)).toEqual([]);
    cleanup();
    const bare = render(<SuggestedUse hit={hit(detail())} />);
    expect(await axeViolations(bare.container)).toEqual([]);
  });
});

describe("an out-of-date hit", () => {
  afterEach(cleanup);

  /** A hit the PR it calls unfinished made out of date, with another reason beside it. */
  const outOfDate = (over: Partial<SearchHit> = {}): SearchHit => ({
    memory_key: "release/freeze",
    memory_type: "semantic",
    content_excerpt: "Hold releases until #4127 lands.",
    distance: 0.2,
    similarity: 0.8,
    rank_score: 0.7,
    confidence: 0.9,
    use_guidance: { next_step: "recheck_source", reasons: ["event_recheck_needed", "review_pending"] },
    event: { ref: "#4127", kind: "pr", state: "merged", at: "2026-12-09 14:30:00" },
    ...over,
  });

  it("words the event in place of its bare reason", () => {
    // Fails when the reason reads "event recheck needed" with no PR, issue or day.
    render(<GuidanceLabel hit={outOfDate()} />);
    expect(
      screen.getByText("Suggested use: recheck source · Out of date: PR #4127 merged 2026-12-09"),
    ).toBeInTheDocument();
    expect(screen.getByText("review pending")).toBeInTheDocument();
    expect(screen.queryByText(/event recheck needed/)).toBeNull();
  });

  it("the suggested use alone, as the header search shows it, names the event", () => {
    render(
      <SuggestedUse
        hit={outOfDate({
          event: {
            ref: "#4090",
            kind: "issue",
            state: "closed",
            state_reason: "not_planned",
            at: "2026-12-08T09:00:00Z",
          },
        })}
      />,
    );
    expect(
      screen.getByText("Suggested use: recheck source · Out of date: issue #4090 closed as not planned 2026-12-08"),
    ).toBeInTheDocument();
  });

  it("a hit with no event, from a server a release behind, keeps the reason as served", () => {
    render(<GuidanceLabel hit={outOfDate({ event: undefined })} />);
    expect(screen.getByText("Suggested use: recheck source")).toBeInTheDocument();
    expect(screen.getByText("event recheck needed, review pending")).toBeInTheDocument();
  });
});
