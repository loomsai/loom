/**
 * Privacy and retention…'s Zoom deletions: the check a recording source starts first, its
 * running, done, failed and stale steps, the review confirmed with the source's name, the
 * refusals it words, turning it off at once, and the line of a kind that always follows
 * its store. Also the row line and the words the steps use.
 */
import { act, cleanup, render, screen } from "../test/rtl";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { inspectKnowledgeSource, setSourceRetention } from "../api/knowledgeSources";
import { toast } from "../components/Toast";
import { ApiError } from "../lib/errors";
import {
  type KnowledgeSourceDetail,
  noRetentionLabel,
  STORE_WORDS,
  type StoreCheck,
  storeAlwaysLine,
  storeCheckIntro,
  storeCheckRowLine,
  type WouldDelete,
} from "../lib/knowledgeSources";
import { CHECK_POLL_MS, StoreSection } from "./StoreSection";

vi.mock("../api/knowledgeSources", async (importOriginal) => ({
  ...(await importOriginal<typeof import("../api/knowledgeSources")>()),
  inspectKnowledgeSource: vi.fn(),
  setSourceRetention: vi.fn(),
}));
vi.mock("../components/Toast", async (importOriginal) => ({
  ...(await importOriginal<typeof import("../components/Toast")>()),
  toast: vi.fn(),
}));

const NAME = "board-calls";
const HASH = "a".repeat(64);

function check(state: StoreCheck["state"], over: Partial<StoreCheck> = {}): StoreCheck {
  const finished = state === "done" || state === "stale";
  return {
    state,
    checked: 512,
    total: 1030,
    missing_at_store: 412,
    started_at: "2026-12-12T10:00:00Z",
    finished_at: finished ? "2026-12-13T09:00:00Z" : null,
    usable_until: finished ? "2026-12-20T09:00:00Z" : null,
    error: "",
    ...over,
  };
}

function detail(over: Partial<KnowledgeSourceDetail> = {}): KnowledgeSourceDetail {
  return {
    name: NAME,
    kind: "recording",
    credential_mode: "shared",
    access: "namespace",
    config: {},
    documents: [],
    retention_days: 0,
    retention_scope: "all",
    pending_changes: [],
    retention_unreadable: false,
    follow_store: false,
    store_check: check("none", { checked: 0, total: 0, missing_at_store: 0 }),
    ...over,
  } as unknown as KnowledgeSourceDetail;
}

function would(documents = 412): WouldDelete {
  return {
    documents,
    by_type: { meeting_transcript: documents },
    decisions_deleted: 9,
    restorable: false,
    decisions_kept: 0,
    decisions_exact: true,
    documents_on_hold: 0,
    unknown_time: 0,
    as_of: "2026-12-13T13:00:00Z",
    expires_at: "2026-12-13T13:10:00Z",
    preview_sha256: HASH,
  };
}

function answer(over: Record<string, unknown> = {}) {
  return {
    name: NAME,
    retention_days: 0,
    retention_scope: "all",
    follow_store: false,
    store_check: null,
    effective_retention: null,
    changed: false,
    would_delete: null,
    pending_change: null,
    previous: null,
    restored: "",
    retention_unreadable: false,
    ...over,
  };
}

const sent = () => vi.mocked(setSourceRetention).mock.calls.map(([, , body]) => body);

function open(d: KnowledgeSourceDetail = detail()) {
  const onChanged = vi.fn();
  const onPending = vi.fn();
  render(
    <StoreSection
      org="acme"
      namespace="legal"
      detail={d}
      errorLine={(e) => (e instanceof Error ? e.message : String(e))}
      onChanged={onChanged}
      onPending={onPending}
    />,
  );
  return { onChanged, onPending, user: userEvent.setup() };
}

const toggle = () => screen.getByRole("switch", { name: STORE_WORDS.label });

beforeEach(() => {
  vi.resetAllMocks();
  vi.useFakeTimers({ toFake: ["Date"], now: Date.parse("2026-12-13T13:00:00Z") });
});
afterEach(() => {
  cleanup();
  vi.useRealTimers();
});

describe("StoreSection: the Zoom check", () => {
  // Fails when turning the switch on sends anything before the check is asked for, or the
  // check is started with another field beside it.
  it("explains the check and starts it alone", async () => {
    const { user, onChanged } = open(detail({ store_check: check("none", { total: 1030, checked: 0 }) }));
    expect(screen.getByText(STORE_WORDS.help)).toBeInTheDocument();
    await user.click(toggle());
    expect(screen.getByText(/Loom first asks Zoom about each of the 1,030 transcripts it holds/)).toBeInTheDocument();
    expect(setSourceRetention).not.toHaveBeenCalled();
    vi.mocked(setSourceRetention).mockResolvedValueOnce(
      answer({ changed: true, store_check: check("running", { checked: 0 }) }),
    );
    await user.click(screen.getByRole("button", { name: STORE_WORDS.checkNow }));
    expect(sent()).toEqual([{ start_store_check: true }]);
    expect(await screen.findByText("Checked 0 of 1,030.")).toBeInTheDocument();
    expect(onChanged).toHaveBeenCalled();
  });

  it("says why a failed or a stale check is not usable", async () => {
    const { user } = open(
      detail({ store_check: check("failed", { error: "Zoom refused the credential: rotate it." }) }),
    );
    await user.click(toggle());
    expect(screen.getByText("Zoom check stopped: Zoom refused the credential: rotate it.")).toBeInTheDocument();
    expect(screen.getByRole("button", { name: STORE_WORDS.checkNow })).toBeInTheDocument();
    cleanup();
    const again = open(detail({ store_check: check("stale") }));
    await again.user.click(toggle());
    expect(screen.getByText(STORE_WORDS.stale)).toBeInTheDocument();
  });

  // Fails when a running check is not read again while the dialog is open.
  it("shows a running check at once and reads it again every 10 seconds", async () => {
    vi.useFakeTimers({ toFake: ["Date", "setInterval", "clearInterval"], now: Date.parse("2026-12-13T13:00:00Z") });
    vi.mocked(inspectKnowledgeSource).mockResolvedValue(detail({ store_check: check("running", { checked: 900 }) }));
    open(detail({ store_check: check("running") }));
    expect(screen.getByText("Checked 512 of 1,030.")).toBeInTheDocument();
    expect(inspectKnowledgeSource).not.toHaveBeenCalled();
    await act(async () => {
      vi.advanceTimersByTime(CHECK_POLL_MS);
    });
    expect(inspectKnowledgeSource).toHaveBeenCalledTimes(1);
    expect(await screen.findByText("Checked 900 of 1,030.")).toBeInTheDocument();
  });
});

describe("StoreSection: turning it on", () => {
  // Fails when the confirm is sent before the name is typed, or without the dry run's hash.
  it("reviews what a done check found and confirms with the source's name", async () => {
    const done = check("done");
    const { user, onChanged } = open(detail({ store_check: done }));
    expect(
      screen.getByText(
        "Zoom no longer has 412 of 1,030 transcripts. You can turn on deletion from this check until Dec 20, 2026.",
      ),
    ).toBeInTheDocument();
    vi.mocked(setSourceRetention)
      .mockResolvedValueOnce(answer({ store_check: done, would_delete: { ...would(), store_check: done } }))
      .mockResolvedValueOnce(
        answer({
          changed: true,
          store_check: done,
          pending_change: {
            id: "pc_9",
            cause: "store_check",
            deletes_at: "2026-12-13T14:00:00Z",
            documents: 412,
            by_type: { meeting_transcript: 412 },
          },
        }),
      );
    await user.click(screen.getByRole("button", { name: STORE_WORDS.review }));
    expect(await screen.findByText(/were deleted at Zoom/)).toBeInTheDocument();
    const confirm = screen.getByRole("button", { name: "Delete and save" });
    expect(confirm).toBeDisabled();
    await user.type(screen.getByRole("textbox"), NAME);
    await user.click(confirm);
    expect(sent()).toEqual([
      { follow_store: true, dry_run: true },
      { follow_store: true, confirm: NAME, preview_sha256: HASH },
    ]);
    expect(toast).toHaveBeenCalledWith(
      "412 transcripts Zoom deleted will be deleted from board-calls in 1 hour.",
      "ok",
    );
    expect(onChanged).toHaveBeenCalled();
  });

  it("turns it on with no confirm when Loom holds none of what Zoom deleted", async () => {
    const done = check("done", { missing_at_store: 3 });
    const { user } = open(detail({ store_check: done }));
    vi.mocked(setSourceRetention)
      .mockResolvedValueOnce(answer({ store_check: done, would_delete: would(0) }))
      .mockResolvedValueOnce(answer({ changed: true, follow_store: true, store_check: done }));
    await user.click(screen.getByRole("button", { name: STORE_WORDS.review }));
    await user.click(await screen.findByRole("button", { name: STORE_WORDS.turnOn }));
    expect(sent()).toEqual([{ follow_store: true, dry_run: true }, { follow_store: true }]);
    expect(toast).toHaveBeenCalledWith("board-calls now deletes the transcripts Zoom has deleted.", "ok");
  });

  it("words a refusal for want of a finished check", async () => {
    const { user } = open(detail({ store_check: check("done") }));
    vi.mocked(setSourceRetention).mockRejectedValueOnce(
      new ApiError({
        status: 409,
        code: "PRECONDITION_FAILED",
        message: "Loom needs a finished Zoom check first.",
        detail: { reason: "store_check_required", store_check: check("stale") },
      }),
    );
    await user.click(screen.getByRole("button", { name: STORE_WORDS.review }));
    expect(await screen.findByText(STORE_WORDS.required)).toBeInTheDocument();
    expect(screen.getByText(STORE_WORDS.stale)).toBeInTheDocument();
  });

  it("names a pending change a refusal points at", async () => {
    const { user, onPending } = open(detail({ store_check: check("failed", { error: "x" }) }));
    const pending = { id: "pc_9", cause: "store_check", deletes_at: "2026-12-13T14:00:00Z", documents: 4, by_type: {} };
    vi.mocked(setSourceRetention).mockRejectedValueOnce(
      new ApiError({
        status: 409,
        code: "PRECONDITION_FAILED",
        message: "A deletion is pending",
        detail: { reason: "change_pending", pending_change: pending },
      }),
    );
    await user.click(toggle());
    await user.click(screen.getByRole("button", { name: STORE_WORDS.checkNow }));
    expect(onPending).toHaveBeenCalledWith(pending);
  });

  it("says a check the server ignored was not applied", async () => {
    const { user, onChanged } = open();
    vi.mocked(setSourceRetention).mockResolvedValueOnce({ ...answer(), ignored_args: ["start_store_check"] });
    await user.click(toggle());
    await user.click(screen.getByRole("button", { name: STORE_WORDS.checkNow }));
    expect(
      await screen.findByText("Not applied by this server: the Zoom check. Try again after the upgrade."),
    ).toBeInTheDocument();
    expect(onChanged).not.toHaveBeenCalled();
  });

  // Fails when a confirmed switch an older server ignored reads as turned on, or closes the
  // confirm step and drops the name typed.
  it("keeps the confirm step open when the server ignored the switch", async () => {
    const done = check("done");
    const { user, onChanged } = open(detail({ store_check: done }));
    vi.mocked(setSourceRetention)
      .mockResolvedValueOnce(answer({ store_check: done, would_delete: { ...would(), store_check: done } }))
      .mockResolvedValueOnce(answer({ store_check: done, ignored_args: ["follow_store", "confirm"] }));
    await user.click(screen.getByRole("button", { name: STORE_WORDS.review }));
    await user.type(await screen.findByRole("textbox"), NAME);
    await user.click(screen.getByRole("button", { name: "Delete and save" }));
    expect(
      await screen.findByText(
        "Not applied by this server: Delete transcripts Zoom has deleted. Try again after the upgrade.",
      ),
    ).toBeInTheDocument();
    expect(screen.getByRole("textbox")).toHaveValue(NAME);
    expect(screen.getByRole("button", { name: "Delete and save" })).toBeInTheDocument();
    expect(toast).not.toHaveBeenCalled();
    expect(onChanged).not.toHaveBeenCalled();
  });
});

describe("StoreSection: turning it off and other kinds", () => {
  it("turns it off at once", async () => {
    const { user, onChanged } = open(detail({ follow_store: true, store_check: check("done") }));
    expect(toggle()).toBeChecked();
    expect(screen.queryByRole("button", { name: STORE_WORDS.review })).toBeNull();
    vi.mocked(setSourceRetention).mockResolvedValueOnce(answer({ changed: true, follow_store: false }));
    await user.click(toggle());
    expect(sent()).toEqual([{ follow_store: false }]);
    expect(toast).toHaveBeenCalledWith("board-calls keeps transcripts Zoom deleted.", "ok");
    expect(onChanged).toHaveBeenCalled();
  });

  it("says a Drive or Slack source always removes what its store deleted", () => {
    open(detail({ kind: "gdrive" } as Partial<KnowledgeSourceDetail>));
    expect(screen.getByText("Documents deleted at the store are removed from Loom. Always on.")).toBeInTheDocument();
    expect(screen.queryByRole("switch")).toBeNull();
    cleanup();
    open(detail({ kind: "slack" } as Partial<KnowledgeSourceDetail>));
    expect(screen.getByText("Messages deleted in Slack are removed from Loom. Always on.")).toBeInTheDocument();
  });
});

describe("store words", () => {
  it("draws a row line for each state an admin acts on", () => {
    expect(storeCheckRowLine(check("running"), false)).toEqual({
      text: "Checking Zoom: 512 of 1,030 transcripts.",
      action: null,
    });
    expect(storeCheckRowLine(check("done"), false)).toEqual({
      text: "Zoom check finished: Zoom no longer has 412 of 1,030 transcripts. You can turn on deletion from this check until Dec 20, 2026.",
      action: "review",
    });
    expect(storeCheckRowLine(check("failed", { error: "Zoom refused the credential: rotate it." }), false)).toEqual({
      text: "Zoom check stopped: Zoom refused the credential: rotate it.",
      action: "again",
    });
    expect(storeCheckRowLine(check("stale"), false)).toEqual({ text: STORE_WORDS.stale, action: "again" });
    expect(storeCheckRowLine(check("none"), false)).toBeNull();
    expect(storeCheckRowLine(null, false)).toBeNull();
  });

  it("draws no row line for a source that deletes what Zoom deleted already", () => {
    for (const state of ["running", "done", "failed", "stale"] as const)
      expect(storeCheckRowLine(check(state, { error: "Zoom refused the credential: rotate it." }), true)).toBeNull();
  });

  it("says what keeps a following source's transcripts and what always follows", () => {
    expect(noRetentionLabel("recording", true)).toBe("No retention: kept while Zoom has them");
    expect(noRetentionLabel("gdrive", true)).toBe("No retention: kept while Drive has them");
    expect(storeAlwaysLine("recording")).toBe("");
    expect(storeAlwaysLine("notion")).toBe("Documents deleted at the store are removed from Loom. Always on.");
    expect(storeCheckIntro(null, 0).at(-1)).toMatch(/^Loom first asks Zoom about each transcript it holds\./);
  });
});
