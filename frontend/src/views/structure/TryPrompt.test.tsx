/**
 * Settings → Structure → Try a prompt: what agents would be told for a prompt, then for a
 * file, with the exact blocks, the terms matched and left out in words, one summary line said
 * for every answer, and the states of a try that does not answer.
 */
import { act, cleanup, render, screen, waitFor, within } from "../../test/rtl";
import userEvent from "@testing-library/user-event";
import { afterEach, describe, expect, it, vi } from "vitest";
import { tryOntology, type OntologyEntry, type TryAnswer } from "../../api/structure";
import { ApiError } from "../../lib/errors";
import { axeViolations } from "../../test/axe";
import { must } from "../../test/must";
import { TryPrompt } from "./TryPrompt";

vi.mock("../../api/structure", async (importOriginal) => ({
  ...(await importOriginal<typeof import("../../api/structure")>()),
  tryOntology: vi.fn(),
}));

const scope = { org: "acme", namespace: "team" };

/** A listed accepted term with refs in id form `declared` (and the shown form beside it). */
function term(name: string, refs: [shown: string, declared: string][] = []): OntologyEntry {
  return {
    kind: "entity_type",
    name,
    status: "accepted",
    description: "",
    cardinality: "",
    created_by: "",
    updated_at: "",
    aliases: [],
    usage_notes: "Notes.",
    code_refs: refs.map(([shown]) => shown),
    code_refs_declared: refs.map(([, declared]) => declared),
    code_refs_hidden: 0,
    code_refs_unread: false,
    transitive: false,
    rejected: false,
  };
}

const ONE_REPO = [term("customer", [["acme/app:src/customer.py", "0a1b2c3d4e:src/customer.py"]])];
const TWO_REPOS = [
  ...ONE_REPO,
  term("invoice", [
    ["acme/billing:src/invoice.py", "9f8e7d6c5b:src/invoice.py"],
    ["acme/app:src/invoice.py", "0a1b2c3d4e:src/invoice.py"],
  ]),
];

const BLOCK =
  "Team vocabulary\nTerms defined by this namespace's admins. Where the code disagrees, the code wins.\n- customer — A paying account.";

/** An answer of a namespace that delivers 3 terms, nothing matched unless `extra` says so. */
function answer(extra: Partial<TryAnswer> = {}): TryAnswer {
  return {
    matched: [],
    skipped: [],
    text: "",
    tokens: 0,
    file_matched: [],
    file_text: "",
    file_tokens: 0,
    enabled: true,
    entries: 3,
    capped: 0,
    budget_tokens: 250,
    ...extra,
  };
}
const tried = (name: string, why: string, tokens: number) => ({
  id: `entity_type/${name}`,
  name,
  why,
  line: `- ${name}`,
  tokens,
});
const skip = (id: string, reason: string, extra: { why?: string; code_only?: boolean } = {}) => ({
  id,
  name: id.slice(id.indexOf("/") + 1),
  reason,
  why: "",
  code_only: false,
  ...extra,
});

function show(entries: OntologyEntry[] = ONE_REPO) {
  const onGone = vi.fn();
  render(<TryPrompt scope={scope} entries={entries} onGone={onGone} />);
  return onGone;
}
async function openPanel(entries?: OntologyEntry[]) {
  const onGone = show(entries);
  await userEvent.click(screen.getByRole("button", { name: "Try a prompt" }));
  return onGone;
}
const tryButton = () => screen.getByRole("button", { name: /^Try(ing…)?$/ });
/** The live region that says each answer's summary line. */
const said = () => must(document.querySelector('p[role="status"]'), "the summary's live region").textContent;
async function tryPrompt(prompt: string, path = "") {
  if (prompt) await userEvent.type(screen.getByLabelText("Prompt"), prompt);
  if (path) await userEvent.type(screen.getByLabelText("File path"), path);
  await userEvent.click(tryButton());
}

afterEach(() => {
  cleanup();
  vi.clearAllMocks();
});

describe("TryPrompt", () => {
  it("stays folded under its heading until opened, and needs a prompt or a file path", async () => {
    show();
    const heading = screen.getByRole("button", { name: "Try a prompt" });
    expect(heading).toHaveAttribute("aria-expanded", "false");
    expect(screen.queryByLabelText("Prompt")).toBeNull();
    await userEvent.click(heading);
    expect(heading).toHaveAttribute("aria-expanded", "true");
    expect(screen.getByLabelText("Prompt")).toHaveAccessibleDescription("0 / 2000 · Ctrl+Enter or Cmd+Enter tries it");
    expect(screen.getByLabelText("File path")).toHaveAccessibleDescription("A repository-relative path an agent opens");
    expect(tryButton()).toHaveAttribute("aria-disabled", "true");
    expect(tryButton()).toHaveAccessibleDescription("Write a prompt or a file path.");
    await userEvent.click(tryButton());
    expect(tryOntology).not.toHaveBeenCalled();
  });

  it("shows the exact block, the terms it matched and the ones it left out, and says the summary line", async () => {
    vi.mocked(tryOntology).mockResolvedValueOnce(
      answer({
        matched: [tried("customer", "name", 30), tried("order", "alias:purchase order", 31)],
        skipped: [skip("entity_type/invoice", "over_budget")],
        text: BLOCK,
        tokens: 61,
      }),
    );
    await openPanel();
    await tryPrompt("why is the customer count off for a purchase order?");
    expect(tryOntology).toHaveBeenCalledExactlyOnceWith(scope, {
      prompt: "why is the customer count off for a purchase order?",
      filePath: "",
      repo: "",
    });
    const line = "2 terms match: customer, order (61 of 250 tokens); 1 left out: invoice (over the budget).";
    await waitFor(() => expect(said()).toBe(line));
    // The live region says the outcome only, never the preface under it.
    expect(screen.getAllByText(line)).toHaveLength(2);
    expect(screen.getByText("As the first prompt of a session: nothing was delivered before it.")).toBeInTheDocument();
    expect(screen.getByRole("heading", { name: "After this prompt" })).toBeInTheDocument();
    const block = screen.getByRole("figure", { name: "What the agent reads (61 of 250 tokens)" });
    expect(must(block.querySelector("pre"), "the block").textContent).toBe(BLOCK);
    expect(screen.getByText("customer: its name, 30 tokens")).toBeInTheDocument();
    expect(screen.getByText("order: its alias purchase order, 31 tokens")).toBeInTheDocument();
    expect(screen.getByRole("heading", { name: "Left out" })).toBeInTheDocument();
    expect(screen.getByText("invoice: over the 250-token budget of a prompt")).toBeInTheDocument();
    // No file path: no file block.
    expect(screen.queryByRole("heading", { name: /opens/ })).toBeNull();
    const footnote = screen.getByText(/^Governed definitions can win for a term without code refs/);
    expect(footnote).toHaveTextContent(
      "Loom does not record which terms a coding-agent plugin delivered on a person's machine; Try a prompt shows what it would deliver.",
    );
    expect(footnote.textContent).not.toContain("§");
  });

  it.each([
    [
      answer({ matched: [tried("customer", "name", 30)], text: BLOCK, tokens: 30 }),
      "1 term matches: customer (30 of 250 tokens).",
      "customer: its name, 30 tokens",
    ],
    [answer(), "No term matches this prompt.", "Agents get no vocabulary text for this prompt."],
    [
      answer({ skipped: [skip("entity_type/order", "common_word_guard", { why: "name", code_only: true })] }),
      "No term is delivered; 1 left out: order (common word).",
      "Agents get no vocabulary text for this prompt.",
    ],
    [
      answer({ enabled: false, entries: 0 }),
      "Delivery is off on this server.",
      "Delivery is off on this server (vocabulary_section_tokens is 0).",
    ],
    [
      answer({ entries: 0 }),
      "This namespace delivers no term yet.",
      "This namespace delivers no term yet: give an accepted term usage notes or code refs.",
    ],
  ])("says the outcome of each answer: %#", async (reply, line, under) => {
    let again = () => {};
    vi.mocked(tryOntology)
      .mockResolvedValueOnce(reply)
      .mockImplementationOnce(() => new Promise((r) => (again = () => r(reply))));
    await openPanel();
    await tryPrompt("put the order in");
    await waitFor(() => expect(said()).toBe(line));
    expect(screen.getByText(under)).toBeInTheDocument();
    // The same answer again is said again: the region is emptied as each try starts.
    await userEvent.click(tryButton());
    expect(said()).toBe("");
    act(() => again());
    await waitFor(() => expect(said()).toBe(line));
  });

  it("shows what opening a file then adds apart from the prompt's block, in the one repository it is sent", async () => {
    vi.mocked(tryOntology).mockResolvedValueOnce(
      answer({
        matched: [tried("customer", "name", 30)],
        text: BLOCK,
        tokens: 30,
        file_matched: [tried("invoice", "file", 12)],
        file_text: "- invoice — A bill.",
        file_tokens: 12,
      }),
    );
    await openPanel();
    // One repository among the refs: no control for it.
    expect(screen.queryByLabelText("Repository")).toBeNull();
    await tryPrompt("customer count", "src/invoice.py");
    expect(tryOntology).toHaveBeenCalledExactlyOnceWith(scope, {
      prompt: "customer count",
      filePath: "src/invoice.py",
      repo: "repo:0a1b2c3d4e",
    });
    await waitFor(() =>
      expect(said()).toBe(
        "1 term matches: customer (30 of 250 tokens). Opening src/invoice.py then adds 1 term: invoice.",
      ),
    );
    expect(screen.getByRole("heading", { name: "After this prompt" })).toBeInTheDocument();
    expect(screen.getByRole("heading", { name: "When the agent then opens src/invoice.py" })).toBeInTheDocument();
    const file = screen.getByRole("figure", { name: "What the agent reads (12 tokens; at most 3 terms a file)" });
    expect(must(file.querySelector("pre"), "the file block").textContent).toBe("- invoice — A bill.");
    expect(screen.getByText("invoice: points at this file, 12 tokens")).toBeInTheDocument();
  });

  it.each([
    [[tried("customer", "file", 9), tried("invoice", "file", 12)], "2 terms point at src/a.py: customer, invoice."],
    [[], "No term points at src/a.py."],
  ])("tries a file alone as the first file an agent opens: %#", async (files, line) => {
    vi.mocked(tryOntology).mockResolvedValueOnce(answer({ file_matched: files, file_text: files.length ? "- x" : "" }));
    await openPanel();
    await tryPrompt("", "src/a.py");
    await waitFor(() => expect(said()).toBe(line));
    expect(screen.queryByRole("heading", { name: "After this prompt" })).toBeNull();
    expect(screen.getByRole("heading", { name: "When the agent opens src/a.py" })).toBeInTheDocument();
    expect(
      screen.getByText("As the first file an agent opens in a session: nothing was delivered before it."),
    ).toBeInTheDocument();
    if (!files.length) expect(screen.getByText("Agents get no vocabulary text for this file.")).toBeInTheDocument();
  });

  it("asks which repository a file is in when the refs point into two, and says when none was chosen, on the focused select", async () => {
    vi.mocked(tryOntology)
      .mockRejectedValueOnce(
        new ApiError({
          status: 422,
          code: "VALIDATION_FAILED",
          message:
            "No repository named for 'src/a.py', and this namespace does not have exactly one you can read; choose one.",
          detail: { reason: "ref_repository_required", field: "file_path", readable: [] },
        }),
      )
      .mockResolvedValueOnce(answer());
    await openPanel(TWO_REPOS);
    await tryPrompt("", "src/a.py");
    const repo = screen.getByLabelText("Repository");
    await waitFor(() => expect(repo).toHaveAccessibleDescription("Choose the repository of this file."));
    // The focus leaves Try for the select, so its words are read.
    expect(repo).toHaveFocus();
    await userEvent.click(repo);
    await userEvent.click(await screen.findByText("acme/billing"));
    expect(repo).not.toHaveAccessibleDescription("Choose the repository of this file.");
    await userEvent.click(tryButton());
    await waitFor(() => expect(tryOntology).toHaveBeenCalledTimes(2));
    expect(vi.mocked(tryOntology).mock.calls[1][1]).toEqual({
      prompt: "",
      filePath: "src/a.py",
      repo: "repo:9f8e7d6c5b",
    });
  });

  it("moves the focus to File path when the server refuses the one repository it was sent", async () => {
    vi.mocked(tryOntology).mockRejectedValueOnce(
      new ApiError({
        status: 422,
        code: "VALIDATION_FAILED",
        message: "No repository repo:0a1b2c3d4e that you can read; choose another.",
        detail: { reason: "ref_repository_unknown", field: "repo" },
      }),
    );
    await openPanel();
    await tryPrompt("", "src/a.py");
    const path = screen.getByLabelText("File path");
    await waitFor(() =>
      expect(path).toHaveAccessibleDescription(
        expect.stringContaining("No repository repo:0a1b2c3d4e that you can read; choose another."),
      ),
    );
    expect(path).toHaveFocus();
    expect(screen.queryByRole("alert")).toBeNull();
  });

  it("offers no file path while no term has code refs", async () => {
    await openPanel([term("customer")]);
    const path = screen.getByLabelText("File path");
    expect(path).toBeDisabled();
    expect(path).toHaveAccessibleDescription("No term has code refs yet.");
  });

  it("keeps Enter a newline in the prompt and tries on Ctrl+Enter or Cmd+Enter", async () => {
    vi.mocked(tryOntology).mockResolvedValue(answer());
    await openPanel();
    const prompt = screen.getByLabelText("Prompt");
    await userEvent.type(prompt, "customer{Enter}count");
    expect(prompt).toHaveValue("customer\ncount");
    expect(tryOntology).not.toHaveBeenCalled();
    await userEvent.keyboard("{Control>}{Enter}{/Control}");
    await waitFor(() => expect(tryOntology).toHaveBeenCalledTimes(1));
    await userEvent.keyboard("{Meta>}{Enter}{/Meta}");
    await waitFor(() => expect(tryOntology).toHaveBeenCalledTimes(2));
    expect(prompt).toHaveValue("customer\ncount");
  });

  it("words each term left out, naming the key a common word held and the remedy only where it is needed", async () => {
    vi.mocked(tryOntology).mockResolvedValueOnce(
      answer({
        skipped: [
          skip("entity_type/order", "common_word_guard", { why: "name", code_only: true }),
          skip("entity_type/line_item", "common_word_guard", { why: "alias:item", code_only: false }),
          skip("attribute/state", "common_word_guard", { why: "name", code_only: true }),
          skip("entity_type/ledger", "entry_cap"),
        ],
      }),
    );
    await openPanel();
    await tryPrompt("the order item state ledger");
    expect(
      await screen.findByText(
        "order is a common word: it matches only written as code (`order`, Order mid-sentence, order.id). To match order in plain prose, add an alias of two or more words.",
      ),
    ).toBeInTheDocument();
    expect(
      screen.getByText(
        "item is a common word: it matches only written as code (`item`, Item mid-sentence, item.id); in plain prose, a prompt names line_item by another of its names.",
      ),
    ).toBeInTheDocument();
    expect(
      screen.getByText(
        "state is a common word: it matches only written as code (`state`, State mid-sentence, state.id). To match state in plain prose, register it as an attribute named in two or more words.",
      ),
    ).toBeInTheDocument();
    expect(screen.getByText("ledger: past the 5-term limit of a prompt")).toBeInTheDocument();
    expect(said()).toBe(
      "No term is delivered; 4 left out: order (common word), line_item (common word), state (common word), ledger (past the 5-term limit).",
    );
  });

  it("says a failed read on the panel's line and clears the last result", async () => {
    vi.mocked(tryOntology)
      .mockResolvedValueOnce(answer({ matched: [tried("customer", "name", 30)], text: BLOCK, tokens: 30 }))
      .mockRejectedValueOnce(
        new ApiError({
          status: 503,
          code: "BACKEND_UNAVAILABLE",
          message: "This namespace's team vocabulary could not be read just now; try again in a few seconds.",
          detail: { reason: "vocabulary_unread", retry_after_s: 10 },
        }),
      );
    await openPanel();
    await tryPrompt("customer");
    expect(await screen.findByRole("figure")).toBeInTheDocument();
    await userEvent.click(tryButton());
    expect(await screen.findByRole("alert")).toHaveTextContent(
      "This namespace's team vocabulary could not be read just now",
    );
    expect(screen.queryByRole("figure")).toBeNull();
    expect(said()).toBe("");
  });

  it("hides itself on a server without the try op, and hands the focus on", async () => {
    vi.mocked(tryOntology).mockRejectedValueOnce(new ApiError({ status: 404, code: "UNKNOWN_OP" }));
    const onGone = await openPanel();
    await tryPrompt("customer");
    await waitFor(() => expect(screen.queryByRole("button", { name: "Try a prompt" })).toBeNull());
    expect(onGone).toHaveBeenCalledOnce();
  });

  it("says Trying… on its button while a try runs", async () => {
    let finish = () => {};
    vi.mocked(tryOntology).mockImplementationOnce(() => new Promise((r) => (finish = () => r(answer()))));
    await openPanel();
    await tryPrompt("customer");
    expect(tryButton()).toHaveTextContent("Trying…");
    expect(tryButton()).toHaveAttribute("aria-busy", "true");
    act(() => finish());
    await waitFor(() => expect(tryButton()).toHaveTextContent(/^Try$/));
  });

  it("has no axe violations, open with an answer and two repositories", async () => {
    vi.mocked(tryOntology).mockResolvedValueOnce(
      answer({
        matched: [tried("customer", "name", 30)],
        skipped: [skip("entity_type/order", "common_word_guard", { why: "name", code_only: true })],
        text: BLOCK,
        tokens: 30,
        file_matched: [tried("invoice", "file", 12)],
        file_text: "- invoice",
        file_tokens: 12,
      }),
    );
    await openPanel(TWO_REPOS);
    await tryPrompt("customer order", "src/a.py");
    await screen.findAllByRole("figure");
    const region = must(screen.getByRole("button", { name: "Try a prompt" }).closest("div.mt-4"), "the panel");
    expect(within(region as HTMLElement).getAllByRole("figure")).toHaveLength(2);
    expect(await axeViolations(region)).toEqual([]);
  });
});
