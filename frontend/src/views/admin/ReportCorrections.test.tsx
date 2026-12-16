import { act, cleanup, render, screen, waitFor, within } from "../../test/rtl";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import type { MyNamespaceEntry, WhoAmI } from "../../api";
import { listCorrections, type CorrectionList, type CorrectionRow } from "../../api/corrections";
import { ApiError } from "../../lib/errors";
import { resetNamespaceRoleCache } from "../../lib/namespaceRole";
import { useStore } from "../../lib/state";
import { axeViolations } from "../../test/axe";
import { ReportCorrections, useReportCorrections } from "./ReportCorrections";

vi.mock("../../api/corrections", () => ({ listCorrections: vi.fn() }));
vi.mock("../../api", async (importOriginal) => ({
  ...(await importOriginal<typeof import("../../api")>()),
  listMine: vi.fn(async () => []),
}));

const SCOPE = { org: "acme", namespace: "team" };
const REPORT = "0123456789abcdef0123456789abcdef";
const OTHER = "fedcba9876543210fedcba9876543210";
const COR = "cor-0123456789abcdef0123-01";
const COR_2 = "cor-0123456789abcdef0123-02";
const NONE = "No correction was opened on this report.";
const NONE_OF_MINE = "You have opened no correction on this report.";
const UNREAD = "The corrections could not be read.";
const ABSENT = "Corrections are not available on this deployment yet.";
const NEEDS_WRITER = "Needs writer on team. An admin of it can grant that.";

const person: WhoAmI = {
  authenticated: true,
  subject: "o@example.com",
  org: "acme",
  roles: ["USER"],
  namespaces: ["team"],
};
const member = (role: MyNamespaceEntry["role"]): MyNamespaceEntry => ({
  namespace: "team",
  role,
  status: "active",
  visibility: "private",
  description: "",
  joined_at: null,
  is_new: false,
});
const correction = (over: Partial<CorrectionRow> = {}): CorrectionRow => ({
  correction_id: COR,
  state: "open",
  opened_by: "host@example.com",
  attempt: 1,
  opened_at: "2026-11-03T10:00:00Z",
  updated_at: "2026-11-03T11:00:00Z",
  ...over,
});
/** A read the test settles when it chooses. */
function pending() {
  let settle: (value: CorrectionList) => void = () => {};
  const promise = new Promise<CorrectionList>((resolve) => {
    settle = resolve;
  });
  return { promise, settle };
}
const asks = () => vi.mocked(listCorrections).mock.calls.map(([scope, opts]) => [scope, opts.ask, opts.limit]);
/** Where a link goes: its path and its query. */
const target = (link: HTMLElement) => {
  const to = new URL(link.getAttribute("href") ?? "", window.location.origin);
  return [to.pathname, Object.fromEntries(to.searchParams)];
};

/** The section over its read, as the opened report mounts the two. */
function Section({ reportId }: { reportId: string }) {
  const { read, retry } = useReportCorrections(SCOPE.org, SCOPE.namespace, reportId);
  return <ReportCorrections namespace={SCOPE.namespace} reportId={reportId} read={read} onRetry={retry} />;
}
const as = (role: MyNamespaceEntry["role"]) =>
  act(() => {
    useStore.setState({ identity: { ...SCOPE, agent: "loom-ui" }, whoami: person, myNamespaces: [member(role)] });
  });

beforeEach(() => {
  resetNamespaceRoleCache();
  vi.mocked(listCorrections).mockReset();
  vi.mocked(listCorrections).mockResolvedValue({ items: [] });
  window.history.replaceState(null, "", "/admin/review_queue?tab=reports");
  as("admin");
});
afterEach(() => {
  cleanup();
  useStore.setState({ whoami: null, myNamespaces: null });
});

describe("the corrections of an opened report", () => {
  // Fails when the read names no report or another limit, when a row is not the link to
  // its correction in this namespace, when the link's name is the id alone, when a row does
  // not say where the correction stands, or when the rows are reordered.
  it("lists the corrections opened on the report, each a link to it", async () => {
    vi.mocked(listCorrections).mockResolvedValue({
      items: [
        correction({ correction_id: COR_2, state: "closed", result: "awaiting_review", plan_state: "awaiting_review" }),
        correction(),
      ],
      next_cursor: "",
    });
    const { container } = render(<Section reportId={REPORT} />);
    const link = await screen.findByRole("link", { name: `Open correction ${COR}` });
    expect(asks()).toEqual([[SCOPE, { report_id: REPORT }, 20]]);
    expect(vi.mocked(listCorrections).mock.calls[0][1].signal).toBeInstanceOf(AbortSignal);
    expect(link).toHaveTextContent(COR);
    expect(target(link)).toEqual(["/admin/review_queue", { tab: "corrections", correction: COR, namespace: "team" }]);
    const rows = screen.getAllByRole("listitem");
    expect(rows.map((row) => within(row).getByRole("link").textContent)).toEqual([COR_2, COR]);
    expect(rows[0]).toHaveTextContent("Plan ready, Awaiting review");
    expect(rows[1]).toHaveTextContent("Open");
    expect(new Date(rows[1].querySelector("time")?.dateTime ?? "").toISOString()).toBe("2026-11-03T11:00:00.000Z");
    // A whole list says nothing of a cut.
    expect(screen.queryByRole("link", { name: "List all" })).toBeNull();
    expect(screen.getByRole("heading", { level: 3, name: "Corrections" })).toBeVisible();
    expect(await axeViolations(container)).toEqual([]);
  });

  // Fails when a caller who is listed only their own corrections is told the report has
  // none, or an administrator is told only that they opened none.
  it("says none was opened in words that fit the caller", async () => {
    render(<Section reportId={REPORT} />);
    expect(await screen.findByText(NONE)).toBeVisible();
    expect(screen.queryByText(NONE_OF_MINE)).toBeNull();
    cleanup();
    as("writer");
    render(<Section reportId={REPORT} />);
    expect(await screen.findByText(NONE_OF_MINE)).toBeVisible();
    expect(screen.queryByText(NONE)).toBeNull();
  });

  // Fails when a failed read reads as no correction, is no alert, offers no Retry, when
  // Retry does not read again, or when the focus is lost with the button.
  it("a failed read says so with Retry, never none", async () => {
    vi.mocked(listCorrections).mockRejectedValueOnce(
      new ApiError({ status: 503, code: "BACKEND_UNAVAILABLE", message: "the store is away" }),
    );
    vi.mocked(listCorrections).mockResolvedValue({ items: [correction()] });
    render(<Section reportId={REPORT} />);
    const alert = await screen.findByRole("alert");
    expect(alert).toHaveTextContent(UNREAD);
    expect(screen.queryByText(NONE)).toBeNull();
    expect(screen.queryByText(NONE_OF_MINE)).toBeNull();
    await userEvent.click(within(alert).getByRole("button", { name: "Retry" }));
    expect(screen.getByRole("heading", { name: "Corrections" })).toHaveFocus();
    expect(await screen.findByRole("link", { name: `Open correction ${COR}` })).toBeVisible();
    expect(screen.queryByRole("alert")).toBeNull();
    expect(listCorrections).toHaveBeenCalledTimes(2);
    expect(screen.getByRole("heading", { name: "Corrections" })).toHaveFocus();
  });

  // Fails when a caller below writer is sent a read the server refuses, is shown nothing,
  // or is told the report has no correction.
  it("tells a viewer the role the read takes and reads nothing", async () => {
    as("viewer");
    render(<Section reportId={REPORT} />);
    expect(await screen.findByText(NEEDS_WRITER)).toBeVisible();
    expect(screen.getByRole("heading", { name: "Corrections" })).toBeVisible();
    expect(listCorrections).not.toHaveBeenCalled();
    expect(screen.queryByText(NONE_OF_MINE)).toBeNull();
    expect(screen.queryByRole("alert")).toBeNull();
  });

  // Fails when a server that does not serve corrections reads as a failure with a Retry
  // that cannot succeed, or as a report with no correction.
  it("says corrections are not served, with no Retry", async () => {
    vi.mocked(listCorrections).mockRejectedValue(new ApiError({ status: 404, code: "", message: "Not Found" }));
    render(<Section reportId={REPORT} />);
    expect(await screen.findByText(ABSENT)).toBeVisible();
    expect(screen.queryByRole("button", { name: "Retry" })).toBeNull();
    expect(screen.queryByRole("alert")).toBeNull();
    expect(screen.queryByText(NONE)).toBeNull();
  });

  // Fails when a list the server cut reads as whole, counts rows it does not hold, or its
  // link does not open the Corrections tab filtered to this report.
  it("says when the list is cut and links the rest", async () => {
    vi.mocked(listCorrections).mockResolvedValue({
      items: Array.from({ length: 20 }, (_, i) =>
        correction({ correction_id: `cor-0123456789abcdef0123-${String(i).padStart(2, "0")}` }),
      ),
      next_cursor: "more",
    });
    render(<Section reportId={REPORT} />);
    const all = await screen.findByRole("link", { name: "List all" });
    expect(screen.getByText("Showing the newest 20")).toBeVisible();
    expect(target(all)).toEqual(["/admin/review_queue", { tab: "corrections", for_report: REPORT, namespace: "team" }]);
    expect(screen.getAllByRole("link", { name: /^Open correction / })).toHaveLength(20);
  });

  // Fails when an answer for the report the dialog left is drawn under the one it is on,
  // or one report's rows stay on screen while another's are read.
  it("never draws another report's corrections", async () => {
    const reads: Record<string, ReturnType<typeof pending>> = { [REPORT]: pending(), [OTHER]: pending() };
    vi.mocked(listCorrections).mockImplementation((_scope, opts) => reads[opts.ask.report_id ?? ""].promise);
    const view = render(<Section reportId={REPORT} />);
    await waitFor(() => expect(listCorrections).toHaveBeenCalledTimes(1));
    view.rerender(<Section reportId={OTHER} />);
    await waitFor(() => expect(listCorrections).toHaveBeenCalledTimes(2));
    // The first report's answer lands after the dialog moved on.
    await act(async () => reads[REPORT].settle({ items: [correction()] }));
    expect(screen.queryByText(COR)).toBeNull();
    await act(async () => reads[OTHER].settle({ items: [correction({ correction_id: COR_2 })] }));
    expect(await screen.findByRole("link", { name: `Open correction ${COR_2}` })).toBeVisible();
    expect(screen.queryByText(COR)).toBeNull();
    // Back on the first report its read starts again: the other's rows are gone at once.
    reads[REPORT] = pending();
    view.rerender(<Section reportId={REPORT} />);
    expect(screen.queryByText(COR_2)).toBeNull();
    expect(screen.queryByText(NONE)).toBeNull();
    await waitFor(() =>
      expect(asks().map(([, ask]) => ask)).toEqual([
        { report_id: REPORT },
        { report_id: OTHER },
        { report_id: REPORT },
      ]),
    );
  });
});
