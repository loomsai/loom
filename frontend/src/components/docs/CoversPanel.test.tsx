import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import type { AnchorOut } from "../../api/knowledge";
import { documentAnchors, setAutoAnchors } from "../../api/livingDocs";
import { axeViolations } from "../../test/axe";
import { cleanup, render, screen, waitFor } from "../../test/rtl";
import { CoversPanel, documentSwitch, resolvedPlace, trackingLine } from "./CoversPanel";

vi.mock("../../api/livingDocs", async (importOriginal) => ({
  ...(await importOriginal<typeof import("../../api/livingDocs")>()),
  documentAnchors: vi.fn(),
  setAutoAnchors: vi.fn(),
}));

const PLACE = { org: "acme", namespace: "team" };

const anchor = (over: Partial<AnchorOut> = {}): AnchorOut => ({
  anchor_key: "a-1",
  section: "Setup > Config",
  channel: "frontmatter",
  kind: "symbol",
  declared: "parse_config",
  state: "fresh",
  tracks: true,
  code_details: true,
  path: "src/config.py",
  name: "parse_config",
  start_line: 10,
  end_line: 40,
  anchored_commit: "0123456789abcdef",
  ...over,
});

const URI = "loom://docs/setup.md";
const SWITCH = "Automatic anchors for this document";

const covers = (writeReason: string | null = null, revision = 3, onReload = () => {}) => (
  <CoversPanel place={PLACE} sourceUri={URI} revision={revision} writeReason={writeReason} onReload={onReload} />
);

const openCovers = async (writeReason: string | null = null, revision = 3, onReload = () => {}) => {
  const view = render(covers(writeReason, revision, onReload));
  await userEvent.click(screen.getByRole("button", { name: /Covers/ }));
  return view;
};

describe("CoversPanel", () => {
  beforeEach(() => localStorage.clear());
  afterEach(() => {
    cleanup();
    vi.clearAllMocks();
  });

  it("lists each anchor with what it resolved to and whether it tracks, and the warnings, with no axe violation", async () => {
    vi.mocked(documentAnchors).mockResolvedValue({
      found: true,
      sections: [{ anchors: [anchor()] }],
      document_anchors: [
        anchor({
          anchor_key: "a-2",
          section: "",
          kind: "glob",
          declared: "src/**",
          tracks: false,
          coverage_only: "glob",
          path: "src/**",
          name: "",
          start_line: 0,
        }),
      ],
      anchor_warnings: [
        { code: "unknown_key", declared: "cover", text: "The frontmatter key cover is not an anchor key." },
      ],
      anchors_current: true,
      automatic: { allowed: true },
    });
    await openCovers();
    expect(await screen.findByText("src/config.py#parse_config:10-40")).toBeInTheDocument();
    expect(screen.getByText("tracks code changes since 0123456789ab")).toBeInTheDocument();
    expect(screen.getByText("coverage only: marks only when nothing matches")).toBeInTheDocument();
    expect(screen.getByText("The frontmatter key cover is not an anchor key.")).toBeInTheDocument();
    expect(await axeViolations(document.body)).toEqual([]);
  });

  it("turns the document's automatic anchors off over the revision read, and reads the anchors again", async () => {
    vi.mocked(documentAnchors)
      .mockResolvedValueOnce({ found: true, sections: [], document_anchors: [], automatic: { allowed: true } })
      .mockResolvedValueOnce({
        found: true,
        sections: [],
        document_anchors: [],
        automatic: { allowed: false, off_by: "document" },
      });
    vi.mocked(setAutoAnchors).mockResolvedValue({ outcome: "updated" });
    await openCovers();
    const toggle = await screen.findByRole("switch", { name: SWITCH });
    expect(toggle).toBeChecked();
    await userEvent.click(toggle);
    expect(setAutoAnchors).toHaveBeenCalledExactlyOnceWith(PLACE, URI, { auto_anchors: false, expected_revision: 3 });
    await waitFor(() => expect(screen.getByRole("switch", { name: SWITCH })).not.toBeChecked());
    expect(documentAnchors).toHaveBeenCalledTimes(2);
  });

  it("reads the outline again when the view reads another revision", async () => {
    vi.mocked(documentAnchors)
      .mockResolvedValueOnce({ found: true, sections: [], document_anchors: [], automatic: { allowed: true } })
      .mockResolvedValueOnce({
        found: true,
        sections: [],
        document_anchors: [],
        automatic: { allowed: false, off_by: "document" },
      });
    const { rerender } = await openCovers();
    expect(await screen.findByRole("switch", { name: SWITCH })).toBeChecked();
    rerender(covers(null, 4));
    await waitFor(() => expect(screen.getByRole("switch", { name: SWITCH })).not.toBeChecked());
    expect(documentAnchors).toHaveBeenCalledTimes(2);
  });

  it("says why nothing was saved: another write came first, or the server ignored the field", async () => {
    vi.mocked(documentAnchors).mockResolvedValue({
      found: true,
      sections: [],
      document_anchors: [],
      automatic: { allowed: false, off_by: "document" },
    });
    vi.mocked(setAutoAnchors).mockResolvedValueOnce({
      outcome: "conflict",
      current: { revision: 4, content_sha256: "c", actor: "human:dana", written_at: new Date().toISOString() },
    });
    const onReload = vi.fn();
    await openCovers(null, 3, onReload);
    await userEvent.click(await screen.findByRole("switch", { name: SWITCH }));
    const alert = await screen.findByRole("alert");
    expect(alert).toHaveTextContent(`${URI} changed since you opened it. Nothing was saved.`);
    expect(alert).toHaveTextContent("Live now: revision 4 by dana (person)");
    await userEvent.click(screen.getByRole("button", { name: "Reload" }));
    expect(onReload).toHaveBeenCalled();
    expect(screen.queryByRole("alert")).toBeNull();
    vi.mocked(setAutoAnchors).mockResolvedValueOnce({ outcome: "unchanged", ignored_args: ["auto_anchors"] });
    await userEvent.click(screen.getByRole("switch", { name: SWITCH }));
    await waitFor(() =>
      expect(screen.getByRole("status")).toHaveTextContent(
        "Not applied by this server: Automatic anchors for this document. Try again after the upgrade.",
      ),
    );
    expect(screen.queryByRole("alert")).toBeNull();
    expect(documentAnchors).toHaveBeenCalledTimes(1);
  });

  it("shows a known viewer the switch disabled with the role it needs", async () => {
    vi.mocked(documentAnchors).mockResolvedValue({
      found: true,
      sections: [],
      document_anchors: [],
      automatic: { allowed: true },
    });
    await openCovers("Needs writer on team.");
    const toggle = await screen.findByRole("switch", { name: SWITCH });
    expect(toggle).toBeDisabled();
    expect(toggle).toHaveAccessibleDescription(/Needs writer on team\.$/);
  });

  it("says how to anchor a document with no anchor", async () => {
    vi.mocked(documentAnchors).mockResolvedValue({ found: true, sections: [], document_anchors: [] });
    await openCovers();
    expect(await screen.findByText(/^This document has no anchors\./)).toBeInTheDocument();
  });

  it("says nothing of anchors a server does not serve", async () => {
    vi.mocked(documentAnchors).mockResolvedValue({ found: true, sections: [] });
    await openCovers();
    await vi.waitFor(() => expect(documentAnchors).toHaveBeenCalled());
    expect(screen.queryByText(/no anchors/)).toBeNull();
  });
});

describe("documentSwitch", () => {
  it("reads the document's own switch only where no wider switch hides it", () => {
    expect(documentSwitch({ allowed: true })).toBe(true);
    expect(documentSwitch({ allowed: false, off_by: "frontmatter" })).toBe(true);
    expect(documentSwitch({ allowed: false, off_by: "document" })).toBe(false);
    for (const off_by of ["repository", "excluded_path", "namespace", ""])
      expect(documentSwitch({ allowed: false, off_by })).toBeNull();
    expect(documentSwitch(null)).toBeNull();
  });
});

describe("resolvedPlace and trackingLine", () => {
  it("hides the code details of a repository the caller cannot read", () => {
    expect(resolvedPlace(anchor({ code_details: false }))).toBe("code details hidden");
  });

  it("says why an automatic anchor only covers", () => {
    const off = anchor({ channel: "automatic", tracks: false, coverage_only: "auto_off" });
    expect(trackingLine(off, { allowed: false, off_by: "namespace" })).toBe("(automatic anchors off: this namespace)");
    expect(trackingLine(off, { allowed: false, off_by: "excluded_path" })).toBe("coverage only (excluded path)");
  });
});
