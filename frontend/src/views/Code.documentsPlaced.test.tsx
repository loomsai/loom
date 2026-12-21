/**
 * A repository whose documents are in a collection is not removed (`DOCUMENTS_PLACED`):
 * whether the server throws the refusal or lists it as a `refused` entry, the page says the
 * two steps and offers an action that opens the repository's Documents panel.
 */
import { act, cleanup, render, screen, within } from "../test/rtl";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { removeCodeRepo, removeCodeRepoAll, type CodeRepoDocuments, type CodeRepoSummary, type WhoAmI } from "../api";
import { toast, type ToastOpts } from "../components/Toast";
import { ApiError } from "../lib/errors";
import { DOCUMENTS_PLACED_STEPS } from "../lib/repositoryCard";
import { invalidateShared } from "../lib/sharedReads";
import { useStore } from "../lib/state";
import { codeRepoFixture, stubCodeFetch } from "../test/codeRepos";
import { must } from "../test/must";
import { CodeView } from "./Code";

vi.mock("../api", async (importOriginal) => {
  const actual = await importOriginal<typeof import("../api")>();
  return { ...actual, removeCodeRepo: vi.fn(), removeCodeRepoAll: vi.fn(), isAuthDisabled: () => false };
});
vi.mock("../api/livingDocs", async (importOriginal) => ({
  ...(await importOriginal<typeof import("../api/livingDocs")>()),
  repositoryChecks: vi.fn(async () => []),
}));
vi.mock("../components/ConfirmDialog", async (importOriginal) => ({
  ...(await importOriginal<typeof import("../components/ConfirmDialog")>()),
  confirmAction: vi.fn(async () => true),
}));
vi.mock("../components/Toast", async (importOriginal) => ({
  ...(await importOriginal<typeof import("../components/Toast")>()),
  toast: vi.fn(),
}));

const whoami: WhoAmI = { authenticated: true, subject: "a@example.com", org: "dev", roles: ["USER"], namespaces: [] };
const documents: CodeRepoDocuments = {
  enabled: true,
  paths: ["docs/**/*.md"],
  link_template: "",
  namespace: "handbook",
  count: 12,
  head: "0123456789abcdef",
  left_out: 0,
  collection: "handbook",
  repo_id: "r-1",
  can_enable: true,
};
const row: CodeRepoSummary = {
  ...codeRepoFixture,
  my_role: "admin",
  my_status: "member",
  source: "registry",
  docs_namespace: "code-app",
  documents,
};
const refusal = () =>
  new ApiError({ status: 409, code: "DOCUMENTS_PLACED", message: "this repository's documents are in a collection" });

/** The steps toast the refusal raised, with the action it carries. */
function placedToast(): ToastOpts {
  const call = vi.mocked(toast).mock.calls.find(([msg]) => msg === DOCUMENTS_PLACED_STEPS);
  expect(call?.[1]).toBe("error");
  return must(call?.[2], "the steps toast's options");
}

/** Runs the toast's action and waits for the Documents panel it opens, focused. */
async function openDocuments(opts: ToastOpts) {
  expect(opts.action?.label).toBe("Open Documents");
  expect(opts.stays).toBe(true);
  act(() => must(opts.action, "the toast's action").run());
  const section = await screen.findByRole("region", { name: "Markdown files as documents" });
  expect(section).toHaveFocus();
}

describe("a removal refused because the documents are in a collection", () => {
  beforeEach(() => {
    invalidateShared();
    useStore.setState({
      authed: true,
      whoami,
      identity: { org: "dev", namespace: "default", agent: "loom-ui" },
      view: "code",
    });
    stubCodeFetch(() => [row], { "/v1/tracker.source.list": { sources: [], self_service: true } });
  });
  afterEach(() => {
    cleanup();
    vi.unstubAllGlobals();
    vi.mocked(toast).mockClear();
    vi.mocked(removeCodeRepo).mockReset();
    vi.mocked(removeCodeRepoAll).mockReset();
    useStore.setState({ whoami: null });
  });

  async function removeRepository() {
    const user = userEvent.setup();
    render(<CodeView />);
    await user.click(await screen.findByRole("button", { name: "More actions for acme/app" }));
    const menu = await screen.findByRole("menu");
    await user.click(await within(menu).findByRole("menuitem", { name: "Remove repository…" }));
  }

  it("names the two steps when the removal throws it, and opens the Documents panel", async () => {
    vi.mocked(removeCodeRepoAll).mockRejectedValue(refusal());
    await removeRepository();
    await vi.waitFor(() => expect(removeCodeRepoAll).toHaveBeenCalledOnce());
    // The panel is folded until the action opens it.
    expect(screen.queryByRole("region", { name: "Markdown files as documents" })).toBeNull();
    await vi.waitFor(() => placedToast());
    await openDocuments(placedToast());
  });

  it("names the two steps when a branch is refused with it, and opens the Documents panel", async () => {
    vi.mocked(removeCodeRepoAll).mockResolvedValue({
      org: "dev",
      repo: "acme/app",
      removed: [],
      refused: [
        {
          namespace: "code-app",
          branch: "main",
          code: "DOCUMENTS_PLACED",
          message: "this repository's documents are in a collection",
          retired: false,
        },
      ],
    });
    await removeRepository();
    await vi.waitFor(() => placedToast());
    await openDocuments(placedToast());
  });
});
