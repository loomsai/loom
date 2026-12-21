/**
 * A source's archive as its namespace admin sets it: the date's label is "Archived on",
 * the CLI's `--archived-on` in words; a save sends the changed fields of `archived_on` and
 * `preferred_sources` in one card change, and "" for an emptied date; a sibling source not
 * yet listed is offered as a replacement; a refusal, or an answer that names the fields as
 * ignored, is shown and nothing is reported saved.
 */
import { cleanup, render, screen, waitFor } from "../test/rtl";
import userEvent from "@testing-library/user-event";
import { afterEach, describe, expect, it, vi } from "vitest";

vi.mock("../api/knowledgeSources", async (importOriginal) => ({
  ...(await importOriginal<typeof import("../api/knowledgeSources")>()),
  updateKnowledgeSource: vi.fn(),
}));
import { updateKnowledgeSource } from "../api/knowledgeSources";
import { ApiError } from "../lib/errors";
import { ARCHIVE_SAVED, SAVE_ARCHIVE, type SourceLifecycle } from "../lib/sourceArchive";
import { axeViolations } from "../test/axe";
import { SourceArchiveFields } from "./SourceArchiveFields";

const STORED: SourceLifecycle = { status: "archived", archived_on: "2026-01-31", preferred: ["docs/new-wiki"] };

function show(lifecycle: SourceLifecycle | null, onSaved = vi.fn()) {
  const user = userEvent.setup();
  const view = render(
    <SourceArchiveFields
      org="o"
      namespace="docs"
      name="old-wiki"
      lifecycle={lifecycle}
      siblings={["old-wiki", "new-wiki", "handbook"]}
      onSaved={onSaved}
    />,
  );
  return { user, onSaved, ...view };
}

const sent = () => vi.mocked(updateKnowledgeSource).mock.calls.at(-1);

describe("SourceArchiveFields", () => {
  afterEach(() => {
    cleanup();
    vi.resetAllMocks();
  });

  // Fails when the label changes from the words the search tooltip and the CLI use, or
  // when the stored archive is not what the fields start from.
  it("shows the stored archive under the label Archived on", async () => {
    const { container } = show(STORED);
    expect(screen.getByLabelText("Archived on")).toHaveValue("2026-01-31");
    expect(screen.getByLabelText("Preferred sources")).toHaveValue("docs/new-wiki");
    expect(await axeViolations(container)).toEqual([]);
  });

  // Fails when the two fields go in separate calls, when a replacement is sent twice, or
  // when the source itself is offered as its own replacement.
  it("sends the date and the replacements in one card change", async () => {
    const answer: SourceLifecycle = { status: "archived", archived_on: "2026-02-28", preferred: ["docs/new-wiki"] };
    vi.mocked(updateKnowledgeSource).mockResolvedValue({ card: { lifecycle: answer } } as never);
    const { user, onSaved } = show(null);
    expect(screen.queryByRole("button", { name: "Add old-wiki" })).toBeNull();
    await user.type(screen.getByLabelText("Archived on"), "2026-02-28");
    await user.click(screen.getByRole("button", { name: "Add new-wiki" }));
    await user.type(screen.getByLabelText("Preferred sources"), ", new-wiki, other/handbook");
    await user.click(screen.getByRole("button", { name: SAVE_ARCHIVE }));
    await waitFor(() => expect(onSaved).toHaveBeenCalledWith(answer));
    expect(sent()).toEqual([
      { org: "o", namespace: "docs" },
      "old-wiki",
      { archived_on: "2026-02-28", preferred_sources: ["new-wiki", "other/handbook"] },
    ]);
    expect(screen.getByRole("status")).toHaveTextContent(ARCHIVE_SAVED);
  });

  // Fails when an unchanged list is sent back as served (which drops a replacement the
  // admin cannot read), or when a listed sibling is offered again.
  it("sends only the date when only the date changed", async () => {
    vi.mocked(updateKnowledgeSource).mockResolvedValue({ card: { lifecycle: STORED } } as never);
    const { user, onSaved } = show(STORED);
    expect(screen.queryByRole("button", { name: "Add new-wiki" })).toBeNull();
    expect(screen.getByRole("button", { name: "Add handbook" })).toBeInTheDocument();
    await user.clear(screen.getByLabelText("Archived on"));
    await user.type(screen.getByLabelText("Archived on"), "2026-03-31");
    await user.click(screen.getByRole("button", { name: SAVE_ARCHIVE }));
    await waitFor(() => expect(onSaved).toHaveBeenCalled());
    expect(sent()?.[2]).toEqual({ archived_on: "2026-03-31" });
  });

  // Fails when a replacement added after a save leaves the saved note on screen.
  it("clears the saved note when a replacement is added", async () => {
    vi.mocked(updateKnowledgeSource).mockResolvedValue({ card: { lifecycle: STORED } } as never);
    const { user, onSaved } = show(STORED);
    await user.clear(screen.getByLabelText("Archived on"));
    await user.type(screen.getByLabelText("Archived on"), "2026-03-31");
    await user.click(screen.getByRole("button", { name: SAVE_ARCHIVE }));
    await waitFor(() => expect(onSaved).toHaveBeenCalled());
    expect(screen.getByRole("status")).toHaveTextContent(ARCHIVE_SAVED);
    await user.click(screen.getByRole("button", { name: "Add handbook" }));
    expect(screen.queryByRole("status")).toBeNull();
  });

  // Fails when a save with nothing changed sends a request.
  it("sends nothing when nothing changed", async () => {
    const { user, onSaved } = show(STORED);
    const button = screen.getByRole("button", { name: SAVE_ARCHIVE });
    expect(button).toHaveAttribute("aria-disabled", "true");
    await user.click(button);
    expect(updateKnowledgeSource).not.toHaveBeenCalled();
    expect(onSaved).not.toHaveBeenCalled();
  });

  // Fails when an emptied date is left out (which keeps it) instead of sent as "".
  it("clears the archive with an empty date and an empty list", async () => {
    vi.mocked(updateKnowledgeSource).mockResolvedValue({ card: { lifecycle: null } } as never);
    const { user, onSaved } = show(STORED);
    await user.clear(screen.getByLabelText("Archived on"));
    await user.clear(screen.getByLabelText("Preferred sources"));
    await user.click(screen.getByRole("button", { name: SAVE_ARCHIVE }));
    await waitFor(() => expect(onSaved).toHaveBeenCalledWith(null));
    expect(sent()?.[2]).toEqual({ archived_on: "", preferred_sources: [] });
  });

  // Fails when a server a release behind, which stored neither field, is reported as having
  // saved the archive, or when the details are told the source is no longer archived.
  it("shows the fields an older server ignored as not applied", async () => {
    vi.mocked(updateKnowledgeSource).mockResolvedValue({
      name: "old-wiki",
      ignored_args: ["archived_on", "preferred_sources"],
    } as never);
    const { user, onSaved } = show(null);
    await user.type(screen.getByLabelText("Archived on"), "2026-02-28");
    await user.type(screen.getByLabelText("Preferred sources"), "new-wiki");
    await user.click(screen.getByRole("button", { name: SAVE_ARCHIVE }));
    expect(await screen.findByRole("alert")).toHaveTextContent(
      "Not applied by this server: the archive date and the preferred sources. Try again after the upgrade.",
    );
    expect(onSaved).not.toHaveBeenCalled();
    expect(screen.queryByRole("status")).toBeNull();
  });

  // Fails when a refusal is swallowed or the archive is reported saved anyway.
  it("shows the server's refusal and reports nothing saved", async () => {
    vi.mocked(updateKnowledgeSource).mockRejectedValue(
      new ApiError({
        status: 422,
        code: "VALIDATION_FAILED",
        message: "preferred_sources entry 'new-wikki' names no source in 'docs'.",
      }),
    );
    const { user, onSaved } = show(STORED);
    await user.type(screen.getByLabelText("Preferred sources"), ", new-wikki");
    await user.click(screen.getByRole("button", { name: SAVE_ARCHIVE }));
    expect(await screen.findByRole("alert")).toHaveTextContent("new-wikki");
    expect(onSaved).not.toHaveBeenCalled();
    expect(screen.queryByRole("status")).toBeNull();
  });
});
