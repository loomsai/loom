import { act, cleanup, render, screen, waitFor, within } from "../../test/rtl";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import type { WhoAmI } from "../../api";
import type { SpeakerPreview, SpeakerPreviewDocument, SpeakerPreviewNamespace } from "../../api/speakerErasure";
import { useStore } from "../../lib/state";
import { ApiError } from "../../lib/errors";
import { axeViolations } from "../../test/axe";
import {
  GROUP_PAGE,
  SpeakerErasure,
  earlierOf,
  foundLine,
  groupsOf,
  listed,
  narrowedSelection,
  selectionOf,
} from "./SpeakerErasure";

vi.mock("../../api/speakerErasure", async (importOriginal) => {
  const actual = await importOriginal<typeof import("../../api/speakerErasure")>();
  return { ...actual, speakerPreview: vi.fn() };
});
vi.mock("../../components/ConfirmDialog", () => ({ confirmAction: vi.fn(async () => true) }));
import { speakerPreview } from "../../api/speakerErasure";
import { confirmAction } from "../../components/ConfirmDialog";

function doc(uri: string, over: Partial<SpeakerPreviewDocument> = {}): SpeakerPreviewDocument {
  return {
    source_uri: uri,
    title: "Weekly planning",
    item_time: "2026-10-02T15:00:00",
    item_type: "meeting_transcript",
    source_name: "Weekly",
    revision: 1,
    matched_names: ["Ana Ruiz"],
    selected_names: ["Ana Ruiz"],
    match_basis: "email",
    turns: 3,
    turn_sha256s: ["a".repeat(64)],
    participant_only: false,
    on_hold: false,
    hold_ids: [],
    deleted: false,
    deleted_at: null,
    ...over,
  };
}

function block(over: Partial<SpeakerPreviewNamespace> = {}): SpeakerPreviewNamespace {
  return {
    namespace: "eng",
    documents: [],
    documents_more: 0,
    unchecked: [],
    resolved: [],
    name_suggestions: [],
    titles_naming: [],
    held: [],
    decisions_quoting: [],
    decisions_naming: [],
    decisions_outside_scope: 0,
    mentions: 0,
    changes: [],
    ...over,
  };
}

function answer(...blocks: SpeakerPreviewNamespace[]): SpeakerPreview {
  return {
    namespaces: blocks,
    preview_sha256: "f".repeat(64),
    leads_with_unchecked: false,
    as_of: "2026-12-01T00:00:00",
    truncated: false,
    unchecked_namespaces: [],
  };
}

function signIn(roles: string[]) {
  const whoami: WhoAmI = { authenticated: true, subject: "alice", org: "dev", roles };
  useStore.setState({
    identity: { org: "dev", namespace: "eng", agent: "loom-ui" },
    whoami,
    myNamespaces: [
      { namespace: "eng", role: "admin", status: "active" } as never,
      { namespace: "ops", role: "admin", status: "active" } as never,
    ],
  });
}

async function preview(email = "ana@acme.com") {
  await userEvent.type(screen.getByLabelText("Email addresses"), email);
  await userEvent.click(screen.getByRole("button", { name: "Preview" }));
}

beforeEach(() => signIn(["writer"]));
afterEach(() => {
  cleanup();
  vi.clearAllMocks();
});

describe("the helpers", () => {
  it("reads one value a line, and commas where they split values", () => {
    expect(listed("ana@acme.com, ana@other.com\n\nana@acme.com", true)).toEqual(["ana@acme.com", "ana@other.com"]);
    expect(listed("Ruiz, Ana\nAna R.", false)).toEqual(["Ruiz, Ana", "Ana R."]);
  });

  it("keeps the selection and the hashes an answer previewed", () => {
    const a = answer(block({ documents: [doc("zoom://a", { selected_names: [] }), doc("zoom://b")] }));
    expect(selectionOf(a)).toEqual({ eng: { "zoom://a": [], "zoom://b": ["Ana Ruiz"] } });
    expect(earlierOf(a)).toEqual({
      earlier: { eng: { "zoom://a": ["a".repeat(64)], "zoom://b": ["a".repeat(64)] } },
      earlier_revisions: { eng: { "zoom://a": 1, "zoom://b": 1 } },
    });
  });

  it("names no namespace that listed no document among what a later preview compares", () => {
    const a = answer(block({ documents: [doc("zoom://a", { revision: 4 })] }), block({ namespace: "ops" }));
    expect(earlierOf(a)).toEqual({
      earlier: { eng: { "zoom://a": ["a".repeat(64)] } },
      earlier_revisions: { eng: { "zoom://a": 4 } },
    });
  });

  it("sends only the narrowed documents, each with the names added since", () => {
    const a = answer(
      block({
        documents: [
          doc("zoom://whole", { matched_names: ["Ana Ruiz", "Ana"], selected_names: ["Ana Ruiz", "Ana"] }),
          doc("zoom://narrow", { matched_names: ["Ana Ruiz", "Ana"], selected_names: ["Ana Ruiz", "Ana"] }),
          doc("zoom://out"),
        ],
      }),
    );
    const chosen = { eng: { "zoom://narrow": ["Ana Ruiz"], "zoom://out": [] } };
    expect(narrowedSelection(a, chosen, ["Ana R."])).toEqual({
      eng: { "zoom://narrow": ["Ana Ruiz", "Ana R."], "zoom://out": [] },
    });
    expect(narrowedSelection(a, selectionOf(a), [])).toEqual({});
  });

  it("says what was found, by kind and namespace", () => {
    const a = answer(
      block({ documents: [doc("zoom://a"), doc("zoom://b")] }),
      block({ namespace: "ops", documents: [doc("slack://t", { item_type: "slack_thread", turns: 2 })] }),
    );
    expect(foundLine(a)).toBe("Found in 2 transcripts and 1 Slack thread in 2 namespaces: 8 turns.");
  });

  it("puts the groups holding a name-only match first", () => {
    const a = answer(
      block({
        documents: [
          doc("zoom://a", { source_name: "Board" }),
          doc("zoom://b", { source_name: "Weekly", match_basis: "name_only" }),
        ],
      }),
    );
    expect(groupsOf(a).map((g) => [g.source, g.nameOnly])).toEqual([
      ["Weekly", true],
      ["Board", false],
    ]);
  });
});

describe("SpeakerErasure", () => {
  it("previews this namespace for a namespace admin and changes nothing", async () => {
    vi.mocked(speakerPreview).mockResolvedValueOnce(answer(block({ documents: [doc("zoom://a")], mentions: 27 })));
    render(<SpeakerErasure onBack={() => undefined} />);
    expect(screen.getByText("Namespace:")).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Preview" })).toBeDisabled();
    await preview();
    expect(speakerPreview).toHaveBeenCalledWith(
      "dev",
      {
        namespaces: ["eng"],
        identifiers: { emails: ["ana@acme.com"], slack_user_ids: [], speaker_names: [] },
      },
      expect.any(AbortSignal),
    );
    expect(await screen.findByText("Found in 1 transcript: 3 turns.")).toBeInTheDocument();
    expect(
      screen.getByText("27 mentions by other speakers stay: an erasure never removes what others said."),
    ).toBeVisible();
    expect(screen.getByText("Nothing was erased.")).toBeInTheDocument();
    await waitFor(() => expect(screen.getByRole("heading", { name: "Erase a person's words" })).toHaveFocus());
  });

  it("lets an org admin preview every namespace", async () => {
    signIn(["org_admin"]);
    vi.mocked(speakerPreview).mockResolvedValueOnce(answer(block()));
    render(<SpeakerErasure onBack={() => undefined} />);
    await userEvent.click(screen.getByRole("radio", { name: "All namespaces" }));
    await preview();
    expect(vi.mocked(speakerPreview).mock.calls[0][1].namespaces).toEqual(["*"]);
  });

  it("says the wait while it searches, and Cancel keeps every entry with no message", async () => {
    let signal: AbortSignal | undefined;
    vi.mocked(speakerPreview).mockImplementationOnce(
      (_org, _body, s) =>
        new Promise((_, reject) => {
          signal = s;
          s?.addEventListener("abort", () => reject(new DOMException("aborted", "AbortError")));
        }),
    );
    render(<SpeakerErasure onBack={() => undefined} />);
    await preview();
    expect(screen.getByRole("status")).toHaveTextContent(
      "Searching this namespace for this person's words. This can take up to a minute.",
    );
    await userEvent.click(screen.getByRole("button", { name: "Cancel" }));
    expect(signal?.aborted).toBe(true);
    await waitFor(() => expect(screen.queryByRole("status")).toBeNull());
    expect(screen.queryByRole("alert")).toBeNull();
    expect(screen.getByLabelText("Email addresses")).toHaveValue("ana@acme.com");
  });

  it("tells a timeout from a refusal, and says why the holds stopped it", async () => {
    vi.mocked(speakerPreview).mockRejectedValueOnce(new DOMException("timed out", "TimeoutError"));
    render(<SpeakerErasure onBack={() => undefined} />);
    await preview();
    expect(await screen.findByRole("alert")).toHaveTextContent(
      "The preview took too long. Preview fewer namespaces, or try again.",
    );
    const holds = "Loom couldn't read this namespace's legal holds; preview again in a moment.";
    vi.mocked(speakerPreview).mockRejectedValueOnce(
      new ApiError({ status: 503, code: "HOLDS_UNREADABLE", message: holds, requestId: "r" }),
    );
    await userEvent.click(screen.getByRole("button", { name: "Preview again" }));
    expect(await screen.findByRole("alert")).toHaveTextContent(holds);
  });

  it("shows what could not be checked first, and the no-match line", async () => {
    vi.mocked(speakerPreview).mockResolvedValueOnce({
      ...answer(
        block({
          unchecked: [
            {
              source_name: "Weekly",
              documents: 412,
              reason: "no_participant_emails",
              hint: "Weekly (Zoom): 412 transcripts have no attendee emails.",
            },
          ],
        }),
      ),
      leads_with_unchecked: true,
      unchecked_namespaces: ["sales", "support"],
    });
    render(<SpeakerErasure onBack={() => undefined} />);
    await preview();
    expect(await screen.findByText("Weekly (Zoom): 412 transcripts have no attendee emails.")).toBeInTheDocument();
    expect(screen.getByText("2 namespaces were not checked.")).toBeInTheDocument();
    expect(screen.getByText("No match by these identifiers in the documents Loom could check.")).toBeInTheDocument();
    vi.mocked(speakerPreview).mockResolvedValueOnce(answer(block({ namespace: "sales" })));
    await userEvent.click(screen.getByRole("button", { name: "Preview those namespaces" }));
    await waitFor(() => expect(vi.mocked(speakerPreview).mock.calls[1][1].namespaces).toEqual(["sales", "support"]));
  });

  it("groups documents by source with name-only groups open, and a choice marks the preview changed", async () => {
    const docs = [
      doc("zoom://n", { match_basis: "name_only", matched_names: ["Ana R."], selected_names: ["Ana R."] }),
      doc("zoom://e", { title: "Board prep", source_name: "Board", on_hold: true, hold_ids: ["H-7"], deleted: true }),
    ];
    vi.mocked(speakerPreview).mockResolvedValueOnce(answer(block({ documents: docs })));
    render(<SpeakerErasure onBack={() => undefined} />);
    await preview();
    const nameOnly = await screen.findByRole("button", { name: "eng · Weekly · 1 document · 3 turns" });
    expect(nameOnly).toHaveAttribute("aria-expanded", "true");
    expect(screen.getByText("Name only: these can be other people with the same name.")).toBeInTheDocument();
    const board = screen.getByRole("button", { name: "eng · Board · 1 document · 3 turns" });
    expect(board).toHaveAttribute("aria-expanded", "false");
    await userEvent.click(board);
    expect(screen.getByText("Deleted, still restorable")).toBeInTheDocument();
    expect(screen.getByText("Legal hold H-7")).toBeInTheDocument();
    expect(
      screen.getByText(
        "1 transcript is on legal hold H-7: this person's 3 turns in it stay searchable until the hold is released, and an erasure would erase them then.",
      ),
    ).toBeInTheDocument();

    await userEvent.click(screen.getByRole("checkbox", { name: "Weekly planning · 2026-10-02" }));
    expect(
      screen.getByText("Your choices changed. Preview again to see what this selection would erase."),
    ).toBeInTheDocument();
    vi.mocked(speakerPreview).mockResolvedValueOnce(answer(block({ documents: docs })));
    await userEvent.click(screen.getByRole("button", { name: "Preview again" }));
    const body = vi.mocked(speakerPreview).mock.calls[1][1];
    expect(body.selection?.eng["zoom://n"]).toEqual([]);
    expect(body.earlier?.eng["zoom://e"]).toEqual(["a".repeat(64)]);
    await waitFor(() => expect(screen.queryByText(/Your choices changed/)).toBeNull());
  });

  it("shows 50 rows of a group, then 50 more", async () => {
    const docs = Array.from({ length: GROUP_PAGE + 5 }, (_, i) =>
      doc(`zoom://${i}`, { match_basis: "name_only", title: `Call ${i}` }),
    );
    vi.mocked(speakerPreview).mockResolvedValueOnce(answer(block({ documents: docs })));
    render(<SpeakerErasure onBack={() => undefined} />);
    await preview();
    const table = await screen.findByRole("table");
    expect(within(table).getAllByRole("checkbox")).toHaveLength(GROUP_PAGE);
    await userEvent.click(screen.getByRole("button", { name: "Show 5 more" }));
    expect(within(screen.getByRole("table")).getAllByRole("checkbox")).toHaveLength(GROUP_PAGE + 5);
  });

  it("adds a suggested name to the next preview, selected in the documents already listed", async () => {
    vi.mocked(speakerPreview).mockResolvedValueOnce(
      answer(
        block({
          documents: [
            doc("zoom://a"),
            doc("zoom://b", { matched_names: ["Ana Ruiz", "Ana"], selected_names: ["Ana Ruiz", "Ana"] }),
          ],
          name_suggestions: [{ label: "Ana R.", sources: [{ name: "Weekly", items: 37 }], sample_turn: "hi there" }],
        }),
      ),
    );
    render(<SpeakerErasure onBack={() => undefined} />);
    await preview();
    await userEvent.click(await screen.findByRole("button", { name: "eng · Weekly · 2 documents · 6 turns" }));
    await userEvent.click(screen.getByRole("button", { name: "Ana in Weekly planning" }));
    await userEvent.click(await screen.findByRole("checkbox", { name: "Ana R. (37 documents of Weekly)" }));
    vi.mocked(speakerPreview).mockResolvedValueOnce(answer(block()));
    await userEvent.click(screen.getByRole("button", { name: "Preview again" }));
    const body = vi.mocked(speakerPreview).mock.calls[1][1];
    expect(body.identifiers.speaker_names).toEqual(["Ana R."]);
    // zoom://a is not named, so the server selects "Ana R." wherever it matches there; the
    // narrowed zoom://b carries it beside the name kept.
    expect(body.selection).toEqual({ eng: { "zoom://b": ["Ana Ruiz", "Ana R."] } });
  });

  it("names the namespace of each warning and suggestion when several were previewed", async () => {
    signIn(["org_admin"]);
    const hint = {
      source_name: "Weekly",
      documents: 3,
      reason: "no_participant_emails" as const,
      hint: "Weekly (Zoom): 3.",
    };
    const suggestion = { label: "Ana R.", sources: [{ name: "Weekly", items: 2 }], sample_turn: "" };
    vi.mocked(speakerPreview).mockResolvedValueOnce(
      answer(
        block({ unchecked: [hint], name_suggestions: [suggestion] }),
        block({ namespace: "ops", unchecked: [hint], name_suggestions: [suggestion] }),
      ),
    );
    render(<SpeakerErasure onBack={() => undefined} />);
    await userEvent.click(screen.getByRole("radio", { name: "All namespaces" }));
    await preview();
    expect(await screen.findByText("eng: Weekly (Zoom): 3.")).toBeInTheDocument();
    expect(screen.getByText("ops: Weekly (Zoom): 3.")).toBeInTheDocument();
    expect(screen.getByRole("checkbox", { name: "Ana R. (eng: 2 documents of Weekly)" })).toBeInTheDocument();
    expect(screen.getByRole("checkbox", { name: "Ana R. (ops: 2 documents of Weekly)" })).toBeInTheDocument();
  });

  it("lists every change and Slack match under its namespace, repeated lines included", async () => {
    signIn(["org_admin"]);
    const errors = vi.spyOn(console, "error").mockImplementation(() => undefined);
    const resolved = [
      { email: "ana@acme.com", workspace: "T1", member_ids: ["U1"] },
      { email: "ana@acme.com", workspace: "T2", member_ids: ["U2"] },
    ];
    const line = "Weekly planning changed since the preview";
    vi.mocked(speakerPreview).mockResolvedValueOnce(
      answer(block({ resolved, changes: [line, line] }), block({ namespace: "ops", changes: [line] })),
    );
    render(<SpeakerErasure onBack={() => undefined} />);
    await userEvent.click(screen.getByRole("radio", { name: "All namespaces" }));
    await preview();
    expect(await screen.findAllByText(`eng: ${line}`)).toHaveLength(2);
    expect(screen.getByText(`ops: ${line}`)).toBeInTheDocument();
    expect(screen.getByText("eng: ana@acme.com is U1 in the Slack workspace T1.")).toBeInTheDocument();
    expect(screen.getByText("eng: ana@acme.com is U2 in the Slack workspace T2.")).toBeInTheDocument();
    expect(errors.mock.calls.flat().join(" ")).not.toMatch(/same key/);
    errors.mockRestore();
  });

  it("counts the documents past the list", async () => {
    vi.mocked(speakerPreview).mockResolvedValueOnce(
      answer(block({ documents: [doc("zoom://a"), doc("zoom://b")], documents_more: 1 })),
    );
    render(<SpeakerErasure onBack={() => undefined} />);
    await preview();
    expect(
      await screen.findByText(
        "2 of 3 documents in eng are listed. Erasing also removes this person's turns from the 1 other that matches by email or Slack ID, never from name-only ones.",
      ),
    ).toBeInTheDocument();
  });

  it("says what an erasure would do to titles and decisions, in the conditional", async () => {
    vi.mocked(speakerPreview).mockResolvedValueOnce(
      answer(
        block({
          documents: [doc("zoom://a")],
          titles_naming: [
            {
              source_uri: "zoom://a",
              title: "Interview: Ana Ruiz",
              matched_text: "Ana Ruiz",
              can_retitle: true,
              decisions_citing: 5,
            },
            {
              source_uri: "slack://c",
              title: "ana-ruiz-onboarding",
              matched_text: "ana-ruiz",
              can_retitle: false,
              decisions_citing: 0,
            },
          ],
          decisions_quoting: Array.from({ length: 9 }, (_, i) => ({
            memory_id: `m${i}`,
            namespace: "eng",
            memory_key: `k${i}`,
            outcome: "",
            frozen: i < 2,
            frozen_by: i < 2 ? "pinned" : "",
            source_uri: "",
          })),
          decisions_naming: [{ memory_id: "n1", namespace: "eng", outcome: "" }],
          decisions_outside_scope: 2,
        }),
      ),
    );
    render(<SpeakerErasure onBack={() => undefined} />);
    await preview();
    expect(await screen.findByText("“Interview: Ana Ruiz” · Would be retitled")).toBeInTheDocument();
    expect(screen.getByText("“ana-ruiz-onboarding” · Kept: Slack owns the channel name")).toBeInTheDocument();
    expect(
      screen.getByText("9 decisions quote this person; an erasure would delete them, 2 of them kept by a person."),
    ).toBeInTheDocument();
    expect(
      screen.getByText(
        "1 decision names this person without quoting them; an erasure keeps them unless asked to delete them too.",
      ),
    ).toBeInTheDocument();
    expect(
      screen.getByText(
        "2 decisions that quote or name this person are in namespaces you don't administer: only an org admin's erasure can change them.",
      ),
    ).toBeInTheDocument();
  });

  it("has no Reference field, and the answered preview passes axe", async () => {
    vi.mocked(speakerPreview).mockResolvedValueOnce(
      answer(
        block({
          documents: [doc("zoom://a"), doc("zoom://n", { match_basis: "name_only", matched_names: ["Ana R."] })],
          unchecked: [{ source_name: "Weekly", documents: 3, reason: "no_participant_emails", hint: "Weekly: 3." }],
          name_suggestions: [{ label: "Ana R.", sources: [{ name: "Weekly", items: 2 }], sample_turn: "hi" }],
          documents_more: 4,
        }),
      ),
    );
    const { container } = render(<SpeakerErasure onBack={() => undefined} />);
    expect(screen.queryByLabelText(/reference/i)).toBeNull();
    await preview();
    await screen.findByText("Nothing was erased.");
    expect(screen.queryByLabelText(/reference/i)).toBeNull();
    expect(screen.queryByRole("textbox", { name: /reference/i })).toBeNull();
    expect(await axeViolations(container)).toEqual([]);
  });

  it("asks before Back to erasures leaves an answered preview", async () => {
    const onBack = vi.fn();
    vi.mocked(speakerPreview).mockResolvedValueOnce(answer(block()));
    render(<SpeakerErasure onBack={onBack} />);
    await preview();
    vi.mocked(confirmAction).mockResolvedValueOnce(false);
    await userEvent.click(await screen.findByRole("button", { name: "Back to erasures" }));
    expect(confirmAction).toHaveBeenCalledWith(expect.objectContaining({ title: "Leave this erasure?" }));
    expect(onBack).not.toHaveBeenCalled();
    await userEvent.click(screen.getByRole("button", { name: "Back to erasures" }));
    await waitFor(() => expect(onBack).toHaveBeenCalledTimes(1));
  });

  it("asks before leaving once a preview answered", async () => {
    const onBack = vi.fn();
    vi.mocked(speakerPreview).mockResolvedValueOnce(answer(block()));
    render(<SpeakerErasure onBack={onBack} />);
    await userEvent.click(screen.getByRole("button", { name: "Erasures" }));
    expect(confirmAction).not.toHaveBeenCalled();
    expect(onBack).toHaveBeenCalledTimes(1);
    await preview();
    await screen.findByText("Nothing was erased.");
    vi.mocked(confirmAction).mockResolvedValueOnce(false);
    await userEvent.click(screen.getByRole("button", { name: "Erasures" }));
    expect(confirmAction).toHaveBeenCalledWith(
      expect.objectContaining({ title: "Leave this erasure?", message: "Your choices are lost." }),
    );
    expect(onBack).toHaveBeenCalledTimes(1);
    await act(async () => undefined);
  });
});
