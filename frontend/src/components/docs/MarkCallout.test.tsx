import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import type { MyNamespaceEntry } from "../../api";
import type { MarkOut, PartOut } from "../../api/knowledge";
import { confirmSections } from "../../api/livingDocs";
import { decisionKindWords, forgetDecisionVersions, rememberDecisionVersion } from "../../lib/decisionParts";
import { ApiError } from "../../lib/errors";
import { needsRole, resetNamespaceRoleCache } from "../../lib/namespaceRole";
import { useWriterReason } from "../../lib/callReason";
import { useStore } from "../../lib/state";
import { axeViolations } from "../../test/axe";
import { cleanup, render, screen, within } from "../../test/rtl";
import {
  CANNOT_CHECK_DECISIONS,
  D2_SCENARIO,
  D_KEY,
  D_SCENARIO,
  decisionMark,
  decisionPart,
  hiddenPart,
  mark,
  part,
} from "./fixtures";
import { changeLink, commitLine, MarkCallout } from "./MarkCallout";

vi.mock("../../api/livingDocs", async (importOriginal) => ({
  ...(await importOriginal<typeof import("../../api/livingDocs")>()),
  confirmSections: vi.fn(),
}));
vi.mock("../Toast", async (importOriginal) => ({
  ...(await importOriginal<typeof import("../Toast")>()),
  toast: vi.fn(),
}));

const TARGET = { org: "acme", namespace: "team", sourceUri: "loom://docs/setup.md", revision: 3 };

// The callout as a page mounts it: the write reason from the caller's role on the namespace.
function Callout({ m, onConfirmed = () => {} }: { m: MarkOut; onConfirmed?: () => void }) {
  const writeReason = useWriterReason()("team");
  return (
    <MarkCallout
      mark={m}
      id="c-1"
      target={TARGET}
      owner={{ kind: "loom" }}
      writeReason={writeReason}
      onReplace={() => {}}
      onConfirmed={onConfirmed}
      onReload={() => {}}
    />
  );
}

const viewer = () =>
  useStore.setState({
    whoami: { authenticated: true, subject: "v", org: "acme", roles: ["VIEWER"], namespaces: ["team"] },
    myNamespaces: [{ namespace: "team", role: "viewer", visibility: "private" } as MyNamespaceEntry],
  });

describe("MarkCallout", () => {
  beforeEach(() => {
    resetNamespaceRoleCache();
    useStore.setState({
      identity: { org: "acme", namespace: "team", agent: "loom-ui" },
      whoami: null,
      myNamespaces: null,
    });
  });
  afterEach(() => {
    cleanup();
    vi.clearAllMocks();
  });

  it("names the section, the server's note, the anchors and the commits, with no axe violation", async () => {
    const { container } = render(<Callout m={mark()} />);
    const region = screen.getByRole("region", { name: "Setup > Config" });
    expect(within(region).getByText("Possibly stale")).toBeInTheDocument();
    expect(region).toHaveTextContent("parse_config changed in src/config.py; fix the text in docs/setup.md.");
    expect(region).toHaveTextContent("parse_config (Frontmatter)");
    expect(region).toHaveTextContent("Commit 0123456789ab by dana");
    expect(await axeViolations(container)).toEqual([]);
  });

  it("offers Still accurate when one open part changed, and its dialog lists every open part", async () => {
    const m = mark({
      parts: [
        part(),
        part({ key: "sym:old", declared: "old_loader", state: "missing", change_kind: "" }),
        part({ key: "sym:done", declared: "closed_one", closed: { at: "x", how: "confirmed", by: "", by_kind: "" } }),
      ],
    });
    render(<Callout m={m} />);
    expect(screen.queryByRole("button", { name: "Ignore the missing anchors" })).toBeNull();
    await userEvent.click(screen.getByRole("button", { name: "Still accurate" }));
    const dialog = await screen.findByRole("dialog", { name: "Still accurate" });
    expect(dialog).toHaveTextContent("This confirms every open part of the mark:");
    const listed = within(dialog)
      .getAllByRole("listitem")
      .map((li) => li.textContent);
    expect(listed).toEqual(["parse_config · Changed · body change", "old_loader · Missing"]);
  });

  it("offers Ignore the missing anchors only when every open part is missing or unresolved", async () => {
    const m = mark({
      parts: [
        part({ state: "missing", change_kind: "" }),
        part({ key: "sym:x", declared: "x_fn", declared_in: "", state: "unresolved", change_kind: "" }),
      ],
    });
    render(<Callout m={m} />);
    expect(screen.queryByRole("button", { name: "Still accurate" })).toBeNull();
    // Each missing anchor is named with where to update it.
    expect(screen.getAllByRole("button", { name: "Update or remove the anchor" })).toHaveLength(2);
    expect(screen.getByText("covers: parse_config")).toBeInTheDocument();
    await userEvent.click(screen.getByRole("button", { name: "Ignore the missing anchors" }));
    const dialog = await screen.findByRole("dialog", { name: "Ignore the missing anchors" });
    expect(dialog).toHaveTextContent(
      "Loom stops marking this section for these anchors until their declaration changes:",
    );
    expect(within(dialog).getByText("x_fn")).toBeInTheDocument();
  });

  it("gives a known viewer the controls with the writer role they need", async () => {
    viewer();
    render(<Callout m={mark()} />);
    const reason = needsRole("writer", "team", null);
    const still = await screen.findByRole("button", { name: "Still accurate" });
    await vi.waitFor(() => expect(still).toHaveAttribute("aria-disabled", "true"));
    expect(still).toHaveAccessibleDescription(reason);
    const replace = screen.getByRole("button", { name: "Replace…" });
    expect(replace).toHaveAttribute("aria-disabled", "true");
    expect(replace).toHaveAccessibleDescription(reason);
    await userEvent.click(still);
    expect(screen.queryByRole("dialog")).toBeNull();
  });

  it("keeps the controls enabled for a caller whose role is not known", () => {
    render(<Callout m={mark()} />);
    expect(screen.getByRole("button", { name: "Still accurate" })).not.toHaveAttribute("aria-disabled");
    expect(screen.getByRole("button", { name: "Replace…" })).not.toHaveAttribute("aria-disabled");
  });

  it("shows the server's note on who can check a change the caller cannot read, in place of Still accurate", () => {
    const note = "The change is in acme/api, which you cannot read. An admin of code-acme-api can check it.";
    render(<Callout m={mark({ change_readable: false, cannot_check_note: note })} />);
    expect(screen.queryByRole("button", { name: "Still accurate" })).toBeNull();
    expect(screen.getByText(note)).toBeInTheDocument();
    expect(screen.queryByText(/^Commit /)).toBeNull();
  });

  it("confirms at the commit read, with the note and the revision read", async () => {
    vi.mocked(confirmSections).mockResolvedValue({ outcome: "updated", confirm_results: [] });
    const onConfirmed = vi.fn();
    render(<Callout m={mark()} onConfirmed={onConfirmed} />);
    await userEvent.click(screen.getByRole("button", { name: "Still accurate" }));
    const dialog = await screen.findByRole("dialog");
    await userEvent.type(within(dialog).getByLabelText("Why it still holds (required)"), "Only a rename");
    await userEvent.click(within(dialog).getByRole("button", { name: "Still accurate" }));
    expect(confirmSections).toHaveBeenCalledWith(TARGET, TARGET.sourceUri, {
      confirm: [{ section: "Setup > Config", seen_commit: mark().latest_commit }],
      note: "Only a rename",
      expected_revision: 3,
    });
    expect(onConfirmed).toHaveBeenCalled();
  });

  it("offers Review the draft first when an open draft clears the section, and only then", async () => {
    const draft = (clears: string[]) => ({
      draft_id: "d-1",
      author: "process:ci-bot",
      author_kind: "agent" as const,
      age_s: 60,
      clears_marks: clears,
    });
    const onReviewDraft = vi.fn();
    const props = {
      mark: mark(),
      id: "c-1",
      target: TARGET,
      owner: { kind: "loom" as const },
      writeReason: null,
      onReplace: () => {},
      onConfirmed: () => {},
      onReload: () => {},
      onReviewDraft,
    };
    const { rerender } = render(<MarkCallout {...props} openDrafts={[draft(["Setup > Other"])]} />);
    expect(screen.queryByRole("button", { name: "Review the draft" })).toBeNull();
    rerender(<MarkCallout {...props} openDrafts={[draft(["Setup > Config"])]} />);
    const buttons = within(screen.getByRole("region", { name: "Setup > Config" })).getAllByRole("button");
    expect(buttons[0]).toHaveAccessibleName("Review the draft");
    await userEvent.click(buttons[0]);
    expect(onReviewDraft).toHaveBeenCalledWith("d-1");
  });
});

describe("MarkCallout on a decision mark", () => {
  const DOC = { org: "acme", namespace: "team-arch", sourceUri: "specs/upload.md", revision: 7 };
  const keyOf = (n: number) => `decision:${String(n).padStart(16, "0")}`;
  const fourParts = () => [1, 2, 3, 4].map((n) => decisionPart({ key: keyOf(n), scenario: `Decision number ${n}` }));

  function decisionCallout(m: MarkOut, over: { onReload?: () => void; onRetry?: () => void } = {}) {
    const props = {
      id: "c-d",
      target: DOC,
      owner: { kind: "loom" as const },
      writeReason: null,
      onConfirmed: () => {},
      onReload: over.onReload ?? (() => {}),
      onRetry: over.onRetry,
    };
    const view = render(<MarkCallout mark={m} {...props} />);
    return { ...view, again: (next: MarkOut) => view.rerender(<MarkCallout mark={next} {...props} />) };
  }
  const region = () => screen.getByRole("region", { name: "Whole document" });
  const params = (link: HTMLElement) => new URL(link.getAttribute("href") ?? "", "http://x").searchParams;

  beforeEach(() => {
    resetNamespaceRoleCache();
    useStore.setState({ identity: { org: "acme", namespace: "team-arch", agent: "loom-ui" }, whoami: null });
  });
  afterEach(() => {
    cleanup();
    vi.clearAllMocks();
    forgetDecisionVersions();
  });

  it("decision mark shows two parts, Show all and one Still accurate", async () => {
    const { container } = decisionCallout(decisionMark(fourParts()));
    const links = () => within(region()).getAllByRole("link", { name: /^Open decision: / });
    expect(links()).toHaveLength(2);
    expect(region()).toHaveTextContent("Decision number 1 · superseded by");
    expect(region()).not.toHaveTextContent("Decision number 3");
    expect(region()).toHaveTextContent("+2 more");
    const showAll = within(region()).getByRole("button", { name: "Show all" });
    expect(showAll).toHaveAttribute("aria-expanded", "false");
    expect(showAll).toHaveAttribute("aria-controls", "c-d-decisions");
    expect(params(links()[0]).get("namespace")).toBe("code-shop");
    expect(params(links()[0]).get("memory")).toBe(keyOf(1));
    expect(links()[0].getAttribute("href")).toMatch(/^\/memories\?namespace=code-shop&memory=decision/);
    expect(await axeViolations(container)).toEqual([]);
    await userEvent.click(showAll);
    expect(links()).toHaveLength(4);
    expect(region()).toHaveTextContent("Decision number 4 · superseded by");
    expect(within(region()).queryByRole("button", { name: "Show all" })).toBeNull();
    expect(document.activeElement).toBe(links()[2]);
    expect(links()[2]).toHaveAccessibleName("Open decision: Decision number 3");
    expect(within(region()).getAllByRole("button", { name: "Still accurate" })).toHaveLength(1);
  });

  it("an unreadable part gets a count line and no kind", () => {
    const note = `Decision revised: "${D_SCENARIO}" (code-shop/${D_KEY}) was revised on 2026-12-14.`;
    decisionCallout(decisionMark([decisionPart({ change_kind: "revised" }), hiddenPart(1)], { note }));
    const r = region();
    expect(within(r).getAllByRole("listitem")).toHaveLength(1);
    expect(within(r).getAllByRole("listitem")[0]).toHaveTextContent(`${D_SCENARIO} · revised`);
    expect(within(r).getAllByRole("link")).toHaveLength(1);
    expect(r).toHaveTextContent(`1 decision you can't read changed. ${CANNOT_CHECK_DECISIONS}`);
    expect(r.textContent).not.toMatch(/superseded|withdrawn|expired/);
    expect(within(r).getByRole("button", { name: "Still accurate" })).not.toHaveAttribute("aria-disabled");
  });

  it("kind words match the dialog's", async () => {
    const kinds: Partial<PartOut["decision"]>[] = [
      {},
      { change_kind: "revised" },
      { change_kind: "outcome_recorded", worked: true },
      { change_kind: "outcome_recorded", worked: false },
      { change_kind: "retired" },
      { change_kind: "expired" },
    ];
    for (const kind of kinds) {
      const p = decisionPart(kind ?? {});
      const words = decisionKindWords(p.decision ?? { readable: false });
      decisionCallout(decisionMark([p]));
      expect(within(region()).getByText(`${D_SCENARIO} ${words}`, { selector: ".sr-only" })).toBeInTheDocument();
      await userEvent.click(within(region()).getByRole("button", { name: "Still accurate" }));
      const dialog = await screen.findByRole("dialog", { name: "Still accurate" });
      expect(within(dialog).getAllByRole("listitem")[0].textContent).toMatch(
        new RegExp(`^${D_SCENARIO} ${words.replace(/[.*+?^${}()|[\]\\]/g, "\\$&")}`),
      );
      cleanup();
    }
  });

  it("a long scenario is read whole", () => {
    const long = "Retry delay for failed upload parts when the network drops mid-transfer";
    decisionCallout(decisionMark([decisionPart({ scenario: long })]));
    const shown = within(region()).getByTitle(`${long} · superseded by ${D2_SCENARIO}`);
    expect(shown).toHaveTextContent(/^Retry delay for failed upload parts whe… · superseded by/);
    expect(within(region()).getByText(`${long} · superseded by ${D2_SCENARIO}`)).toBeInTheDocument();
    const link = within(region()).getByRole("link");
    expect(link).toHaveAccessibleName(`Open decision: ${long}`);
    expect(link).toHaveTextContent("Open decision: Retry delay for failed upload parts whe…");
  });

  it("unread parts offer Retry and a disabled Still accurate", async () => {
    const onRetry = vi.fn();
    const onReload = vi.fn();
    decisionCallout(decisionMark([hiddenPart(1, true), hiddenPart(2, true)]), { onRetry, onReload });
    const r = region();
    expect(within(r).getAllByText("Couldn't read the decisions this mark names; try again.").length).toBeGreaterThan(0);
    const still = within(r).getByRole("button", { name: "Still accurate" });
    expect(still).toHaveAttribute("aria-disabled", "true");
    expect(still).toHaveAccessibleDescription("Couldn't read the decisions this mark names; try again.");
    expect(r).not.toHaveTextContent(CANNOT_CHECK_DECISIONS);
    expect(within(r).queryByRole("link")).toBeNull();
    await userEvent.click(within(r).getByRole("button", { name: "Retry" }));
    expect(onRetry).toHaveBeenCalledTimes(1);
    expect(onReload).not.toHaveBeenCalled();
  });

  it("Still accurate offered with one readable part of two", () => {
    decisionCallout(decisionMark([decisionPart(), hiddenPart(1)]));
    expect(within(region()).getByRole("button", { name: "Still accurate" })).toBeInTheDocument();
  });

  it("offers no Still accurate when every part is one the reader may not read", () => {
    decisionCallout(decisionMark([hiddenPart(1), hiddenPart(2)]));
    expect(within(region()).queryByRole("button", { name: "Still accurate" })).toBeNull();
    expect(region()).toHaveTextContent(`2 decisions you can't read changed. ${CANNOT_CHECK_DECISIONS}`);
  });

  it("a mark behind a 409's version shows the updating line with Retry", async () => {
    rememberDecisionVersion("acme", "code-shop", D_KEY, 5);
    const onRetry = vi.fn();
    const onReload = vi.fn();
    const { again } = decisionCallout(decisionMark([decisionPart({ version_now: 4 })]), { onRetry, onReload });
    expect(region()).toHaveTextContent(
      "Loom is still updating this mark to the decision's latest version; try again in a minute.",
    );
    expect(within(region()).queryByRole("button", { name: "Still accurate" })).toBeNull();
    await userEvent.click(within(region()).getByRole("button", { name: "Retry" }));
    expect(onRetry).toHaveBeenCalledTimes(1);
    expect(onReload).not.toHaveBeenCalled();
    again(decisionMark([decisionPart({ version_now: 4 })]));
    const retry = within(region()).getByRole("button", { name: "Retry" });
    expect(document.activeElement).toBe(retry);
    await userEvent.click(retry);
    again(decisionMark([decisionPart({ version_now: 5 })]));
    expect(within(region()).getByRole("button", { name: "Still accurate" })).toBeInTheDocument();
    expect(document.activeElement).toBe(region());
  });

  it("Cancel after a 409 decision_changed reads the document again", async () => {
    vi.mocked(confirmSections).mockRejectedValue(
      new ApiError({
        status: 409,
        message: `Not confirmed: decision ${D_KEY} changed again since version 4; it is at version 5. Read it, then confirm with that version.`,
        requestId: "7f3a9c",
        detail: { reason: "decision_changed", namespace: "code-shop", key: D_KEY, version_now: 5 },
      }),
    );
    const onReload = vi.fn();
    decisionCallout(decisionMark([decisionPart()]), { onReload });
    await userEvent.click(within(region()).getByRole("button", { name: "Still accurate" }));
    const dialog = await screen.findByRole("dialog", { name: "Still accurate" });
    await userEvent.type(within(dialog).getByLabelText("Why it still holds (required)"), "Still holds");
    await userEvent.click(within(dialog).getByRole("button", { name: "Still accurate" }));
    expect(await within(dialog).findByRole("alert")).toHaveTextContent("it is at version 5");
    await userEvent.click(within(dialog).getByRole("button", { name: "Cancel" }));
    expect(onReload).toHaveBeenCalledTimes(1);
    expect(screen.queryByRole("dialog")).toBeNull();
  });

  it("Retry moves the focus to the callout once the parts are read", async () => {
    const onRetry = vi.fn();
    const onReload = vi.fn();
    const { again } = decisionCallout(decisionMark([hiddenPart(1, true)]), { onRetry, onReload });
    await userEvent.click(within(region()).getByRole("button", { name: "Retry" }));
    expect(onRetry).toHaveBeenCalledTimes(1);
    expect(onReload).not.toHaveBeenCalled();
    again(decisionMark([hiddenPart(1, true)]));
    const retry = within(region()).getByRole("button", { name: "Retry" });
    expect(document.activeElement).toBe(retry);
    await userEvent.click(retry);
    again(decisionMark([decisionPart()]));
    expect(document.activeElement).toBe(region());
  });

  it("a read another Retry asked for leaves the focus where it is", async () => {
    const { again } = decisionCallout(decisionMark([hiddenPart(1, true)]), { onRetry: () => {} });
    await userEvent.click(within(region()).getByRole("button", { name: "Retry" }));
    again(decisionMark([hiddenPart(1, true)]));
    // The Rests on panel's Retry, pressed next, reads the document again and succeeds.
    const elsewhere = document.body.appendChild(document.createElement("button"));
    elsewhere.focus();
    again(decisionMark([decisionPart()]));
    expect(document.activeElement).toBe(elsewhere);
    elsewhere.remove();
  });

  it("a readable and an unread part: the unread line, no cannot_check_note, Still accurate offered", () => {
    decisionCallout(decisionMark([decisionPart({ change_kind: "revised" }), hiddenPart(1, true)]));
    const r = region();
    expect(within(r).getAllByRole("listitem")[0]).toHaveTextContent(`${D_SCENARIO} · revised`);
    expect(within(r).getAllByRole("link")).toHaveLength(1);
    expect(r).toHaveTextContent("Couldn't read the decisions this mark names; try again.");
    expect(within(r).getByRole("button", { name: "Retry" })).toBeInTheDocument();
    expect(r).not.toHaveTextContent(CANNOT_CHECK_DECISIONS);
    expect(within(r).getByRole("button", { name: "Still accurate" })).not.toHaveAttribute("aria-disabled");
  });
});

describe("changeLink and commitLine", () => {
  it("fills the repository's link template with the part's commit and file", () => {
    const template = "https://git.example.com/acme/api/blob/{commit}/{path}";
    expect(changeLink(mark(), (repo) => (repo === "r-1" ? template : ""))).toBe(
      `https://git.example.com/acme/api/blob/${mark().latest_commit}/src/config.py`,
    );
    // Each path segment is percent-encoded, as the server fills the template.
    const spaced = mark({ parts: [part({ place: { path: "src/my config (v2)/a#b.py" } })] });
    expect(changeLink(spaced, () => template)).toBe(
      `https://git.example.com/acme/api/blob/${mark().latest_commit}/src/my%20config%20%28v2%29/a%23b.py`,
    );
    expect(changeLink(mark(), () => "")).toBeNull();
    expect(changeLink(mark({ change_readable: false }), () => template)).toBeNull();
    // A template that links the documentation site's page links no commit.
    expect(changeLink(mark(), () => "https://docs.example.com/{doc_path}")).toBeNull();
  });

  it("names the commits the change spans only for a caller who reads it", () => {
    expect(commitLine(mark({ first_commit: "fedcba9876543210" }))).toBe("Commits fedcba987654 to 0123456789ab by dana");
    expect(commitLine(mark({ change_readable: false }))).toBe("");
  });
});
