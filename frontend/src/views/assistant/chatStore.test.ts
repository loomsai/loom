import { describe, expect, it } from "vitest";
import { ApiError } from "../../lib/errors";
import { humanizeError } from "../../lib/errorWords";
import { NO_READ_WORDS, endAnnouncement, nextStepWords, refusalReason, turnFailure } from "./chatStore";

describe("endAnnouncement", () => {
  it("says the end with the label, or alone with none", () => {
    expect(endAnnouncement({ label: "Couldn't confirm: it gives no sources", allFound: false, saidDone: false })).toBe(
      "The answer is complete. Couldn't confirm: it gives no sources.",
    );
    expect(endAnnouncement({ label: "", allFound: false, saidDone: false })).toBe("The answer is complete.");
  });

  it("says a fully confirmed label with the end when the end was not said yet", () => {
    expect(endAnnouncement({ label: "Checked against what Loom holds", allFound: true, saidDone: false })).toBe(
      "The answer is complete. Checked against what Loom holds.",
    );
  });

  it("after the end was said, says only a label not fully confirmed", () => {
    expect(endAnnouncement({ label: "Couldn't confirm: it gives no sources", allFound: false, saidDone: true })).toBe(
      "Couldn't confirm: it gives no sources.",
    );
    expect(endAnnouncement({ label: "Checked against what Loom holds", allFound: true, saidDone: true })).toBe("");
    expect(endAnnouncement({ label: "", allFound: false, saidDone: true })).toBe("");
  });
});

const failed = (status: number, detail: Record<string, unknown>, requestId = "") =>
  new ApiError({
    status,
    code: String(detail.code ?? ""),
    message: String(detail.message ?? ""),
    detail,
    requestId,
  });

describe("turnFailure", () => {
  it("is Loom's next step with the request id", () => {
    const tool = failed(
      0,
      {
        code: "ASSISTANT_UPSTREAM_FAILED",
        reason: "tool_failed",
        message: "an assistant tool failed or was refused",
        next_step: "A search or the model failed; try again in a minute.",
        retryable: true,
      },
      "r-1",
    );
    expect(turnFailure(tool, false)).toBe("A search or the model failed; try again in a minute. Request id r-1.");
    const subject = failed(
      403,
      {
        code: "AUTH_INSUFFICIENT",
        reason: "subject_refused",
        message: "the person this request acts for is refused",
        next_step: "You don't have access to these sources.",
      },
      "r-2",
    );
    expect(turnFailure(subject, true)).toBe("You don't have access to these sources. Request id r-2.");
  });

  it("is the next step alone when the response carried no request id", () => {
    const detail = {
      code: "ANSWER_ALREADY_STARTED",
      reason: "running",
      next_step: "This question is already being answered; use that answer.",
    };
    expect(turnFailure(failed(409, detail, "r-4"), true)).toBe(
      "This question is already being answered; use that answer. Request id r-4.",
    );
    expect(turnFailure(failed(409, detail), true)).toBe("This question is already being answered; use that answer.");
  });

  it("tells a person without read on the namespace to ask its admins, as a turn line", () => {
    const noRead = failed(
      403,
      {
        code: "AUTH_INSUFFICIENT",
        reason: "no_read",
        message: "the caller cannot read 'team' in 'acme'",
        next_step: "The assistant is misconfigured; the team has been told.",
      },
      "r-3",
    );
    expect(nextStepWords(noRead)).toBe(`${NO_READ_WORDS} Request id r-3.`);
    expect(turnFailure(noRead, true)).toBe(
      "You can't read this namespace; ask one of its admins for access. Request id r-3.",
    );
    expect(refusalReason(noRead)).toBeNull();
  });

  it("says a refused credential ended the session, not that the setup is wrong", () => {
    const expired = failed(
      401,
      {
        code: "AUTH_INVALID",
        message: "token expired",
        next_step: "The assistant is misconfigured; the team has been told.",
      },
      "r-6",
    );
    expired.sessionEnded = true;
    expect(nextStepWords(expired)).toBeNull();
    expect(turnFailure(expired, true)).toBe("Your session ended — sign in again.");
  });

  it("keeps the dashboard's words where Loom sent no next step", () => {
    const older = failed(503, { code: "ASSISTANT_UPSTREAM_FAILED", message: "the model failed" });
    expect(nextStepWords(older)).toBeNull();
    expect(turnFailure(older, true)).toBe(humanizeError(older, { read: true }));
    const ended = new ApiError({ status: 0, code: "STREAM_ENDED", message: "cut", requestId: "r-5" });
    expect(turnFailure(ended, false)).toBe("The answer stopped before it finished. Your question is kept.");
  });
});
