import { cleanup, fireEvent, render, screen, waitFor, within } from "../../test/rtl";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

// jsdom's input has no folder picking: the button works only where the browser has it.
vi.hoisted(() => {
  Object.defineProperty(HTMLInputElement.prototype, "webkitdirectory", {
    value: false,
    writable: true,
    configurable: true,
  });
});
vi.mock("../../api", async (importOriginal) => ({
  ...(await importOriginal<typeof import("../../api")>()),
  checkSkill: vi.fn(),
}));
import { ApiError, checkSkill, type SkillCheckResponse } from "../../api";
import { useStore } from "../../lib/state";
import { axeViolations } from "../../test/axe";
import { CheckFolder, FINDING_DOCS } from "./CheckFolder";

// Check a folder: what the browser sends of a picked folder, what stops it before anything
// is sent, and how the server's answer is drawn.

const ACCEPTED: SkillCheckResponse = {
  ok: true,
  refusals: [],
  findings: [],
  name: "deploy-notes",
  description: "How this team deploys.",
  content_sha256: "f".repeat(64),
  bytes: 120,
  file_count: 2,
  operations: [],
};

/** A file as the folder picker gives it: its bytes and its path from the picked folder. */
function picked(path: string, body: BlobPart = "text"): File {
  const file = new File([body], path.split("/").pop() as string);
  Object.defineProperty(file, "webkitRelativePath", { value: path });
  return file;
}

function pick(files: File[]) {
  fireEvent.change(screen.getByLabelText("Choose a folder to check"), { target: { files } });
}

describe("Check a folder", () => {
  beforeEach(() => {
    useStore.setState({
      authed: true,
      whoami: { authenticated: true, subject: "alice", org: "dev", roles: ["admin"] },
      identity: { org: "dev", namespace: "ns", agent: "loom-ui" },
      deniedNamespace: null,
      myNamespaces: null,
      view: "skills",
    });
    vi.mocked(checkSkill).mockResolvedValue(ACCEPTED);
  });
  afterEach(() => {
    cleanup();
    vi.clearAllMocks();
  });

  // Fails if a hidden file or folder is sent to the server, if the picked folder's own name
  // stays in the paths (the package's SKILL.md would not be at its root), or if what was
  // left out is not listed.
  it("leaves hidden paths out and says so", async () => {
    const { container } = render(<CheckFolder />);
    // The button opens the browser's folder picker.
    const opened = vi.spyOn(HTMLInputElement.prototype, "click").mockImplementation(() => {});
    const button = screen.getByRole("button", { name: "Check a folder" });
    expect(button).not.toHaveAttribute("aria-disabled");
    await userEvent.click(button);
    expect(opened).toHaveBeenCalledTimes(1);
    opened.mockRestore();
    pick([
      picked("deploy-notes/SKILL.md", "---\nname: deploy-notes\n---\n"),
      picked("deploy-notes/references/steps.md", "one"),
      picked("deploy-notes/.git/config"),
      picked("deploy-notes/.git/objects/ab/cd"),
      picked("deploy-notes/.DS_Store"),
      picked("deploy-notes/references/.cache/x.md"),
      picked("deploy-notes/__MACOSX/._SKILL.md"),
    ]);
    const dialog = await screen.findByRole("dialog", { name: "Check a folder" });
    expect(
      await within(dialog).findByRole("heading", { name: "This folder is a package Loom accepts" }),
    ).toBeInTheDocument();
    expect(vi.mocked(checkSkill)).toHaveBeenCalledTimes(1);
    expect(vi.mocked(checkSkill).mock.calls[0][0]).toMatchObject({ org: "dev", namespace: "ns" });
    expect(vi.mocked(checkSkill).mock.calls[0][1]).toEqual([
      { path: "SKILL.md", text: "---\nname: deploy-notes\n---\n" },
      { path: "references/steps.md", text: "one" },
    ]);
    const leftOut = within(dialog).getByRole("list", { name: "Not sent" });
    expect(
      within(leftOut)
        .getAllByRole("listitem")
        .map((li) => li.textContent),
    ).toEqual([".DS_Store", ".git/", "__MACOSX/", "references/.cache/"]);
    // What the folder declares, under the lists.
    expect(within(dialog).getByText("deploy-notes")).toBeInTheDocument();
    expect(within(dialog).getByText("How this team deploys.")).toBeInTheDocument();
    expect(within(dialog).getByText("f".repeat(64))).toBeInTheDocument();
    // The verdict is about the package rules: the page never calls a folder safe.
    expect(dialog.textContent).not.toMatch(/\bsafe\b/i);
    expect(await axeViolations(container)).toEqual([]);
    expect(await axeViolations(dialog)).toEqual([]);
  });

  // Fails if a file that is not UTF-8 text is sent as mangled text or dropped silently: the
  // server would check a package that is not the folder.
  it("a file that is not text stops the check", async () => {
    render(<CheckFolder />);
    pick([picked("deploy-notes/SKILL.md"), picked("deploy-notes/assets/logo.png", new Uint8Array([0xff, 0xfe, 0x00]))]);
    const dialog = await screen.findByRole("dialog", { name: "Check a folder" });
    expect(await within(dialog).findByRole("alert")).toHaveTextContent(
      "assets/logo.png is not UTF-8 text. Nothing was sent.",
    );
    expect(vi.mocked(checkSkill)).not.toHaveBeenCalled();
    expect(within(dialog).queryByRole("heading", { name: /package Loom accepts/ })).toBeNull();
    expect(await axeViolations(dialog)).toEqual([]);
  });

  // Fails if a file the browser could not read is reported as text in another encoding:
  // the message would name a cause the page does not know.
  it("a file that cannot be read stops the check and is not called another encoding", async () => {
    const gone = picked("deploy-notes/references/steps.md");
    Object.defineProperty(gone, "arrayBuffer", {
      value: () => Promise.reject(new DOMException("The file could not be found.", "NotFoundError")),
    });
    render(<CheckFolder />);
    pick([picked("deploy-notes/SKILL.md"), gone]);
    const dialog = await screen.findByRole("dialog", { name: "Check a folder" });
    const alert = await within(dialog).findByRole("alert");
    expect(alert).toHaveTextContent("references/steps.md could not be read. Nothing was sent.");
    expect(alert).not.toHaveTextContent("UTF-8");
    expect(vi.mocked(checkSkill)).not.toHaveBeenCalled();
    expect(await axeViolations(dialog)).toEqual([]);
  });

  // Fails if a file with more characters than the server takes is sent: the server refuses
  // the whole request, and its answer names a place in the request instead of the file.
  it("a file with more characters than a skill's file holds stops the check", async () => {
    render(<CheckFolder />);
    pick([picked("deploy-notes/SKILL.md"), picked("deploy-notes/references/long.md", "a".repeat(400_001))]);
    const dialog = await screen.findByRole("dialog", { name: "Check a folder" });
    expect(await within(dialog).findByRole("alert")).toHaveTextContent(
      "references/long.md is larger than a skill's file can be. Nothing was sent.",
    );
    expect(vi.mocked(checkSkill)).not.toHaveBeenCalled();
    expect(await axeViolations(dialog)).toEqual([]);

    // The bound is counted as the server counts it: 400,000 characters pass, and a
    // character outside the basic plane is one character, not two.
    pick([
      picked("deploy-notes/SKILL.md", "a".repeat(400_000)),
      picked("deploy-notes/references/faces.md", "\u{1F600}".repeat(250_000)),
    ]);
    expect(
      await within(dialog).findByRole("heading", { name: "This folder is a package Loom accepts" }),
    ).toBeInTheDocument();
    expect(vi.mocked(checkSkill)).toHaveBeenCalledTimes(1);
  });

  // Fails if a refusal is drawn among the findings (a refused folder would read as
  // accepted), if a name this build does not hold goes unmarked, or if the heading says
  // "accepts" while the server refuses.
  it("draws refusals, findings and operations apart", async () => {
    vi.mocked(checkSkill).mockResolvedValue({
      ...ACCEPTED,
      ok: false,
      refusals: [
        { code: "file_type", path: "run.sh", line: 0, message: "run.sh: a skill holds text files of known types." },
      ],
      findings: [
        { code: "names_secret", path: "SKILL.md", line: 12, message: "SKILL.md line 12 asks for a credential." },
      ],
      operations: [
        { name: "memory.search", kind: "op", known: true, path: "SKILL.md", line: 4 },
        { name: "memory.teleport", kind: "op", known: false, path: "SKILL.md", line: 9 },
      ],
    });
    render(<CheckFolder />);
    pick([picked("deploy-notes/SKILL.md"), picked("deploy-notes/run.sh")]);
    const dialog = await screen.findByRole("dialog", { name: "Check a folder" });
    expect(
      await within(dialog).findByRole("heading", { name: "This folder is not a package Loom accepts" }),
    ).toBeInTheDocument();
    expect(within(dialog).queryByRole("heading", { name: "This folder is a package Loom accepts" })).toBeNull();
    expect(within(dialog).getByRole("heading", { name: "Checks" })).toBeInTheDocument();

    const refused = within(dialog).getByRole("list", { name: "Refused" });
    expect(within(refused).getAllByRole("listitem")).toHaveLength(1);
    expect(refused).toHaveTextContent("run.sh: a skill holds text files of known types.");
    expect(refused).toHaveTextContent("file_type");
    const look = within(dialog).getByRole("list", { name: "Worth a look" });
    expect(within(look).getAllByRole("listitem")).toHaveLength(1);
    expect(look).toHaveTextContent("SKILL.md line 12 asks for a credential.");
    expect(look).not.toHaveTextContent("run.sh");

    const named = within(within(dialog).getByRole("list", { name: "Operations it names" })).getAllByRole("listitem");
    expect(named).toHaveLength(2);
    expect(named[0]).toHaveTextContent("memory.search");
    expect(named[0]).toHaveTextContent("SKILL.md:4");
    expect(named[0]).not.toHaveTextContent("not held by this server's build");
    expect(named[1]).toHaveTextContent("memory.teleport");
    expect(named[1]).toHaveTextContent("not held by this server's build");
    expect(dialog.textContent).not.toMatch(/\bsafe\b/i);
    expect(await axeViolations(dialog)).toEqual([]);
  });

  // Fails if anything but a refusal keeps a folder from being accepted: a finding is advice,
  // and a name this build does not hold is a fact about the build.
  it("accepts a folder with a finding and an operation this build does not hold", async () => {
    vi.mocked(checkSkill).mockResolvedValue({
      ...ACCEPTED,
      findings: [
        { code: "names_secret", path: "SKILL.md", line: 12, message: "SKILL.md line 12 asks for a credential." },
      ],
      operations: [{ name: "memory.teleport", kind: "op", known: false, path: "SKILL.md", line: 9 }],
    });
    render(<CheckFolder />);
    pick([picked("deploy-notes/SKILL.md")]);
    const dialog = await screen.findByRole("dialog", { name: "Check a folder" });
    expect(
      await within(dialog).findByRole("heading", { name: "This folder is a package Loom accepts" }),
    ).toBeInTheDocument();
    expect(within(dialog).queryByRole("heading", { name: "This folder is not a package Loom accepts" })).toBeNull();
    expect(within(dialog).queryByRole("list", { name: "Refused" })).toBeNull();
    const look = within(dialog).getByRole("list", { name: "Worth a look" });
    expect(within(look).getAllByRole("listitem")).toHaveLength(1);
    expect(look).toHaveTextContent("SKILL.md line 12 asks for a credential.");
    const named = within(within(dialog).getByRole("list", { name: "Operations it names" })).getAllByRole("listitem");
    expect(named).toHaveLength(1);
    expect(named[0]).toHaveTextContent("memory.teleport");
    expect(named[0]).toHaveTextContent("not held by this server's build");
    expect(await axeViolations(dialog)).toEqual([]);
  });

  // Fails if a row does not say the role a call needs, hides that MCP does not serve the
  // name, leaves out the toolsets that list it, words a served name as not served, or
  // draws a role for a name the build does not hold.
  it("marks the role, the MCP reach and the toolsets of each operation", async () => {
    vi.mocked(checkSkill).mockResolvedValue({
      ...ACCEPTED,
      operations: [
        {
          name: "memory.set",
          kind: "op",
          known: true,
          path: "SKILL.md",
          line: 4,
          required_role: "WRITER",
          mcp: "tool",
          toolsets: ["all", "core"],
        },
        {
          name: "admin/token.mint",
          kind: "op",
          known: true,
          path: "SKILL.md",
          line: 6,
          required_role: "ORG_ADMIN",
          mcp: "none",
          toolsets: [],
        },
        {
          name: "memory.health",
          kind: "op",
          known: true,
          path: "SKILL.md",
          line: 8,
          required_role: "VIEWER",
          mcp: "loom_op",
          toolsets: [],
        },
        {
          name: "memory.teleport",
          kind: "op",
          known: false,
          path: "SKILL.md",
          line: 9,
          required_role: "",
          mcp: "",
          toolsets: [],
        },
      ],
    });
    render(<CheckFolder />);
    pick([picked("deploy-notes/SKILL.md")]);
    const dialog = await screen.findByRole("dialog", { name: "Check a folder" });
    const named = within(await within(dialog).findByRole("list", { name: "Operations it names" })).getAllByRole(
      "listitem",
    );
    expect(named.map((row) => row.textContent)).toEqual([
      "memory.setneeds writerin toolsets: all, coreSKILL.md:4",
      "admin/token.mintneeds org adminNot served over MCPSKILL.md:6",
      "memory.healthneeds viewerSKILL.md:8",
      "memory.teleportSKILL.md:9not held by this server's build",
    ]);
    expect(await axeViolations(dialog)).toEqual([]);
  });

  // Fails if an answer that carries none of the three fields draws a word for them.
  it("draws a row as before when the answer carries none of the three", async () => {
    vi.mocked(checkSkill).mockResolvedValue({
      ...ACCEPTED,
      operations: [{ name: "memory.search", kind: "op", known: true, path: "SKILL.md", line: 4 }],
    });
    render(<CheckFolder />);
    pick([picked("deploy-notes/SKILL.md")]);
    const dialog = await screen.findByRole("dialog", { name: "Check a folder" });
    const named = within(await within(dialog).findByRole("list", { name: "Operations it names" })).getAllByRole(
      "listitem",
    );
    expect(named.map((row) => row.textContent)).toEqual(["memory.searchSKILL.md:4"]);
  });

  // Fails if a code in the map is drawn without the link to its docs section, if the link
  // leads to another section, or if a code outside the map gains a link.
  it("links a finding to its docs section", async () => {
    expect(Object.keys(FINDING_DOCS).sort()).toEqual([
      "builtin_name",
      "builtin_text",
      "literal_namespace",
      "unknown_argument",
    ]);
    vi.mocked(checkSkill).mockResolvedValue({
      ...ACCEPTED,
      findings: [
        {
          code: "unknown_argument",
          path: "SKILL.md",
          line: 12,
          message: "SKILL.md line 12: `memory.update` takes no argument `pinned`",
        },
        { code: "literal_namespace", path: "SKILL.md", line: 3, message: "SKILL.md line 3: the namespace's own name" },
        { code: "external_link", path: "SKILL.md", line: 5, message: "SKILL.md line 5: a link to an address" },
        { code: "toString", path: "SKILL.md", line: 6, message: "SKILL.md line 6: a code of a later server" },
      ],
    });
    render(<CheckFolder />);
    pick([picked("deploy-notes/SKILL.md")]);
    const dialog = await screen.findByRole("dialog", { name: "Check a folder" });
    const items = within(await within(dialog).findByRole("list", { name: "Worth a look" })).getAllByRole("listitem");
    expect(items).toHaveLength(4);
    const docs = "https://loom.clickhouse.com/docs/features/skills";
    expect(within(items[0]).getByRole("link", { name: /^What to do/ })).toHaveAttribute(
      "href",
      `${docs}#an-argument-the-operation-does-not-take`,
    );
    expect(items[0]).toHaveTextContent("`memory.update` takes no argument `pinned` unknown_argument");
    expect(within(items[1]).getByRole("link", { name: /^What to do/ })).toHaveAttribute(
      "href",
      `${docs}#name-the-namespace-in-a-skill`,
    );
    expect(within(items[2]).queryByRole("link")).toBeNull();
    expect(within(items[3]).queryByRole("link")).toBeNull();
    expect(await axeViolations(dialog)).toEqual([]);
  });

  // Fails if a finding about a built-in skill is drawn without its link, or if the link
  // leads anywhere but the section that says what to save instead of a copy.
  it("links the built-in findings to the add-on section", async () => {
    vi.mocked(checkSkill).mockResolvedValue({
      ...ACCEPTED,
      name: "loom-memory",
      findings: [
        {
          code: "builtin_name",
          path: "SKILL.md",
          line: 0,
          message: "SKILL.md: This name is a built-in skill's, so a session is listed two skills with one name.",
        },
        {
          code: "builtin_text",
          path: "SKILL.md",
          line: 0,
          message: "SKILL.md: 45 of the 46 lines of the built-in skill `loom-memory` are repeated here.",
        },
      ],
    });
    render(<CheckFolder />);
    pick([picked("loom-memory/SKILL.md")]);
    const dialog = await screen.findByRole("dialog", { name: "Check a folder" });
    // A finding refuses nothing: the folder is still accepted.
    expect(
      await within(dialog).findByRole("heading", { name: "This folder is a package Loom accepts" }),
    ).toBeInTheDocument();
    const items = within(within(dialog).getByRole("list", { name: "Worth a look" })).getAllByRole("listitem");
    expect(items).toHaveLength(2);
    const section = "https://loom.clickhouse.com/docs/features/skills#add-a-skill-beside-a-built-in-skill";
    expect(items[0]).toHaveTextContent("two skills with one name. builtin_name");
    expect(within(items[0]).getByRole("link", { name: /^What to do/ })).toHaveAttribute("href", section);
    expect(items[1]).toHaveTextContent("`loom-memory` are repeated here. builtin_text");
    expect(within(items[1]).getByRole("link", { name: /^What to do/ })).toHaveAttribute("href", section);
    expect(await axeViolations(dialog)).toEqual([]);
  });

  // Fails if a check the server could not run draws as a report with nothing refused.
  it("a failed check shows the error, never an accepted folder", async () => {
    vi.mocked(checkSkill).mockRejectedValue(new ApiError({ status: 500, message: "boom" }));
    render(<CheckFolder />);
    pick([picked("deploy-notes/SKILL.md")]);
    const dialog = await screen.findByRole("dialog", { name: "Check a folder" });
    const alert = await within(dialog).findByRole("alert");
    expect(alert).toHaveTextContent("The folder was not checked.");
    // The lead-in is bold text: a heading here would skip levels under the dialog's title.
    expect(within(alert).queryByRole("heading")).toBeNull();
    expect(within(dialog).queryByRole("heading", { name: /package Loom accepts/ })).toBeNull();
    expect(within(dialog).queryByRole("list", { name: "Refused" })).toBeNull();
    expect(await axeViolations(dialog)).toEqual([]);
  });

  // Fails if an account with no role on the namespace can start a check the server refuses,
  // or if the button disappears instead of saying why.
  it("stays in view with its reason for an account without a role", async () => {
    useStore.setState({
      whoami: { authenticated: true, subject: "bob", org: "dev", roles: [], namespaces: [] },
      myNamespaces: [],
    });
    const { container } = render(<CheckFolder />);
    const button = screen.getByRole("button", { name: "Check a folder" });
    expect(button).toHaveAttribute("aria-disabled", "true");
    expect(button).toHaveAccessibleDescription(/.+/);
    const opened = vi.spyOn(HTMLInputElement.prototype, "click");
    await userEvent.click(button);
    expect(opened).not.toHaveBeenCalled();
    opened.mockRestore();
    await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
    expect(await axeViolations(container)).toEqual([]);
  });
});
