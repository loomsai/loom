import { cleanup, render, screen, waitFor, within } from "../../test/rtl";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import type { WhoAmI } from "../../api";
import type { SuppressionEntry, SuppressionsPage } from "../../api/speakerErasure";
import { useStore } from "../../lib/state";
import { axeViolations } from "../../test/axe";
import { SpeakerSuppressions } from "./SpeakerSuppressions";

vi.mock("../../api/speakerErasure", async (importOriginal) => {
  const actual = await importOriginal<typeof import("../../api/speakerErasure")>();
  return {
    ...actual,
    listSuppressions: vi.fn(async () => ({ entries: [], next_cursor: null })),
    removeSuppression: vi.fn(async () => ({ removed: true, returns: actual.SUPPRESSION_RETURNS })),
  };
});
vi.mock("../../components/Toast", () => ({ toast: vi.fn(), toastError: vi.fn(), ToastViewport: () => null }));
import { SUPPRESSION_RETURNS, listSuppressions, removeSuppression } from "../../api/speakerErasure";

const ANA: SuppressionEntry = {
  entry_id: "sx_41a2c9e0b7d1",
  identifiers: { emails: 1, slack_user_ids: 0, speaker_names: 1 },
  erasure_id: "3f1c2b7e-0d4e-4c55-9a7b-2f1e8c0d9a11",
  reference: "PRIV-4411",
  created_at: "2025-12-03T10:12:00Z",
  requester: "human:dana@acme.com",
  turns_dropped: 31,
  documents_dropped: 4,
  last_dropped_at: "2025-12-09T08:00:00Z",
  retitle_later: true,
};
const OTHER: SuppressionEntry = {
  ...ANA,
  entry_id: "sx_0b7d141a2c9e",
  erasure_id: "9b0e4c1d-2a3f-4b5c-8d6e-7f8091a2b3c4",
  reference: "",
  created_at: "2025-11-20T09:00:00Z",
  requester: "",
};

function signIn(grant: "admin" | "writer") {
  const whoami: WhoAmI = { authenticated: true, subject: "alice", org: "dev", roles: ["writer"] };
  useStore.setState({
    identity: { org: "dev", namespace: "ns1", agent: "loom-ui" },
    whoami,
    myNamespaces: [{ namespace: "ns1", role: grant, status: "active" } as never],
  });
}

function rows() {
  return within(screen.getByRole("list", { name: "Words kept out after erasures" })).getAllByRole("listitem");
}

beforeEach(() => signIn("admin"));
afterEach(() => {
  cleanup();
  vi.clearAllMocks();
});

describe("SpeakerSuppressions", () => {
  it("shows nothing to a caller who is not admin of the namespace, and reads nothing", () => {
    signIn("writer");
    const { container } = render(<SpeakerSuppressions onErasure={vi.fn()} />);
    expect(container).toBeEmptyDOMElement();
    expect(listSuppressions).not.toHaveBeenCalled();
  });

  it("says what the panel lists when nothing is kept out", async () => {
    const { container } = render(<SpeakerSuppressions onErasure={vi.fn()} />);
    expect(
      await screen.findByText(
        "No words are kept out. After a speaker erasure, Loom drops that person's words from later syncs and lists them here.",
      ),
    ).toBeInTheDocument();
    expect(screen.getByRole("heading", { name: "Words kept out after erasures" })).toBeInTheDocument();
    expect(listSuppressions).toHaveBeenCalledWith(
      { org: "dev", namespace: "ns1" },
      expect.objectContaining({ personEmail: "" }),
    );
    expect(await axeViolations(container)).toEqual([]);
  });

  it("tells two entries with equal counts apart by erasure, date and requester", async () => {
    vi.mocked(listSuppressions).mockResolvedValueOnce({ entries: [ANA, OTHER], next_cursor: null });
    const onErasure = vi.fn();
    const { container } = render(<SpeakerSuppressions onErasure={onErasure} />);
    await screen.findByText("sx_41a2c9e0b7d1");
    const [first, second] = rows();
    expect(first).toHaveTextContent(
      "a person (1 email, 1 name) · PRIV-4411 · from erasure 3f1c2b7e on Dec 3, 2025 · requested by dana@acme.com · " +
        "31 turns kept out of 4 documents since Dec 3, 2025, last Dec 9, 2025",
    );
    // No reference: the row goes from the person to the erasure; no requester is named.
    expect(second).toHaveTextContent(
      "a person (1 email, 1 name) · from erasure 9b0e4c1d on Nov 20, 2025 · 31 turns kept out of 4 documents",
    );
    expect(second).not.toHaveTextContent("requested by");
    await userEvent.click(within(first).getByRole("button", { name: `Open erasure ${ANA.erasure_id}` }));
    expect(onErasure).toHaveBeenCalledWith(ANA.erasure_id);
    expect(await axeViolations(container)).toEqual([]);
  });

  it("counts the accounts an entry holds and the change-history comments it kept out", async () => {
    const coder = {
      ...OTHER,
      identifiers: { ...OTHER.identifiers, upstream_ids: 2 },
      comments_dropped: 3,
      documents_dropped: 2,
    };
    vi.mocked(listSuppressions).mockResolvedValueOnce({ entries: [coder], next_cursor: null });
    render(<SpeakerSuppressions onErasure={vi.fn()} />);
    await screen.findByText("sx_0b7d141a2c9e");
    expect(rows()[0]).toHaveTextContent(
      "a person (1 email, 2 accounts, 1 name) · from erasure 9b0e4c1d on Nov 20, 2025 · " +
        "31 turns kept out of 2 documents and 3 comments out of change history",
    );
  });

  it("finds one person's entry by email, and says when none matches", async () => {
    render(<SpeakerSuppressions onErasure={vi.fn()} />);
    await screen.findByText(/No words are kept out/);
    const field = screen.getByRole("textbox", { name: "Find by email" });
    expect(field).toHaveAccessibleDescription("Loom matches the email's hash; it does not store the email.");
    await userEvent.type(field, "ana@acme.com");
    await userEvent.click(screen.getByRole("button", { name: "Find" }));
    await waitFor(() =>
      expect(listSuppressions).toHaveBeenLastCalledWith(
        { org: "dev", namespace: "ns1" },
        expect.objectContaining({ personEmail: "ana@acme.com" }),
      ),
    );
    expect(await screen.findByText("No entry in this namespace matches this email.")).toBeInTheDocument();
    await userEvent.click(screen.getByRole("button", { name: "Clear" }));
    await waitFor(() =>
      expect(listSuppressions).toHaveBeenLastCalledWith(
        { org: "dev", namespace: "ns1" },
        expect.objectContaining({ personEmail: "" }),
      ),
    );
  });

  it("loads the next page after the last entry", async () => {
    vi.mocked(listSuppressions)
      .mockResolvedValueOnce({ entries: [ANA], next_cursor: "c1" })
      .mockResolvedValueOnce({ entries: [OTHER], next_cursor: null });
    render(<SpeakerSuppressions onErasure={vi.fn()} />);
    await userEvent.click(await screen.findByRole("button", { name: "Load more" }));
    await screen.findByText(OTHER.entry_id);
    expect(listSuppressions).toHaveBeenLastCalledWith(
      { org: "dev", namespace: "ns1" },
      expect.objectContaining({ cursor: "c1" }),
    );
    expect(rows()).toHaveLength(2);
    expect(screen.queryByRole("button", { name: "Load more" })).toBeNull();
  });

  it("drops a page Load more asked for once the filter changed", async () => {
    let answerStale: (page: SuppressionsPage) => void = () => undefined;
    vi.mocked(listSuppressions)
      .mockResolvedValueOnce({ entries: [ANA], next_cursor: "c1" })
      .mockReturnValueOnce(new Promise((resolve) => (answerStale = resolve)))
      .mockResolvedValueOnce({ entries: [], next_cursor: null });
    render(<SpeakerSuppressions onErasure={vi.fn()} />);
    await userEvent.click(await screen.findByRole("button", { name: "Load more" }));
    await userEvent.type(screen.getByRole("textbox", { name: "Find by email" }), "ben@acme.com");
    await userEvent.click(screen.getByRole("button", { name: "Find" }));
    expect(await screen.findByText("No entry in this namespace matches this email.")).toBeInTheDocument();
    // The unfiltered list's second page answers last: neither its entry nor its cursor is kept.
    answerStale({ entries: [OTHER], next_cursor: "c2" });
    await waitFor(() => expect(listSuppressions).toHaveBeenCalledTimes(3));
    await new Promise((r) => setTimeout(r, 0));
    expect(screen.queryByText(OTHER.entry_id)).toBeNull();
    expect(screen.getByText("No entry in this namespace matches this email.")).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "Load more" })).toBeNull();
  });

  it("removes an entry only once its full id is typed, and copies the id", async () => {
    const writeText = vi.fn(async () => undefined);
    Object.assign(navigator, { clipboard: { writeText } });
    vi.mocked(listSuppressions).mockResolvedValueOnce({ entries: [ANA], next_cursor: null });
    render(<SpeakerSuppressions onErasure={vi.fn()} />);
    await userEvent.click(await screen.findByRole("button", { name: `Remove entry ${ANA.entry_id}…` }));
    const dialog = await screen.findByRole("dialog", {
      name: "Remove the entry that keeps this person's words out of ns1?",
    });
    expect(within(dialog).getByText(ANA.entry_id)).toBeInTheDocument();
    expect(within(dialog).getByText(SUPPRESSION_RETURNS)).toBeInTheDocument();
    await userEvent.click(within(dialog).getByRole("button", { name: `Copy entry id ${ANA.entry_id}` }));
    expect(writeText).toHaveBeenCalledWith(ANA.entry_id);
    const remove = within(dialog).getByRole("button", { name: "Remove" });
    const field = within(dialog).getByRole("textbox", { name: "Type the entry id to confirm" });
    expect(remove).toBeDisabled();
    await userEvent.type(field, ANA.entry_id.slice(0, -1));
    expect(remove).toBeDisabled();
    await userEvent.type(field, ANA.entry_id.slice(-1));
    expect(remove).toBeEnabled();
    expect(await axeViolations(dialog)).toEqual([]);
    await userEvent.click(remove);
    await waitFor(() =>
      expect(removeSuppression).toHaveBeenCalledWith({ org: "dev", namespace: "ns1" }, ANA.entry_id, ANA.entry_id),
    );
    await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
    expect(listSuppressions).toHaveBeenCalledTimes(2);
  });
});
