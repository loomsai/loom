import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { ApiError, type CodeRepoSummary } from "../../api";
import { setRepoGroup, type RepositoryGroup } from "../../api/repoGroups";
import { toast } from "../../components/Toast";
import { axeViolations } from "../../test/axe";
import { codeRepoFixture } from "../../test/codeRepos";
import { cleanup, render, screen, waitFor } from "../../test/rtl";
import { RepoGroupDialog } from "./RepoGroupDialog";

// The group dialog: what a create and an edit send, what it refuses before sending, and how
// it shows the server's refusals without closing.

vi.mock("../../api/repoGroups", async (importOriginal) => ({
  ...(await importOriginal<typeof import("../../api/repoGroups")>()),
  setRepoGroup: vi.fn(),
}));
vi.mock("../../components/Toast", async (importOriginal) => ({
  ...(await importOriginal<typeof import("../../components/Toast")>()),
  toast: vi.fn(),
}));

const row = (
  namespace: string,
  repo: string,
  branch: string,
  over: Partial<CodeRepoSummary> = {},
): CodeRepoSummary => ({
  ...codeRepoFixture,
  namespace,
  repo,
  branch,
  my_role: "admin",
  ...over,
});

const REPOS = [
  row("code-app", "acme/app", "main"),
  row("code-app-dev", "acme/app", "dev"),
  row("code-web", "acme/web", "main"),
  row("code-docs", "acme/docs", "main", { my_role: "viewer" }),
  row("code-wiki", "acme/wiki", "main", { my_role: "viewer" }),
  row("code-vault", "acme/vault", "main", { readable: false, my_role: "", my_status: "none" }),
];

const PLATFORM: RepositoryGroup = {
  repo_group: "platform",
  members: ["code-web", "code-app"],
  description: "Shared services",
  readable: true,
  maintainer: true,
  unreadable: [],
  hidden_members: 0,
  not_indexed: 0,
  version: 7,
  updated_at: "",
};

const saved = (members: string[]) => ({
  group: { ...PLATFORM, members },
  created: true,
  added: members,
  removed: [],
});

function open(over: { group?: RepositoryGroup | null; repos?: CodeRepoSummary[]; taken?: string[] } = {}) {
  const props = {
    onClose: vi.fn(),
    onSaved: vi.fn(),
    onStale: vi.fn(),
    onRequestMaintainer: vi.fn(),
  };
  const view = render(
    <RepoGroupDialog
      org="dev"
      repos={over.repos ?? REPOS}
      group={over.group ?? null}
      taken={new Set(over.taken ?? [])}
      {...props}
    />,
  );
  return { ...props, ...view };
}

const nameField = () => screen.getByRole("textbox", { name: "Name" });
const box = (name: string) => screen.getByRole("checkbox", { name });

beforeEach(() => {
  vi.mocked(setRepoGroup).mockReset();
  vi.mocked(toast).mockClear();
});
afterEach(() => cleanup());

describe("creating a group", () => {
  // Fails if the members go out in another order than chosen, the description is dropped,
  // or a create is sent without `if_version` 0, which would overwrite a group of that name.
  it("sends the name, the members in the order chosen and the description, as create only", async () => {
    vi.mocked(setRepoGroup).mockResolvedValue(saved(["code-web", "code-app"]));
    const user = userEvent.setup();
    const { onSaved, baseElement } = open();
    expect(screen.getByRole("dialog", { name: "New repository group" })).toBeInTheDocument();
    expect(screen.queryByRole("checkbox", { name: "acme/vault @ main" })).toBeNull();
    await user.type(nameField(), "platform");
    await user.type(screen.getByRole("textbox", { name: "Description (optional)" }), "Shared services");
    expect(screen.getByText("15 / 280")).toBeInTheDocument();
    await user.click(box("acme/web @ main"));
    await user.click(box("acme/app @ main"));
    expect(screen.getByText("2 of 16 chosen")).toBeInTheDocument();
    expect(await axeViolations(baseElement)).toEqual([]);
    await user.click(screen.getByRole("button", { name: "Create group" }));
    await waitFor(() =>
      expect(vi.mocked(setRepoGroup)).toHaveBeenCalledWith("dev", {
        repo_group: "platform",
        members: ["code-web", "code-app"],
        description: "Shared services",
        if_version: 0,
      }),
    );
    expect(vi.mocked(toast)).toHaveBeenCalledWith("Saved platform · 2 branches", "ok");
    expect(onSaved).toHaveBeenCalledTimes(1);
  });

  // Fails if Save stays available for a branch the server would refuse, or the reason does
  // not name it, or the dialog offers no way to ask for the role.
  it("holds Save back for branches the caller does not maintain and offers to ask for them", async () => {
    const user = userEvent.setup();
    const { onRequestMaintainer } = open();
    await user.type(nameField(), "docs");
    for (const name of ["acme/app @ main", "acme/docs @ main", "acme/wiki @ main"]) await user.click(box(name));
    const save = screen.getByRole("button", { name: "Create group" });
    expect(save).toHaveAttribute("aria-disabled", "true");
    expect(save).toHaveAccessibleDescription(
      "You do not maintain acme/docs @ main and acme/wiki @ main. A maintainer of each can add it to a group, or you can ask to maintain it.",
    );
    await user.click(save);
    expect(vi.mocked(setRepoGroup)).not.toHaveBeenCalled();
    expect(screen.queryByRole("button", { name: "Ask to maintain acme/app @ main" })).toBeNull();
    await user.click(screen.getByRole("button", { name: "Ask to maintain acme/docs @ main" }));
    expect(onRequestMaintainer).toHaveBeenCalledWith(REPOS[3]);
  });

  it("holds Save back over sixteen branches", async () => {
    const many = Array.from({ length: 17 }, (_, i) => row(`code-s${i}`, `acme/s${String(i).padStart(2, "0")}`, "main"));
    const user = userEvent.setup();
    open({ repos: many });
    await user.type(nameField(), "everything");
    for (const r of many) await user.click(box(`${r.repo} @ main`));
    expect(screen.getByText("17 of 16 chosen")).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Create group" })).toHaveAccessibleDescription(
      "A group holds at most 16 branches; 17 are chosen.",
    );
  });

  it("shows a name problem once the field is left", async () => {
    const user = userEvent.setup();
    open();
    await user.type(nameField(), "Platform");
    expect(nameField()).not.toHaveAttribute("aria-invalid");
    await user.tab();
    expect(nameField()).toHaveAttribute("aria-invalid", "true");
    expect(nameField()).toHaveAccessibleDescription(
      "Use lowercase letters, digits and hyphens, starting with a letter or digit, up to 63 characters.",
    );
  });

  // Fails if Enter in the field, which the unavailable Save refuses, leaves no word on screen.
  it("shows a name problem when Enter is pressed in the field", async () => {
    const user = userEvent.setup();
    open();
    await user.type(nameField(), "Platform{Enter}");
    expect(nameField()).toHaveAttribute("aria-invalid", "true");
    expect(vi.mocked(setRepoGroup)).not.toHaveBeenCalled();
  });

  it("refuses the name of a group the caller sees", async () => {
    const user = userEvent.setup();
    open({ taken: ["platform"] });
    await user.type(nameField(), "platform");
    await user.tab();
    expect(nameField()).toHaveAccessibleDescription(
      "A group named platform exists. Open it from the list to change it.",
    );
    await user.click(box("acme/web @ main"));
    await user.click(box("acme/app @ main"));
    expect(screen.getByRole("button", { name: "Create group" })).toHaveAttribute("aria-disabled", "true");
  });

  // Fails if a name taken by a group the caller cannot see closes the dialog, or reads as a
  // generic error rather than on the name.
  it("puts a 409 on the name field and stays open", async () => {
    vi.mocked(setRepoGroup).mockRejectedValue(
      new ApiError({ status: 409, code: "PRECONDITION_FAILED", message: "repository group 'platform' exists" }),
    );
    const user = userEvent.setup();
    const { onSaved } = open();
    await user.type(nameField(), "platform");
    await user.click(box("acme/web @ main"));
    await user.click(box("acme/app @ main"));
    await user.click(screen.getByRole("button", { name: "Create group" }));
    await waitFor(() =>
      expect(nameField()).toHaveAccessibleDescription(
        "A group named platform already exists, possibly one you cannot see. Choose another name.",
      ),
    );
    expect(screen.getByRole("dialog")).toBeInTheDocument();
    expect(onSaved).not.toHaveBeenCalled();
    // A new name clears it.
    await user.type(nameField(), "-2");
    expect(nameField()).not.toHaveAttribute("aria-invalid");
  });

  it("shows the server's refusal inline and stays open", async () => {
    vi.mocked(setRepoGroup).mockRejectedValue(
      new ApiError({
        status: 403,
        code: "AUTH_INSUFFICIENT",
        message: "code.repo_group.set: you do not maintain these members of repository group 'platform': code-web",
      }),
    );
    const user = userEvent.setup();
    const { onSaved } = open();
    await user.type(nameField(), "platform");
    await user.click(box("acme/web @ main"));
    await user.click(box("acme/app @ main"));
    await user.click(screen.getByRole("button", { name: "Create group" }));
    const alert = await screen.findByRole("alert");
    expect(alert).toHaveTextContent("you do not maintain these members of repository group 'platform': code-web");
    expect(screen.getByRole("dialog")).toBeInTheDocument();
    expect(onSaved).not.toHaveBeenCalled();
  });

  // Fails if the filter is case-sensitive on the name or the namespace, or misses a name
  // outside ASCII.
  it("filters the branches by any case of the name or the namespace", async () => {
    const repos = [
      ...Array.from({ length: 8 }, (_, i) => row(`code-r${i}`, `acme/r${i}`, "main")),
      row("code-cafe", "acme/café", "main"),
      row("Team-Ops", "acme/tools", "main"),
    ];
    const user = userEvent.setup();
    open({ repos });
    const filter = screen.getByRole("textbox", { name: "Filter branches" });
    await user.type(filter, "CAFÉ");
    await waitFor(() => expect(screen.getAllByRole("checkbox")).toHaveLength(1));
    expect(box("acme/café @ main")).toBeInTheDocument();
    await user.clear(filter);
    await user.type(filter, "team-ops");
    await waitFor(() => expect(screen.getAllByRole("checkbox")).toHaveLength(1));
    expect(box("acme/tools @ main")).toBeInTheDocument();
  });
});

describe("editing a group", () => {
  // Fails if an edit renames the group, reorders its members, or replaces it without the
  // version it read.
  it("keeps the name and the stored order, appends a new member, and sends the version read", async () => {
    vi.mocked(setRepoGroup).mockResolvedValue(saved(["code-web", "code-app", "code-app-dev"]));
    const user = userEvent.setup();
    open({ group: PLATFORM });
    expect(screen.getByRole("dialog", { name: "Edit platform" })).toBeInTheDocument();
    expect(nameField()).toHaveAttribute("readonly");
    expect(box("acme/web @ main")).toBeChecked();
    await user.click(box("acme/app @ dev"));
    await user.click(screen.getByRole("button", { name: "Save" }));
    await waitFor(() =>
      expect(vi.mocked(setRepoGroup)).toHaveBeenCalledWith("dev", {
        repo_group: "platform",
        members: ["code-web", "code-app", "code-app-dev"],
        description: "Shared services",
        if_version: 7,
      }),
    );
    expect(vi.mocked(toast)).toHaveBeenCalledWith("Saved platform · 3 branches", "ok");
  });

  it("says a group changed meanwhile, and has the list read again", async () => {
    vi.mocked(setRepoGroup).mockRejectedValue(
      new ApiError({ status: 409, code: "PRECONDITION_FAILED", message: "repository group changed since it was read" }),
    );
    const user = userEvent.setup();
    const { onStale, onSaved } = open({ group: PLATFORM });
    await user.click(screen.getByRole("button", { name: "Save" }));
    expect(await screen.findByRole("alert")).toHaveTextContent(
      "platform changed since you opened it. Close this and open it again.",
    );
    expect(onStale).toHaveBeenCalledTimes(1);
    expect(onSaved).not.toHaveBeenCalled();
  });

  // Fails if Enter in the filter submits the form: Save would send the members as they stand.
  it("does not save on Enter in the branch filter", async () => {
    const repos = [...REPOS, ...Array.from({ length: 8 }, (_, i) => row(`code-r${i}`, `acme/r${i}`, "main"))];
    const user = userEvent.setup();
    const { onSaved } = open({ group: PLATFORM, repos });
    await user.type(screen.getByRole("textbox", { name: "Filter branches" }), "web{Enter}");
    await waitFor(() => expect(screen.getAllByRole("checkbox")).toHaveLength(1));
    expect(vi.mocked(setRepoGroup)).not.toHaveBeenCalled();
    expect(onSaved).not.toHaveBeenCalled();
    expect(screen.getByRole("dialog", { name: "Edit platform" })).toBeInTheDocument();
  });

  it("says a save drops the members no longer indexed", () => {
    open({ group: { ...PLATFORM, not_indexed: 1 } });
    expect(screen.getByText("Saving drops the member no longer indexed.")).toBeInTheDocument();
  });
});
