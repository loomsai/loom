import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import type { MyNamespaceEntry } from "../../api";
import type { MarkOut } from "../../api/knowledge";
import { confirmSections } from "../../api/livingDocs";
import { needsRole, resetNamespaceRoleCache, useWriterReason } from "../../lib/namespaceRole";
import { useStore } from "../../lib/state";
import { axeViolations } from "../../test/axe";
import { cleanup, render, screen, within } from "../../test/rtl";
import { mark, part } from "./fixtures";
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
    const reason = needsRole("writer", "team");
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
  });

  it("names the commits the change spans only for a caller who reads it", () => {
    expect(commitLine(mark({ first_commit: "fedcba9876543210" }))).toBe("Commits fedcba987654 to 0123456789ab by dana");
    expect(commitLine(mark({ change_readable: false }))).toBe("");
  });
});
