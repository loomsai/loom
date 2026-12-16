import { cleanup, render, screen } from "../test/rtl";
import { afterEach, describe, expect, it } from "vitest";
import type { DiscussionHit, DiscussionTurn } from "../api";
import { axeViolations } from "../test/axe";
import {
  DiscussionCitation,
  DiscussionCitationLink,
  DiscussionExcerpt,
  discussionLabel,
  LowConfidenceLine,
} from "./DiscussionCitation";

// Who said a search row's passage and when: the speakers the agent's label lists, where the
// passage plays, a chat's time in words a screen reader reads, and the link with the time to
// go to beside it.

afterEach(cleanup);

const turn = (more: Partial<DiscussionTurn> = {}): DiscussionTurn => ({
  turn_id: 1,
  speaker: "Ben",
  offset_start_ms: 754_000,
  offset_end_ms: 760_000,
  recording_file: 1,
  said_at: "2026-11-03T14:12:00Z",
  permalink: "",
  char_start: 0,
  char_end: 20,
  ...more,
});

const hit = (more: Partial<DiscussionHit> = {}): DiscussionHit => ({
  kind: "meeting",
  title: "Weekly",
  topic: "",
  item_time: "2026-11-03T14:00:00Z",
  recording_link: null,
  recording_files: 1,
  time_precision: "turn",
  confidence_available: false,
  low_confidence_spans: [],
  offset_text: "12:34 into the recording",
  turns: [turn(), turn({ turn_id: 3, speaker: "Ana", offset_start_ms: 765_000, offset_end_ms: 771_000 })],
  turn_count: 3,
  speakers: ["Ben", "Ana"],
  turns_truncated: false,
  ...more,
});

const line = (d: DiscussionHit) => render(<DiscussionCitation discussion={d} />).container.textContent;

describe("DiscussionCitation", () => {
  it("names a meeting passage's speakers and where it plays", () => {
    expect(line(hit())).toBe("Ben, Ana · 12:34–12:51 into the recording");
  });

  it("lists three speakers, then how many more", () => {
    expect(line(hit({ speakers: ["Ben", "Ana", "Cy", "Dee"] }))).toBe(
      "Ben, Ana, Cy and 1 more · 12:34–12:51 into the recording",
    );
  });

  it("gives only the first offset across recording files, and names a later file", () => {
    const across = hit({
      recording_files: 2,
      turns: [
        turn({ offset_start_ms: 1_198_000, offset_end_ms: 1_200_000 }),
        turn({ turn_id: 4, speaker: "Ana", recording_file: 2, offset_start_ms: 3_000, offset_end_ms: 9_000 }),
      ],
    });
    expect(line(across)).toBe("Ben, Ana · 19:58 into recording 1 of 2");
    cleanup();
    const later = hit({
      recording_files: 2,
      speakers: ["Ben"],
      turns: [turn({ recording_file: 2, offset_start_ms: 5_000, offset_end_ms: 21_000 })],
    });
    expect(line(later)).toBe("Ben · 0:05–0:21 into recording 2 of 2");
  });

  it("gives a Meet export's time marker and a section nothing more", () => {
    const marker = hit({
      time_precision: "marker",
      recording_files: 0,
      speakers: ["Ben"],
      turns: [turn({ offset_end_ms: null, recording_file: 0 })],
    });
    expect(line(marker)).toBe("Ben · 12:34 into the meeting");
    cleanup();
    const section = hit({ time_precision: "section", turns: [], speakers: [], turn_count: 0 });
    expect(render(<DiscussionCitation discussion={section} />).container.innerHTML).toBe("");
  });

  it("says a chat message's time in words a screen reader reads", async () => {
    const chat = hit({
      kind: "chat",
      recording_files: 0,
      speakers: ["Ana"],
      turns: [turn({ speaker: "Ana", offset_start_ms: null, offset_end_ms: null, recording_file: 0 })],
    });
    const { container } = render(<DiscussionCitation discussion={chat} />);
    expect(container.textContent).toMatch(/^Ana · /);
    expect(container.textContent).toContain("14:12 UTC");
    expect(discussionLabel(chat)).toMatch(/^Ana · .*14:12 UTC$/);
    expect(await axeViolations(container)).toEqual([]);
  });
});

describe("DiscussionCitationLink", () => {
  it("opens the recording and says where to go in it, beside the link", async () => {
    const d = hit({ recording_link: "https://zoom.us/rec/share/xyz" });
    const { container } = render(<DiscussionCitationLink discussion={d} name="Weekly" id="row-0" />);
    const link = screen.getByRole("link", { name: "Open recording: Weekly (opens in a new tab)" });
    expect(link).toHaveAttribute("href", "https://zoom.us/rec/share/xyz");
    const goTo = screen.getByText("then go to 12:34");
    expect(link.getAttribute("aria-describedby")).toBe(goTo.id);
    expect(link).not.toContainElement(goTo);
    expect(await axeViolations(container)).toEqual([]);
  });

  it("links a chat's first cited message and nothing for a link that fails the check", () => {
    const message = "https://acme.slack.com/archives/C1/p1";
    const chat = hit({ kind: "chat", turns: [turn({ permalink: message, offset_start_ms: null })] });
    render(<DiscussionCitationLink discussion={chat} name="general" id="row-1" />);
    const link = screen.getByRole("link", { name: /^Open in Slack/ });
    expect(link).toHaveAttribute("href", message);
    expect(link).not.toHaveAttribute("aria-describedby");
    cleanup();
    const unsafe = hit({ recording_link: "http://zoom.us/rec/share/xyz" });
    const { container } = render(<DiscussionCitationLink discussion={unsafe} name="Weekly" id="row-2" />);
    expect(container.innerHTML).toBe("");
  });
});

describe("DiscussionExcerpt and LowConfidenceLine", () => {
  // A hit's content and the spans its vendor scored low, counted in that content.
  const CONTENT = "Ben: we ship   Rusk,\n\neighteen 😀 units.";
  const spans = [
    { char_start: 15, char_end: 19, asr_confidence: 0.42, offset_ms: 760_000 },
    { char_start: 22, char_end: 30, asr_confidence: 0.31, offset_ms: -1 },
  ];
  const scored = hit({
    confidence_available: true,
    low_confidence_spans: spans,
    turns: [turn({ char_start: 0, char_end: 39, offset_start_ms: 756_000 })],
  });

  it("marks the spans in the row's excerpt, its whitespace collapsed", async () => {
    const { container } = render(
      <p>
        <DiscussionExcerpt content={CONTENT} discussion={scored} max={280} />
      </p>,
    );
    const marks = [...container.querySelectorAll("mark")];
    expect(marks.map((m) => m.firstChild?.textContent)).toEqual(["Rusk", "eighteen"]);
    expect(marks[0].textContent).toBe("Rusk (low confidence 0.42, check the recording)");
    const shown = [...container.querySelectorAll("mark .sr-only")].reduce(
      (text, note) => text.replace(note.textContent ?? "", ""),
      container.textContent ?? "",
    );
    expect(shown).toBe("Ben: we ship Rusk, eighteen 😀 units.");
    expect(await axeViolations(container)).toEqual([]);
  });

  it("cuts the excerpt where the plain one is cut", () => {
    const { container } = render(
      <p>
        <DiscussionExcerpt content={CONTENT} discussion={scored} max={17} />
      </p>,
    );
    const marks = [...container.querySelectorAll("mark")];
    expect(marks.map((m) => m.firstChild?.textContent)).toEqual(["Rus"]);
    expect(container.textContent?.endsWith("…")).toBe(true);
  });

  it("lists the words with their scores and where they are said", () => {
    const { container } = render(<LowConfidenceLine content={CONTENT} discussion={scored} />);
    // The second span has no offset of its own: the time its turn starts.
    expect(container.textContent).toBe(
      "Low confidence: Rusk (0.42) at 12:40, eighteen (0.31) at 12:36. Check the recording.",
    );
    cleanup();
    const none = render(<LowConfidenceLine content={CONTENT} discussion={hit()} />);
    expect(none.container.innerHTML).toBe("");
  });
});
