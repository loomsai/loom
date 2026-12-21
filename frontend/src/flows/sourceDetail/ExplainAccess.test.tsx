/** Explain access in a source's Access section: one call with the typed item and person, an
 *  answer read for its `reads` and `codes` alone, a result cleared by an edit and dropped
 *  when a second call overtakes it, a server that does not serve it said so, and the control
 *  shown only to the place's admin and a platform admin. */
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import userEvent from "@testing-library/user-event";
import type { KnowledgeSourceDetail, SourceCaller } from "../../lib/knowledgeSources";
import { useStore } from "../../lib/state";
import { axeViolations } from "../../test/axe";
import { renderAsRoles, ROLE_NAMESPACE, roleState, type TestRole } from "../../test/renderAsRoles";
import { act, cleanup, render, screen, within } from "../../test/rtl";
import {
  ACCESS_CODE_WORDS,
  CODES_ONLY_NOTE,
  DOES_NOT_READ,
  FILL_BOTH,
  NOT_SERVED_LINE,
  READS,
  UNKNOWN_CODE,
} from "../../lib/accessExplainWords";
import { SourceDetailsDialog } from "../SourceDetailsDialog";
import { ExplainAccess } from "./ExplainAccess";

const PLACE = { org: "dev", namespace: ROLE_NAMESPACE };
const ITEM = "issue://example/app/7";
const PERSON = "bob@example.com";
const ADMIN: SourceCaller = {
  subject: "admin@example.com",
  admin: true,
  writer: true,
  platformAdmin: false,
  closed: false,
};
const EXPLAIN = "/v1/knowledge.access.explain";

const DETAIL: KnowledgeSourceDetail = {
  name: "tracker",
  kind: "gdrive",
  credential_mode: "shared",
  access: "mirrored",
  config: {},
  created_by: "alice",
  created_at: "",
  sync: {
    requested_at: "",
    last_synced_at: "",
    status: "ok",
    documents_seen: 0,
    changed: 0,
    removed: 0,
    unconverted: 0,
    unconverted_reasons: {},
    skipped: 0,
    error: "",
  },
  documents: [],
};

// What the explainer answers next: a body, a failure as [status, detail], or a promise of
// either, which a case resolves when it chooses.
type Answer = Record<string, unknown> | [number, unknown];
let answers: (Answer | Promise<Answer>)[];
// The source the details open on.
let inspected: KnowledgeSourceDetail;
const fetchMock = vi.fn(async (path: string, _init: { body: string; signal?: AbortSignal }) => {
  const json = (body: unknown, status = 200) => new Response(JSON.stringify(body), { status });
  if (path === "/v1/knowledge.source.inspect") return json(inspected);
  if (path !== EXPLAIN) return json({ detail: { code: "NOT_FOUND", message: "unknown" } }, 404);
  const next = (await answers.shift()) ?? { reads: false, codes: [] };
  return Array.isArray(next) ? json({ detail: next[1] }, next[0]) : json(next);
});
/** The bodies sent to the explainer, without the dashboard's `consumer`. */
const sent = () =>
  fetchMock.mock.calls
    .filter(([path]) => path === EXPLAIN)
    .map(([, init]) => {
      const { consumer: _consumer, ...body } = JSON.parse(init.body) as Record<string, unknown>;
      return body;
    });
const settle = () => act(async () => void (await new Promise((resolve) => setTimeout(resolve, 0))));

async function ask(item = ITEM, person = PERSON) {
  const user = userEvent.setup();
  await user.type(screen.getByLabelText("Item"), item);
  await user.type(screen.getByLabelText("Person"), person);
  await user.click(screen.getByRole("button", { name: "Explain" }));
  await settle();
  return user;
}

const result = () => screen.getByRole("status");
const reasons = () => within(screen.getByRole("list", { name: "Reasons" })).queryAllByRole("listitem");

beforeEach(() => {
  vi.clearAllMocks();
  answers = [];
  inspected = DETAIL;
  useStore.setState(roleState("admin"));
  vi.stubGlobal("fetch", fetchMock);
});
afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
});

describe("Explain access", () => {
  // Fails when the dashboard sends more or other than the place, the item and the person,
  // or sends twice.
  it("sends one call with the place, the item and the person", async () => {
    render(<ExplainAccess place={PLACE} caller={ADMIN} />);
    await ask();
    expect(sent()).toEqual([{ org: "dev", namespace: ROLE_NAMESPACE, item: ITEM, principal: PERSON }]);
  });

  // Fails when the panel shows any field of the answer but `reads` and `codes`, or loses
  // the server's order of the codes.
  it("shows the codes in the answer's order with their words, and never the item's title or text", async () => {
    answers = [
      {
        reads: false,
        codes: ["namespace_grant", "not_listed"],
        title: "Quarterly plan 7f3a",
        text: "secret body 7f3a",
      },
    ];
    render(<ExplainAccess place={PLACE} caller={ADMIN} />);
    await ask();
    expect(screen.getByText(DOES_NOT_READ)).toBeInTheDocument();
    expect(screen.getByText(`For ${PERSON} on ${ITEM}`)).toBeInTheDocument();
    const rows = reasons();
    expect(rows.map((row) => row.querySelector("code")?.textContent)).toEqual(["namespace_grant", "not_listed"]);
    expect(rows[0]).toHaveTextContent(ACCESS_CODE_WORDS.namespace_grant);
    expect(rows[1]).toHaveTextContent(ACCESS_CODE_WORDS.not_listed);
    expect(screen.getByText(CODES_ONLY_NOTE)).toBeInTheDocument();
    expect(screen.queryByText(/7f3a/)).toBeNull();
  });

  // Fails when a reader the server admits is not told so, or an empty list reads as an error.
  it("says Can read, and renders an empty list of codes without an error", async () => {
    answers = [{ reads: true, codes: [] }];
    render(<ExplainAccess place={PLACE} caller={ADMIN} />);
    await ask();
    expect(screen.getByText(READS)).toBeInTheDocument();
    expect(reasons()).toEqual([]);
    expect(screen.queryByRole("alert")).toBeNull();
  });

  // Fails when a code a newer server answers is dropped or shown without a sentence.
  it("shows a code this dashboard has no words for with the unknown-code sentence", async () => {
    answers = [{ reads: false, codes: ["listed_badge"] }];
    render(<ExplainAccess place={PLACE} caller={ADMIN} />);
    await ask();
    const [row] = reasons();
    expect(row).toHaveTextContent("listed_badge");
    expect(row).toHaveTextContent(UNKNOWN_CODE);
  });

  // Fails when an answer stays beside inputs it was not asked with, or a late answer to an
  // overtaken call replaces the newer one.
  it("clears the result on an edit, and drops the answer of a call a second Explain overtook", async () => {
    answers = [{ reads: true, codes: ["namespace_grant", "listed_email"] }];
    render(<ExplainAccess place={PLACE} caller={ADMIN} />);
    const user = await ask();
    expect(screen.getByText(READS)).toBeInTheDocument();
    await user.type(screen.getByLabelText("Item"), "8");
    expect(screen.queryByText(READS)).toBeNull();
    expect(screen.queryByRole("list", { name: "Reasons" })).toBeNull();

    let late: (answer: Answer) => void = () => {};
    answers = [new Promise<Answer>((resolve) => (late = resolve)), { reads: false, codes: ["no_namespace_grant"] }];
    await user.click(screen.getByRole("button", { name: "Explain" }));
    await user.click(screen.getByRole("button", { name: "Explain" }));
    await settle();
    late({ reads: true, codes: ["anyone"] });
    await settle();
    const calls = fetchMock.mock.calls.filter(([path]) => path === EXPLAIN);
    expect(calls).toHaveLength(3);
    expect(calls[1]![1].signal?.aborted).toBe(true);
    expect(screen.getByText(DOES_NOT_READ)).toBeInTheDocument();
    expect(reasons().map((row) => row.querySelector("code")?.textContent)).toEqual(["no_namespace_grant"]);
  });

  // Fails when a server without the op reads as a failure, a refusal is not an alert, or a
  // refusal of one field's value is not shown under that field.
  it("says a server that does not serve it does not explain access yet", async () => {
    answers = [[404, "Not Found"]];
    render(<ExplainAccess place={PLACE} caller={ADMIN} />);
    await ask();
    expect(result()).toHaveTextContent(NOT_SERVED_LINE);
    expect(screen.queryByText(DOES_NOT_READ)).toBeNull();
    expect(screen.queryByRole("alert")).toBeNull();
  });

  it("shows a refusal in the server's words as an alert", async () => {
    answers = [[403, { code: "AUTH_INSUFFICIENT", message: "Requires admin on team" }]];
    render(<ExplainAccess place={PLACE} caller={ADMIN} />);
    await ask();
    expect(screen.getByRole("alert")).toHaveTextContent(/Requires admin on team/);
    expect(screen.queryByText(DOES_NOT_READ)).toBeNull();
  });

  it("shows a refusal of the person under the Person field", async () => {
    const error = { loc: ["principal"], msg: "String should have at most 320 characters", type: "string_too_long" };
    answers = [[422, { code: "VALIDATION_FAILED", message: "Input validation failed", errors: [error] }]];
    render(<ExplainAccess place={PLACE} caller={ADMIN} />);
    await ask();
    const person = screen.getByLabelText("Person");
    expect(person).toHaveAttribute("aria-invalid", "true");
    expect(person).toHaveAccessibleDescription(/String should have at most 320 characters\./);
    expect(screen.queryByRole("alert")).toBeNull();
  });

  // Fails when an empty field lets a call go, or the button hides why it does nothing.
  it("keeps Explain unavailable until both fields hold text, and sends nothing", async () => {
    render(<ExplainAccess place={PLACE} caller={ADMIN} />);
    const user = userEvent.setup();
    const button = screen.getByRole("button", { name: "Explain" });
    expect(button).toHaveAttribute("aria-disabled", "true");
    expect(button).toHaveAccessibleDescription(FILL_BOTH);
    await user.click(button);
    await user.type(screen.getByLabelText("Item"), "   {Enter}");
    await settle();
    expect(sent()).toEqual([]);
  });

  // Fails when a role the Access section is hidden from sees the control, or a role it is
  // shown to cannot ask.
  it("shows the control in the Access section to an admin and a platform admin only", async () => {
    const callerOf = (role: TestRole): SourceCaller => ({
      subject: `${role}@example.com`,
      admin: role === "admin" || role === "platform_admin",
      writer: role !== "viewer",
      platformAdmin: role === "platform_admin",
      closed: false,
    });
    const details = (role: TestRole) => () => (
      <SourceDetailsDialog
        org={PLACE.org}
        namespace={PLACE.namespace}
        name={DETAIL.name}
        noun="namespace"
        caller={callerOf(role)}
        onChanged={() => {}}
        onClose={() => {}}
      />
    );
    for (const role of ["viewer", "writer", "admin", "platform_admin"] as const) {
      await renderAsRoles(details(role), [role], async (_role, view) => {
        await view.findByRole("heading", { name: "Overview" });
        if (role === "viewer" || role === "writer") {
          expect(view.queryByRole("heading", { name: "Explain access" }), role).toBeNull();
          return;
        }
        fetchMock.mockClear();
        await ask();
        expect(sent(), role).toEqual([{ org: "dev", namespace: ROLE_NAMESPACE, item: ITEM, principal: PERSON }]);
      });
    }
  });

  // Fails when the subject that assigned a source, to whom Access shows for its exclusion
  // list without the place's admin role, is offered Explain access.
  it("is not offered in an assigned source's Access section to the subject that assigned it", async () => {
    inspected = {
      ...DETAIL,
      kind: "mcp",
      credential_mode: "worker",
      worker_subject: "sa:docs-sync",
      managed_by: "sa:assigner",
      exclusions: [],
    };
    useStore.setState(roleState("writer"));
    const assigner: SourceCaller = { ...ADMIN, subject: "sa:assigner", admin: false };
    render(
      <SourceDetailsDialog
        org={PLACE.org}
        namespace={PLACE.namespace}
        name={DETAIL.name}
        noun="namespace"
        caller={assigner}
        onChanged={() => {}}
        onClose={() => {}}
      />,
    );
    expect(await screen.findByRole("heading", { name: "Access" })).toBeInTheDocument();
    expect(screen.getByRole("heading", { name: "Excluded" })).toBeInTheDocument();
    expect(screen.queryByRole("heading", { name: "Explain access" })).toBeNull();
    expect(screen.queryByLabelText("Item")).toBeNull();
  });

  // Fails when the answered state breaks an accessibility rule.
  it("has no axe violations with an answer shown", async () => {
    answers = [{ reads: true, codes: ["namespace_grant", "listed_email"] }];
    const { container } = render(<ExplainAccess place={PLACE} caller={ADMIN} />);
    await ask();
    expect(result()).toHaveTextContent(READS);
    expect(await axeViolations(container)).toEqual([]);
  });
});
