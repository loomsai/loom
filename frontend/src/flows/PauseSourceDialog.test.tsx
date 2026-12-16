// Pausing and resuming a worker source from its row: what the dialog asks, the one change
// its request names, and the server's word for the copies in the toast. The request is
// read at `post`, so a body is what the server would get.
import { cleanup, fireEvent, render, screen, waitFor } from "../test/rtl";
import { afterEach, describe, expect, it, vi } from "vitest";
import { post } from "../api";
import { toast } from "../components/Toast";
import { ApiError } from "../lib/errors";
import type { KnowledgeSource } from "../lib/knowledgeSources";
import { axeViolations } from "../test/axe";
import { PauseSourceDialog } from "./PauseSourceDialog";

vi.mock("../api", async (importOriginal) => ({
  ...(await importOriginal<typeof import("../api")>()),
  post: vi.fn(),
}));
vi.mock("../components/Toast", async (importOriginal) => ({
  ...(await importOriginal<typeof import("../components/Toast")>()),
  toast: vi.fn(),
}));

const NS = { org: "acme", namespace: "docs" };
const UPDATE = "/v1/knowledge.source.update";

const REGISTERED: KnowledgeSource = {
  name: "wiki",
  kind: "mcp",
  credential_mode: "worker",
  access: "mirrored",
  config: {},
  created_by: "alice",
  created_at: "2026-01-01T00:00:00Z",
  owned_by_caller: true,
  paused: false,
  worker: { mode: "selected_refresh", interval_seconds: 900, resource_count: 2 },
  sync: {
    requested_at: "",
    last_synced_at: "",
    status: "",
    documents_seen: 0,
    changed: 0,
    removed: 0,
    unconverted: 0,
    unconverted_reasons: {},
    skipped: 0,
    error: "",
  },
};

// The times of the list entry, and later ones the answer carries.
const LISTED_TIMES = { copies_withheld_at: "2030-01-02T00:00:00+00:00", copies_delete_at: "2030-01-09T00:00:00+00:00" };
const ANSWERED_TIMES = {
  copies_withheld_at: "2030-02-03T00:00:00+00:00",
  copies_delete_at: "2030-02-10T00:00:00+00:00",
};

const ASSIGNED: KnowledgeSource = {
  ...REGISTERED,
  name: "notes",
  access: "namespace",
  owned_by_caller: false,
  worker: null,
  worker_subject: "sa:fleet:scout",
  managed_by: "alice",
  sync: { ...REGISTERED.sync, ...LISTED_TIMES },
};

function open(source: KnowledgeSource, paused: boolean) {
  const onOpenChange = vi.fn();
  const onDone = vi.fn();
  render(
    <PauseSourceDialog open onOpenChange={onOpenChange} {...NS} source={source} paused={paused} onDone={onDone} />,
  );
  return { onOpenChange, onDone };
}

describe("PauseSourceDialog", () => {
  afterEach(() => {
    cleanup();
    vi.clearAllMocks();
  });

  // Fails when the request names another change beside the flag (the server refuses it),
  // or when the toast claims something of the copies the server did not say.
  it("pause sends the flag and shows the sentence for its word", async () => {
    vi.mocked(post).mockResolvedValue({ name: "wiki", copies: "kept", copies_withheld_at: "", copies_delete_at: "" });
    const paused = open(REGISTERED, true);
    expect(screen.getByRole("dialog", { name: "Pause wiki?" })).toBeInTheDocument();
    expect(screen.getByText("Loom stops reading it until it is resumed.")).toBeInTheDocument();
    // A registration's copies start no expiry: no time is shown.
    expect(screen.queryByText(/withheld after/)).toBeNull();
    expect(await axeViolations(document.body)).toEqual([]);
    fireEvent.click(screen.getByRole("button", { name: "Pause" }));
    await waitFor(() => expect(paused.onDone).toHaveBeenCalled());
    expect(vi.mocked(post).mock.calls).toEqual([[UPDATE, { ...NS, name: "wiki", paused: true }]]);
    expect(toast).toHaveBeenCalledWith(
      "Paused wiki. Stored copies are kept. They are not served while it is paused.",
      "ok",
    );
    expect(paused.onOpenChange).toHaveBeenCalledWith(false);
    cleanup();
    vi.clearAllMocks();

    vi.mocked(post).mockResolvedValue({ name: "wiki", copies: "kept" });
    const resumed = open({ ...REGISTERED, paused: true }, false);
    expect(screen.getByRole("dialog", { name: "Resume wiki?" })).toBeInTheDocument();
    expect(screen.queryByText(/until it is resumed/)).toBeNull();
    fireEvent.click(screen.getByRole("button", { name: "Resume" }));
    await waitFor(() => expect(resumed.onDone).toHaveBeenCalled());
    expect(vi.mocked(post).mock.calls).toEqual([[UPDATE, { ...NS, name: "wiki", paused: false }]]);
    expect(toast).toHaveBeenCalledWith("Resumed wiki. Stored copies are kept.", "ok");
    cleanup();
    vi.clearAllMocks();

    // An answer without a word says nothing of the copies.
    vi.mocked(post).mockResolvedValue({ name: "wiki" });
    const silent = open(REGISTERED, true);
    fireEvent.click(screen.getByRole("button", { name: "Pause" }));
    await waitFor(() => expect(silent.onDone).toHaveBeenCalled());
    expect(toast).toHaveBeenCalledWith("Paused wiki.", "ok");
  });

  // Fails when the person confirms a pause that starts an expiry without having been
  // shown its two times, or when the toast repeats the entry's times for the answer's.
  it("an assigned pause shows both times", async () => {
    vi.mocked(post).mockResolvedValue({ name: "notes", copies: "expiring", ...ANSWERED_TIMES });
    const paused = open(ASSIGNED, true);
    expect(screen.getByText("Its worker stops syncing it until it is resumed.")).toBeInTheDocument();
    expect(
      screen.getByText(
        "Its copies are withheld after Jan 2, 2030, 00:00 UTC and deleted on Jan 9, 2030, 00:00 UTC unless it is resumed and verified.",
      ),
    ).toBeInTheDocument();
    expect(await axeViolations(document.body)).toEqual([]);
    fireEvent.click(screen.getByRole("button", { name: "Pause" }));
    await waitFor(() => expect(paused.onDone).toHaveBeenCalled());
    expect(toast).toHaveBeenCalledWith(
      "Paused notes. Its copies are withheld after Feb 3, 2030, 00:00 UTC and deleted on Feb 10, 2030, 00:00 UTC unless it is resumed and verified.",
      "ok",
    );
    cleanup();
    vi.clearAllMocks();

    // A resume starts no expiry, and an entry without the times shows none.
    open({ ...ASSIGNED, paused: true }, false);
    expect(screen.queryByText(/withheld after/)).toBeNull();
    cleanup();
    open({ ...ASSIGNED, sync: REGISTERED.sync }, true);
    expect(screen.queryByText(/withheld after/)).toBeNull();
  });

  // Fails when a refusal closes the dialog or reads as a success, or when a replica that
  // serves no pause is worded as the caller's fault.
  it("a replica that cannot pause says not changed", async () => {
    vi.mocked(post).mockRejectedValueOnce(
      new ApiError({ status: 422, code: "SOURCE_WORKER_OWNED", message: "source 'wiki' is owned by a source worker" }),
    );
    const { onOpenChange, onDone } = open(REGISTERED, true);
    fireEvent.click(screen.getByRole("button", { name: "Pause" }));
    expect(await screen.findByRole("alert")).toHaveTextContent(
      "Not changed: the server that answered does not pause or refresh worker sources yet. Try again.",
    );
    expect(onDone).not.toHaveBeenCalled();
    expect(onOpenChange).not.toHaveBeenCalled();
    expect(toast).not.toHaveBeenCalled();
    // Any other refusal keeps the server's words.
    vi.mocked(post).mockRejectedValueOnce(
      new ApiError({
        status: 403,
        code: "SOURCE_MANAGED_BY_REGISTRANT",
        message: "source 'wiki' is managed by bob; only that subject changes it",
      }),
    );
    fireEvent.click(screen.getByRole("button", { name: "Pause" }));
    await waitFor(() =>
      expect(screen.getByRole("alert")).toHaveTextContent(
        "source 'wiki' is managed by bob; only that subject changes it",
      ),
    );
    expect(onDone).not.toHaveBeenCalled();
  });
});
