import { afterEach, describe, expect, it, vi } from "vitest";
import { listReports, type ReportRow } from "../../api/reports";
import { axeViolations } from "../../test/axe";
import { cleanup, render, screen } from "../../test/rtl";
import { ReportsPanel } from "./ReportsPanel";

vi.mock("../../api/reports", () => ({ listReports: vi.fn() }));

const report = (over: Partial<ReportRow> = {}): ReportRow => ({
  report_id: "r-1",
  version: 1,
  kind: "outdated",
  state: "open",
  target_kind: "document",
  target_key: "loom://docs/setup.md",
  reporter: "human:dana",
  created_at: "2026-12-01T10:00:00Z",
  updated_at: "2026-12-01T10:00:00Z",
  ...over,
});

const PLACE = { org: "acme", namespace: "team" };

describe("ReportsPanel", () => {
  afterEach(() => {
    cleanup();
    vi.clearAllMocks();
  });

  it("titles everyone's reports for an admin, each linking to the Review queue, with no axe violation", async () => {
    vi.mocked(listReports).mockResolvedValue({ reports: [report(), report({ report_id: "r-2" })] } as never);
    const { container } = render(<ReportsPanel place={PLACE} sourceUri="loom://docs/setup.md" admin />);
    expect(await screen.findByRole("region", { name: "Open outdated reports (2)" })).toBeInTheDocument();
    expect(listReports).toHaveBeenCalledWith(
      PLACE,
      expect.objectContaining({ kinds: ["outdated"], targetKind: "document", targetKey: "loom://docs/setup.md" }),
    );
    const links = screen.getAllByRole("link");
    expect(links[0]).toHaveTextContent(/^dana, .+: /);
    expect(links[0].getAttribute("href")).toContain("report=r-1");
    expect(await axeViolations(container)).toEqual([]);
  });

  it("titles the caller's own reports for anyone else", async () => {
    vi.mocked(listReports).mockResolvedValue({ reports: [report()] } as never);
    render(<ReportsPanel place={PLACE} sourceUri="loom://docs/setup.md" admin={false} />);
    expect(await screen.findByRole("region", { name: "Your open outdated reports (1)" })).toBeInTheDocument();
  });

  it("counts the reports read as a floor when more match", async () => {
    vi.mocked(listReports).mockResolvedValue({ reports: [report(), report({ report_id: "r-2" })], truncated: true });
    render(<ReportsPanel place={PLACE} sourceUri="loom://docs/setup.md" admin />);
    expect(await screen.findByRole("region", { name: "Open outdated reports (2+)" })).toBeInTheDocument();
  });

  it("draws nothing with no open report or a refused read", async () => {
    vi.mocked(listReports).mockResolvedValue({ reports: [] } as never);
    const { container } = render(<ReportsPanel place={PLACE} sourceUri="loom://docs/setup.md" admin />);
    await vi.waitFor(() => expect(listReports).toHaveBeenCalled());
    expect(container).toBeEmptyDOMElement();
    cleanup();
    vi.mocked(listReports).mockRejectedValue(new Error("forbidden"));
    const refused = render(<ReportsPanel place={PLACE} sourceUri="loom://docs/setup.md" admin />);
    await vi.waitFor(() => expect(listReports).toHaveBeenCalledTimes(2));
    expect(refused.container).toBeEmptyDOMElement();
  });
});
