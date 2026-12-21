// Explore's Docs covering: the sections that describe a file or a symbol, read on mount, each
// with its anchor, its mark's class and served note, and why coding sessions' hooks leave it
// out; Show all, the empty text with Draft a document under a file's, a server without the
// read and a failed read.
import { act, cleanup, fireEvent, render, screen, waitFor } from "../../test/rtl";
import { afterEach, describe, expect, it, vi } from "vitest";
import type { CoveringRow, KnowledgeCovering } from "../../api/knowledgeCovering";
import { ApiError } from "../../lib/errors";
import { useStore } from "../../lib/state";
import { axeViolations } from "../../test/axe";
import { DocsCovering } from "./DocsCovering";

const api = vi.hoisted(() => ({ knowledgeCovering: vi.fn() }));
vi.mock("../../api/knowledgeCovering", async (importOriginal) => ({
  ...(await importOriginal<typeof import("../../api/knowledgeCovering")>()),
  ...api,
}));
// DraftFromCode's own reads are its spec's: here, where it mounts and with what.
vi.mock("./DraftFromCode", () => ({
  DraftFromCode: ({ org, repo, path }: { org: string; repo: string; path: string }) => (
    <p data-testid="draft-from-code">{`${org} ${repo} ${path}`}</p>
  ),
}));

const ME = { org: "acme", namespace: "team" };
const REPO = "code/acme-widgets";
const FILE = "src/auth/token.ts";

function row(over: Partial<CoveringRow> = {}): CoveringRow {
  return {
    namespace: "team",
    source_uri: "notes/auth.md",
    title: "Auth",
    text_owner: { kind: "loom" },
    location: "[notes/auth.md] Auth › Token validation",
    section: "Token validation",
    section_path: ["Token validation"],
    anchor: { declared: "validateToken", channel: "automatic", kind: "symbol", path: FILE, name: "validateToken" },
    mark: null,
    in_hook: true,
    not_in_hook: "",
    ...over,
  };
}

function answer(rows: CoveringRow[], over: Partial<KnowledgeCovering> = {}): KnowledgeCovering {
  return {
    repo: "0123456789",
    code_namespace: REPO,
    rows,
    total: rows.length,
    checked: { state: "checked", reason: "", note: "" },
    ...over,
  };
}

async function shown(query: { path: string } | { symbol: string } = { path: FILE }) {
  const view = render(<DocsCovering identity={ME} repo={REPO} query={query} />);
  await act(async () => {});
  return view;
}

afterEach(() => {
  cleanup();
  vi.clearAllMocks();
});

describe("DocsCovering", () => {
  it("reads the file's sections for the caller's namespace and words each row", async () => {
    api.knowledgeCovering.mockResolvedValue(
      answer(
        [
          row({
            mark: {
              mark_id: "m1",
              trust: "possibly_stale",
              cause: "code",
              note: "validateToken's signature changed in a1b2c3d4e5f6.",
            },
          }),
          row({
            source_uri: "notes/billing.md",
            location: "[notes/billing.md] Billing",
            section: "",
            section_path: [],
            anchor: { declared: "src/auth/**", channel: "frontmatter", kind: "glob", path: "src/auth/", name: "" },
            mark: { mark_id: "m2", trust: "code_moved", cause: "code", note: "The code moved." },
            in_hook: false,
            not_in_hook: "not_taken_up",
          }),
        ],
        { checked: { state: "behind", reason: "", note: "Checked up to a1b2c3d4e5f6, 2 hours behind." } },
      ),
    );
    const { container } = await shown();
    expect(api.knowledgeCovering).toHaveBeenCalledWith(ME, { path: FILE }, { repo: REPO }, expect.any(AbortSignal));
    expect(screen.getByText("Checked up to a1b2c3d4e5f6, 2 hours behind.")).toBeInTheDocument();
    const link = screen.getByRole("link", { name: "[notes/auth.md] Auth › Token validation" });
    expect(link.getAttribute("href")).toContain("doc=notes%2Fauth.md");
    expect(screen.getByText("describes validateToken (Automatic)")).toBeInTheDocument();
    expect(screen.getByText("Possibly stale")).toBeInTheDocument();
    expect(screen.getByText("validateToken's signature changed in a1b2c3d4e5f6.")).toBeInTheDocument();
    expect(screen.getByText("covers src/auth/** (Frontmatter)")).toBeInTheDocument();
    expect(screen.getByText("Code moved")).toBeInTheDocument();
    expect(screen.getByText("Not in coding sessions: not taken up")).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: /Show all/ })).not.toBeInTheDocument();
    expect(await axeViolations(container)).toEqual([]);
  });

  it("labels a returned mark by its cause, as the Library's callout does", async () => {
    api.knowledgeCovering.mockResolvedValue(
      answer([
        row({ mark: { mark_id: "m1", trust: "back", cause: "code", note: "" } }),
        row({
          source_uri: "notes/billing.md",
          location: "[notes/billing.md] Billing",
          section: "",
          section_path: [],
          mark: { mark_id: "m2", trust: "back", cause: "source", note: "" },
        }),
      ]),
    );
    await shown();
    expect(screen.getByText("Code back to anchored text")).toBeInTheDocument();
    expect(screen.getByText("Source back to the revision it was built from")).toBeInTheDocument();
  });

  it("names a symbol anchor served without a name by the part after its path, as the CLI does", async () => {
    const anchor: CoveringRow["anchor"] = {
      declared: "src/auth.ts#validateToken",
      channel: "inline",
      kind: "symbol",
      path: FILE,
      name: "",
    };
    api.knowledgeCovering.mockResolvedValue(answer([row({ anchor })]));
    await shown();
    expect(screen.getByText("describes validateToken (Inline)")).toBeInTheDocument();
  });

  it("opens a document of the caller's namespace in the Library here", async () => {
    api.knowledgeCovering.mockResolvedValue(answer([row()]));
    await shown();
    fireEvent.click(screen.getByRole("link", { name: "[notes/auth.md] Auth › Token validation" }));
    expect(useStore.getState().pendingDocSourceUri).toBe("notes/auth.md");
    expect(window.location.search).toContain("doc=notes%2Fauth.md");
  });

  it("links a collection's document there, another namespace's with its namespace, a repository's file at its host", async () => {
    api.knowledgeCovering.mockResolvedValue(
      answer([
        row({ namespace: "col-handbook", source_uri: "h.md", location: "[h.md] Handbook" }),
        row({ namespace: "platform", source_uri: "p.md", location: "[p.md] Platform" }),
        row({
          source_uri: "repo-doc:0123456789:docs/auth.md",
          location: "docs/auth.md › Token validation",
          text_owner: {
            kind: "repository",
            repo_name: REPO,
            repo_path: "docs/auth.md",
            link: "https://git.example/docs/auth.md",
          },
        }),
        row({ source_uri: "repo-doc:0123456789:docs/b.md", location: "docs/b.md", text_owner: { kind: "repository" } }),
      ]),
    );
    await shown();
    const handbook = screen.getByRole("link", { name: "[h.md] Handbook" }).getAttribute("href") ?? "";
    expect(handbook).toContain("collection=col-handbook");
    expect(handbook).toContain("doc=h.md");
    // The browser loads another namespace's document: at /library, which every build serves.
    expect(screen.getByRole("link", { name: "[p.md] Platform" })).toHaveAttribute(
      "href",
      "/library?namespace=platform&doc=p.md",
    );
    expect(screen.getByRole("link", { name: /docs\/auth\.md › Token validation/ })).toHaveAttribute(
      "href",
      "https://git.example/docs/auth.md",
    );
    expect(screen.queryByRole("link", { name: "docs/b.md" })).not.toBeInTheDocument();
    expect(screen.getByText("docs/b.md")).toBeInTheDocument();
    fireEvent.click(screen.getByRole("link", { name: "[h.md] Handbook" }));
    expect(useStore.getState().pendingDocSourceUri).toBe("h.md");
    expect(window.location.search).toContain("collection=col-handbook");
  });

  it("shows all, up to the most one read answers, and hands the focus to the rows", async () => {
    const ten = Array.from({ length: 10 }, (_, i) => row({ source_uri: `n${i}.md`, location: `[n${i}.md] N${i}` }));
    const twelve = [
      ...ten,
      row({ source_uri: "n10.md", location: "[n10.md] N10" }),
      row({ source_uri: "n11.md", location: "[n11.md] N11" }),
    ];
    api.knowledgeCovering.mockResolvedValueOnce(answer(ten, { total: 12 })).mockResolvedValueOnce(answer(twelve));
    await shown();
    expect(screen.getAllByRole("listitem")).toHaveLength(10);
    await act(async () => {
      fireEvent.click(screen.getByRole("button", { name: "Show all (12)" }));
    });
    expect(api.knowledgeCovering).toHaveBeenLastCalledWith(
      ME,
      { path: FILE },
      { repo: REPO, limit: 50 },
      expect.any(AbortSignal),
    );
    await waitFor(() => expect(screen.getAllByRole("listitem")).toHaveLength(12));
    expect(screen.queryByRole("button", { name: /Show all/ })).not.toBeInTheDocument();
    expect(document.activeElement).toBe(screen.getByRole("list"));
  });

  it("says which of more than fifty sections it shows", async () => {
    const ten = Array.from({ length: 10 }, (_, i) => row({ source_uri: `n${i}.md`, location: `[n${i}.md] N${i}` }));
    const fifty = Array.from({ length: 50 }, (_, i) => row({ source_uri: `n${i}.md`, location: `[n${i}.md] N${i}` }));
    api.knowledgeCovering
      .mockResolvedValueOnce(answer(ten, { total: 60 }))
      .mockResolvedValueOnce(answer(fifty, { total: 60 }));
    await shown();
    await act(async () => {
      fireEvent.click(screen.getByRole("button", { name: "Show all (60)" }));
    });
    await waitFor(() => expect(screen.getByText("The nearest 50 of 60 covering sections.")).toBeInTheDocument());
  });

  it("says how a section comes to cover a file or a symbol when none does", async () => {
    api.knowledgeCovering.mockResolvedValue(answer([]));
    const { container } = await shown();
    const empty = screen.getByText(/No document section covers this file/);
    expect(empty).toHaveTextContent(
      "No document section covers this file. A section covers code through paths: frontmatter, a <!-- loom:covers … --> line or a backticked name.",
    );
    expect([...empty.querySelectorAll("code")].map((c) => c.textContent)).toEqual(["paths:", "<!-- loom:covers … -->"]);
    expect(await axeViolations(container)).toEqual([]);
    cleanup();
    await shown({ symbol: "Invoice.total" });
    expect(api.knowledgeCovering).toHaveBeenLastCalledWith(
      ME,
      { symbol: "Invoice.total" },
      { repo: REPO },
      expect.any(AbortSignal),
    );
    expect(screen.getByText(/No document section describes Invoice\.total\./)).toBeInTheDocument();
  });

  it("empty file panel mounts DraftFromCode; symbol panel and rows do not", async () => {
    api.knowledgeCovering.mockResolvedValue(answer([]));
    await shown();
    expect(screen.getByTestId("draft-from-code")).toHaveTextContent(`acme ${REPO} ${FILE}`);
    cleanup();
    await shown({ symbol: "Invoice.total" });
    expect(screen.queryByTestId("draft-from-code")).not.toBeInTheDocument();
    cleanup();
    api.knowledgeCovering.mockResolvedValue(answer([row()]));
    await shown();
    expect(screen.queryByTestId("draft-from-code")).not.toBeInTheDocument();
    cleanup();
    api.knowledgeCovering.mockResolvedValue(
      answer([], { checked: { state: "not_checked", reason: "unknown", note: "Unknown repository." } }),
    );
    await shown();
    expect(screen.queryByTestId("draft-from-code")).not.toBeInTheDocument();
  });

  it("prints only the check's note for a repository the server does not know", async () => {
    api.knowledgeCovering.mockResolvedValue(
      answer([], {
        checked: { state: "not_checked", reason: "unknown", note: "This server does not know that repository." },
      }),
    );
    await shown();
    expect(screen.getByText("This server does not know that repository.")).toBeInTheDocument();
    expect(screen.queryByText(/No document section/)).not.toBeInTheDocument();
  });

  it("says a server without the read does not support it", async () => {
    api.knowledgeCovering.mockRejectedValue(new ApiError({ status: 404 }));
    const { container } = await shown();
    expect(screen.getByRole("status")).toHaveTextContent("This server does not support Docs covering.");
    expect(await axeViolations(container)).toEqual([]);
  });

  it("words a failed read and reads again on Retry", async () => {
    api.knowledgeCovering
      .mockRejectedValueOnce(new ApiError({ status: 503, code: "BACKEND_UNAVAILABLE", message: "ClickHouse is busy." }))
      .mockResolvedValueOnce(answer([row()]));
    await shown();
    expect(screen.getByRole("alert")).toHaveTextContent(/^Couldn't load the covering sections: .*ClickHouse is busy\./);
    await act(async () => {
      fireEvent.click(screen.getByRole("button", { name: "Retry" }));
    });
    expect(api.knowledgeCovering).toHaveBeenCalledTimes(2);
    await waitFor(() => expect(screen.getByRole("link", { name: /Token validation/ })).toBeInTheDocument());
  });
});
