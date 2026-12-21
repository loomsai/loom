import { cleanup, render, screen, waitFor } from "../test/rtl";
import userEvent from "@testing-library/user-event";
import { afterEach, describe, expect, it, vi } from "vitest";
import type { DiscussionDocument, DiscussionTurn, KnowledgeDocument } from "../api";
import { ApiError } from "../lib/errors";
import { axeViolations } from "../test/axe";
import { DiscussionTurns } from "./DiscussionTurns";

// The Library's turn list: the precision line, a meeting's one link above the list, a chat's
// link on each row, the absolute time said in the DOM, and later pages on request.

vi.mock("../api", async (importOriginal) => {
  const actual = await importOriginal<typeof import("../api")>();
  return { ...actual, getKnowledge: vi.fn() };
});
import { getKnowledge } from "../api";

afterEach(() => {
  cleanup();
  vi.mocked(getKnowledge).mockReset();
});

const CONTENT = "👋 Ana: hello\n\nBen: picking up where we stopped.";
const PLACE = { org: "acme", namespace: "team" };

const turn = (more: Partial<DiscussionTurn> = {}): DiscussionTurn => ({
  turn_id: 1,
  speaker: "Ana",
  offset_start_ms: 754_000,
  offset_end_ms: 760_000,
  recording_file: 1,
  said_at: "2026-11-03T14:12:00Z",
  permalink: "",
  char_start: 2,
  char_end: 12,
  ...more,
});

const discussion = (more: Partial<DiscussionDocument> = {}): DiscussionDocument => ({
  kind: "meeting",
  title: "Weekly",
  topic: "",
  item_time: "2026-11-03T14:00:00Z",
  recording_link: null,
  recording_files: 1,
  time_precision: "turn",
  confidence_available: false,
  low_confidence_spans: [],
  participants: [],
  turns: [],
  next_turns_cursor: null,
  ...more,
});

const answer = (d: DiscussionDocument, more: Partial<KnowledgeDocument> = {}): KnowledgeDocument => ({
  found: true,
  source_uri: "zoom://m/1",
  content: CONTENT,
  discussion: d,
  ...more,
});

const show = (d: DiscussionDocument, sourceLink?: string) =>
  render(<DiscussionTurns place={PLACE} sourceUri="zoom://m/1" discussion={d} sourceLink={sourceLink} />);

describe("DiscussionTurns", () => {
  it("lists a recording's turns under one link that opens at the start", async () => {
    const d = discussion({ recording_link: "https://zoom.us/rec/share/abc" });
    vi.mocked(getKnowledge).mockResolvedValue(answer({ ...d, turns: [turn()] }));
    const { container } = show(d);
    expect(await screen.findByText("Ana: hello")).toBeInTheDocument();
    expect(getKnowledge).toHaveBeenCalledWith(PLACE, "zoom://m/1", expect.objectContaining({ includeTurns: true }));
    const links = screen.getAllByRole("link", { name: /^Open recording/ });
    expect(links).toHaveLength(1);
    expect(screen.getByText("Opens at the start.")).toBeInTheDocument();
    expect(screen.getByText("12:34 into the recording")).toBeInTheDocument();
    expect(container.textContent).not.toContain("into it");
    // The absolute time is text a screen reader reads, not only a tooltip.
    expect(container.textContent).toContain("14:12 UTC");
    expect(await axeViolations(container)).toEqual([]);
  });

  it("says a recording source's links are off, and a Zoom link may ask for the passcode", async () => {
    const off = discussion();
    vi.mocked(getKnowledge).mockResolvedValue(answer({ ...off, turns: [turn()] }));
    render(<DiscussionTurns place={PLACE} sourceUri="zoom://m/1" discussion={off} recordingLinks={false} />);
    expect(await screen.findByText("No link: recording links are off for this source")).toBeInTheDocument();
    cleanup();
    const on = discussion({ recording_link: "https://zoom.us/rec/share/abc" });
    vi.mocked(getKnowledge).mockResolvedValue(answer({ ...on, turns: [turn()] }));
    render(<DiscussionTurns place={PLACE} sourceUri="zoom://m/1" discussion={on} recordingLinks />);
    expect(
      await screen.findByText("People outside the host's Zoom account may be asked for the recording's passcode."),
    ).toBeInTheDocument();
    expect(screen.queryByText(/recording links are off/)).toBeNull();
  });

  it("shows an upload's link with no passcode line", async () => {
    const d = discussion({ recording_link: "https://zoom.us/rec/share/abc" });
    vi.mocked(getKnowledge).mockResolvedValue(answer({ ...d, turns: [turn()] }));
    show(d);
    expect(await screen.findByText("Opens at the start.")).toBeInTheDocument();
    expect(screen.queryByText(/passcode/)).toBeNull();
  });

  it("names the recording a later part's turn is in", async () => {
    const d = discussion({ recording_files: 2 });
    vi.mocked(getKnowledge).mockResolvedValue(
      answer({ ...d, turns: [turn({ offset_start_ms: 5000, recording_file: 2 })] }),
    );
    show(d);
    expect(await screen.findByText("0:05 into recording 2 of 2")).toBeInTheDocument();
    expect(
      screen.getByText(/This meeting has 2 recordings because recording was stopped and started/),
    ).toBeInTheDocument();
    expect(screen.queryByRole("link")).toBeNull();
    expect(screen.queryByText("Opens at the start.")).toBeNull();
  });

  it("says what each precision gives", async () => {
    vi.mocked(getKnowledge).mockResolvedValue(answer(discussion({ time_precision: "section" })));
    show(discussion({ time_precision: "section" }));
    expect(
      await screen.findByText("This transcript has no turn times yet: citations name its 5-minute section."),
    ).toBeInTheDocument();
    cleanup();
    const drive = discussion({ time_precision: "marker", recording_files: 0 });
    vi.mocked(getKnowledge).mockResolvedValue(
      answer({ ...drive, turns: [turn({ offset_end_ms: null, recording_file: 0, said_at: null })] }),
    );
    show(drive, "https://docs.google.com/document/d/x");
    expect(await screen.findByText("12:34 into the meeting")).toBeInTheDocument();
    expect(screen.getByText("Times are the transcript's time markers; turns have no end time.")).toBeInTheDocument();
    expect(screen.getByRole("link", { name: /^Open transcript in Drive/ })).toBeInTheDocument();
  });

  it("links each chat message on its own row", async () => {
    const d = discussion({ kind: "chat", recording_files: 0 });
    const message = (n: number) =>
      turn({
        turn_id: n,
        offset_start_ms: null,
        offset_end_ms: null,
        recording_file: 0,
        permalink: `https://acme.slack.com/archives/C1/p${n}`,
      });
    vi.mocked(getKnowledge).mockResolvedValue(answer({ ...d, turns: [message(1), message(2)] }));
    show(d);
    await waitFor(() => expect(screen.getAllByRole("link", { name: /^Open in Slack/ })).toHaveLength(2));
    expect(screen.queryByText(/into the recording/)).toBeNull();
  });

  it("labels a bot's message and not a person's", async () => {
    const d = discussion({ kind: "chat", recording_files: 0 });
    const message = { offset_start_ms: null, offset_end_ms: null, recording_file: 0 };
    vi.mocked(getKnowledge).mockResolvedValue(
      answer({
        ...d,
        turns: [
          turn({ ...message, author_kind: "person" }),
          turn({ ...message, turn_id: 2, speaker: "Monitor", author_kind: "bot", char_start: 14, char_end: 48 }),
        ],
      }),
    );
    const { container } = show(d);
    const [ana, monitor] = await screen.findAllByRole("listitem");
    expect(monitor).toHaveTextContent(/^MonitorBot/);
    expect(ana).not.toHaveTextContent("Bot");
    expect(screen.getAllByText("Bot")).toHaveLength(1);
    expect(await axeViolations(container)).toEqual([]);
  });

  it("reads the next page on request", async () => {
    const d = discussion();
    vi.mocked(getKnowledge)
      .mockResolvedValueOnce(answer({ ...d, turns: [turn()], next_turns_cursor: "c1" }))
      .mockResolvedValueOnce(
        answer({ ...d, turns: [turn({ turn_id: 2, speaker: "Ben", char_start: 14, char_end: 48 })] }),
      );
    show(d);
    await userEvent.click(await screen.findByRole("button", { name: "Show more turns" }));
    expect(await screen.findByText("Ben: picking up where we stopped.")).toBeInTheDocument();
    expect(screen.getByText("Ana: hello")).toBeInTheDocument();
    expect(getKnowledge).toHaveBeenLastCalledWith(PLACE, "zoom://m/1", expect.objectContaining({ turnsCursor: "c1" }));
    expect(screen.queryByRole("button", { name: "Show more turns" })).toBeNull();
  });

  it("starts again from the first page when a write moved the cursor's revision", async () => {
    const d = discussion();
    vi.mocked(getKnowledge)
      .mockResolvedValueOnce(answer({ ...d, turns: [turn()], next_turns_cursor: "c1" }))
      .mockRejectedValueOnce(new ApiError({ status: 400, code: "CURSOR_FILTERS_CHANGED", message: "stale" }))
      .mockResolvedValueOnce(
        answer({ ...d, turns: [turn({ char_start: 0, char_end: 16 })] }, { content: "Zed: newer words\n\nAna: hi" }),
      );
    show(d);
    await userEvent.click(await screen.findByRole("button", { name: "Show more turns" }));
    expect(await screen.findByText("Zed: newer words")).toBeInTheDocument();
    expect(screen.queryByText("Ana: hello")).toBeNull();
    expect(screen.queryByRole("alert")).toBeNull();
    expect(getKnowledge).toHaveBeenCalledTimes(3);
    expect(vi.mocked(getKnowledge).mock.calls[2][2]).toMatchObject({ turnsCursor: undefined });
    expect(screen.queryByRole("button", { name: "Show more turns" })).toBeNull();
  });

  it("slices each turn from the text its own read served", async () => {
    // Written since the preview read it: the turns' ranges count the newer text.
    const d = discussion();
    vi.mocked(getKnowledge).mockResolvedValue(
      answer({ ...d, turns: [turn({ char_start: 0, char_end: 16 })] }, { content: "Zed: newer words\n\nAna: hi" }),
    );
    show(d);
    expect(await screen.findByText("Zed: newer words")).toBeInTheDocument();
  });

  it("says when the server lists no turns", async () => {
    vi.mocked(getKnowledge).mockResolvedValue({
      found: true,
      source_uri: "zoom://m/1",
      ignored_args: ["include_turns"],
    });
    show(discussion());
    expect(await screen.findByText("This server lists no turns yet.")).toBeInTheDocument();
  });

  it("shows emails beside names only when the server sent them", async () => {
    const d = discussion({
      participants: [
        { name: "Ana Ruiz", email: "ana@acme.com" },
        { name: "Ben Cole", email: null },
      ],
    });
    vi.mocked(getKnowledge).mockResolvedValue(answer(d));
    show(d);
    expect(await screen.findByText("Participants: Ana Ruiz (ana@acme.com), Ben Cole")).toBeInTheDocument();
  });

  it("marks the words a transcript's vendor scored low and lists them under the turn", async () => {
    // "Ben: we ship Rusk, eighteen." after the first turn; "Rusk" and "eighteen" scored low.
    const content = `${CONTENT}\n\nBen: we ship Rusk, eighteen.`;
    const d = discussion({ confidence_available: true });
    const spans = [
      { char_start: 62, char_end: 66, asr_confidence: 0.42, offset_ms: 760_000 },
      { char_start: 68, char_end: 76, asr_confidence: 0.31, offset_ms: 761_000 },
    ];
    vi.mocked(getKnowledge).mockResolvedValue(
      answer(
        {
          ...d,
          low_confidence_spans: spans,
          turns: [turn(), turn({ turn_id: 2, speaker: "Ben", char_start: 49, char_end: 77, offset_start_ms: 756_000 })],
        },
        { content },
      ),
    );
    const { container } = show(d);
    expect(
      await screen.findByText("Low confidence: Rusk (0.42) at 12:40, eighteen (0.31) at 12:41. Check the recording."),
    ).toBeInTheDocument();
    const marks = container.querySelectorAll("mark");
    expect([...marks].map((m) => m.textContent)).toEqual([
      "Rusk (low confidence 0.42, check the recording)",
      "eighteen (low confidence 0.31, check the recording)",
    ]);
    // The note is text a screen reader reads in place, not only the pointer's tooltip.
    expect(marks[0].querySelector(".sr-only")?.textContent).toBe(" (low confidence 0.42, check the recording)");
    // Only the turn that holds the words lists them.
    expect(screen.getAllByText(/^Low confidence:/)).toHaveLength(1);
    expect(screen.queryByText("This store gives no confidence scores.")).toBeNull();
    expect(await axeViolations(container)).toEqual([]);
  });

  it("keeps each page's spans for its own turns", async () => {
    const content = `${CONTENT}\n\nBen: we ship Rusk.`;
    const d = discussion({ confidence_available: true });
    vi.mocked(getKnowledge)
      .mockResolvedValueOnce(answer({ ...d, turns: [turn()], next_turns_cursor: "c1" }, { content }))
      .mockResolvedValueOnce(
        answer(
          {
            ...d,
            low_confidence_spans: [{ char_start: 62, char_end: 66, asr_confidence: 0.42, offset_ms: -1 }],
            turns: [turn({ turn_id: 2, speaker: "Ben", char_start: 49, char_end: 67, offset_start_ms: 756_000 })],
          },
          { content },
        ),
      );
    show(d);
    await userEvent.click(await screen.findByRole("button", { name: "Show more turns" }));
    // No offset of its own: the time the turn starts.
    expect(await screen.findByText("Low confidence: Rusk (0.42) at 12:36. Check the recording.")).toBeInTheDocument();
  });

  it("says when a meeting's store gives no confidence scores", async () => {
    const d = discussion();
    vi.mocked(getKnowledge).mockResolvedValue(answer({ ...d, turns: [turn()] }));
    show(d);
    expect(await screen.findByText("This store gives no confidence scores.")).toBeInTheDocument();
    cleanup();
    const chat = discussion({ kind: "chat", recording_files: 0 });
    vi.mocked(getKnowledge).mockResolvedValue(answer({ ...chat, turns: [turn({ offset_start_ms: null })] }));
    show(chat);
    expect(await screen.findByText("Ana: hello")).toBeInTheDocument();
    expect(screen.queryByText("This store gives no confidence scores.")).toBeNull();
  });

  it("shows no link for a recording without one", async () => {
    const d = discussion();
    vi.mocked(getKnowledge).mockResolvedValue(answer({ ...d, turns: [turn()] }));
    show(d);
    expect(await screen.findByText("Ana: hello")).toBeInTheDocument();
    expect(screen.queryByRole("link")).toBeNull();
    expect(screen.queryByText("Opens at the start.")).toBeNull();
  });
});
