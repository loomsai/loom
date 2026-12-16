import { describe, expect, it } from "vitest";
import type { CuratorRequest } from "../api/curator";
import { cutSentence, needNewOpinion, requestCost, requestMade } from "./curatorWords";

const request = (over: Partial<CuratorRequest>): CuratorRequest => ({
  request_id: "req-1",
  state: "done",
  filed_at: "2026-01-02 03:04:05.000",
  asked: 3,
  answered: 3,
  calls: 0,
  usd: 0,
  model: "",
  model_title: "",
  ...over,
});

describe("The words of the curator's report", () => {
  // Fails if a folded list names no count, or a list drawn whole below the limit says it
  // is cut.
  it("a folded list says how many rows it shows of those listed", () => {
    expect(cutSentence(10, 37, 50)).toBe("Showing 10 of 37.");
    expect(cutSentence(37, 37, 50)).toBe("");
    expect(cutSentence(8, 8, 50)).toBe("");
  });

  // Fails if a list as long as the tab asked for reads as every finding of the section: the
  // answer carries no total.
  it("a list as long as the limit is never said to be whole", () => {
    expect(cutSentence(10, 50, 50)).toBe("Showing 10 of at least 50.");
    expect(cutSentence(50, 50, 50)).toBe("Showing the first 50. Settle these to list the rest.");
  });

  // Fails if a request that made calls names no cost, if one call reads "calls", if a
  // model with no listed price reads as $0, or if a request the model never took names a
  // cost of nothing.
  it("a request's cost names its calls, or says the cost is unknown", () => {
    const five = request({ calls: 5, usd: 0.0123 });
    expect(requestCost(five)).toBe(", $0.0123 for 5 model calls");
    expect(requestMade(five)).toBe(" It made 5 model calls, $0.0123.");

    const one = request({ calls: 1, usd: 0.002 });
    expect(requestCost(one)).toBe(", $0.0020 for 1 model call");
    expect(requestMade(one)).toBe(" It made 1 model call, $0.0020.");

    const unpriced = request({ calls: 2, usd: null });
    expect(requestCost(unpriced)).toBe(", cost unknown");
    expect(requestMade(unpriced)).toBe(" It made 2 model calls, cost unknown.");

    const none = request({ calls: 0, usd: 0 });
    expect(requestCost(none)).toBe("");
    expect(requestMade(none)).toBe("");
  });

  // Fails if one proposal "need" a new opinion, or if no proposal draws a line.
  it("one proposal needs, several need, a new opinion", () => {
    expect(needNewOpinion(1)).toBe("1 needs a new opinion.");
    expect(needNewOpinion(3)).toBe("3 need a new opinion.");
    expect(needNewOpinion(0)).toBe("");
    expect(needNewOpinion(undefined)).toBe("");
  });
});
