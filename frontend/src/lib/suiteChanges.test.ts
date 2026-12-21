import { describe, expect, it } from "vitest";
import type { SuiteCase, SuiteDocument } from "../api/suites";
import {
  applyChanges,
  bothChanged,
  caseErrors,
  changeCount,
  documentProblem,
  NO_CHANGES,
  rebase,
  removeCase,
  repin,
  sameOrigin,
  saveCase,
  setName,
  setRequired,
  type SuiteChanges,
  unreadDocuments,
} from "./suiteChanges";

// A suite's unpublished changes as a list: what they make of the revision they are sent
// on, which cases a newer revision also changed, and what the page refuses before it sends.

const make = (case_id: string, over: Partial<SuiteCase> = {}): SuiteCase => ({
  case_id,
  kind: "expect",
  prompt: `Prompt of ${case_id}`,
  expectation: `Answer of ${case_id}`,
  withdrawn: "",
  origin: [],
  ...over,
});

const BASE: SuiteDocument = {
  memory_keys: ["billing/refund-window"],
  memory_key_prefixes: ["billing/plans/"],
  cases: [make("a", { origin: [{ namespace: "team", run_id: "run-1" }] }), make("b"), make("c")],
};

const ids = (doc: SuiteDocument) => doc.cases.map((c) => c.case_id);

describe("suiteChanges", () => {
  // Fails if the document sent is not the head with exactly the changes: a case the list
  // does not name is touched, a name is added twice, or the order is not the server's.
  it("applies an add, an edit and a remove to the head", () => {
    let changes: SuiteChanges = NO_CHANGES;
    changes = saveCase(BASE, changes, make("d", { kind: "decline", expectation: "" }), null);
    changes = saveCase(BASE, changes, make("a", { prompt: "Reworded" }), "a");
    changes = removeCase(BASE, changes, "b");
    changes = { ...changes, keys: setName(BASE.memory_keys, changes.keys, "billing/invoice-day", true) };
    changes = { ...changes, prefixes: setName(BASE.memory_key_prefixes, changes.prefixes, "billing/plans/", false) };
    expect(changes.cases.map((c) => [c.case_id, c.change])).toEqual([
      ["d", "add"],
      ["a", "edit"],
      ["b", "remove"],
    ]);
    expect(changeCount(changes)).toBe(5);

    // A head someone else published since: it holds a case and a key the base did not.
    const head: SuiteDocument = {
      memory_keys: [...BASE.memory_keys, "billing/tax"],
      memory_key_prefixes: BASE.memory_key_prefixes,
      cases: [...BASE.cases, make("e")],
    };
    const sent = applyChanges(head, changes);
    expect(ids(sent)).toEqual(["a", "c", "d", "e"]);
    expect(sent.cases[0]).toEqual({ ...BASE.cases[0], prompt: "Reworded" });
    expect(sent.cases[1]).toBe(BASE.cases[2]);
    expect(sent.memory_keys).toEqual(["billing/invoice-day", "billing/refund-window", "billing/tax"]);
    expect(sent.memory_key_prefixes).toEqual([]);
    // The head and the list are not changed by applying one to the other.
    expect(ids(head)).toEqual(["a", "b", "c", "e"]);
    expect(applyChanges(BASE, NO_CHANGES)).toEqual(BASE);
  });

  // Fails if an edit sends back an origin other than the one the head was served with:
  // the server refuses an entry a stored case does not hold.
  it("an edited case keeps the origin the head serves", () => {
    const changes = saveCase(BASE, NO_CHANGES, make("a", { prompt: "Reworded", origin: [] }), "a");
    const head = { ...BASE, cases: [make("a", { origin: [{ namespace: "team", run_id: "run-9" }] })] };
    expect(applyChanges(head, changes).cases[0].origin).toEqual([{ namespace: "team", run_id: "run-9" }]);
  });

  const PIN = {
    kind: "memory_version" as const,
    namespace: "",
    key: "billing/refund-window",
    path: "",
    revision: "7",
    digest: "1".repeat(64),
  };
  const PINNED: SuiteDocument = { ...BASE, cases: [make("a", { pins: [PIN] }), make("b"), make("c")] };

  // Fails if an edit drops or replaces the pins the head serves: the publish would leave
  // the case pinning nothing, which the page cannot edit.
  it("an edited case keeps the pins the head serves, as it keeps the origin", () => {
    const changes = saveCase(PINNED, NO_CHANGES, make("a", { prompt: "Reworded" }), "a");
    expect(applyChanges(PINNED, changes).cases[0].pins).toEqual([PIN]);
    const head = { ...PINNED, cases: [make("a", { pins: [{ ...PIN, revision: "8" }] })] };
    expect(applyChanges(head, changes).cases[0].pins).toEqual([{ ...PIN, revision: "8" }]);
    expect(rebase(head, changes).cases).toEqual([
      {
        case_id: "a",
        change: "edit",
        next: { ...make("a", { prompt: "Reworded" }), pins: [{ ...PIN, revision: "8" }] },
      },
    ]);
  });

  // Fails if a re-pin is not counted, sends the stored revision or digest, survives the
  // removal of its case, or is lost when the requirement changes or a newer head is read.
  it("a re-pinned case sends its pins with no revision and no digest", () => {
    let changes = repin(NO_CHANGES, "a");
    expect(changeCount(changes)).toBe(1);
    expect(applyChanges(PINNED, changes).cases[0].pins).toEqual([{ ...PIN, revision: "", digest: "" }]);
    // with an edit of the same case
    changes = saveCase(PINNED, changes, make("a", { prompt: "Reworded" }), "a");
    const sent = applyChanges(PINNED, changes).cases[0];
    expect([sent.prompt, sent.pins]).toEqual(["Reworded", [{ ...PIN, revision: "", digest: "" }]]);
    expect(setRequired(PINNED, changes, true).repin).toEqual(["a"]);
    expect(rebase(PINNED, changes).repin).toEqual(["a"]);
    // a head that no longer pins the case has nothing to re-pin
    expect(rebase(BASE, repin(NO_CHANGES, "a"))).toEqual(NO_CHANGES);
    expect(removeCase(PINNED, repin(NO_CHANGES, "a"), "a")).toEqual({
      ...NO_CHANGES,
      cases: [{ case_id: "a", change: "remove" }],
    });
  });

  // Fails if a concurrent edit of one case is merged silently: the case is not named, or
  // a case only one side changed is.
  it("names a case both sides changed", () => {
    let changes = saveCase(BASE, NO_CHANGES, make("a", { prompt: "Mine" }), "a");
    changes = saveCase(BASE, changes, make("b", { prompt: "Mine too" }), "b");
    changes = removeCase(BASE, changes, "c");
    changes = saveCase(BASE, changes, make("d"), null);
    const head: SuiteDocument = {
      ...BASE,
      cases: [make("a", { prompt: "Theirs" }), make("b"), make("c", { prompt: "Theirs" }), make("d", { prompt: "x" })],
    };
    // a: both edited. b: only this side. c: removed here, edited there. d: added on both
    // sides with different text.
    expect(bothChanged(BASE, head, changes)).toEqual(["a", "c", "d"]);
    expect(bothChanged(BASE, BASE, changes)).toEqual([]);
    // Two sides that made the same change have nothing to choose between.
    const same = { ...BASE, cases: [make("a", { prompt: "Mine" }), make("b"), make("d")] };
    expect(bothChanged(BASE, same, changes)).toEqual([]);
  });

  // Fails if a re-applied removal throws, or puts back a case the head no longer holds.
  it("drops a remove of a case the head no longer holds", () => {
    const changes = removeCase(BASE, NO_CHANGES, "b");
    const head = { ...BASE, cases: [make("a"), make("c")] };
    expect(ids(applyChanges(head, changes))).toEqual(["a", "c"]);
    expect(rebase(head, changes)).toEqual(NO_CHANGES);
  });

  // Fails if the changes shown after a conflict are not the ones the next publish makes:
  // a change the head already holds is still counted, or an add of an id the head holds
  // is still called an add.
  it("reads the changes again on a newer head", () => {
    let changes = saveCase(BASE, NO_CHANGES, make("d"), null);
    changes = saveCase(BASE, changes, make("b", { prompt: "Mine" }), "b");
    changes = { ...changes, keys: { added: ["billing/tax"], removed: ["billing/refund-window"] } };
    const head: SuiteDocument = {
      memory_keys: ["billing/tax"],
      memory_key_prefixes: [],
      cases: [make("a"), make("d", { prompt: "Theirs" })],
    };
    const again = rebase(head, changes);
    expect(again.cases.map((c) => [c.case_id, c.change])).toEqual([
      ["d", "edit"],
      ["b", "add"],
    ]);
    expect(again.keys).toEqual({ added: [], removed: [] });
    expect(applyChanges(head, again)).toEqual(applyChanges(head, changes));
  });

  // Fails if undoing a change leaves it counted: Publish would offer to send nothing.
  it("a change taken back is no change", () => {
    let changes = saveCase(BASE, NO_CHANGES, make("a", { prompt: "Reworded" }), "a");
    changes = saveCase(BASE, changes, BASE.cases[0], "a");
    expect(changes).toEqual(NO_CHANGES);
    changes = saveCase(BASE, changes, make("d"), null);
    // A case not published yet takes another id, and is then removed without a trace.
    changes = saveCase(BASE, changes, make("d2"), "d");
    expect(changes.cases.map((c) => c.case_id)).toEqual(["d2"]);
    expect(removeCase(BASE, changes, "d2")).toEqual(NO_CHANGES);
    const keys = setName(BASE.memory_keys, NO_CHANGES.keys, "billing/refund-window", false);
    expect(keys).toEqual({ added: [], removed: ["billing/refund-window"] });
    expect(setName(BASE.memory_keys, keys, "billing/refund-window", true)).toEqual(NO_CHANGES.keys);
  });

  // Fails if the page sends what the server refuses for a reason the page can see: a
  // malformed or repeated id, a kind without its field, or a covering suite with no case.
  it("refuses a case or a document the server would", () => {
    expect(caseErrors(make("ok.id:1-x"), ["a"])).toEqual({});
    expect(caseErrors(make("has space"), [])).toHaveProperty("case_id");
    expect(caseErrors(make(""), [])).toHaveProperty("case_id");
    expect(caseErrors(make("a"), ["a", "b"]).case_id).toBe("Another case of this suite has this id.");
    expect(caseErrors(make("x", { prompt: "" }), [])).toHaveProperty("prompt");
    // The server takes a prompt of spaces: a case published with one from a file can be
    // saved again from the form.
    expect(caseErrors(make("x", { prompt: "  " }), [])).toEqual({});
    expect(caseErrors(make("x", { expectation: " " }), [])).toHaveProperty("expectation");
    expect(caseErrors(make("x", { kind: "decline", expectation: "" }), [])).toEqual({});
    expect(caseErrors(make("x", { kind: "must_not_state", expectation: "" }), [])).toEqual({
      withdrawn: "Enter the statement the answer must not make.",
    });
    expect(documentProblem({ ...BASE, cases: [] })).toBe(
      "A suite that covers a key or a document holds at least one case.",
    );
    expect(documentProblem({ memory_keys: [], memory_key_prefixes: [], cases: [] })).toBeNull();
    expect(documentProblem(BASE)).toBeNull();
  });

  const REPORT = "0123456789abcdef0123456789abcdef";
  const run = (run_id: string) => ({ namespace: "team", run_id, report_id: "" });
  const report = (report_id: string) => ({ namespace: "team", run_id: "", report_id });

  // Fails if the page sends an origin entry the server refuses, whose refusal names no
  // row, or refuses an id at the server's bound.
  it("refuses an origin the server would", () => {
    const origin = (...entries: SuiteCase["origin"]) => caseErrors(make("x", { origin: entries }), []);
    expect(origin(run("r".repeat(129)))).toEqual({ origin: "At most 128 characters; this has 129." });
    expect(origin(run("report:x"))).toEqual({
      origin: "A run id cannot start with report:. Choose Report for a report.",
    });
    const shape = { origin: "Enter the report's id: 32 characters, 0 to 9 and a to f." };
    expect(origin(report(REPORT.slice(1)))).toEqual(shape);
    expect(origin(report(REPORT.toUpperCase()))).toEqual(shape);
    // One refused entry among entries the server takes is enough.
    expect(origin(run("run-1"), report(REPORT.slice(1)))).toEqual(shape);
    expect(origin(run("r".repeat(128)), report(REPORT))).toEqual({});
    // An entry a server a release behind served holds no report id: it is a run.
    expect(origin({ namespace: "team", run_id: "run-1" })).toEqual({});
    expect(origin()).toEqual({});
  });

  // Fails if the page refuses an origin its form lists as served and cannot change (a
  // published case's, a draft's): the refusal has no row to show under, so Save would do
  // nothing and say nothing. A server a release behind serves such a run id.
  it("checks an origin only where it is typed", () => {
    const served = make("x", { origin: [{ namespace: "team", run_id: `report:${REPORT}` }] });
    const refused = { origin: "A run id cannot start with report:. Choose Report for a report." };
    expect(caseErrors(served, [], { originTyped: false })).toEqual({});
    expect(caseErrors(served, [], { originTyped: true })).toEqual(refused);
    // A caller that says nothing holds a typed origin.
    expect(caseErrors(served, [])).toEqual(refused);
    // Every other check is made whoever set the origin.
    expect(caseErrors({ ...served, prompt: "" }, ["x"], { originTyped: false })).toEqual({
      case_id: "Another case of this suite has this id.",
      prompt: "Enter the prompt.",
    });
  });

  // Fails if a form is said to hold typed text because its entries are listed in another
  // order than it opened with, or to hold none when an entry was added, removed or changed.
  it("two origins are the same whatever their order", () => {
    expect(sameOrigin([], [])).toBe(true);
    expect(sameOrigin([run("a"), report(REPORT)], [report(REPORT), run("a")])).toBe(true);
    // A served entry with no report id is the run it names.
    expect(sameOrigin([{ namespace: "team", run_id: "a" }], [run("a")])).toBe(true);
    expect(sameOrigin([run("a")], [])).toBe(false);
    expect(sameOrigin([run("a")], [run("b")])).toBe(false);
    expect(sameOrigin([run("a")], [{ ...run("a"), namespace: "desk" }])).toBe(false);
    // A run and a report of one id are two entries.
    expect(sameOrigin([run(REPORT)], [report(REPORT)])).toBe(false);
    expect(sameOrigin([run("a"), run("a")], [run("a")])).toBe(false);
  });

  // Fails if the page sends a text or a suite over a bound of the server, whose refusal
  // names no case, field or limit, or refuses one that is at the bound.
  it("refuses what is over the server's bounds, and nothing at them", () => {
    const text = (n: number) => "x".repeat(n);
    expect(caseErrors(make("x", { prompt: text(4000), expectation: text(4000) }), [])).toEqual({});
    expect(caseErrors(make("x", { prompt: text(4001) }), [])).toEqual({
      prompt: "At most 4,000 characters; this has 4,001.",
    });
    expect(caseErrors(make("x", { expectation: text(4001) }), [])).toEqual({
      expectation: "At most 4,000 characters; this has 4,001.",
    });
    // A rubric the kind does not need is bounded all the same.
    expect(caseErrors(make("x", { kind: "decline", expectation: text(4001) }), [])).toHaveProperty("expectation");
    const withdrawn = (n: number) => make("x", { kind: "must_not_state", withdrawn: text(n) });
    expect(caseErrors(withdrawn(2000), [])).toEqual({});
    expect(caseErrors(withdrawn(2001), [])).toEqual({ withdrawn: "At most 2,000 characters; this has 2,001." });
    // The server counts characters: 4,000 of a character a string holds as two units go.
    expect(caseErrors(make("x", { prompt: "\u{1F9EA}".repeat(4000) }), [])).toEqual({});

    const names = (n: number) => Array.from({ length: n }, (_, i) => `k${i}`);
    const cases = (n: number) => names(n).map((id) => make(id));
    expect(documentProblem({ memory_keys: names(200), memory_key_prefixes: names(50), cases: cases(200) })).toBeNull();
    expect(documentProblem({ ...BASE, memory_keys: names(201) })).toBe("A suite covers at most 200 memory keys.");
    expect(documentProblem({ ...BASE, memory_key_prefixes: names(51) })).toBe(
      "A suite covers at most 50 key prefixes.",
    );
    expect(documentProblem({ ...BASE, cases: cases(201) })).toBe("A suite holds at most 200 cases.");
  });

  const POLICY = "https://docs.example.com/policy/refunds";
  const PAGES = "https://docs.example.com/pages/";
  const SELECTING: SuiteDocument = { ...BASE, source_uris: [POLICY], source_uri_prefixes: [PAGES] };

  // Fails if a document change is lost when the suite moved: an address the newer head
  // already holds is still counted, a removal of one it no longer holds is kept, or the
  // document sent on the newer head differs from the one the changes describe.
  it("document changes survive a rebase onto a newer revision", () => {
    const runbook = "https://docs.example.com/runbook";
    const changes: SuiteChanges = {
      ...NO_CHANGES,
      documents: { added: [runbook, "https://docs.example.com/fees"], removed: [POLICY] },
      documentPrefixes: { added: ["https://wiki.example.com/"], removed: [PAGES] },
    };
    expect(changeCount(changes)).toBe(5);
    const head: SuiteDocument = { ...BASE, source_uris: [POLICY, runbook], source_uri_prefixes: [] };
    const again = rebase(head, changes);
    expect(again.documents).toEqual({ added: ["https://docs.example.com/fees"], removed: [POLICY] });
    expect(again.documentPrefixes).toEqual({ added: ["https://wiki.example.com/"], removed: [] });
    expect(changeCount(again)).toBe(3);
    expect(applyChanges(head, again)).toEqual(applyChanges(head, changes));
    expect(applyChanges(head, again)).toMatchObject({
      source_uris: ["https://docs.example.com/fees", runbook],
      source_uri_prefixes: ["https://wiki.example.com/"],
    });
    // A head read from a server a release behind holds no document list.
    expect(rebase(BASE, changes).documents).toEqual({ added: changes.documents.added, removed: [] });
  });

  // Fails if a publish that changes no document states the selection: the request would
  // differ from the one a server a release behind expects, and an empty list read from
  // such a server would empty the suite's selection.
  it("an unchanged document selection is not sent", () => {
    const keysOnly: SuiteChanges = { ...NO_CHANGES, keys: { added: ["billing/tax"], removed: [] } };
    const sent = applyChanges(SELECTING, keysOnly);
    expect(sent).not.toHaveProperty("source_uris");
    expect(sent).not.toHaveProperty("source_uri_prefixes");
    // One changed list states both, so the stored selection is the whole of it.
    const one = applyChanges(SELECTING, { ...NO_CHANGES, documents: { added: [], removed: [POLICY] } });
    expect(one).toMatchObject({ source_uris: [], source_uri_prefixes: [PAGES] });
    // The checks read the suite's own selection where the document leaves it out.
    expect(documentProblem({ ...sent, cases: [] }, SELECTING)).toBe(
      "A suite that covers a key or a document holds at least one case.",
    );
    expect(documentProblem({ memory_keys: [], memory_key_prefixes: [], cases: [] }, SELECTING)).toBe(
      "A suite that covers a key or a document holds at least one case.",
    );
    // A required suite selects documents: the server holds a document write for it.
    expect(documentProblem({ ...sent, required: true }, SELECTING)).toBeNull();
    expect(documentProblem({ ...one, source_uri_prefixes: [], required: true })).toBeNull();
    const names = (n: number) => Array.from({ length: n }, (_, i) => `https://docs.example.com/${i}`);
    expect(documentProblem({ ...BASE, source_uris: names(200), source_uri_prefixes: names(50) })).toBeNull();
    expect(documentProblem({ ...BASE, source_uris: names(201) })).toBe(
      "A suite covers at most 200 document addresses.",
    );
    expect(documentProblem({ ...BASE, source_uri_prefixes: names(51) })).toBe(
      "A suite covers at most 50 document address prefixes.",
    );
  });

  // Fails if a document change made on a read that served no document list can be
  // published: the lists built on that read hold the change alone, and a server that
  // stores a selection would replace the addresses the page never showed with them.
  it("a document change on a read without the document lists cannot be published", () => {
    const added: SuiteChanges = { ...NO_CHANGES, documents: { added: [POLICY], removed: [] } };
    // BASE is a read from a server a release behind: it holds neither list.
    const blind = applyChanges(BASE, added);
    expect(blind).toMatchObject({ source_uris: [POLICY], source_uri_prefixes: [] });
    expect(unreadDocuments(blind, BASE)).toBe(
      "This server did not serve the suite's documents: it runs a release that does not hold a document selection. Remove the document changes, or reload the page once the server is upgraded.",
    );
    // The same holds for changes kept across a conflict whose newer head came without the lists.
    expect(unreadDocuments(applyChanges(BASE, rebase(BASE, added)), BASE)).not.toBeNull();
    // A change to the keys alone states no document list, so that read publishes it.
    const keysOnly: SuiteChanges = { ...NO_CHANGES, keys: { added: ["billing/tax"], removed: [] } };
    expect(unreadDocuments(applyChanges(BASE, keysOnly), BASE)).toBeNull();
    // A read that served both lists, empty ones included, publishes a document change.
    const served: SuiteDocument = { ...BASE, source_uris: [], source_uri_prefixes: [] };
    expect(unreadDocuments(applyChanges(served, added), served)).toBeNull();
    expect(unreadDocuments(applyChanges(SELECTING, added), SELECTING)).toBeNull();
  });
});
