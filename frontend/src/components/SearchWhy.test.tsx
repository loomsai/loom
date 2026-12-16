import { cleanup, render, screen, within } from "../test/rtl";
import userEvent from "@testing-library/user-event";
import { afterEach, describe, expect, it } from "vitest";
import type { SearchHit } from "../api";
import { axeViolations } from "../test/axe";
import { SearchScores, SearchWhy } from "./SearchWhy";

// A ranked hit's similarity and score, shown in the row's meta line, and its "Why this
// result": an info button after the meta whose popover says the rank, similarity, blended
// score and the signed ranking terms.

const hit = (over: Partial<SearchHit> = {}): SearchHit => ({
  memory_key: "k1",
  memory_type: "semantic",
  content_excerpt: "the user prefers oat milk",
  distance: 0.38,
  similarity: 0.62,
  rank_score: 0.71,
  confidence: 0.9,
  ...over,
});

const open = async () => {
  await userEvent.click(screen.getByRole("button", { name: "Why this result" }));
  return screen.findByTestId("search-why");
};

describe("SearchWhy", () => {
  afterEach(cleanup);

  it("shows the server's suggested action and reasons for the returned hit", async () => {
    const guidance = { next_step: "recheck_source", reasons: ["code_recheck_needed", "human_review_current"] };
    render(<SearchWhy rank={1} hit={hit({ use_guidance: guidance })} />);
    const why = await open();
    expect(why).toHaveTextContent("Matched text: the user prefers oat milk");
    expect(why).toHaveTextContent("Suggested use: recheck source");
    expect(why).toHaveTextContent("code recheck needed, human review current");
  });

  // Fails when the popover drops the dispute object on the way to the label.
  it("renders the chip from the hit's guidance", async () => {
    const use_guidance = {
      next_step: "clarify_dispute",
      reasons: ["dispute_unresolved"],
      dispute: "unresolved",
      definition_dispute: {
        state: "suspected",
        names: ["active user"],
        applies_to: {},
        others: [
          {
            memory_key: "definition/active-user-finance",
            memory_id: "m-2",
            content_sha256: "b".repeat(64),
            actor: "human:dana@example.com",
            term: "Active User",
            applies_to: {},
            body: "Signed in during the last 90 days.",
          },
        ],
        incomplete: false,
      },
    };
    render(<SearchWhy rank={1} hit={hit({ use_guidance })} />);
    const why = await open();
    expect(within(why).getByText("Disputed")).toBeInTheDocument();
    await userEvent.click(within(why).getByRole("button", { name: "Other definitions (1)" }));
    expect(why).toHaveTextContent("definition/active-user-finance");
    expect(why).toHaveTextContent("Signed in during the last 90 days.");
  });

  it("shows suggested use without a matched-text line when the excerpt is empty", async () => {
    const guidance = { next_step: "recheck_source", reasons: ["code_recheck_needed"] };
    render(<SearchWhy rank={1} hit={hit({ content_excerpt: "", use_guidance: guidance })} />);
    const why = await open();
    expect(why).toHaveTextContent("Suggested use: recheck source");
    expect(why).not.toHaveTextContent("Matched text:");
  });

  it("is one button until opened; the popover shows rank, similarity, score and the terms by magnitude", async () => {
    const { container } = render(
      <SearchWhy
        rank={3}
        hit={hit({
          explanation: "fact hit from namespace alice; similarity=0.62; rank_score=0.71; mode=hybrid",
          score_components: {
            rank_score: 0.71,
            key_match_boost_effective: 0.12,
            date_proximity_boost: -0.05,
            semantic: 0.25,
          },
        })}
      />,
    );
    expect(screen.queryByTestId("search-why")).toBeNull();
    const why = await open();
    expect(why).toHaveTextContent("#3");
    expect(why).toHaveTextContent("similarity 0.62");
    expect(why).toHaveTextContent("score 0.71");
    // Terms by |value|: semantic 0.25, key match 0.12, date proximity -0.05.
    expect(why.textContent).toMatch(/semantic \+0\.25.*key match \+0\.12.*date proximity -0\.05/);
    // The server's note is in the popover as written, flattened to one line.
    expect(why).toHaveTextContent("fact hit from namespace alice");
    expect(await axeViolations(container.ownerDocument.body)).toEqual([]);
  });

  it("shows a reranker's move in places, not as a score", async () => {
    render(<SearchWhy rank={1} hit={hit({ score_components: { rerank_from: 4, rerank_delta: 3, semantic: 0.25 } })} />);
    const why = await open();
    expect(why.textContent).toMatch(/reranked \+3(?!\.)/);
    expect(why.textContent).not.toMatch(/rerank from/);
  });

  it("marks a term that pushed the hit down", async () => {
    render(<SearchWhy rank={1} hit={hit({ score_components: { reinforcement: -0.2 } })} />);
    await open();
    const chip = screen.getByText(/reinforcement -0\.20/);
    expect(chip.closest('[class*="state_warning"]')).not.toBeNull();
  });

  it("says so when the server reported no ranking terms", async () => {
    render(<SearchWhy rank={1} hit={hit()} />);
    expect(await open()).toHaveTextContent("No ranking terms reported");
  });

  it("says a keyword row holds the typed text", async () => {
    render(<SearchWhy contains="refund" />);
    expect(await open()).toHaveTextContent('Contains "refund"');
  });
});

describe("SearchScores", () => {
  afterEach(cleanup);

  it("shows a hit's similarity and score", () => {
    render(<SearchScores hit={hit()} />);
    expect(screen.getByTestId("search-score")).toHaveTextContent("similarity 0.62 · score 0.71");
  });

  it("leaves out the similarity when it is not a number", () => {
    render(<SearchScores hit={hit({ similarity: Number.NaN })} />);
    expect(screen.getByTestId("search-score")).toHaveTextContent(/^score 0\.71$/);
  });

  it("leaves out the score when it is not a number", () => {
    render(<SearchScores hit={hit({ rank_score: Number.NaN })} />);
    expect(screen.getByTestId("search-score")).toHaveTextContent(/^similarity 0\.62$/);
  });

  it("renders nothing when neither score is a number", () => {
    render(<SearchScores hit={hit({ similarity: Number.NaN, rank_score: Number.NaN })} />);
    expect(screen.queryByTestId("search-score")).toBeNull();
  });
});
