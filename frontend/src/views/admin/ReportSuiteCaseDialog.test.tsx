import { act, cleanup, render, screen, waitFor, within } from "../../test/rtl";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { listSuites, type SuiteHead } from "../../api/suites";
import { ApiError } from "../../lib/errors";
import { readBackLabel } from "../../lib/place";
import { navigationHref, useStore } from "../../lib/state";
import { axeViolations } from "../../test/axe";
import { ReportSuiteCaseDialog } from "./ReportSuiteCaseDialog";

// The picker an opened report's "Add a suite case…" opens: the namespace's suites, the
// navigation to the chosen suite's page with the report's id, and what it says for a
// namespace with no suite, a failed read and a server that does not serve suites.

vi.mock("../../api/suites", async (importOriginal) => ({
  ...(await importOriginal<typeof import("../../api/suites")>()),
  listSuites: vi.fn(),
}));

const REPORT = "0123456789abcdef0123456789abcdef";
const SCOPE = { org: "acme", namespace: "team" };
const suite = (name: string): SuiteHead => ({
  suite: name,
  revision: 3,
  memory_keys: ["billing/refund-window"],
  memory_key_prefixes: [],
  case_counts: { expect: 1 },
  written_by: "human:olga",
  written_at: "2026-03-04T10:00:00.000Z",
});

const onClose = vi.fn();
/** The picker, open and past its read. */
async function open(): Promise<HTMLElement> {
  render(<ReportSuiteCaseDialog {...SCOPE} reportId={REPORT} onClose={onClose} />);
  const dialog = await screen.findByRole("dialog", { name: "Add a suite case" });
  await waitFor(() => expect(within(dialog).queryByText("Loading regression suites")).toBeNull());
  return dialog;
}
const query = (key: string) => new URLSearchParams(window.location.search).get(key);

beforeEach(() => {
  vi.mocked(listSuites).mockReset();
  vi.mocked(listSuites).mockResolvedValue({ suites: [suite("finance"), suite("legacy-pricing")] });
  onClose.mockReset();
  window.history.replaceState(null, "", "/admin/review_queue?tab=reports");
  act(() => {
    useStore.setState({ identity: { ...SCOPE, agent: "loom-ui" }, view: "admin:review_queue" });
  });
});
afterEach(cleanup);

describe("the suite picker of an opened report", () => {
  // Fails when the picker reads another scope, starts on no suite or on another than the
  // first, opens a suite other than the one chosen, hands over no report or another id, or
  // leaves the suite's page without its way back to the report.
  it("lists the namespace's suites and opens the chosen one with the report", async () => {
    const dialog = await open();
    expect(dialog).toHaveAccessibleDescription(
      "The suite's page opens with a new case that names this report. Nothing is saved until you publish.",
    );
    expect(vi.mocked(listSuites).mock.calls).toEqual([[SCOPE, { signal: expect.any(AbortSignal) }]]);
    const select = within(dialog).getByLabelText("Suite");
    expect(select).toHaveTextContent("finance");
    expect(await axeViolations(dialog)).toEqual([]);

    await userEvent.click(select);
    // Click UI's Select items carry no option role.
    const items = await waitFor(() => {
      const found = [...document.querySelectorAll<HTMLElement>("[cui-select-item]")];
      expect(found.map((el) => el.dataset.value)).toEqual(["finance", "legacy-pricing"]);
      return found;
    });
    await userEvent.click(items[1]);
    await waitFor(() => expect(within(dialog).getByLabelText("Suite")).toHaveTextContent("legacy-pricing"));

    await userEvent.click(within(dialog).getByRole("button", { name: "Open suite" }));
    expect(useStore.getState().view).toBe("admin:suites");
    expect(window.location.pathname).toBe("/admin/suites");
    expect([query("suite"), query("from_report")]).toEqual(["legacy-pricing", REPORT]);
    expect(readBackLabel()).toBe("Review queue");
    // The navigation leaves the Review queue: nothing asks the picker to close first.
    expect(onClose).not.toHaveBeenCalled();
  });

  // Fails when a namespace with no suite draws an empty select or a button that opens
  // nothing, or gives no way to the page where a suite is made.
  it("a namespace with no suite says so", async () => {
    vi.mocked(listSuites).mockResolvedValue({ suites: [] });
    const dialog = await open();
    expect(within(dialog).getByText("This namespace has no regression suite.")).toBeVisible();
    expect(within(dialog).getByRole("link", { name: "Open Regression suites" })).toHaveAttribute(
      "href",
      navigationHref("admin:suites", {}, "team"),
    );
    expect(within(dialog).queryByLabelText("Suite")).toBeNull();
    expect(within(dialog).queryByRole("button", { name: "Open suite" })).toBeNull();
    expect(await axeViolations(dialog)).toEqual([]);
    await userEvent.click(within(dialog).getByRole("button", { name: "Cancel" }));
    expect(onClose).toHaveBeenCalledTimes(1);
  });

  // Fails when a read that failed draws as a namespace with no suite or offers a suite, or
  // when Retry does not read again.
  it("a failed read says so, and Retry reads again", async () => {
    vi.mocked(listSuites).mockRejectedValueOnce(new ApiError({ status: 500, message: "boom" }));
    const dialog = await open();
    const alert = within(dialog).getByRole("alert");
    expect(alert).toHaveTextContent(/^The suites could not be read\. .+/);
    expect(within(dialog).queryByText("This namespace has no regression suite.")).toBeNull();
    expect(within(dialog).queryByRole("button", { name: "Open suite" })).toBeNull();

    await userEvent.click(within(alert).getByRole("button", { name: "Retry" }));
    await waitFor(() => expect(within(dialog).getByLabelText("Suite")).toHaveTextContent("finance"));
    expect(listSuites).toHaveBeenCalledTimes(2);
    expect(within(dialog).queryByRole("alert")).toBeNull();
  });

  // Fails when a server that serves no suites is told as a failure with a Retry that
  // cannot succeed, or as a namespace with no suite.
  it("a server without suites says it is a release behind", async () => {
    vi.mocked(listSuites).mockRejectedValue(
      new ApiError({ status: 404, code: "NOT_FOUND", message: "no such operation" }),
    );
    const dialog = await open();
    expect(within(dialog).getByRole("alert")).toHaveTextContent(
      /^This server is a release behind and cannot add a suite case yet\. Try again after the upgrade\.$/,
    );
    expect(within(dialog).queryByRole("button", { name: "Retry" })).toBeNull();
    expect(within(dialog).queryByRole("button", { name: "Open suite" })).toBeNull();
    expect(within(dialog).queryByText("This namespace has no regression suite.")).toBeNull();
  });
});
