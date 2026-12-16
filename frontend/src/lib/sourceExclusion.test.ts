import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import * as api from "../api/knowledgeSources";
import * as toasts from "../components/Toast";
import { ApiError } from "./errors";
import { exclusionErrorWords, sendExclusion } from "./sourceExclusion";

vi.mock("../api/knowledgeSources", async (importOriginal) => ({
  ...(await importOriginal<typeof import("../api/knowledgeSources")>()),
  excludeFromSource: vi.fn(),
}));

const EXCLUDED = "Nothing was excluded.";
const CHANGED = "Nothing was changed.";
const BEHIND = "This server is a release behind and cannot exclude documents yet. Try again after the upgrade.";

function refusal(status: number, code = "", detail: Record<string, unknown> = {}, message = ""): ApiError {
  return new ApiError({ status, code, message, detail: { ...(code ? { code } : {}), ...detail } });
}

describe("a refused change of an exclusion list", () => {
  // Fails when a refusal the server made before any write is worded from its message,
  // gets another refusal's sentence, loses its tail, or reads as a release behind when the
  // server answered about the source or the namespace.
  it("each refusal has its sentence and its tail", () => {
    const cases: [ApiError, "exclude" | "let-in", string, string][] = [
      [
        refusal(422, "VALIDATION_FAILED", { reason: "not_a_copy" }, "add: drive/a.md is not the address"),
        "exclude",
        "This document is no longer a copy of notes.",
        EXCLUDED,
      ],
      [
        refusal(422, "VALIDATION_FAILED", { reason: "list_full" }, "the exclusion list holds at most"),
        "exclude",
        "The exclusion list is full. Let a document back in first.",
        EXCLUDED,
      ],
      [refusal(404, "SOURCE_NOT_FOUND"), "exclude", "This document is no longer a copy of notes.", EXCLUDED],
      [
        refusal(403, "SOURCE_MANAGED_BY_REGISTRANT"),
        "exclude",
        "Only the subject that assigned notes, or a platform administrator, can change what it excludes.",
        EXCLUDED,
      ],
      [
        refusal(403, "SOURCE_MANAGED_BY_REGISTRANT"),
        "let-in",
        "Only the subject that assigned notes, or a platform administrator, can change what it excludes.",
        CHANGED,
      ],
      // A path the server does not serve answers 404 with no code.
      [refusal(404), "exclude", BEHIND, EXCLUDED],
      [
        refusal(404),
        "let-in",
        "This server is a release behind and cannot let documents back in yet. Try again after the upgrade.",
        CHANGED,
      ],
    ];
    for (const [err, action, cause, tail] of cases)
      expect(exclusionErrorWords(err, "notes", action)).toBe(`${cause} ${tail}`);

    // The server's own answer about the namespace: its words, not the release-behind sentence.
    const missing = exclusionErrorWords(
      refusal(404, "RESOURCE_NOT_FOUND", {}, "no namespace 'docs'"),
      "notes",
      "exclude",
    );
    expect(missing).not.toContain("release behind");
    expect(missing).toContain("no namespace 'docs'");
    expect(missing.endsWith(` ${EXCLUDED}`)).toBe(true);

    // A 422 that carries no reason (a server a release behind, a mirrored source's document).
    const plain = exclusionErrorWords(
      refusal(422, "VALIDATION_FAILED", {}, "it has no exclusion list"),
      "notes",
      "exclude",
    );
    expect(plain).toBe(`Not accepted: it has no exclusion list. ${EXCLUDED}`);
    // A reason on another action is not this action's sentence.
    const letIn = exclusionErrorWords(
      refusal(422, "VALIDATION_FAILED", { reason: "list_full" }, "odd"),
      "notes",
      "let-in",
    );
    expect(letIn).toBe(`Not accepted: odd. ${CHANGED}`);

    // Refused before any write: the server marked it safe to resend.
    const busy = exclusionErrorWords(
      refusal(503, "BACKEND_UNAVAILABLE", { retryable: true, category: "capacity" }, "the lease is held"),
      "notes",
      "exclude",
    );
    expect(busy).toContain("the lease is held");
    expect(busy.endsWith(` ${EXCLUDED}`)).toBe(true);
  });

  // Fails when a call that may have written the list is followed by a claim that nothing
  // was written: the op writes the list before it retires the copy.
  it("a failure that may have landed claims nothing", () => {
    const timeout = Object.assign(new Error("signal timed out"), { name: "TimeoutError" });
    const failures: unknown[] = [
      new TypeError("Failed to fetch"),
      timeout,
      refusal(503, "BACKEND_UNAVAILABLE", { retryable: false, category: "dependency" }, "the delete failed"),
      refusal(500, "INTERNAL_ERROR", {}, "boom"),
    ];
    for (const err of failures)
      for (const action of ["exclude", "let-in"] as const) {
        const words = exclusionErrorWords(err, "notes", action);
        expect(words).not.toContain(EXCLUDED);
        expect(words).not.toContain(CHANGED);
        expect(words).not.toBe("");
      }
  });
});

describe("sending a change", () => {
  const ID = { org: "acme", namespace: "docs" };
  const DOC = { source_uri: "drive/a.md", title: "Runbook" };
  let toast: ReturnType<typeof vi.spyOn>;
  let toastErrorLine: ReturnType<typeof vi.spyOn>;
  beforeEach(() => {
    vi.mocked(api.excludeFromSource).mockReset();
    toast = vi.spyOn(toasts, "toast").mockImplementation(() => {});
    toastErrorLine = vi.spyOn(toasts, "toastErrorLine").mockImplementation(() => {});
  });
  afterEach(() => vi.restoreAllMocks());

  // Fails when an exclusion is sent as a removal or the reverse, when the toast claims an
  // effect the server did not confirm, or when one press toasts twice.
  it("sending toasts once and says whether the server took it", async () => {
    vi.mocked(api.excludeFromSource).mockResolvedValue({ name: "notes", excluded: 1, retired: [DOC.source_uri] });
    expect(await sendExclusion(ID, "notes", DOC, "exclude")).toBe(true);
    expect(api.excludeFromSource).toHaveBeenLastCalledWith(ID, "notes", { add: ["drive/a.md"] });
    expect(toast.mock.calls).toEqual([["Excluded Runbook. It left search.", "ok"]]);

    expect(await sendExclusion(ID, "notes", DOC, "let-in")).toBe(true);
    expect(api.excludeFromSource).toHaveBeenLastCalledWith(ID, "notes", { remove: ["drive/a.md"] });
    expect(toast.mock.calls[1]).toEqual(["Runbook is let back in. A full sync of notes was requested.", "ok"]);
    expect(toast).toHaveBeenCalledTimes(2);
    expect(toastErrorLine).not.toHaveBeenCalled();

    const full = refusal(422, "VALIDATION_FAILED", { reason: "list_full" }, "full");
    vi.mocked(api.excludeFromSource).mockRejectedValue(full);
    expect(await sendExclusion(ID, "notes", DOC, "exclude")).toBe(false);
    expect(toastErrorLine.mock.calls).toEqual([
      ["The exclusion list is full. Let a document back in first. Nothing was excluded.", full],
    ]);
    expect(toast).toHaveBeenCalledTimes(2);
  });

  // Fails when a legal hold's refusal of an exclusion reads as a generic failure, loses the
  // admin's way to the hold, or the unread holds' line says something other than nothing saved.
  it("words a legal hold's refusal with the way to the hold", async () => {
    const heldCopy = refusal(423, "LEGAL_HOLD", { hold_ids: ["H-7"], held: [DOC.source_uri], held_count: 1 }, "on H-7");
    vi.mocked(api.excludeFromSource).mockRejectedValue(heldCopy);
    expect(await sendExclusion(ID, "notes", DOC, "exclude")).toBe(false);
    const [[text, kind, opts]] = toast.mock.calls as [string, string, { action?: { label: string } }][];
    expect([text, kind, opts.action?.label]).toEqual(["on H-7", "error", "Open the hold"]);

    vi.mocked(api.excludeFromSource).mockRejectedValue(refusal(503, "HOLDS_UNREADABLE", {}, "x"));
    expect(await sendExclusion(ID, "notes", DOC, "exclude")).toBe(false);
    expect(toast.mock.calls[1]?.[0]).toBe(
      "Loom couldn't check legal holds, so nothing was saved. Try again in a minute.",
    );
    expect(toastErrorLine).not.toHaveBeenCalled();
  });
});
