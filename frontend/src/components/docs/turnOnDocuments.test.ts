import { afterEach, describe, expect, it, vi } from "vitest";
import { type CodeRepoDocuments, type CodeRepoSummary, setCodeRepoDocuments } from "../../api";
import { sharedCodeRepos } from "../../lib/sharedReads";
import { codeRepoFixture } from "../../test/codeRepos";
import { must } from "../../test/must";
import { act, cleanup, renderHook } from "../../test/rtl";
import { confirmAction } from "../ConfirmDialog";
import { check } from "./fixtures";
import { enableEffects, turnOnDocuments, useEnableDocuments } from "./turnOnDocuments";

vi.mock("../../api", async (importOriginal) => ({
  ...(await importOriginal<typeof import("../../api")>()),
  setCodeRepoDocuments: vi.fn(async () => ({ enabled: true })),
}));
vi.mock("../../lib/sharedReads", async (importOriginal) => ({
  ...(await importOriginal<typeof import("../../lib/sharedReads")>()),
  sharedCodeRepos: vi.fn(async () => []),
}));
vi.mock("../ConfirmDialog", () => ({ confirmAction: vi.fn(async () => true) }));

const OFF = { paths: ["docs/**/*.md"], link_template: "https://git.example.com/acme/api/blob/{commit}/{path}" };
const EFFECTS = "Turning it on puts acme/api's Markdown in loom_search for everyone who reads acme/api.";

describe("turnOnDocuments", () => {
  afterEach(() => vi.clearAllMocks());

  it("asks with the server's words on what turning them on does, keeping the paths and template", async () => {
    await turnOnDocuments("acme", "code-acme-api", OFF, EFFECTS);
    expect(confirmAction).toHaveBeenCalledWith(expect.objectContaining({ message: EFFECTS }));
    expect(setCodeRepoDocuments).toHaveBeenCalledExactlyOnceWith("acme", "code-acme-api", { enabled: true, ...OFF });
  });

  it("turns nothing on when the person cancels", async () => {
    vi.mocked(confirmAction).mockResolvedValueOnce(false);
    expect(await turnOnDocuments("acme", "code-acme-api", OFF, EFFECTS)).toBeNull();
    expect(setCodeRepoDocuments).not.toHaveBeenCalled();
  });
});

describe("enableEffects", () => {
  it("words the turn-on only for a repository whose files have an address, from a server that words it", () => {
    expect(enableEffects({ repo_id: "r-1", enable_effects: EFFECTS })).toBe(EFFECTS);
    expect(enableEffects({ repo_id: "", enable_effects: EFFECTS })).toBe("");
    expect(enableEffects({})).toBe("");
  });
});

// The Library's check line: the repository row `code.repos` lists for the check's code
// namespace decides, whatever grant the caller holds there.
describe("useEnableDocuments", () => {
  afterEach(() => {
    cleanup();
    vi.clearAllMocks();
  });

  const OFF_CHECK = check({ documents_off: true });
  const SERVED: CodeRepoDocuments = {
    ...OFF,
    enabled: false,
    namespace: "code-acme-api",
    count: 0,
    head: "",
    left_out: 0,
    repo_id: "r-1",
    can_enable: true,
    enable_effects: EFFECTS,
  };
  const listed = (documents: CodeRepoDocuments, my_role: CodeRepoSummary["my_role"] = "viewer"): CodeRepoSummary => ({
    ...codeRepoFixture,
    org: "acme",
    namespace: "code-acme-api",
    my_role,
    documents,
  });

  /** The action the check line offers for `OFF_CHECK` once `code.repos` answered `row`. */
  async function offered(row: CodeRepoSummary, onDone = () => {}) {
    vi.mocked(sharedCodeRepos).mockResolvedValue([row]);
    const { result } = renderHook(() => useEnableDocuments("acme", [OFF_CHECK], onDone));
    await act(async () => {});
    return result.current(OFF_CHECK);
  }

  it("turns the documents on where the server says the caller can, with its words and the stored option", async () => {
    const onDone = vi.fn();
    must(await offered(listed(SERVED), onDone), "Turn on")();
    await vi.waitFor(() => expect(onDone).toHaveBeenCalledOnce());
    expect(sharedCodeRepos).toHaveBeenCalledExactlyOnceWith("acme");
    expect(confirmAction).toHaveBeenCalledWith(expect.objectContaining({ message: EFFECTS }));
    expect(setCodeRepoDocuments).toHaveBeenCalledExactlyOnceWith("acme", "code-acme-api", { enabled: true, ...OFF });
  });

  it("offers nothing where the server does not admit the caller, the files have no address or no effects are worded", async () => {
    for (const over of [{ can_enable: false }, { repo_id: "" }, { enable_effects: undefined }]) {
      expect(await offered(listed({ ...SERVED, ...over }, "admin"))).toBeNull();
      cleanup();
    }
  });

  it("reads no repositories while no check has the documents off", async () => {
    renderHook(() => useEnableDocuments("acme", [check()], () => {}));
    await act(async () => {});
    expect(sharedCodeRepos).not.toHaveBeenCalled();
  });
});
