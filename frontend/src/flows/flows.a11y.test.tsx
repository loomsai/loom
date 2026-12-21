import { fireEvent, render, screen, waitFor } from "../test/rtl";
import userEvent from "@testing-library/user-event";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { axeViolations, unlabeledControls } from "../test/axe";
import { useStore } from "../lib/state";
import { AddMemoryDialog } from "./AddMemoryDialog";
import { AddDocumentDialog } from "./AddDocumentDialog";
import { ApplyReview } from "./ApplyReview";
import { BulkExpireDialog } from "./BulkExpireDialog";
import { CopyRuleDialog } from "./CopyRuleDialog";
import { CopyRulePreviewDialog } from "./CopyRulePreviewDialog";
import { CopyToNamespaceDialog } from "./CopyToNamespaceDialog";
import { CreateNamespaceDialog } from "./CreateNamespaceDialog";
import { EditDocumentMetadataDialog } from "./EditDocumentMetadataDialog";
import { MembersDialog } from "./MembersDialog";
import { NamespaceSettingsDialog } from "./NamespaceSettingsDialog";
import { TaskEditDialog } from "./TaskEditDialog";
import { TaskActionDialog } from "./TaskActionDialog";
import { InboxSettingsDialog } from "./InboxSettingsDialog";

// Every dialog renders open, and every input, select and textarea in it has a name —
// through `<label htmlFor>`, a wrapping `<label>` or `aria-label`. axe runs over the
// whole document because Radix portals the dialog to `document.body`. An unlabelled
// control is announced by a screen reader as "edit text".

vi.mock("../api", async (importOriginal) => {
  const actual = await importOriginal<typeof import("../api")>();
  return {
    ...actual,
    listMemories: vi.fn(async () => ({ entries: [], truncated: false, total: 0 })),
    liveRevision: vi.fn(async () => ({ revision: 3, ingested_at: "2026-01-01T00:00:00Z", title: "A", tags: ["x"] })),
    // A bulk expire's preview and its write: one row with every mark, one refused.
    applyMemories: vi.fn(async (_id: unknown, body: { dry_run: boolean }) => ({
      dry_run: body.dry_run,
      matched: 2,
      applied: body.dry_run ? 0 : 1,
      would_apply: body.dry_run ? 1 : 0,
      refused: 1,
      noop: 0,
      failed: 0,
      truncated: false,
      protected: { pinned: 1, verified: 1, has_files: 1 },
      rows: [
        {
          memory_key: "notes/a",
          status: body.dry_run ? "would_apply" : "applied",
          version_text: "1790000000000000001",
          detail: "",
          pinned: true,
          verified: true,
          has_files: true,
        },
        { memory_key: "notes/b", status: "refused", detail: "locked read_only: audit hold" },
      ],
    })),
    listMine: vi.fn(async () => [
      {
        namespace: "team",
        role: "writer",
        status: "active",
        visibility: "private",
        description: "",
        joined_at: null,
        kind: "memory",
      },
      {
        namespace: "other",
        role: "writer",
        status: "active",
        visibility: "private",
        description: "",
        joined_at: null,
        kind: "memory",
      },
    ]),
    listGrants: vi.fn(async () => ({
      rows: [
        {
          subject: "peer@example.com",
          role: "viewer",
          granted_at: "2026-01-01T00:00:00Z",
          granted_by: "op@example.com",
        },
      ],
    })),
    getNamespace: vi.fn(async () => ({
      namespace: "team",
      owner_email: "op@example.com",
      description: "shared",
      tags: [],
      active: true,
      consolidation_enabled: false,
      conflict_threshold: null,
      visibility: "private",
      requires_approval: false,
      join_policy: "inherit",
      effective_join_policy: "approval",
      kind: "memory",
      created_at: "2026-01-01T00:00:00Z",
    })),
  };
});

import { listMine } from "../api";

const identity = { org: "dev", namespace: "team", agent: "dashboard" };

// A copy rule's preview, and the run of it: two memories to propose, one held back, one
// whose hash the server withholds.
vi.mock("../api/copyRules", async (importOriginal) => {
  const row = (memory_key: string, status: string, reason: string, content_sha256: string) => ({
    memory_key,
    agent: "planner",
    session_id: "-",
    memory_id: `id-${memory_key}`,
    content_sha256,
    status,
    reason,
    target_memory_id: "",
  });
  const hash = "0123456789abcdef".repeat(4);
  const preview = {
    rule_id: "runbooks",
    revision: 2,
    from_namespace: "other",
    conditions_sha256: "c".repeat(64),
    matched: 4,
    would_apply: 2,
    noop: 0,
    refused: 2,
    already_copied: 0,
    truncated: false,
    reasons: { collision: 1, sensitive: 1 },
    rows: [
      row("runbooks/deploy", "would_apply", "", hash),
      row("runbooks/rollback", "would_apply", "", hash),
      row("runbooks/paging", "refused", "collision", hash),
      row("runbooks/keys", "refused", "sensitive", ""),
    ],
    dry_run: true,
    applied: 0,
    failed: 0,
    pending: 0,
  };
  const ran = {
    ...preview,
    would_apply: 0,
    dry_run: false,
    applied: 2,
    rows: preview.rows.map((r) => (r.status === "would_apply" ? { ...r, status: "applied" } : r)),
  };
  return {
    ...(await importOriginal<typeof import("../api/copyRules")>()),
    runCopyRule: vi.fn(async (_id: unknown, run: { revision?: number }) =>
      run.revision === undefined ? preview : ran,
    ),
  };
});

// The task inbox plane's dialogs.
vi.mock("../api/tasks", async (importOriginal) => {
  const actual = await importOriginal<typeof import("../api/tasks")>();
  return {
    ...actual,
    listInboxes: vi.fn(async () => []),
    // The poster picker's directory: one person listed, one bot that posts anyway.
    listPrincipals: vi.fn(async () => ({
      principals: [
        {
          subject: "alice@example.com",
          label: "alice@example.com",
          kind: "human",
          namespaces: ["team", "other", "qa", "code-x"],
          roles: ["writer"],
          last_seen: "2026-09-19T22:00:00Z",
          can_already_post: false,
          listed: true,
        },
        {
          subject: "sa:team-bot-9f8e7d",
          label: "team-bot",
          kind: "service_account",
          namespaces: ["team"],
          roles: ["writer"],
          last_seen: null,
          can_already_post: true,
          listed: false,
        },
      ],
      truncated: false,
    })),
    listPolicies: vi.fn(async () => [
      {
        org: "dev",
        inbox: "private-bot",
        poster: "sa:reporter-public-1a2b3c",
        kind: "bug_report",
        mode: "review",
        require_evidence: ["repro"],
        set_by: "human:op@example.com",
        set_at: "2026-09-20T00:00:00",
        version: 1,
      },
    ]),
  };
});
const INBOX = {
  org: "dev",
  inbox: "private-bot",
  owner_agent: "reporter-private",
  owner_namespace: "team",
  description: "",
  posters: [],
  accept_disclosure: ["internal" as const],
  default_lease_seconds: 1800,
  max_attempts: 3,
  max_defers: 5,
  triage_escalate_after_seconds: 14400,
  webhook_url: "",
  created_by: "",
  created_at: "2026-09-20T00:00:00",
  updated_at: "2026-09-20T00:00:00",
  version: 1,
};
const TASK = {
  task_id: "00000000-0000-4000-8000-000000000001",
  org: "dev",
  inbox: "private-bot",
  namespace: "team",
  kind: "bug_report",
  priority: 2,
  disclosure: "internal" as const,
  status: "todo" as const,
  reason: "",
  blocked_on: "",
  not_before: null,
  resume_at: null,
  deadline: "2026-09-30T12:00:00",
  defer_count: 0,
  title: "A regression",
  brief: { objective: "fix it", acceptance_criteria: ["a test"] },
  from_agent: "reporter-public",
  from_subject: "sa:reporter-public-1a2b3c",
  origin: "",
  parent_task_id: null,
  owner: "",
  attempt: 0,
  fence: 0,
  lease_until: null,
  outcome: {},
  last_actor: "",
  created_at: "2026-09-20T00:00:00",
  updated_at: "2026-09-20T00:00:00",
  version: 3,
};
const noop = () => undefined;

async function expectLabelledAndClean(name: string) {
  const dialog = await screen.findByRole("dialog");
  expect(dialog, `${name} did not open`).toBeInTheDocument();
  expect(unlabeledControls(document.body), `${name}: controls without a name`).toEqual([]);
  expect(await axeViolations(document.body), `${name}: axe`).toEqual([]);
}

beforeEach(() => {
  useStore.setState({
    whoami: { authenticated: true, subject: "op@example.com", org: "dev", roles: ["ADMIN"] },
    identity,
    myNamespaces: null,
  });
});

describe("dialogs: every control is labelled and axe is clean", () => {
  it("AddMemoryDialog", async () => {
    render(<AddMemoryDialog open onOpenChange={noop} identity={identity} onAdded={noop} />);
    await expectLabelledAndClean("AddMemoryDialog");
  });

  it("AddDocumentDialog", async () => {
    render(<AddDocumentDialog open onOpenChange={noop} identity={identity} onAdded={noop} />);
    await expectLabelledAndClean("AddDocumentDialog");
  });

  // Fails when the form, the preview's rows or the write's answer has an unnamed control or
  // an axe violation, or when the totals land outside a status region that was there first.
  it("BulkExpireDialog, its form, a preview's rows and the result of the write", async () => {
    render(<BulkExpireDialog identity={identity} agents={["bot"]} agent="bot" onClose={noop} onExpired={noop} />);
    await expectLabelledAndClean("BulkExpireDialog");
    const status = screen.getByRole("status");
    expect(status).toBeEmptyDOMElement();
    fireEvent.change(screen.getByLabelText("Tag"), { target: { value: "old" } });
    fireEvent.change(screen.getByLabelText("Reason"), { target: { value: "old notes" } });
    const user = userEvent.setup();
    await user.click(screen.getByRole("button", { name: "Preview" }));
    await screen.findByRole("table", { name: "Memories the filter selects" });
    expect(status).toHaveTextContent("2 match: 1 pinned, 1 verified, 1 with file rules");
    await expectLabelledAndClean("BulkExpireDialog, preview");
    await user.click(screen.getByRole("button", { name: "Expire 1 memory" }));
    await waitFor(() => expect(status).toHaveTextContent("1 set to expire, 1 refused, 0 unchanged, 0 failed"));
    await expectLabelledAndClean("BulkExpireDialog, after the write");
  });

  // Fails when the review's form, its preview's rows or the outcome of the write has an
  // unnamed control or an axe violation, or when the totals land outside a status region
  // that was there first.
  it("ApplyReview, its form, a preview's rows and the outcome of the write", async () => {
    const writer = { namespace: "team", agent: "bot", user_id: "-", session_id: "-" };
    const rows = ["notes/a", "notes/b"].map((memory_key) => ({ id: memory_key, memory_key, writer }));
    render(<ApplyReview identity={identity} action="expire" rows={rows} unavailable={null} onClose={noop} />);
    await expectLabelledAndClean("ApplyReview");
    const status = screen.getByRole("status");
    expect(status).toBeEmptyDOMElement();
    fireEvent.change(screen.getByLabelText("Reason"), { target: { value: "old notes" } });
    const user = userEvent.setup();
    await user.click(screen.getByRole("button", { name: "Preview" }));
    await screen.findByRole("table", { name: "Selected memories" });
    expect(status).toHaveTextContent("2 selected: 1 set to expire, 1 refused, 0 unchanged, 0 not found");
    await expectLabelledAndClean("ApplyReview, preview");
    await user.click(screen.getByRole("button", { name: "Expire 1 memory" }));
    await waitFor(() => expect(status).toHaveTextContent("1 set to expire, 1 refused, 0 unchanged, 0 failed"));
    await expectLabelledAndClean("ApplyReview, after the write");
  });

  it("CopyToNamespaceDialog", async () => {
    // The destinations come from the stored list_mine rows, as Propose to namespace's do.
    useStore.setState({ myNamespaces: await listMine("dev") });
    render(<CopyToNamespaceDialog open onOpenChange={noop} source={identity} memoryKey="user_coffee" searchable />);
    // The destination Select leaves its loading state once the writable namespaces arrive.
    await screen.findByText("Select a namespace…");
    await expectLabelledAndClean("CopyToNamespaceDialog");
  });

  it("CopyRuleDialog, adding", async () => {
    render(<CopyRuleDialog rule={null} rules={[]} onClose={noop} onSaved={noop} />);
    // The From Select leaves its loading state once the readable namespaces arrive.
    await screen.findByText("Select a namespace…");
    await expectLabelledAndClean("CopyRuleDialog, adding");
  });

  it("CopyRuleDialog, revising, with its fixed name and source and a tag in each list", async () => {
    const rule = {
      rule_id: "runbooks",
      from_namespace: "other",
      conditions: { key_prefix: "runbooks/", tags_all: ["reviewed"], tags_any: ["public"], pinned: true },
      enabled: true,
      revision: 2,
      owner: "op@example.com",
      created_at: "2026-01-01T00:00:00",
      updated_at: "2026-01-02T00:00:00",
      readable: true,
    };
    render(<CopyRuleDialog rule={rule} rules={[rule]} onClose={noop} onSaved={noop} />);
    await expectLabelledAndClean("CopyRuleDialog, revising");
  });

  // Fails when the preview or the run's answer has an unnamed control or an axe violation,
  // or when the run's result lands outside a status region that was there before it.
  it("CopyRulePreviewDialog, with a preview's rows and after its owner ran the rule", async () => {
    const rule = {
      rule_id: "runbooks",
      from_namespace: "other",
      conditions: { key_prefix: "runbooks/" },
      enabled: true,
      revision: 2,
      owner: "op@example.com",
      created_at: "2026-01-01T00:00:00",
      updated_at: "2026-01-02T00:00:00",
      readable: true,
    };
    render(<CopyRulePreviewDialog rule={rule} onClose={noop} onRule={noop} />);
    await screen.findByRole("table", { name: "Memories the rule selects" });
    await expectLabelledAndClean("CopyRulePreviewDialog, preview");
    const status = screen.getByRole("status");
    expect(status).toBeEmptyDOMElement();
    await userEvent.setup().click(screen.getByRole("button", { name: "Propose 2 memories" }));
    await waitFor(() => expect(status).toHaveTextContent("2 proposed. 0 could not be written. 2 were held back."));
    await expectLabelledAndClean("CopyRulePreviewDialog, after a run");
  });

  // Fails when the preview opened as a consent has an unnamed control or an axe violation.
  it("CopyRulePreviewDialog, as the consent to a schedule", async () => {
    const rule = {
      rule_id: "runbooks",
      from_namespace: "other",
      conditions: { key_prefix: "runbooks/" },
      enabled: true,
      revision: 2,
      owner: "op@example.com",
      created_at: "2026-01-01T00:00:00",
      updated_at: "2026-01-02T00:00:00",
      readable: true,
    };
    render(<CopyRulePreviewDialog rule={rule} consent onClose={noop} onRule={noop} />);
    await screen.findByRole("table", { name: "Memories the rule selects" });
    expect(screen.getByRole("button", { name: "Save schedule" })).toBeEnabled();
    // The schedule's form is drawn: its number field and its unit select each have a name.
    expect(screen.getByRole("checkbox", { name: "Run on a schedule" })).toBeChecked();
    expect(screen.getByRole("group", { name: "Every" })).toBeInTheDocument();
    await expectLabelledAndClean("CopyRulePreviewDialog, consent");
  });

  it("CreateNamespaceDialog", async () => {
    render(<CreateNamespaceDialog open onOpenChange={noop} onCreated={noop} />);
    await expectLabelledAndClean("CreateNamespaceDialog");
  });

  it("EditDocumentMetadataDialog", async () => {
    const entry = {
      source_uri: "docs/a.md",
      title: "A",
      tags: ["x"],
      ingested_at: "2026-01-01T00:00:00Z",
      chunk_count: 1,
      superseded: false,
    };
    render(
      <EditDocumentMetadataDialog
        open
        onOpenChange={noop}
        identity={identity}
        entry={entry}
        onSaved={noop}
        onReload={noop}
      />,
    );
    await expectLabelledAndClean("EditDocumentMetadataDialog");
  });

  it("MembersDialog, with a member row and the add-member form open", async () => {
    render(<MembersDialog open onOpenChange={noop} org="dev" namespace="team" kind="memory" />);
    await screen.findByText("peer@example.com");
    // The dialog's own "Add member" button reveals the subject + role form.
    await userEvent.setup().click(screen.getAllByRole("button", { name: /Add member/ })[0]);
    await screen.findByRole("textbox", { name: /member to add/ });
    await expectLabelledAndClean("MembersDialog");
  });

  it("NamespaceSettingsDialog", async () => {
    render(<NamespaceSettingsDialog open onOpenChange={noop} org="dev" namespace="team" />);
    await screen.findByDisplayValue("shared");
    await expectLabelledAndClean("NamespaceSettingsDialog");
  });

  it("TaskEditDialog, creating", async () => {
    render(
      <TaskEditDialog
        open
        onOpenChange={noop}
        identity={identity}
        mode={{ kind: "create", inbox: "private-bot", inboxes: [INBOX, { ...INBOX, inbox: "pool" }] }}
        onSaved={noop}
      />,
    );
    await expectLabelledAndClean("TaskEditDialog (create)");
  });

  it("TaskEditDialog, editing", async () => {
    render(
      <TaskEditDialog
        open
        onOpenChange={noop}
        identity={identity}
        mode={{ kind: "edit", task: TASK }}
        onSaved={noop}
      />,
    );
    await screen.findByDisplayValue("A regression");
    await expectLabelledAndClean("TaskEditDialog (edit)");
  });

  it("TaskActionDialog, for each transition", async () => {
    for (const action of ["accept", "wont_do", "defer", "block", "unblock", "cancel", "reassign", "reopen"] as const) {
      const { unmount } = render(
        <TaskActionDialog
          open
          onOpenChange={noop}
          identity={identity}
          action={action}
          task={TASK}
          inboxes={[INBOX, { ...INBOX, inbox: "pool" }]}
          onDone={noop}
        />,
      );
      await expectLabelledAndClean(`TaskActionDialog (${action})`);
      unmount();
    }
  });

  it("InboxSettingsDialog, editing, with the trust table and the add-rule form open", async () => {
    render(<InboxSettingsDialog open onOpenChange={noop} identity={identity} inbox={INBOX} onSaved={noop} />);
    await screen.findByText("sa:reporter-public-1a2b3c");
    await screen.findByRole("checkbox", { name: /alice@example\.com/ });
    await userEvent.setup().click(screen.getByRole("button", { name: /Add rule/ }));
    await screen.findByRole("textbox", { name: /^Poster \(subject/ });
    await expectLabelledAndClean("InboxSettingsDialog");
  });
});
