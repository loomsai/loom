/** The guide dialog with a record time: the read carries the time, the guide of then is
 *  shown read-only with what happened to it since, and the coverage sentence with its mark. */
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { cleanup, fireEvent, render, screen, waitFor } from "../test/rtl";
import { GuideDialog } from "./GuideDialog";
import * as api from "../api";
import { NOT_ANSWERED } from "../lib/pastTimeWords";
import { axeViolations } from "../test/axe";

vi.mock("../api", async (importOriginal) => {
  const actual = await importOriginal<typeof import("../api")>();
  return { ...actual, getNamespaceGuide: vi.fn(), saveNamespaceGuide: vi.fn(), guideHistory: vi.fn() };
});

const THEN = "2030-01-01T09:00:00Z";
const COVERAGE: api.Coverage = {
  clock: "record",
  known_as_of: THEN,
  namespace: "billing",
  complete: false,
  gaps: [{ kind: "guides", reason: "below_precision", count: 1 }],
  todays: ["access"],
  summary: "Guides as recorded at 2030-01-01 09:00:00 UTC in namespace billing: incomplete.",
};
const TODAY: api.NamespaceGuide = {
  found: true,
  revision: 3,
  content: "Keys: account/<id>/plan",
  summary: "Per-account plans",
  note: "",
  updated_by: "process:sa:billing-bot",
  updated_at: "2030-02-01T10:00:00Z",
};
/** Revision 2, current at the time asked and replaced since. */
const OLD: api.NamespaceGuide = {
  ...TODAY,
  revision: 2,
  content: "Keys: acct/<id>/plan",
  updated_at: "2029-12-30T10:00:00Z",
  since: "changed",
  superseded_at: "2030-02-01T10:00:00Z",
  coverage: COVERAGE,
};

const open = () =>
  render(<GuideDialog open onOpenChange={() => {}} org="o" namespace="billing" canEdit onSaved={() => {}} />);

function at(search: string) {
  window.history.replaceState(null, "", `/${search}`);
}

describe("The guide at another time", () => {
  beforeEach(() => {
    vi.mocked(api.getNamespaceGuide).mockImplementation(async (_org, _namespace, opts) =>
      opts?.knownAsOf ? OLD : TODAY,
    );
  });
  afterEach(() => {
    cleanup();
    vi.clearAllMocks();
    at("");
  });

  // Fails if the read leaves the time out, if the guide of then can be edited or restored
  // from, or if the block's mark and sentence are not drawn.
  it("reads the guide of then, read-only, with its mark and coverage", async () => {
    at(`?known_as_of=${THEN}`);
    const { baseElement } = open();

    expect(await screen.findByText("Keys: acct/<id>/plan")).toBeInTheDocument();
    expect(vi.mocked(api.getNamespaceGuide).mock.calls[0][2]).toMatchObject({ knownAsOf: THEN });
    expect(screen.getByText("changed since")).toBeInTheDocument();
    expect(screen.getByTestId("past-time-coverage")).toHaveTextContent(COVERAGE.summary);
    expect(screen.getByTestId("past-time-coverage")).toHaveTextContent("incomplete");
    expect(screen.getByRole("button", { name: "1 gap" })).toBeInTheDocument();
    expect(screen.getByLabelText("As recorded at")).toHaveValue(THEN);
    expect(screen.queryByLabelText("About the date")).toBeNull();

    expect(screen.getByRole("button", { name: "Edit" })).toHaveAttribute("aria-disabled", "true");
    fireEvent.click(screen.getByRole("button", { name: "Edit" }));
    expect(screen.queryByLabelText("Guide (Markdown)")).toBeNull();
    expect(screen.queryByRole("button", { name: "History" })).toBeNull();
    expect(await axeViolations(baseElement)).toEqual([]);
  });

  // Fails if the control does not put the time in the address or the dialog does not read
  // again at it, and if Today does not bring back the guide that can be edited.
  it("sends the time chosen in the control, and Today reads the current guide again", async () => {
    open();
    expect(await screen.findByText("Keys: account/<id>/plan")).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Edit" })).not.toHaveAttribute("aria-disabled");
    expect(screen.queryByText("changed since")).toBeNull();

    fireEvent.change(screen.getByLabelText("As recorded at"), { target: { value: THEN } });
    fireEvent.click(screen.getByRole("button", { name: "Show" }));

    expect(await screen.findByText("Keys: acct/<id>/plan")).toBeInTheDocument();
    expect(new URLSearchParams(window.location.search).get("known_as_of")).toBe(THEN);
    expect(vi.mocked(api.getNamespaceGuide).mock.lastCall?.[2]).toMatchObject({ knownAsOf: THEN });
    expect(screen.getByRole("button", { name: "Edit" })).toHaveAttribute("aria-disabled", "true");

    fireEvent.click(screen.getByRole("button", { name: "Today" }));
    expect(await screen.findByText("Keys: account/<id>/plan")).toBeInTheDocument();
    await waitFor(() => expect(screen.getByRole("button", { name: "Edit" })).not.toHaveAttribute("aria-disabled"));
  });

  // Fails if a namespace with no guide then is offered the first-guide text, or if today's
  // guide from a server that did not read the time is drawn as the guide of then.
  it("says there was no guide then, and refuses an answer with no coverage", async () => {
    vi.mocked(api.getNamespaceGuide).mockResolvedValue({
      ...TODAY,
      found: false,
      revision: 0,
      content: "",
      coverage: { ...COVERAGE, gaps: [{ kind: "guides", reason: "before_retained_history" }] },
    });
    at(`?known_as_of=${THEN}`);
    open();
    expect(await screen.findByText("This namespace had no guide at that time.")).toBeInTheDocument();
    expect(screen.queryByText(/No guide yet/)).toBeNull();
    cleanup();

    vi.mocked(api.getNamespaceGuide).mockResolvedValue(TODAY);
    open();
    expect(await screen.findByText(NOT_ANSWERED)).toBeInTheDocument();
    expect(screen.queryByText("Keys: account/<id>/plan")).toBeNull();
  });
});
