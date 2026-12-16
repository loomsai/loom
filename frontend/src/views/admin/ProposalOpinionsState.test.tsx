import { act, cleanup, render, screen } from "../../test/rtl";
import userEvent from "@testing-library/user-event";
import { afterEach, describe, expect, it, vi } from "vitest";
import { ApiError } from "../../lib/errors";
import type { CuratorRequest } from "../../api/curator";
import { errorLine } from "../../lib/errorWords";
import { timeOfDay } from "../../lib/format";
import { axeViolations } from "../../test/axe";
import { ENDED_SHOWN_MS, POLL_MS, ProposalOpinionsState, QUEUED_AGE_MS } from "./ProposalOpinionsState";

// The line of the Proposals tab that says how the namespace's newest request for opinions
// stands: its words in each state, when it asks the panel to read again and when it stops.

const MINUTE = 60_000;
const ago = (ms: number) => new Date(Date.now() - ms).toISOString();

/** A request filed a minute ago, as `curator.status` serves it. */
const request = (over: Partial<CuratorRequest> = {}): CuratorRequest => ({
  request_id: "curq-1700000000",
  state: "queued",
  filed_at: ago(MINUTE),
  asked: 3,
  answered: 0,
  calls: 0,
  usd: 0,
  model: "",
  model_title: "",
  ...over,
});

const ASK_AGAIN = "Ask again; if it happens again, an administrator of the deployment checks the curator worker.";

/** What a read of the opinions failed with, and the line's words for it. */
const FAILURE = new Error("no answer");
const WHY = "Couldn't load the model's opinions: no answer";

function show(row: CuratorRequest | null, failure: unknown = null) {
  const onPoll = vi.fn();
  const onRetry = vi.fn();
  const draw = (request: CuratorRequest | null, failed: unknown) => (
    <ProposalOpinionsState request={request} failure={failed} onPoll={onPoll} onRetry={onRetry} />
  );
  const view = render(draw(row, failure));
  const redraw = (next: CuratorRequest | null, failed: unknown = null) => view.rerender(draw(next, failed));
  return { onPoll, onRetry, redraw, line: () => screen.getByRole("status") };
}

function hide(hidden: boolean) {
  Object.defineProperty(document, "hidden", { configurable: true, get: () => hidden });
  document.dispatchEvent(new Event("visibilitychange"));
}

afterEach(() => {
  cleanup();
  vi.useRealTimers();
  hide(false);
});

describe("The state of a request for opinions", () => {
  it("queued says when it was asked and the wait", () => {
    // Fails when a sent request leaves the tab silent until the opinions appear.
    const row = request();
    const { line } = show(row);
    expect(line()).toHaveTextContent(
      `Opinions requested at ${timeOfDay(row.filed_at)}. The curator starts at its next check, within 5 minutes.`,
    );
  });

  it("running says how many proposals the model is reading", () => {
    expect(show(request({ state: "running" })).line()).toHaveTextContent("The model is reading 3 proposals.");
    cleanup();
    expect(show(request({ state: "running", asked: 1 })).line()).toHaveTextContent("The model is reading 1 proposal.");
  });

  it("done says answered of asked and the model's words when fewer", () => {
    // Fails when a request that stopped early reads as complete, or says why without cause.
    const stopped = "The curator's share of the namespace's daily cost cap is spent";
    const { line, redraw } = show(request({ state: "done", answered: 3, model_title: stopped }));
    expect(line().textContent).toBe("3 of 3 proposals got an opinion.");
    redraw(request({ state: "done", answered: 1, model: "over_cap", model_title: stopped }));
    expect(line().textContent).toBe(`1 of 3 proposals got an opinion. ${stopped}.`);
    redraw(request({ state: "done", answered: 1 }));
    expect(line().textContent).toBe("1 of 3 proposals got an opinion.");
  });

  it("done says what the calls cost", () => {
    // Fails when a request that spent money ends with no figure, when one call reads
    // "calls", or when the cost pushes out why the model work stopped early.
    const { line, redraw } = show(request({ state: "done", answered: 3, calls: 3, usd: 0.0123 }));
    expect(line().textContent).toBe("3 of 3 proposals got an opinion, $0.0123 for 3 model calls.");
    redraw(request({ state: "done", asked: 1, answered: 1, calls: 1, usd: 0.004 }));
    expect(line().textContent).toBe("1 of 1 proposal got an opinion, $0.0040 for 1 model call.");
    const stopped = "The curator's share of the namespace's daily cost cap is spent";
    redraw(request({ state: "done", answered: 1, calls: 2, usd: 0.01, model: "over_cap", model_title: stopped }));
    expect(line().textContent).toBe(`1 of 3 proposals got an opinion, $0.0100 for 2 model calls. ${stopped}.`);
  });

  it("done says the cost is unknown for a model with no listed price", () => {
    // Fails when calls the server could not price read as free.
    const { line } = show(request({ state: "done", answered: 3, calls: 3, usd: null }));
    expect(line().textContent).toBe("3 of 3 proposals got an opinion, cost unknown.");
  });

  it("mode changed says what the calls made before it cost", () => {
    // Fails when a request cut short by the mode shows no cost for the calls it had made.
    const left = "The namespace left assist mode before the request finished. Opinions are asked for in assist mode.";
    const { line, redraw } = show(request({ state: "mode_changed", answered: 1, calls: 2, usd: 0.0061 }));
    expect(line().textContent).toBe(`${left} It made 2 model calls, $0.0061.`);
    redraw(request({ state: "mode_changed", answered: 1, calls: 1, usd: null }));
    expect(line().textContent).toBe(`${left} It made 1 model call, cost unknown.`);
  });

  it("expired says the request was dropped and what to do", () => {
    expect(show(request({ state: "expired", filed_at: ago(25 * MINUTE) })).line().textContent).toBe(
      `The request was not started within 20 minutes and was dropped. ${ASK_AGAIN}`,
    );
  });

  it("abandoned says the request stopped and what to do", () => {
    expect(show(request({ state: "abandoned" })).line().textContent).toBe(
      `The request stopped before it finished. ${ASK_AGAIN}`,
    );
  });

  it("mode changed says the namespace left assist mode", () => {
    expect(show(request({ state: "mode_changed" })).line().textContent).toBe(
      "The namespace left assist mode before the request finished. Opinions are asked for in assist mode.",
    );
  });

  it("a failed read keeps the last line and offers Retry", async () => {
    // Fails when a read that failed blanks the line, or leaves no way to read again.
    const { line, redraw, onPoll, onRetry } = show(request({ state: "running" }));
    expect(screen.queryByRole("button", { name: "Retry" })).toBeNull();
    redraw(request({ state: "running" }), FAILURE);
    expect(line().textContent).toBe(`The model is reading 3 proposals. ${WHY}`);
    // Retry is the panel's to answer, which moves the focus; a tick is not.
    await userEvent.click(screen.getByRole("button", { name: "Retry" }));
    expect(onRetry).toHaveBeenCalledTimes(1);
    expect(onPoll).not.toHaveBeenCalled();
  });

  it("a failed read says why, in the server's words", () => {
    // Fails when the line says only that a read failed: the reason and whether to try
    // again are the server's to give.
    const refused = new ApiError({
      status: 503,
      code: "BACKEND_UNAVAILABLE",
      message: "the curator's report is not available",
    });
    const { line } = show(null, refused);
    expect(line().textContent).toBe(`Couldn't load the model's opinions: ${errorLine(refused, { read: true })}`);
    expect(line()).toHaveTextContent("the curator's report is not available");
  });

  it.each<[string, CuratorRequest | null]>([
    ["no request", null],
    ["a request that ended over an hour ago", request({ state: "done", filed_at: ago(ENDED_SHOWN_MS + MINUTE) })],
    ["a state this build has no words for", request({ state: "paused" })],
  ])("a failed read with %s says so, names no request and offers Retry", async (_what, row) => {
    // Fails when a read that failed with no request line to keep leaves the tab silent,
    // or when the failure is worded as a request's.
    const { line, redraw, onRetry } = show(row, FAILURE);
    expect(line().textContent).toBe(WHY);
    await userEvent.click(screen.getByRole("button", { name: "Retry" }));
    expect(onRetry).toHaveBeenCalledTimes(1);
    expect(await axeViolations(document.body)).toEqual([]);
    // The read that answers takes the line and the button away.
    redraw(row);
    expect(line()).toBeEmptyDOMElement();
    expect(screen.queryByRole("button", { name: "Retry" })).toBeNull();
  });

  it("the tab stops reading at a terminal state and at the queued age", () => {
    // Fails on a read after `done`, and on a second read after the queued age has passed.
    vi.useFakeTimers();
    const { onPoll, redraw } = show(request());
    act(() => void vi.advanceTimersByTime(POLL_MS * 2));
    expect(onPoll).toHaveBeenCalledTimes(2);
    redraw(request({ state: "running" }));
    act(() => void vi.advanceTimersByTime(POLL_MS));
    expect(onPoll).toHaveBeenCalledTimes(3);
    redraw(request({ state: "done", answered: 3 }));
    act(() => void vi.advanceTimersByTime(POLL_MS * 10));
    expect(onPoll).toHaveBeenCalledTimes(3);

    // A second request, queued since just under the queued age: it is read once more when
    // that age has passed, and not again while it still reads queued.
    const late = request({ request_id: "curq-1700000900", filed_at: ago(QUEUED_AGE_MS - POLL_MS / 2) });
    redraw(late);
    act(() => void vi.advanceTimersByTime(POLL_MS));
    expect(onPoll).toHaveBeenCalledTimes(4);
    redraw({ ...late });
    act(() => void vi.advanceTimersByTime(POLL_MS * 10));
    expect(onPoll).toHaveBeenCalledTimes(4);
    // The line stays: the request is still the newest.
    expect(screen.getByRole("status")).toHaveTextContent("Opinions requested at");
  });

  it("a hidden page reads nothing", () => {
    // Fails when a tab in the background keeps calling the server.
    vi.useFakeTimers();
    const { onPoll } = show(request({ state: "running" }));
    act(() => hide(true));
    act(() => void vi.advanceTimersByTime(POLL_MS * 4));
    expect(onPoll).not.toHaveBeenCalled();
    // Back in view it reads once, then on its interval.
    act(() => hide(false));
    expect(onPoll).toHaveBeenCalledTimes(1);
    act(() => void vi.advanceTimersByTime(POLL_MS));
    expect(onPoll).toHaveBeenCalledTimes(2);
  });

  it("an older ended request draws nothing", () => {
    // Fails when a request that ended hours ago still heads the tab.
    const { line, redraw, onPoll } = show(
      request({ state: "done", answered: 3, filed_at: ago(ENDED_SHOWN_MS + MINUTE) }),
    );
    expect(line()).toBeEmptyDOMElement();
    redraw(request({ state: "expired", filed_at: ago(ENDED_SHOWN_MS - MINUTE) }));
    expect(line()).not.toBeEmptyDOMElement();
    // An open request is shown whatever its age.
    redraw(request({ state: "running", filed_at: ago(ENDED_SHOWN_MS + MINUTE) }));
    expect(line()).toHaveTextContent("The model is reading 3 proposals.");
    expect(onPoll).not.toHaveBeenCalled();
  });

  it("a namespace with no request draws an empty status region and reads nothing", () => {
    // Fails when the region is mounted with the first line, which a screen reader then
    // does not announce, or when the tab polls with no request open.
    vi.useFakeTimers();
    const { line, onPoll, redraw } = show(null);
    expect(line()).toBeEmptyDOMElement();
    act(() => void vi.advanceTimersByTime(POLL_MS * 4));
    expect(onPoll).not.toHaveBeenCalled();
    // A state this build has no words for draws nothing and reads nothing.
    redraw(request({ state: "paused" }));
    expect(line()).toBeEmptyDOMElement();
    act(() => void vi.advanceTimersByTime(POLL_MS * 4));
    expect(onPoll).not.toHaveBeenCalled();
  });

  it("the line has no accessibility violation", async () => {
    const { redraw } = show(request());
    expect(await axeViolations(document.body)).toEqual([]);
    redraw(request({ state: "running" }), FAILURE);
    expect(await axeViolations(document.body)).toEqual([]);
  });
});
