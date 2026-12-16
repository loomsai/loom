import { cleanup, fireEvent, render, screen, waitFor } from "../test/rtl";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { getLatestSkill, getSkill, listGrants, skillUsage, type Coverage, type SkillDetail } from "../api";
import { NOT_ANSWERED } from "../lib/pastTimeWords";
import { resetNamespaceRoleCache } from "../lib/namespaceRole";
import { useStore } from "../lib/state";
import { axeViolations } from "../test/axe";
import { Skills } from "./Skills";

// A namespace's skill with a record time in the address: the read carries the time, the
// page shows the revision published then with what happened to it since, text the skill
// no longer serves is marked, and nothing on the page edits, deletes or decides.

vi.mock("../api", async (importOriginal) => ({
  ...(await importOriginal<typeof import("../api")>()),
  listSkills: vi.fn(),
  countListedSkills: vi.fn(),
  getSkill: vi.fn(),
  getLatestSkill: vi.fn(),
  skillUsage: vi.fn(),
  listGrants: vi.fn(),
}));

const THEN = "2030-01-01T09:00:00Z";
const COVERAGE: Coverage = {
  clock: "record",
  known_as_of: THEN,
  namespace: "ns",
  complete: true,
  gaps: [],
  todays: ["access", "state"],
  summary: "Skills as recorded at 2030-01-01 09:00:00 UTC in namespace ns: complete.",
};
const NOTICE = "Revision 1 was published and is no longer served: revision 2 is the published revision of this skill.";
/** Revision 1 of `ns/deploy-notes`, published at the time asked and replaced since. */
const OLD: SkillDetail = {
  found: true,
  namespace: "ns",
  name: "deploy-notes",
  kind: "team",
  description: "How this team deploys.",
  notice: NOTICE,
  content: "",
  files: [],
  revision: 1,
  state: "published",
  revision_state: "superseded",
  unserved_content: "---\nname: deploy-notes\ndescription: How this team deploys.\n---\n\n# Old steps\n",
  unserved_files: [],
  author: "human:alice",
  contributors: ["alice"],
  recorded_at: "2029-12-30T10:00:00Z",
  since: "changed",
  superseded_at: "2030-01-02T08:00:00Z",
  coverage: COVERAGE,
};
const EMPTY: SkillDetail = {
  found: false,
  namespace: "",
  name: "",
  kind: "",
  description: "",
  notice: "",
  content: "",
  files: [],
};

function at(address: string) {
  window.history.replaceState(null, "", address);
}

describe("A skill at another time", () => {
  beforeEach(() => {
    useStore.setState({
      authed: true,
      whoami: { authenticated: true, subject: "alice", org: "dev", roles: ["admin"] },
      identity: { org: "dev", namespace: "ns", agent: "loom-ui" },
      deniedNamespace: null,
      myNamespaces: null,
      view: "skills",
    });
    resetNamespaceRoleCache();
    vi.mocked(getSkill).mockResolvedValue(OLD);
    vi.mocked(listGrants).mockResolvedValue({ rows: [] });
    vi.mocked(skillUsage).mockResolvedValue({ window_days: 30, statement: "", skills: [] });
  });
  afterEach(() => {
    cleanup();
    vi.clearAllMocks();
    at("/");
  });

  // Fails if the read leaves the time out or asks for today's latest revision, if text the
  // skill no longer serves is drawn without its mark, or if the page of then offers an
  // edit, a delete or a decision.
  it("reads the revision published then, marks it and takes no edit", async () => {
    at(`/skills?skill=ns/deploy-notes&known_as_of=${THEN}`);
    const { container } = render(<Skills />);

    expect(await screen.findByRole("heading", { level: 1, name: "deploy-notes" })).toBeInTheDocument();
    expect(vi.mocked(getLatestSkill)).not.toHaveBeenCalled();
    const [id, skill, opts] = vi.mocked(getSkill).mock.calls[0];
    expect(id).toMatchObject({ org: "dev", namespace: "ns" });
    expect(skill).toEqual({ name: "deploy-notes", kind: "team" });
    expect(opts).toMatchObject({ knownAsOf: THEN });
    expect(opts?.history).toBeUndefined();

    expect(screen.getByTestId("skill-since")).toHaveTextContent("changed since");
    expect(screen.getByText(/was published and is no longer served/)).toBeInTheDocument();
    expect(screen.getByTestId("past-time-coverage")).toHaveTextContent(COVERAGE.summary);
    expect(screen.getByTestId("past-time-coverage")).toHaveTextContent("complete");
    // One input: a skill has a record time only.
    expect(screen.getByLabelText("As recorded at")).toHaveValue(THEN);
    expect(screen.queryByLabelText("About the date")).toBeNull();

    expect(screen.getByRole("button", { name: "Edit" })).toHaveAttribute("aria-disabled", "true");
    fireEvent.click(screen.getByRole("button", { name: "Edit" }));
    expect(screen.queryByRole("dialog")).toBeNull();
    expect(screen.queryByRole("button", { name: /Delete/ })).toBeNull();
    expect(screen.queryByRole("button", { name: /Archive/ })).toBeNull();
    expect(screen.queryByRole("button", { name: /Fork to another namespace/ })).toBeNull();
    expect(screen.queryByRole("heading", { name: "Decision" })).toBeNull();
    expect(await axeViolations(container)).toEqual([]);
  });

  // Fails if a revision deleted since is drawn as a skill that never existed, or with text.
  it("says a revision deleted since is removed, and shows nothing of it", async () => {
    vi.mocked(getSkill).mockResolvedValue({ ...EMPTY, since: "deleted", coverage: COVERAGE });
    at(`/skills?skill=ns/deploy-notes&known_as_of=${THEN}`);
    render(<Skills />);

    expect(await screen.findByTestId("skill-since")).toHaveTextContent("removed since");
    expect(screen.getByText(/was deleted since/)).toBeInTheDocument();
    expect(screen.queryByText("No skill with this name on this server.")).toBeNull();
    expect(screen.queryByRole("button", { name: "Edit" })).toBeNull();
  });

  // Fails if today's skill from a server that did not read the time is drawn as the skill
  // of then.
  it("shows an answer with no coverage as an error, never as the skill of then", async () => {
    vi.mocked(getSkill).mockResolvedValue({ ...OLD, coverage: null });
    at(`/skills?skill=ns/deploy-notes&known_as_of=${THEN}`);
    render(<Skills />);

    expect(await screen.findByText(NOT_ANSWERED)).toBeInTheDocument();
    expect(screen.queryByText(/Old steps/)).toBeNull();
  });

  // Fails if the control does not put the time in the address, or the page does not read
  // again at it.
  it("sends the time chosen in the control and keeps it in the address", async () => {
    vi.mocked(getLatestSkill).mockResolvedValue({ ...OLD, since: undefined, coverage: undefined });
    at("/skills?skill=ns/deploy-notes");
    render(<Skills />);
    await screen.findByRole("heading", { level: 1, name: "deploy-notes" });
    expect(screen.queryByTestId("skill-since")).toBeNull();

    fireEvent.change(screen.getByLabelText("As recorded at"), { target: { value: THEN } });
    fireEvent.click(screen.getByRole("button", { name: "Show" }));

    await waitFor(() => expect(vi.mocked(getSkill).mock.lastCall?.[2]).toMatchObject({ knownAsOf: THEN }));
    expect(new URLSearchParams(window.location.search).get("known_as_of")).toBe(THEN);
    expect(await screen.findByTestId("skill-since")).toHaveTextContent("changed since");

    fireEvent.click(screen.getByRole("button", { name: "Today" }));
    await waitFor(() => expect(new URLSearchParams(window.location.search).get("known_as_of")).toBeNull());
    await waitFor(() => expect(screen.queryByTestId("skill-since")).toBeNull());
  });
});
