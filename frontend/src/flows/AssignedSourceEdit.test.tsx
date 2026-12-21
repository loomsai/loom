// Editing an assigned source's documents and document limit from its row: what the dialog
// reads, what its review and its save send, and the sentence for each answer. The requests
// are read at `post`, so a body is what the server would get.
import { act, cleanup, fireEvent, render, screen, waitFor } from "../test/rtl";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { post } from "../api";
import { toast } from "../components/Toast";
import { ApiError } from "../lib/errors";
import type { KnowledgeSourceDetail } from "../lib/knowledgeSources";
import { useStore } from "../lib/state";
import { axeViolations } from "../test/axe";
import { AssignedSourceEditDialog } from "./AssignedSourceEdit";

vi.mock("../api", async (importOriginal) => ({
  ...(await importOriginal<typeof import("../api")>()),
  post: vi.fn(),
}));
vi.mock("../components/Toast", async (importOriginal) => ({
  ...(await importOriginal<typeof import("../components/Toast")>()),
  toast: vi.fn(),
}));

const NS = { org: "acme", namespace: "docs" };
const INSPECT = "/v1/knowledge.source.inspect";
const PREVIEW = "/v1/knowledge.source.worker_assign_preview";
const ASSIGN = "/v1/knowledge.source.worker_assign";
const UPDATE = "/v1/knowledge.source.update";

const DIGEST = "ab".repeat(32);
const UNEDITABLE = "This source cannot be edited here. Change it with `loom knowledge source assign`.";
const EVERYONE =
  "Everyone who can see this collection can read the copies. The provider's permissions are not checked.";

/** A source of documents named one by one, as the server answers the subject that assigned it. */
const DETAIL: KnowledgeSourceDetail = {
  name: "notes",
  kind: "mcp",
  credential_mode: "worker",
  access: "namespace",
  access_rule: { reader_policy: "collection_wide", stores_copy: true, later_matches: false },
  config: {},
  items: [{ id: "page-1" }, { id: "page-2" }],
  created_by: "alice",
  created_at: "2026-01-01T00:00:00Z",
  worker_subject: "sa:fleet:scout",
  reader: "wiki_pages",
  managed_by: "alice",
  max_documents: 500,
  paused: true,
  assignment: { ref: "conn-7", generation: 3, profile_digest: DIGEST, selection: "selected", changed_since: true },
  sync: {
    requested_at: "",
    last_synced_at: "",
    status: "",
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

/** The same source reading one container on every pass. */
const LISTED: KnowledgeSourceDetail = {
  ...DETAIL,
  items: [{ id: "space-1" }],
  assignment: { ...DETAIL.assignment!, selection: "listed" },
};

/** What the dialog sends back unchanged, whatever is typed. */
const READ = {
  ...NS,
  name: "notes",
  worker_subject: "sa:fleet:scout",
  reader: "wiki_pages",
  ref: "conn-7",
  generation: 3,
  profile_digest: DIGEST,
  selection: "selected",
  changed_since: true,
  paused: true,
};

const previewed = (over: Record<string, unknown> = {}) => ({
  name: "notes",
  source_id: "0b9d7c1e-5a55-4a0e-9a53-6f0f4d1f3c11",
  created: false,
  changed: true,
  access_rule: { reader_policy: "collection_wide", stores_copy: true, later_matches: false },
  stores_copy: true,
  includes_later_matches: false,
  item_count: 2,
  ...over,
});

type Handler = (body: Record<string, unknown>, signal?: AbortSignal) => unknown;

/** Answer each of the dialog's calls; a call with no handler fails the test. Every replica
 *  stores access lists unless `lists` says otherwise. */
function serve(handlers: {
  inspect?: Handler;
  preview?: Handler;
  assign?: Handler;
  update?: Handler;
  lists?: "enforced" | "pending";
}) {
  const byPath: Record<string, Handler | undefined> = {
    [INSPECT]: handlers.inspect ?? (() => DETAIL),
    [PREVIEW]: handlers.preview,
    [ASSIGN]: handlers.assign,
    [UPDATE]: handlers.update,
    "/v1/ops.capabilities": () => ({ access_lists: handlers.lists ?? "enforced" }),
  };
  vi.mocked(post).mockImplementation(async (path, body, signal) => {
    const handler = byPath[path];
    if (!handler) throw new Error(`unexpected call: ${path}`);
    return handler(body as Record<string, unknown>, signal) as never;
  });
}

/** The bodies sent to one path, in order. */
const sent = (path: string) =>
  vi
    .mocked(post)
    .mock.calls.filter(([to]) => to === path)
    .map(([, body]) => body);

function open() {
  const onOpenChange = vi.fn();
  const onSaved = vi.fn();
  const onUnserved = vi.fn();
  render(
    <AssignedSourceEditDialog
      open
      onOpenChange={onOpenChange}
      {...NS}
      name="notes"
      noun="collection"
      onSaved={onSaved}
      onUnserved={onUnserved}
    />,
  );
  return { onOpenChange, onSaved, onUnserved };
}

const documents = () => screen.findByRole<HTMLTextAreaElement>("textbox", { name: "Documents" });
const limit = () => screen.getByRole<HTMLInputElement>("spinbutton", { name: "Document limit" });
const button = (name: string) => screen.getByRole("button", { name });
const type = async (text: string) => fireEvent.change(await documents(), { target: { value: text } });

/** Type the documents and review them, up to the answer. */
async function review(text = "page-2\npage-3") {
  await type(text);
  const before = sent(PREVIEW).length;
  fireEvent.click(button("Review"));
  await waitFor(() => expect(sent(PREVIEW).length).toBe(before + 1));
  // The form is read-only until the answer.
  await waitFor(() => expect(limit()).not.toBeDisabled());
}

describe("AssignedSourceEditDialog", () => {
  beforeEach(() => {
    useStore.setState({
      authed: true,
      sessionExpired: false,
      identity: { ...NS, agent: "loom-ui" },
      whoami: { authenticated: true, subject: "alice", org: "acme", roles: ["admin"] },
    });
  });
  afterEach(() => {
    cleanup();
    vi.clearAllMocks();
    vi.restoreAllMocks();
    useStore.setState({ whoami: null, sessionExpired: false });
  });

  // Fails when the options a sitemap worker reported are not shown read-only under the
  // reader, each as its sentence, when an option without a sentence, another reader's
  // included, is not listed as reported, or when a report that names an option reads
  // as one that names none, or as one that was never made.
  it("shows the reader options the worker reported", async () => {
    const options = {
      sitemap_path: "/sitemap.xml",
      max_pages: 1000,
      delay_ms: 200,
      path_tag_segments: 0,
      follow_redirects: "same_origin",
      markdown_alternate: { mode: "suffix", suffix: ".md", root_document: "index.md" },
      drop_leading_blockquote_prefix: true,
    };
    serve({ inspect: () => ({ ...DETAIL, reader: "sitemap", reader_options: options }) });
    open();
    await documents();
    for (const line of [
      "Markdown sources: by suffix (.md).",
      "Redirects: one hop on the same site.",
      "Leading note removed.",
      "Other options: sitemap_path: /sitemap.xml, max_pages: 1000, delay_ms: 200, path_tag_segments: 0.",
    ])
      expect(screen.getByText(line)).toBeInTheDocument();
    expect(screen.queryByText(/^Reader options: shown after the first sync/)).toBeNull();
    // Read-only: the dialog sends back the assignment, and no option is a field.
    expect(screen.queryByRole("textbox", { name: /markdown|redirect/i })).toBeNull();
    cleanup();

    const index = { mode: "llms_txt", suffix: ".md", root_document: "index.md", index_path: "/llms.txt" };
    serve({
      inspect: () => ({
        ...DETAIL,
        reader_options: { ...options, markdown_alternate: index, follow_redirects: "never" },
      }),
    });
    open();
    await documents();
    expect(screen.getByText("Markdown sources: by suffix (.md), with the index /llms.txt read.")).toBeInTheDocument();
    expect(screen.queryByText("Redirects: one hop on the same site.")).toBeNull();
    cleanup();

    const unset = {
      ...options,
      markdown_alternate: null,
      follow_redirects: "never",
      drop_leading_blockquote_prefix: false,
    };
    serve({ inspect: () => ({ ...DETAIL, reader_options: unset }) });
    open();
    await documents();
    expect(screen.getByText(/^Other options: sitemap_path: \/sitemap.xml,/)).toBeInTheDocument();
    expect(screen.queryByText(/^Markdown sources|^Redirects|^Leading note/)).toBeNull();
    expect(screen.queryByText("Reader options: none set.")).toBeNull();
    cleanup();

    const another = { depth: 2, scope: { kind: "space", key: "ENG" }, archived: false };
    serve({ inspect: () => ({ ...DETAIL, reader_options: another }) });
    open();
    await documents();
    expect(screen.getByText("Other options: depth: 2, scope: space (ENG).")).toBeInTheDocument();
    cleanup();

    serve({ inspect: () => ({ ...DETAIL, reader_options: {} }) });
    open();
    await documents();
    expect(screen.getByText("Reader options: none set.")).toBeInTheDocument();
  });

  // Fails when Save can be used before a review, or when the panel lacks the policy
  // sentence, the copy sentence, the later-matches sentence or the count.
  it("review shows the rule before save", async () => {
    let answer!: (detail: KnowledgeSourceDetail) => void;
    serve({ inspect: () => new Promise((resolve) => (answer = resolve)), preview: () => previewed() });
    open();
    expect(screen.getByRole("dialog", { name: "Edit the assignment of notes" })).toBeInTheDocument();
    // While the assignment loads there is no form, and neither button can be used.
    expect(await screen.findByText("Loading the assignment")).toBeInTheDocument();
    expect(screen.queryByRole("textbox")).toBeNull();
    expect(button("Review")).toBeDisabled();
    expect(button("Save")).toBeDisabled();
    await act(async () => answer(DETAIL));
    expect((await documents()).value).toBe("page-1\npage-2");
    expect(limit().value).toBe("500");
    expect(sent(INSPECT)).toEqual([{ ...NS, name: "notes" }]);
    expect(screen.getByText("Synced by sa:fleet:scout with the reader wiki_pages.")).toBeInTheDocument();
    expect(screen.getByText("Selection: documents named one by one.")).toBeInTheDocument();
    // No sync has reported the reader's options, and this reader may never report them.
    expect(
      screen.getByText("Reader options: shown after the first sync, for a reader that reports them."),
    ).toBeInTheDocument();
    // Nothing differs from what was read: there is nothing to review.
    expect(button("Review")).toBeDisabled();
    expect(button("Save")).toBeDisabled();

    await review();
    const panel = screen.getByRole("status");
    expect(panel).toHaveTextContent(EVERYONE);
    expect(panel).toHaveTextContent("Loom stores a copy of each document.");
    expect(panel).toHaveTextContent("Only the documents named here are imported.");
    expect(panel).toHaveTextContent("2 documents named: 1 added, 1 removed, 1 kept.");
    expect(panel).not.toHaveTextContent("Nothing would change.");
    expect(button("Save")).not.toBeDisabled();
    expect(sent(ASSIGN)).toEqual([]);
  });

  // Fails when the dialog changes or drops a field it did not edit, or when the save sends
  // another request than the one that was reviewed.
  it("save sends the assignment with the fields it read", async () => {
    serve({
      preview: () => previewed({ item_count: 3 }),
      assign: () => ({ name: "notes", source_id: "s", created: false, changed: true }),
    });
    const { onOpenChange, onSaved } = open();
    await type("page-1\npage-2\npage-9");
    fireEvent.change(limit(), { target: { value: "750" } });
    fireEvent.click(button("Review"));
    await waitFor(() => expect(button("Save")).not.toBeDisabled());
    fireEvent.click(button("Save"));
    await waitFor(() => expect(onOpenChange).toHaveBeenCalledWith(false));
    const body = { ...READ, items: [{ id: "page-1" }, { id: "page-2" }, { id: "page-9" }], max_documents: 750 };
    expect(sent(PREVIEW)).toEqual([body]);
    expect(sent(ASSIGN)).toEqual([body]);
    expect(onSaved).toHaveBeenCalledTimes(1);
    expect(toast).toHaveBeenCalledWith("Saved notes. Its worker lists everything again on its next turn.", "ok");
  });

  // Fails when a save that another caller's same change made empty claims a new listing.
  it("a save that changed nothing says so", async () => {
    serve({
      preview: () => previewed(),
      assign: () => ({ name: "notes", source_id: "s", created: false, changed: false }),
    });
    const { onSaved } = open();
    await review();
    fireEvent.click(button("Save"));
    await waitFor(() => expect(toast).toHaveBeenCalledWith("Nothing changed.", "ok"));
    expect(onSaved).toHaveBeenCalledTimes(1);
  });

  // Fails when a save that made a new source, because the reviewed one was removed before
  // the save reached the server, is reported as an edit of the source that was reviewed.
  it("a save that finds the source removed says it was assigned again", async () => {
    serve({
      preview: () => previewed(),
      assign: () => ({ name: "notes", source_id: "another-id", created: true, changed: true }),
    });
    const { onOpenChange, onSaved } = open();
    await review();
    fireEvent.click(button("Save"));
    await waitFor(() => expect(onOpenChange).toHaveBeenCalledWith(false));
    expect(toast).toHaveBeenCalledTimes(1);
    expect(toast).toHaveBeenCalledWith(
      "notes had been removed since the review: it is assigned again, as a new source.",
      "info",
    );
    expect(onSaved).toHaveBeenCalledTimes(1);
  });

  // Fails when a review of one request lets another be saved.
  it("an edit after a review asks for a new review", async () => {
    serve({ preview: () => previewed() });
    open();
    await review();
    expect(button("Save")).not.toBeDisabled();
    await type("page-2\npage-3\npage-4");
    expect(screen.getByRole("status")).toBeEmptyDOMElement();
    expect(button("Save")).toBeDisabled();
    // The limit is part of the request too.
    await review();
    expect(button("Save")).not.toBeDisabled();
    fireEvent.change(limit(), { target: { value: "20" } });
    expect(screen.getByRole("status")).toBeEmptyDOMElement();
    expect(button("Save")).toBeDisabled();
    expect(sent(ASSIGN)).toEqual([]);
  });

  // Fails when a review of no change counts documents as added or removed.
  it("nothing would change keeps save disabled", async () => {
    serve({ preview: () => previewed({ changed: false }) });
    open();
    await review();
    expect(screen.getByRole("status")).toHaveTextContent("Nothing would change.");
    expect(screen.getByRole("status")).toHaveTextContent("2 documents named: 0 added, 0 removed, 2 kept.");
    expect(button("Save")).toBeDisabled();
  });

  // Fails when the dialog offers to save what would assign a new source under the name.
  it("a source that is gone keeps save disabled", async () => {
    serve({ preview: () => previewed({ created: true, source_id: "" }) });
    open();
    await review();
    expect(screen.getByRole("status")).toHaveTextContent(
      "This source no longer exists. Close this and assign it again from Add a source.",
    );
    expect(screen.getByRole("status")).not.toHaveTextContent(EVERYONE);
    expect(button("Save")).toBeDisabled();
  });

  // Fails when the dialog trims an id, which is the host's opaque text, or sends a blank line.
  it("ids are sent as typed, one a line", async () => {
    serve({ preview: () => previewed({ item_count: 3 }) });
    open();
    await review(" page 1\n\n   \npage-2  \nPage-2");
    expect(sent(PREVIEW)).toEqual([
      { ...READ, items: [{ id: " page 1" }, { id: "page-2  " }, { id: "Page-2" }], max_documents: 500 },
    ]);
  });

  // Fails when a request the server refuses whole is sent, or a problem goes unnamed.
  it("a repeated id, a long id and a control character are named before any request", async () => {
    serve({});
    open();
    const cases: [string, string][] = [
      ["", "Name at least one document."],
      ["  \n\n", "Name at least one document."],
      [Array.from({ length: 1001 }, (_, n) => `page-${n}`).join("\n"), "At most 1,000 documents."],
      ["page-1\npage-3\npage-1", "An id is named twice."],
      [`page-1\n${"é".repeat(1025)}`, "An id is longer than 2,048 bytes."],
      ["page-1\npage\t3", "An id holds a control character."],
      ["page-1\npage-\u00853", "An id holds a control character."],
    ];
    for (const [text, problem] of cases) {
      await type(text);
      expect(screen.getByText(problem)).toBeInTheDocument();
      expect(await documents()).toHaveAttribute("aria-invalid", "true");
      expect(button("Review")).toBeDisabled();
    }
    // The bounds themselves pass: 1,000 ids, and an id of exactly 2,048 bytes.
    await type(Array.from({ length: 1000 }, (_, n) => `page-${n}`).join("\n"));
    expect(button("Review")).not.toBeDisabled();
    await type(`page-1\n${"é".repeat(1024)}`);
    expect(button("Review")).not.toBeDisabled();

    for (const value of ["0", "", "1.5", "-3"]) {
      fireEvent.change(limit(), { target: { value } });
      expect(screen.getByText("The document limit is a whole number from 1.")).toBeInTheDocument();
      expect(limit()).toHaveAttribute("aria-invalid", "true");
      expect(button("Review")).toBeDisabled();
    }
    expect(sent(PREVIEW)).toEqual([]);
  });

  // Fails when a listed source is offered a list of documents, or its one id is split.
  it("a listed source edits one container", async () => {
    serve({
      inspect: () => LISTED,
      preview: () =>
        previewed({
          access_rule: { reader_policy: "collection_wide", stores_copy: true, later_matches: true },
          includes_later_matches: true,
          item_count: 1,
        }),
    });
    open();
    const container = await screen.findByRole<HTMLInputElement>("textbox", { name: "Container" });
    expect(container.value).toBe("space-1");
    expect(screen.getByText("Selection: one container, listed on every pass.")).toBeInTheDocument();
    expect(screen.queryByRole("textbox", { name: "Documents" })).toBeNull();
    fireEvent.change(container, { target: { value: "  " } });
    expect(screen.getByText("Name the container.")).toBeInTheDocument();
    expect(button("Review")).toBeDisabled();
    fireEvent.change(container, { target: { value: "space 2" } });
    fireEvent.click(button("Review"));
    await waitFor(() => expect(button("Save")).not.toBeDisabled());
    expect(sent(PREVIEW)).toEqual([{ ...READ, selection: "listed", items: [{ id: "space 2" }], max_documents: 500 }]);
    const panel = screen.getByRole("status");
    expect(panel).toHaveTextContent("Documents that appear in the container later are imported too.");
    expect(panel).toHaveTextContent("1 container named.");
    expect(panel).not.toHaveTextContent("added");
  });

  // Fails when the dialog builds a request from an answer that is not the registrant's.
  it("an answer without the assignment block is not edited", async () => {
    const answers: KnowledgeSourceDetail[] = [
      { ...DETAIL, assignment: null },
      { ...DETAIL, assignment: undefined },
      { ...DETAIL, reader: "" },
      { ...DETAIL, paused: undefined },
      { ...DETAIL, max_documents: undefined },
      { ...DETAIL, items: undefined },
      { ...DETAIL, assignment: { ...DETAIL.assignment!, profile_digest: "" } },
      { ...DETAIL, assignment: { ...DETAIL.assignment!, selection: "sampled" } },
      { ...LISTED, items: [{ id: "space-1" }, { id: "space-2" }] },
    ];
    for (const answer of answers) {
      serve({ inspect: () => answer });
      open();
      expect(await screen.findByText(UNEDITABLE)).toBeInTheDocument();
      expect(screen.queryByRole("textbox")).toBeNull();
      expect(screen.queryByRole("spinbutton")).toBeNull();
      expect(button("Review")).toBeDisabled();
      expect(button("Save")).toBeDisabled();
      cleanup();
    }
  });

  // Fails when a generation the browser read rounded is sent back as another number.
  it("a generation that is not a safe integer is not edited", async () => {
    serve({ inspect: () => ({ ...DETAIL, assignment: { ...DETAIL.assignment!, generation: 2 ** 53 } }) });
    open();
    expect(await screen.findByText(UNEDITABLE)).toBeInTheDocument();
    expect(screen.queryByRole("textbox")).toBeNull();
    cleanup();
    // The largest one a browser reads exactly is edited.
    serve({ inspect: () => ({ ...DETAIL, assignment: { ...DETAIL.assignment!, generation: 2 ** 53 - 1 } }) });
    open();
    expect(await documents()).toBeInTheDocument();
  });

  // Fails when a server that knows no preview is asked to save, or the list keeps the item.
  it("an unknown preview operation says the server is a release behind and offers no save", async () => {
    serve({
      preview: () => {
        throw new ApiError({ status: 404, message: "Not Found" });
      },
    });
    const { onUnserved, onSaved } = open();
    await type("page-2\npage-3");
    fireEvent.click(button("Review"));
    expect(
      await screen.findByText(
        "This server is a release behind and cannot take an assignment yet. Try again after the upgrade. Nothing was saved.",
      ),
    ).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "Save" })).toBeNull();
    expect(button("Review")).toBeDisabled();
    expect(screen.queryByRole("alert")).toBeNull();
    expect(onUnserved).toHaveBeenCalledTimes(1);
    expect(onSaved).not.toHaveBeenCalled();
    expect(sent(ASSIGN)).toEqual([]);
  });

  // Fails when the server's answer that the namespace is missing is read as a server that
  // knows no preview: the list would stop offering the dialog, with a sentence that is false.
  it("a review answered that the place is missing is a refusal, not a release behind", async () => {
    const missing = "namespace 'docs' not found";
    serve({
      preview: () => {
        throw new ApiError({ status: 404, code: "RESOURCE_NOT_FOUND", message: missing });
      },
    });
    const { onUnserved } = open();
    await type("page-2\npage-3");
    fireEvent.click(button("Review"));
    expect(await screen.findByRole("alert")).toHaveTextContent(missing);
    expect(screen.queryByText(/release behind/)).toBeNull();
    expect(button("Save")).toBeDisabled();
    expect(button("Review")).toBeEnabled();
    expect(onUnserved).not.toHaveBeenCalled();
  });

  // Fails when a refusal loses what was typed, or the dialog words it in place of the server.
  it("a refusal shows the server's words and keeps the form", async () => {
    const managed = "source 'notes' is managed by bob; only that subject changes it";
    let refusal = new ApiError({ status: 403, code: "SOURCE_MANAGED_BY_REGISTRANT", message: managed });
    serve({
      preview: () => {
        throw refusal;
      },
    });
    const { onOpenChange, onSaved, onUnserved } = open();
    await review();
    expect(await screen.findByRole("alert")).toHaveTextContent(managed);
    expect((await documents()).value).toBe("page-2\npage-3");
    expect(button("Save")).toBeDisabled();

    refusal = new ApiError({
      status: 422,
      code: "BAD_CONFIG",
      message: "max_documents: Input should be less than or equal to 1000",
    });
    fireEvent.change(limit(), { target: { value: "5000" } });
    expect(screen.queryByRole("alert")).toBeNull();
    fireEvent.click(button("Review"));
    expect(await screen.findByRole("alert")).toHaveTextContent("max_documents");
    expect(limit().value).toBe("5000");
    expect(onUnserved).not.toHaveBeenCalled();

    // A save the server refuses wrote nothing: the review stands and the list is not read.
    serve({
      preview: () => previewed(),
      assign: () => {
        throw new ApiError({ status: 409, code: "SOURCE_RETIRING", message: "source 'notes' is being removed" });
      },
    });
    fireEvent.change(limit(), { target: { value: "600" } });
    fireEvent.click(button("Review"));
    await waitFor(() => expect(button("Save")).not.toBeDisabled());
    fireEvent.click(button("Save"));
    expect(await screen.findByRole("alert")).toHaveTextContent("source 'notes' is being removed");
    expect(screen.getByRole("status")).toHaveTextContent(EVERYONE);
    expect(onSaved).not.toHaveBeenCalled();
    expect(onOpenChange).not.toHaveBeenCalled();
    expect(toast).not.toHaveBeenCalled();
  });

  // Fails when a save whose outcome is unknown leaves the list as it was, or keeps a review
  // of a request that may already be stored.
  it("a lost save answer reads the list again", async () => {
    serve({
      preview: () => previewed(),
      assign: () => {
        throw new TypeError("Failed to fetch");
      },
    });
    const { onOpenChange, onSaved } = open();
    await review();
    fireEvent.click(button("Save"));
    expect(await screen.findByRole("alert")).toHaveTextContent("Lost connection to Loom mid-request.");
    expect(onSaved).toHaveBeenCalledTimes(1);
    expect(onOpenChange).not.toHaveBeenCalled();
    expect(toast).not.toHaveBeenCalled();
    expect(screen.getByRole("status")).toBeEmptyDOMElement();
    expect(button("Save")).toBeDisabled();
    // The form is kept, so the next review says whether anything would still change.
    expect((await documents()).value).toBe("page-2\npage-3");
    expect(button("Review")).not.toBeDisabled();
  });

  // Fails when an ended session loses what was typed, or lets a request go out.
  it("an ended session keeps the input and says to sign in again", async () => {
    serve({ preview: () => previewed() });
    open();
    await type("page-2\npage-3");
    act(() => useStore.setState({ sessionExpired: true }));
    expect((await documents()).value).toBe("page-2\npage-3");
    expect(button("Review")).toHaveAttribute("aria-disabled", "true");
    expect(button("Review")).toHaveAccessibleDescription("Sign in again to use this.");
    fireEvent.click(button("Review"));
    expect(sent(PREVIEW)).toEqual([]);
    act(() => useStore.setState({ sessionExpired: false }));
    fireEvent.click(button("Review"));
    await waitFor(() => expect(sent(PREVIEW)).toHaveLength(1));
  });

  it("the dialog has no accessibility violation", async () => {
    serve({ preview: () => previewed() });
    open();
    await documents();
    expect(await axeViolations(document.body)).toEqual([]);
    // With a problem under each field.
    await type("page-1\npage-1");
    fireEvent.change(limit(), { target: { value: "0" } });
    expect(await axeViolations(document.body)).toEqual([]);
    // In the review state.
    fireEvent.change(limit(), { target: { value: "500" } });
    await review();
    expect(screen.getByRole("status")).toHaveTextContent("Loom stores a copy of each document.");
    expect(await axeViolations(document.body)).toEqual([]);
  });

  describe("the declared rate", () => {
    /** As inspect answers a namespace admin: a declared rate with a burst. */
    const RATED: KnowledgeSourceDetail = { ...DETAIL, rate_budget: { declared_rps: 1, burst: 3, classes: {} } };
    const rate = () => screen.getByRole<HTMLInputElement>("spinbutton", { name: "Declared rate (requests a second)" });
    const assigned = () => ({ name: "notes", source_id: "s", created: false, changed: true });

    // Fails when a rate-only change waits for a review, sends the assignment, or drops the
    // stored burst.
    it("a rate-only change sends the update alone, with the burst kept", async () => {
      serve({ inspect: () => RATED, update: () => ({ name: "notes" }) });
      const { onOpenChange, onSaved } = open();
      await documents();
      expect(rate().value).toBe("1");
      // The worker sends its own requests: the field says the rate paces none of them.
      expect(rate()).toHaveAccessibleDescription(/which this rate does not pace/);
      fireEvent.change(rate(), { target: { value: "0.5" } });
      expect(button("Save")).not.toBeDisabled();
      fireEvent.click(button("Save"));
      await waitFor(() => expect(onOpenChange).toHaveBeenCalledWith(false));
      expect(sent(UPDATE)).toEqual([{ ...NS, name: "notes", rate_budget: { declared_rps: 0.5, burst: 3 } }]);
      expect(sent(PREVIEW)).toEqual([]);
      expect(sent(ASSIGN)).toEqual([]);
      expect(onSaved).toHaveBeenCalledTimes(1);
      expect(toast).toHaveBeenCalledWith("Saved the declared rate of notes", "ok");
    });

    it("an items-only change sends no update, and no field shows to a reader inspect sends none", async () => {
      serve({ inspect: () => RATED, preview: () => previewed(), assign: assigned });
      const { onOpenChange } = open();
      await review();
      fireEvent.click(button("Save"));
      await waitFor(() => expect(onOpenChange).toHaveBeenCalledWith(false));
      expect(sent(ASSIGN)).toHaveLength(1);
      expect(sent(UPDATE)).toEqual([]);
      cleanup();
      serve({ inspect: () => DETAIL });
      open();
      await documents();
      expect(screen.queryByRole("spinbutton", { name: "Declared rate (requests a second)" })).toBeNull();
    });

    // Fails when a rate refused after the assignment saved closes the form, loses the
    // rate typed, sends the assignment again on the next Save, or leaves a later change to
    // the items unreviewable.
    it("a failed rate after a saved assignment keeps the form open with its line", async () => {
      let refuse = true;
      serve({
        inspect: () => RATED,
        preview: () => previewed(),
        assign: assigned,
        update: () => {
          if (refuse) throw new ApiError({ status: 503, code: "BACKEND_UNAVAILABLE", message: "try again" });
          return { name: "notes" };
        },
      });
      const { onOpenChange, onSaved } = open();
      await review();
      fireEvent.change(rate(), { target: { value: "2" } });
      fireEvent.click(button("Review"));
      await waitFor(() => expect(button("Save")).not.toBeDisabled());
      fireEvent.click(button("Save"));
      expect(await screen.findByText(/^The items were saved; the declared rate was not:/)).toBeInTheDocument();
      expect(onOpenChange).not.toHaveBeenCalledWith(false);
      expect(onSaved).toHaveBeenCalledTimes(1);
      expect(rate().value).toBe("2");
      // The saved items are what a further change is reviewed against.
      expect(button("Review")).toBeDisabled();
      await type("page-2\npage-3\npage-4");
      expect(button("Review")).not.toBeDisabled();
      await type("page-2\npage-3");
      expect(button("Review")).toBeDisabled();
      refuse = false;
      await waitFor(() => expect(button("Save")).not.toBeDisabled());
      fireEvent.click(button("Save"));
      await waitFor(() => expect(onOpenChange).toHaveBeenCalledWith(false));
      expect(sent(ASSIGN)).toHaveLength(1);
      expect(sent(UPDATE)).toHaveLength(2);
    });

    // Fails when a rate the stored burst no longer fits, which the server refuses, can be
    // saved.
    it("refuses a rate too low for the stored burst it keeps", async () => {
      serve({ inspect: () => RATED });
      open();
      await documents();
      fireEvent.change(rate(), { target: { value: "0.02" } });
      expect(
        await screen.findByText(
          "At least 0.03 with the stored burst of 3, so a later change of the rate waits 100 seconds at most.",
        ),
      ).toBeInTheDocument();
      expect(button("Save")).toBeDisabled();
      fireEvent.change(rate(), { target: { value: "0.03" } });
      await waitFor(() => expect(button("Save")).not.toBeDisabled());
    });

    it("refuses a rate the server does not take", async () => {
      serve({ inspect: () => RATED });
      open();
      await documents();
      fireEvent.change(rate(), { target: { value: "0" } });
      expect(await screen.findByText("A rate of at least 0.01 and at most 10,000.")).toBeInTheDocument();
      expect(button("Save")).toBeDisabled();
      expect(await axeViolations(document.body)).toEqual([]);
    });
  });
  describe("switching who reads the copies", () => {
    const MIRRORED = "Only the people each document's list names";
    const EVERYONE_RADIO = "Everyone in this namespace";
    const MIRRORED_DETAIL: KnowledgeSourceDetail = {
      ...DETAIL,
      access: "mirrored",
      access_rule: { reader_policy: "source_permission_checked", stores_copy: true, later_matches: false },
      assignment: { ...DETAIL.assignment!, changed_since: false },
    };
    const MIRRORED_READ = { ...READ, changed_since: false, items: [{ id: "page-1" }, { id: "page-2" }] };
    const widened = (over: Record<string, unknown> = {}) =>
      previewed({ switch: "widen", copies: 12, access_stale: 0, readers: 3, preview_sha256: "c3".repeat(32), ...over });
    const changed = () =>
      new ApiError({
        status: 409,
        code: "PRECONDITION_FAILED",
        message: "what the change does has changed since its preview",
        detail: { code: "PRECONDITION_FAILED", reason: "preview_changed" },
      });

    // Fails when an edit of a mirrored source that leaves the choice shows the bound's field
    // or sends `access` or a bound, which would reset the source's own.
    it("an edit of a mirrored source that keeps the choice sends neither access nor a bound", async () => {
      serve({ inspect: () => MIRRORED_DETAIL, preview: () => previewed({ item_count: 3 }) });
      open();
      await documents();
      expect(screen.getByRole("radio", { name: MIRRORED })).toBeChecked();
      expect(screen.queryByRole("spinbutton", { name: "Trust each list for" })).toBeNull();
      await review("page-1\npage-2\npage-3");
      expect(sent(PREVIEW)).toEqual([
        { ...MIRRORED_READ, items: [{ id: "page-1" }, { id: "page-2" }, { id: "page-3" }], max_documents: 500 },
      ]);
    });

    // Fails when moving a namespace source to the lists does not send `access: "mirrored"`
    // with its bound in seconds, keeps asking for changes alone, or reviews without the
    // narrowing's sentence.
    it("moving a namespace source to the lists sends its access and bound and says what narrows", async () => {
      serve({ preview: () => previewed({ switch: "narrow", copies: 2 }) });
      open();
      await documents();
      const radio = screen.getByRole("radio", { name: MIRRORED });
      await waitFor(() => expect(radio).not.toHaveAttribute("aria-disabled", "true"));
      fireEvent.click(radio);
      const trust = await screen.findByRole("spinbutton", { name: "Trust each list for" });
      fireEvent.change(trust, { target: { value: "2" } });
      fireEvent.click(button("Review"));
      await waitFor(() => expect(sent(PREVIEW)).toHaveLength(1));
      expect(sent(PREVIEW)[0]).toEqual({
        ...READ,
        items: [{ id: "page-1" }, { id: "page-2" }],
        max_documents: 500,
        changed_since: false,
        access: "mirrored",
        permission_lag_bound_s: 7200,
      });
      expect(
        await screen.findByText(
          "Copies stop being shown to every reader now; each document is sent again with its list.",
        ),
      ).toBeInTheDocument();
    });

    // Fails when the lists are offered before every replica stores them.
    it("a namespace source is offered no switch to the lists before every replica stores them", async () => {
      serve({ lists: "pending" });
      open();
      await documents();
      await waitFor(() => expect(sent("/v1/ops.capabilities")).toHaveLength(1));
      expect(screen.getByRole("radio", { name: MIRRORED })).toHaveAttribute("aria-disabled", "true");
    });

    // Fails when a widening is saved without its review's hash, or a refusal for a review
    // that no longer holds does not review again and wait for a new confirm.
    it("a widening is confirmed with its review's hash, and reviewed again when that changed", async () => {
      let reviews = 0;
      let saves = 0;
      serve({
        inspect: () => MIRRORED_DETAIL,
        preview: () => {
          reviews += 1;
          return widened({ readers: 2 + reviews, preview_sha256: String(reviews).repeat(64) });
        },
        assign: () => {
          saves += 1;
          if (saves === 1) throw changed();
          return { name: "notes", source_id: "s", created: false, changed: true, switch: "widen" };
        },
      });
      const { onOpenChange } = open();
      await documents();
      fireEvent.click(screen.getByRole("radio", { name: EVERYONE_RADIO }));
      fireEvent.click(button("Review"));
      expect(
        await screen.findByText("12 copies become readable by every reader of this collection (3 grants)."),
      ).toBeInTheDocument();
      fireEvent.click(button("Confirm"));
      await waitFor(() => expect(sent(PREVIEW)).toHaveLength(2));
      expect(sent(ASSIGN)[0]).toEqual({
        ...MIRRORED_READ,
        max_documents: 500,
        access: "namespace",
        preview_sha256: "1".repeat(64),
      });
      expect(
        await screen.findByText(
          "What the change does has changed since its review. Check this review, then confirm again.",
        ),
      ).toBeInTheDocument();
      expect(
        screen.getByText("12 copies become readable by every reader of this collection (4 grants)."),
      ).toBeInTheDocument();
      expect(onOpenChange).not.toHaveBeenCalledWith(false);
      fireEvent.click(button("Confirm"));
      await waitFor(() => expect(onOpenChange).toHaveBeenCalledWith(false));
      expect(sent(ASSIGN)[1]).toEqual({
        ...MIRRORED_READ,
        max_documents: 500,
        access: "namespace",
        preview_sha256: "2".repeat(64),
      });
    });
  });
});
