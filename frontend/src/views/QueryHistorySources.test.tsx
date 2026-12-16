import userEvent from "@testing-library/user-event";
import { beforeEach, expect, it, onTestFinished, vi } from "vitest";
import { act, fireEvent, render, screen, waitFor } from "../test/rtl";
import { axeViolations } from "../test/axe";
import { addQueryHistory, listQueryHistory, removeQueryHistory, type QueryHistorySource } from "../api/queryHistory";
import { ApiError } from "../lib/errors";
import { QueryHistorySources } from "./QueryHistorySources";

vi.mock("../api/queryHistory", () => ({
  addQueryHistory: vi.fn(),
  listQueryHistory: vi.fn(),
  removeQueryHistory: vi.fn(),
}));
const source: QueryHistorySource = {
  name: "metrics",
  source_id: "source",
  kind: "clickhouse_queries",
  host: "db.example",
  port: 8443,
  secure: true,
  user: "reader",
  databases: ["analytics"],
  cluster: "",
  created_at: "2026-01-01",
};
beforeEach(() => {
  vi.resetAllMocks();
});

it("connects only the entered database scope and clears the credential form", async () => {
  vi.mocked(listQueryHistory)
    .mockResolvedValueOnce({ enabled: true, sources: [] })
    .mockResolvedValue({ enabled: true, sources: [source] });
  vi.mocked(addQueryHistory).mockResolvedValue(source);
  const { container } = render(<QueryHistorySources org="o" namespace="n" />);
  fireEvent.click(screen.getByRole("button", { name: "Query history" }));
  fireEvent.click(await screen.findByRole("button", { name: "Connect query history" }));
  for (const [label, value] of [
    ["Source name", "metrics"],
    ["ClickHouse host", "db.example"],
    ["Read-only username", "reader"],
    ["Password", "test-credential"],
    ["Databases (comma separated)", "analytics, finance"],
  ]) {
    fireEvent.change(screen.getByLabelText(label), { target: { value } });
  }
  expect(screen.getByLabelText("Password")).toHaveAttribute("type", "password");
  expect(await axeViolations(container)).toEqual([]);
  fireEvent.click(screen.getByRole("button", { name: /^Connect$/ }));
  await screen.findByRole("button", { name: "Actions for metrics" });
  expect(addQueryHistory).toHaveBeenCalledWith(
    { org: "o", namespace: "n" },
    {
      name: "metrics",
      host: "db.example",
      port: 8443,
      user: "reader",
      password: "test-credential",
      databases: ["analytics", "finance"],
      cluster: "",
      secure: true,
      query_log: true,
    },
  );
  expect(screen.queryByLabelText("Password")).toBeNull();
});

it("shows the server's words when the source refuses the log read", async () => {
  const words = "query history requires SELECT on system.query_log, its tables and columns included";
  vi.mocked(listQueryHistory).mockResolvedValue({ enabled: true, sources: [] });
  vi.mocked(addQueryHistory).mockRejectedValue(
    new ApiError({ status: 422, code: "VALIDATION_FAILED", message: words }),
  );
  render(<QueryHistorySources org="o" namespace="n" />);
  fireEvent.click(screen.getByRole("button", { name: "Query history" }));
  fireEvent.click(await screen.findByRole("button", { name: "Connect query history" }));
  for (const [label, value] of [
    ["Source name", "metrics"],
    ["ClickHouse host", "db.example"],
    ["Read-only username", "reader"],
    ["Password", "test-credential"],
    ["Databases (comma separated)", "analytics"],
  ]) {
    fireEvent.change(screen.getByLabelText(label), { target: { value } });
  }
  fireEvent.click(screen.getByRole("button", { name: /^Connect$/ }));
  expect(await screen.findByRole("alert")).toHaveTextContent(`Couldn't connect query history — ${words}.`);
  // Nothing was stored, so the form and its credential stay for a second try.
  expect(screen.getByLabelText("Password")).toHaveValue("test-credential");
});

it("keeps disconnect available when the operator turns drafting off", async () => {
  vi.mocked(listQueryHistory)
    .mockResolvedValueOnce({ enabled: false, sources: [source] })
    .mockResolvedValue({ enabled: false, sources: [] });
  vi.mocked(removeQueryHistory).mockResolvedValue({ removed: true });
  render(<QueryHistorySources org="o" namespace="n" />);
  fireEvent.click(screen.getByRole("button", { name: "Query history" }));
  await userEvent.click(await screen.findByRole("button", { name: "Actions for metrics" }));
  await userEvent.click(await screen.findByRole("menuitem", { name: "Disconnect" }));
  await waitFor(() => expect(removeQueryHistory).toHaveBeenCalledWith({ org: "o", namespace: "n" }, "metrics"));
  // A source can still be connected for schema checks, so Connect stays and takes the focus.
  await waitFor(() => expect(screen.getByRole("button", { name: "Connect query history" })).toHaveFocus());
});

async function openForm() {
  render(<QueryHistorySources org="o" namespace="n" />);
  fireEvent.click(screen.getByRole("button", { name: "Query history" }));
  fireEvent.click(await screen.findByRole("button", { name: "Connect query history" }));
}

function fill(fields: [string, string][]) {
  for (const [label, value] of fields) fireEvent.change(screen.getByLabelText(label), { target: { value } });
}

const CHECKS: [string, string][] = [
  ["Source name", "warehouse"],
  ["ClickHouse host", "db.example"],
  ["Read-only username", "reader"],
  ["Password", "test-credential"],
  ["Databases (comma separated)", "analytics"],
];

it("offers Connect with drafting off and the checkbox disabled with its reason", async () => {
  vi.mocked(listQueryHistory).mockResolvedValue({ enabled: false, sources: [] });
  const { container } = render(<QueryHistorySources org="o" namespace="n" />);
  fireEvent.click(screen.getByRole("button", { name: "Query history" }));
  expect(
    await screen.findByText(
      "Definition drafting from query history is off on this deployment. A source can still be connected for schema checks.",
    ),
  ).toBeVisible();
  fireEvent.click(screen.getByRole("button", { name: "Connect query history" }));
  const drafting = screen.getByRole("checkbox", { name: "Read the query log to draft definitions" });
  expect(drafting).not.toBeChecked();
  expect(drafting).toBeDisabled();
  expect(drafting).toHaveAccessibleDescription("Drafting is off on this deployment");
  expect(screen.queryByLabelText("Cluster (optional)")).toBeNull();
  expect(
    screen.getByText(
      "The account needs read access to the tables a check names and nothing else; its password is stored encrypted.",
    ),
  ).toBeVisible();
  expect(await axeViolations(container)).toEqual([]);
});

it("sends query_log false and no cluster for a schema-checks-only source", async () => {
  vi.mocked(listQueryHistory).mockResolvedValue({ enabled: true, sources: [] });
  vi.mocked(addQueryHistory).mockResolvedValue({ ...source, name: "warehouse", query_log: false });
  await openForm();
  fill([...CHECKS, ["Cluster (optional)", "main"]]);
  const drafting = screen.getByRole("checkbox", { name: "Read the query log to draft definitions" });
  expect(drafting).toBeChecked();
  expect(screen.getByText(/The account needs read access to system.query_log/)).toBeVisible();
  await userEvent.click(drafting);
  expect(drafting).not.toBeChecked();
  expect(screen.queryByLabelText("Cluster (optional)")).toBeNull();
  fireEvent.click(screen.getByRole("button", { name: /^Connect$/ }));
  await waitFor(() => expect(screen.queryByLabelText("Password")).toBeNull());
  expect(addQueryHistory).toHaveBeenCalledWith(
    { org: "o", namespace: "n" },
    {
      name: "warehouse",
      host: "db.example",
      port: 8443,
      user: "reader",
      password: "test-credential",
      databases: ["analytics"],
      cluster: "",
      secure: true,
      query_log: false,
    },
  );
});

it("marks a schema-checks-only source", async () => {
  vi.mocked(listQueryHistory).mockResolvedValue({
    enabled: false,
    sources: [
      { ...source, name: "warehouse", source_id: "checks", query_log: false },
      { ...source, name: "drafts", source_id: "drafts", query_log: true },
      source,
    ],
  });
  render(<QueryHistorySources org="o" namespace="n" />);
  fireEvent.click(screen.getByRole("button", { name: "Query history" }));
  const marks = await screen.findAllByText("Schema checks only");
  expect(marks).toHaveLength(1);
  expect(marks[0].closest("li")).toHaveTextContent("warehouse");
  // Each form keeps its Disconnect with drafting off.
  for (const name of ["warehouse", "drafts", "metrics"]) {
    expect(screen.getByRole("button", { name: `Actions for ${name}` })).toBeVisible();
  }
});

it.each([
  ["names query_log in ignored_args", { ignored_args: ["query_log"] }],
  ["answers a source that is not for schema checks only", {}],
])("warns and offers Remove when the server ignored query_log: it %s", async (_case, answer) => {
  vi.mocked(listQueryHistory)
    .mockResolvedValueOnce({ enabled: true, sources: [] })
    .mockResolvedValueOnce({ enabled: true, sources: [{ ...source, name: "warehouse" }] })
    .mockResolvedValue({ enabled: true, sources: [] });
  vi.mocked(addQueryHistory).mockResolvedValue({ ...source, name: "warehouse", ...answer });
  vi.mocked(removeQueryHistory).mockResolvedValue({ removed: true });
  await openForm();
  fill(CHECKS);
  await userEvent.click(screen.getByRole("checkbox", { name: "Read the query log to draft definitions" }));
  fireEvent.click(screen.getByRole("button", { name: /^Connect$/ }));
  expect(await screen.findByRole("alert")).toHaveTextContent(
    "The server stored this as a drafting source: it does not know sources for schema checks only yet. Remove it, or keep it for drafting.",
  );
  // The form stays open over the refreshed list, which shows the stored source.
  expect(screen.getByLabelText("Source name")).toHaveValue("warehouse");
  expect(await screen.findByRole("button", { name: "Actions for warehouse" })).toBeVisible();
  await userEvent.click(screen.getByRole("button", { name: "Remove" }));
  await waitFor(() => expect(removeQueryHistory).toHaveBeenCalledWith({ org: "o", namespace: "n" }, "warehouse"));
  await waitFor(() => expect(screen.queryByRole("alert")).toBeNull());
  await waitFor(() => expect(screen.queryByRole("button", { name: "Actions for warehouse" })).toBeNull());
});

it("does not show the old namespace's late source response", async () => {
  let finish!: (value: { enabled: boolean; sources: QueryHistorySource[] }) => void;
  vi.mocked(listQueryHistory)
    .mockImplementationOnce(
      () =>
        new Promise((resolve) => {
          finish = resolve;
        }),
    )
    .mockResolvedValue({ enabled: true, sources: [] });
  const { rerender } = render(<QueryHistorySources org="o" namespace="first" />);
  fireEvent.click(screen.getByRole("button", { name: "Query history" }));
  await waitFor(() => expect(listQueryHistory).toHaveBeenCalledTimes(1));
  rerender(<QueryHistorySources org="o" namespace="second" />);
  await screen.findByText("No query-history sources");
  finish({ enabled: true, sources: [source] });
  await waitFor(() => expect(screen.queryByText("metrics")).toBeNull());
});

it("delays its initial loading label for 300 ms and removes it when sources arrive", async () => {
  vi.useFakeTimers();
  onTestFinished(() => {
    vi.useRealTimers();
  });
  let finish!: (value: { enabled: boolean; sources: QueryHistorySource[] }) => void;
  vi.mocked(listQueryHistory).mockReturnValue(
    new Promise((resolve) => {
      finish = resolve;
    }),
  );
  render(<QueryHistorySources org="o" namespace="n" />);
  fireEvent.click(screen.getByRole("button", { name: "Query history" }));
  expect(screen.queryByText(/Loading query-history sources/)).toBeNull();
  act(() => vi.advanceTimersByTime(299));
  expect(screen.queryByText(/Loading query-history sources/)).toBeNull();
  act(() => vi.advanceTimersByTime(1));
  expect(screen.getByText(/Loading query-history sources/)).toBeVisible();
  await act(async () => finish({ enabled: true, sources: [source] }));
  expect(screen.queryByText(/Loading query-history sources/)).toBeNull();
  expect(screen.getByText("metrics")).toBeVisible();
});

it("never flashes a loading label for a fast source response", async () => {
  vi.useFakeTimers();
  onTestFinished(() => {
    vi.useRealTimers();
  });
  vi.mocked(listQueryHistory).mockResolvedValue({ enabled: true, sources: [source] });
  render(<QueryHistorySources org="o" namespace="n" />);
  fireEvent.click(screen.getByRole("button", { name: "Query history" }));
  expect(screen.queryByText(/Loading query-history sources/)).toBeNull();
  await act(async () => {});
  act(() => vi.advanceTimersByTime(300));
  expect(screen.queryByText(/Loading query-history sources/)).toBeNull();
  expect(screen.getByText("metrics")).toBeVisible();
});

it("keeps displayed sources busy until a refresh settles", async () => {
  let refresh!: (value: { enabled: boolean; sources: QueryHistorySource[] }) => void;
  vi.mocked(listQueryHistory)
    .mockResolvedValueOnce({ enabled: false, sources: [source] })
    .mockReturnValueOnce(
      new Promise((resolve) => {
        refresh = resolve;
      }),
    );
  vi.mocked(removeQueryHistory).mockResolvedValue({ removed: true });
  const { container } = render(<QueryHistorySources org="o" namespace="n" />);
  fireEvent.click(screen.getByRole("button", { name: "Query history" }));
  await userEvent.click(await screen.findByRole("button", { name: "Actions for metrics" }));
  await userEvent.click(await screen.findByRole("menuitem", { name: "Disconnect" }));
  await waitFor(() => expect(listQueryHistory).toHaveBeenCalledTimes(2));
  expect(screen.getByText("metrics")).toBeVisible();
  const retained = screen.getByText("metrics").closest("[aria-busy]");
  expect(retained).toHaveAttribute("aria-busy", "true");
  expect(screen.queryByText(/Loading query-history sources/)).toBeNull();
  await act(async () => refresh({ enabled: false, sources: [] }));
  expect(screen.getByText("No query-history sources")).toBeVisible();
  expect(retained).toHaveAttribute("aria-busy", "false");
  expect(await axeViolations(container)).toEqual([]);
});
