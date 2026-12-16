#!/usr/bin/env node
// loom-file-context — PostToolUse (Read|Grep|Bash), PreToolUse
// (Edit|Write|MultiEdit|NotebookEdit, and Codex's apply_patch) and PreCompact.
//
// When the agent first reads a file locally, and before it edits one it has
// not read, ask Loom what it knows about THAT file (`memory.for_file`:
// memories whose files[] facet names it) and hand the rendered block to the
// model as additionalContext: on the read's result, or before the edit.
// A constraint that arrives after the edit is a review comment; before the
// edit it is a constraint. The agent does not have to remember to search.
//
// Posture matches the other hooks: fail-open, bounded requests, never a
// permission decision — this hook only ADDS context, and costs no model
// request. The same request reads the repository's primary code namespace
// (team file rules and design decisions, marked "Team rule (by …)" or
// "Decision (by …)") when the checkout's cached repo entry names one (a
// fresh cache: the primer and the shunt write it, and a read or an edit
// renews one that has lapsed).
//
// One lookup per session, agent context and file. Seen files are kept in
// $TMPDIR (sessionStatePath "file-context") by their path on disk, keyed
// under the subagent's id for a call a subagent made, and forgotten at
// PreCompact, since a compaction drops the blocks from the context. Two hooks
// of one turn that read the same file ask once: the lookup is claimed
// (claimLookup), and the hook that does not get it adds nothing. A hook gives
// its claim back when its lookup is over, when the launcher stops waiting for
// its answer, and when its process exits (releaseOnce); only one the host ends
// leaves a claim, which holds off the file's lookups for CLAIM_STALE_MS.
//
// A record is handed once: the state also keeps what the agent context was
// handed, a record whole with a prompt (loom-prompt-recall, the main thread's)
// and each line of a file's block, and forgets them at PreCompact too. The
// server names the rows a block prints, each with its line, and a row the
// context holds is taken out after the answers, in the call's order: a record
// linked to two files is printed under the first where it reads the same under
// both, and a block with no new row is not sent. A row's line is its file's:
// a record whose code changed in the second file is printed there with that
// state. A row the server marks binding (a team row, a decision, a constraint)
// is printed under every file it names, since a block's header is what says
// the rule holds for that file. A server that names no rows gets its block
// sent as it is.
//   - After a read (Read, a Grep of one file, a shell read or one-file grep of
//     files in the checkout): a file seen is not asked about again. At most
//     READ_FILES_PER_CALL files per call, asked side by side under one
//     READ_LOOKUP_TIMEOUT_MS bound, and READ_LOOKUPS_PER_SESSION lookups per
//     session; READ_UNANSWERED_PER_SESSION lookups the server did not answer
//     end them for the session. An unanswered file stays unseen.
//   - An empty answer counts as the file's answer, except while the checkout's
//     last repository lookup is one the server did not answer: the request
//     then lacks the id of a fork's parent that only the server names, so the
//     file stays unseen and its next read or edit asks again.
//   - Before an edit: each file the edit targets (an apply_patch's first
//     READ_FILES_PER_CALL, asked side by side) is looked up unless it was
//     seen within LOOM_FILE_CONTEXT_TTL_MIN (default 30), so the tenth edit
//     costs nothing and a rule written mid-session still arrives; the
//     request has the hooks' bound. A lookup the server did not answer holds
//     off the file's next edit lookup for as long, and leaves the file unseen
//     for a read. A line or a whole record handed within the same window is
//     not printed again; one handed longer ago is, with its file's block.
// Before the first edit of a file in the session's run the hook also asks
// run.intent with the file's path (lib/run-intent.mjs), beside the memory
// lookup and waiting at most 800 ms for it, and puts the warning of any other
// active run on the same file first in the same context. That part is the run
// ledger's, so it runs in code-only installs and with LOOM_FILE_CONTEXT=off
// too, and only while the server advertises its pre-edit switch on; it never
// refuses the edit and says nothing on an error or a timeout.
// Documents (lib/doc-context.mjs): under Claude Code and Codex every lookup
// also asks for the document sections that cover the file
// (`include_documents`; a client whose own instruction files the server does
// not know asks for none), and a file's block ends
// with them, inside the same recalled-data block: each section once per
// session and agent context after a read, once per TTL before an edit, and
// shown again when its text or note changed. A repository document read gets
// its open marks instead. A section of the checkout's own repository is
// compared with the checkout's copy: a copy that differs from trunk's prints
// no trunk text but the local file, and for a marked section whether the
// branch changes it or predates the commit that marked it (git, at most four
// calls of 1 s each, none started past the hook's bound). An answer's
// anchored symbols are kept per file, and before an edit of the file, looked
// up or not, lines name the sections that describe them, with no server call:
// first those of the symbols the edit names, then those whose lines it
// changes, then the rest (at most EDIT_LINES_MAX per call, across every file
// an apply_patch names). Past the session's document tokens, sections print
// by location and only the edit lines of named or changed symbols print, in
// short form. A repository whose Markdown files are not documents brings its
// notice once per machine, where the checkout tracks Markdown the client does
// not load: under Claude Code as the systemMessage, else as a line for the
// agent to relay, its own instruction on the next.
//
//   LOOM_FILE_CONTEXT=off             disable
//   LOOM_FILE_CONTEXT_TOKENS=300      budget for the block's rows other than decisions
//                                     and constraints, which the server prints whole
//   LOOM_FILE_CONTEXT_TTL_MIN=30      before an edit, re-inject for the same file after this
//   LOOM_FILE_CONTEXT_DOCS=off        no documents, edit lines or notice
//   LOOM_FILE_CONTEXT_DOC_TOKENS=300  budget for one file's documents (0-2000)
//   LOOM_FILE_CONTEXT_DOC_SESSION_TOKENS=3000
//                                     document tokens a session prints before short lines
//   LOOM_FILE_CONTEXT_EDIT_SHORT_MAX=40
//                                     short edit lines a session prints after that

import fs from "node:fs";
import path from "node:path";
import {
  gitToplevel,
  hookCheckout,
  pathUnder,
  planeEnabled,
  postBounded,
  readStdinJson,
  realPath,
  resolveScope,
  resolveServerUrl,
  resolveToken,
  runHookMain,
  scheduleExit,
  envSwitch,
} from "../lib/loom-client.mjs";
import {
  afterCompaction,
  docSettings,
  documentsBlock,
  documentsOffDue,
  documentsOffNotice,
  documentsRequest,
  editLines,
  editMayPrint,
  editedFileText,
  editedText,
  lineMap,
  markdownBeyondHost,
  readDocState,
  sessionSpent,
  withAnchored,
  withBases,
  withCheckout,
  withPrinted,
  writeDocState,
} from "../lib/doc-context.mjs";
import {
  FILE_CONTEXT_STATE as STATE,
  READ_FILES_PER_CALL,
  READ_LOOKUP_TIMEOUT_MS,
  checkoutRepoIds,
  claimLookup,
  contextPayload,
  decideInject,
  heldLine,
  holdsRecord,
  lookupFileContext,
  readLookupsLeft,
  readPaths,
  relativeForLookup,
  releaseLookup,
  repoLookupUnanswered,
  runLabelHeaders,
  seenKey,
  targetPaths,
  teamRulesNamespace,
  withHeld,
  withoutHeld,
} from "../lib/file-context.mjs";
import { hookClient } from "../lib/hook-client.mjs";
import { readCache } from "../lib/repo-due.mjs";
import { resolveIndexedRepo } from "../lib/repo-scope.mjs";
import { runLedgerEnabled } from "../lib/run-hook.mjs";
import { firstEditIntent } from "../lib/run-intent.mjs";
import { noRecallNow, offView } from "../lib/session-switches.mjs";
import { readSessionState, writeSessionState } from "../lib/tmp-state.mjs";

const EVENT = process.argv[2] || "";
const ENABLED = planeEnabled("memory") && envSwitch("LOOM_FILE_CONTEXT", true);
const CODE = planeEnabled("code");
// The first edit's run.intent is the run ledger's, not memory's.
const INTENT = planeEnabled("ledger") && runLedgerEnabled();
const TOKENS = Number(process.env.LOOM_FILE_CONTEXT_TOKENS || 300);
const TTL_MS = Number(process.env.LOOM_FILE_CONTEXT_TTL_MIN || 30) * 60 * 1000;
const DOCS = docSettings();
// A read's result is held for its lookups: stdin, git, the renewal of a
// lapsed repository entry and the request each have a bound of their own,
// which together can pass this. Started as a hook of its own, the script ends
// its process by this whatever hangs; in the launcher its answer is waited
// for no longer (its row in WAITED, loom-record.mjs).
const READ_EXIT_MS = 2 * READ_LOOKUP_TIMEOUT_MS;
const NO_DOCUMENTS = { documents: [], edits: "", notice: [], systemMessage: "" };
// What a read leaves of READ_EXIT_MS after its last checkout git call, to print
// and keep the answer; and the time an edit's checkout comparison has.
const CHECKOUT_MARGIN_MS = 250;
const CHECKOUT_EDIT_MS = 1000;

/** Mark `keys` seen and `records` (unheld's) held, and add to the session's counts, on
 *  the state as it is now: another hook of the session may have written it
 *  during the lookup. */
function remember(sessionId, keys, { reads = 0, unanswered = 0, records = [] } = {}) {
  let state = readSessionState(STATE, sessionId);
  const now = Date.now();
  for (const key of keys) state = decideInject(state, key, now, 0).cache;
  if (records.length) state = withHeld(state, records, now);
  if (reads) {
    state.reads = Number(state.reads || 0) + reads;
    state.unanswered = Number(state.unanswered || 0) + unanswered;
  }
  writeSessionState(STATE, sessionId, state);
}

/** The keys of `keys` whose lookup this hook takes (claimLookup), still
 *  unseen within `ttlMs` on the state as it is once they are taken: another
 *  hook of the turn may have asked about a file since this one read the
 *  state. The caller releases what it gets. */
function takeLookups(sessionId, keys, ttlMs) {
  const taken = keys.filter((key) => claimLookup(sessionId, key));
  const state = readSessionState(STATE, sessionId);
  const now = Date.now();
  return taken.filter((key) => {
    if (decideInject(state, key, now, ttlMs).inject) return true;
    releaseLookup(sessionId, key);
    return false;
  });
}

/** Give the lookups of `keys` back, once: when they are over (the caller's
 *  `finally`), when the launcher stops waiting for the answer (`wait`: the
 *  session is not shown it), or when the process exits first, which runs no
 *  `finally`. A claim left behind holds off the file's lookups (CLAIM_STALE_MS). */
function releaseOnce(sessionId, keys, wait) {
  let claimed = true;
  const release = () => {
    if (!claimed) return;
    claimed = false;
    for (const key of keys) releaseLookup(sessionId, key);
  };
  process.once("exit", release);
  wait?.addEventListener("abort", release, { once: true });
  return release;
}

/** What `answers` (lookupFileContext's, in the call's order) add for the agent
 *  context `agentId`: each one's text without the rows the context holds, ""
 *  for one with nothing new, and what the lines they hand are held under
 *  (heldLine). A row is held when the state as it is now says so within
 *  `ttlMs`, of its record whole or of this line of it, or an earlier answer of
 *  the call prints the line. A binding row is never held. */
function unheld(sessionId, agentId, answers, ttlMs) {
  const state = readSessionState(STATE, sessionId);
  const now = Date.now();
  const handed = new Set();
  const record = (row) => seenKey(agentId, row.id);
  const line = (row) => heldLine(record(row), row.line);
  const held = (row) =>
    !row.binding &&
    (handed.has(line(row)) || holdsRecord(state, record(row), now, ttlMs) || holdsRecord(state, line(row), now, ttlMs));
  const blocks = answers.map((answer) => {
    const block = withoutHeld(answer, held);
    for (const row of block.rows) if (!row.binding) handed.add(line(row));
    return block.rendered;
  });
  return { blocks, records: [...handed] };
}

function isFile(abs) {
  try {
    return fs.statSync(abs).isFile();
  } catch {
    return false;
  }
}

/** `abs` as the file system names it, a symlink to a file under its own name:
 *  in a checkout it is a path of its own, as pathUnder reads it, and its
 *  target is another file. */
function diskPath(abs) {
  let link = false;
  try {
    link = fs.lstatSync(abs).isSymbolicLink();
  } catch {
    // A path that does not exist yet (a Write's new file) is no link.
  }
  return link ? path.join(realPath(path.dirname(abs)), path.basename(abs)) : realPath(abs);
}

/** Renew the checkout's repository entry when it has lapsed, where the mode
 *  runs the code index it comes from. Under Claude Code only a shell read,
 *  search or issue search the code hook judges looks the checkout up before a
 *  shell command, so a session that works through other shell commands lets
 *  the shared entry lapse, and with it the team namespace of this request. The lookup has READ_LOOKUP_TIMEOUT_MS for its first request and
 *  what is left of it, half a second at least, for its second, ahead of the
 *  request's own bound: a read whose lookup and request together pass
 *  READ_EXIT_MS leaves its file unseen, and the next read asks with the
 *  renewed entry. */
async function renewRepoEntry(root) {
  if (!CODE || !root || readCache(root)) return;
  await resolveIndexedRepo(root, { consumer: "claude-code-file-context", timeoutMs: READ_LOOKUP_TIMEOUT_MS });
}

/** The documents fields of the session's `memory.for_file` requests: none,
 *  and no state read, while documents are off. */
const documentsAsked = (sessionId) => (DOCS.on ? documentsRequest(DOCS, readDocState(sessionId)) : {});

/** The documents-off block of the first of `answered` that brings one. */
const offIn = (answered) => answered.find((f) => f.answer.repositoryDocuments)?.answer.repositoryDocuments;

/** `state` with the anchored symbols of each of `answered` kept. */
const withAnswered = (state, answered, now) =>
  answered.reduce((s, f) => withAnchored(s, f.abs, f.rel, f.answer, now), state);

/** Where the indexed lines of the edit's kept files are on disk, and what the
 *  edit changes in each: {abs, edited, map} for each target whose edit may
 *  print a line (editMayPrint), in the call's order. */
function editedFiles(root, { targets, toolName, toolInput }, state, opts) {
  return Promise.all(
    targets
      .filter((t) => editMayPrint(t.abs, state, opts))
      .map(async (t) => {
        const edited = editedText(toolName, toolInput, t.paths, () => editedFileText(t.abs));
        const map = edited.ranges.length ? await lineMap(root, state.files[t.abs]) : null;
        return { abs: t.abs, edited, map };
      }),
  );
}

/** What git says that documentsPart needs, asked first: the part then reads,
 *  changes and writes the doc-context state with no wait in between (another
 *  hook of the session may write it while git answers), and a read checks
 *  after this that the launcher still waits. {files, markdown, answered,
 *  bases}: editedFiles' answer for `edit` ({targets, toolName, toolInput}),
 *  with the anchored symbols of `answered` kept; when an answer brings a
 *  documents-off notice still to be shown on this machine, whether the
 *  checkout at `root` tracks Markdown its client does not load, asked once per
 *  checkout and session (a git that does not answer, as in a timeout in a large
 *  checkout, counts as no such Markdown: no notice and no second wait), else
 *  undefined; and `answered` with each section of the checkout's repository
 *  compared with the checkout's copy when `own` (withCheckout, no git call
 *  started past `deadline`, epoch ms), with the merge bases git read. */
async function documentsProbe(payload, root, answered, ttlMs, { own = false, deadline = 0, edit = null } = {}) {
  const off = offIn(answered);
  const compares = Boolean(own && root && answered.length);
  if (!DOCS.on || (!edit && !off && !compares)) return { files: [], answered, bases: {} };
  const state = readDocState(payload.session_id);
  const asksMarkdown = root && off && state.markdown?.[root] === undefined && documentsOffDue(off);
  const now = Date.now();
  const opts = { agentId: payload.agent_id, now, ttlMs, settings: DOCS };
  // Past the session's budget rows print their short lines, which say nothing of the checkout.
  const checks = compares && !sessionSpent(state, DOCS);
  const [checked, files, markdown] = await Promise.all([
    checks
      ? withCheckout(answered, { root, state, deadline, agentId: opts.agentId, now, ttlMs })
      : { files: answered, bases: {} },
    edit ? editedFiles(root, edit, withAnswered(state, answered, now), opts) : [],
    asksMarkdown ? markdownBeyondHost(root, hookClient()).then(Boolean) : undefined,
  ]);
  return { files, markdown, answered: checked.files, bases: checked.bases };
}

/** Whether the request named the checkout's own repository (its first `repo:`
 *  tag is the scope's): only then are its repository documents files of this
 *  checkout, which the checkout comparison reads. */
const ownRepository = (scope, repoIds) => Boolean(scope.repo?.id) && repoIds[0] === scope.repo.id;

/** What the documents add to the hook's answer, printed from and kept in the
 *  session's doc-context state, which is read and written here with no wait
 *  between: the documents part of each answered file (`answered`: {abs, rel,
 *  answer}, shown once within `ttlMs`, its rows compared by documentsProbe),
 *  the edit lines of `probe.files` (documentsProbe's answer), then the
 *  documents-off notice; the merge bases the probe read are kept. {documents,
 *  edits, notice, systemMessage}; nothing while documents are off. A state
 *  that nothing changed is not written. */
function documentsPart(payload, root, answered, ttlMs, probe) {
  if (!DOCS.on) return NO_DOCUMENTS;
  const opts = { agentId: payload.agent_id, now: Date.now(), ttlMs, settings: DOCS };
  const before = readDocState(payload.session_id);
  let state = withBases(before, probe.bases);
  const documents = answered.map(({ abs, rel, answer }) => {
    const block = documentsBlock(answer, state, { ...opts, fileAbs: abs });
    state = withAnchored(withPrinted(state, block, opts.now), abs, rel, answer, opts.now);
    return block.text;
  });
  const edits = editLines(probe.files, state, opts);
  state = withPrinted(state, edits, opts.now);
  if (probe.markdown !== undefined) state = { ...state, markdown: { ...state.markdown, [root]: probe.markdown } };
  const off = offIn(answered);
  const notice = off && state.markdown?.[root] ? documentsOffNotice(off, hookClient()) : null;
  if (state !== before) writeDocState(payload.session_id, state);
  return { documents, edits: edits.text, notice: notice?.notice || [], systemMessage: notice?.systemMessage || "" };
}

/** The hook's answer for `event`, or undefined when it adds nothing: one block
 *  per file with memory or documents (`files`: {rel, rendered, teamNamespace}
 *  each, `docs.documents` in the same order), the edit lines and the notice. */
function answerOf(event, files, teamNamespace, docs) {
  const blocks = files
    .map((f, i) => ({ rel: f.rel, rendered: f.rendered, documents: docs.documents[i] || "", teamNamespace }))
    .filter((f) => f.rendered || f.documents);
  if (!blocks.length && !docs.edits && !docs.notice.length && !docs.systemMessage) return undefined;
  return contextPayload(event, blocks, docs);
}

/** Whether an answer prints memory or documents for its file. Such an answer
 *  counts for the session even when its request may have lacked a repository
 *  id (repoLookupUnanswered); one that brings only the documents-off notice,
 *  which prints once per machine, does not. */
const printsAny = (answer) => Boolean(answer.rendered || answer.documentsRendered);

/** After a read: the block of each file of the checkout the call read that
 *  this agent context has not been shown, as the hook's answer, without the
 *  records the context holds. A call that read only seen files costs no git
 *  call and no request. `wait` is the launcher's signal, aborted once it no
 *  longer waits for the answer. */
async function afterRead(payload, token, wait) {
  const started = Date.now();
  scheduleExit(0, READ_EXIT_MS);
  const cwd = payload.cwd || process.cwd();
  const sessionId = payload.session_id;
  const key = (abs) => seenKey(payload.agent_id, abs);
  const state = readSessionState(STATE, sessionId);
  const now = Date.now();
  // A directory or a missing path has no memory to look up.
  const fresh = [...new Set(readPaths(payload.tool_name, payload.tool_input, cwd).filter(isFile).map(diskPath))].filter(
    (abs) => decideInject(state, key(abs), now, Infinity).inject,
  );
  const left = Math.min(READ_FILES_PER_CALL, readLookupsLeft(state));
  const root = fresh.length && left ? gitToplevel(cwd) : "";
  if (!root) return;
  // Nor has a file outside the checkout.
  const inCheckout = fresh
    .map((abs) => ({ abs, rel: pathUnder(root, abs) }))
    .filter((f) => f.rel)
    .slice(0, left);
  const taken = new Set(
    takeLookups(
      sessionId,
      inCheckout.map((f) => key(f.abs)),
      Infinity,
    ),
  );
  const unseen = inCheckout.filter((f) => taken.has(key(f.abs)));
  if (!unseen.length) return;
  const release = releaseOnce(
    sessionId,
    unseen.map((f) => key(f.abs)),
    wait,
  );

  try {
    const scope = resolveScope(cwd);
    await renewRepoEntry(root);
    // An empty answer is also an answer for this session, unless the request
    // may have lacked a repository id (repoLookupUnanswered). Read where the
    // request's ids are: another hook's repository lookup can be answered while
    // this request waits, and the entry it writes says nothing about this request.
    const emptyCounts = !repoLookupUnanswered(root);
    const entry = readCache(root);
    const repoIds = checkoutRepoIds(scope, cwd);
    const documents = documentsAsked(sessionId);
    const bound = {
      token,
      serverUrl: resolveServerUrl(),
      timeoutMs: READ_LOOKUP_TIMEOUT_MS,
      headers: runLabelHeaders(sessionId),
    };
    const answers = await Promise.all(
      unseen.map(({ rel }) =>
        lookupFileContext({ scope, rel, tokenBudget: TOKENS, entry, repoIds, documents, post: postBounded, bound }),
      ),
    );
    // An unanswered file stays unseen: its next read, or its edit, asks again.
    // So does one whose answer does not count, which may still bring the notice.
    const counts = (f) => printsAny(f.answer) || emptyCounts;
    const replied = unseen
      .map((f, i) => ({ ...f, answer: answers[i] }))
      .filter((f) => f.answer && (counts(f) || f.answer.repositoryDocuments));
    const probe = await documentsProbe(payload, root, replied, Infinity, {
      own: ownRepository(scope, repoIds),
      deadline: started + READ_EXIT_MS - CHECKOUT_MARGIN_MS,
    });
    // A file of an answer the launcher no longer waits for stays unseen too: the
    // session is not shown it. Nothing waits after this check, so what is
    // marked shown below is what the answer shows.
    const answered = wait?.aborted ? [] : probe.answered;
    const { blocks, records } = unheld(
      sessionId,
      payload.agent_id,
      answered.map((f) => f.answer),
      Infinity,
    );
    remember(
      sessionId,
      answered.filter(counts).map((f) => key(f.abs)),
      { reads: unseen.length, unanswered: answers.filter((a) => a === null).length, records },
    );
    const docs = documentsPart(payload, root, answered, Infinity, probe);
    const files = answered.map(({ rel }, i) => ({ rel, rendered: blocks[i] }));
    return answerOf("PostToolUse", files, teamRulesNamespace(entry, scope), docs);
  } finally {
    release();
  }
}

/** The lookups of an edit's files this hook took (`lookups`: {path, abs}
 *  each) in `checkout` (hookCheckout), asked side by side with the hooks'
 *  bound: {answered, teamNamespace, own}, `answered` being {abs, rel, answer,
 *  rendered} for each file the server answered, `rendered` its memory part
 *  without what the agent context holds, and `own` whether the request named
 *  the checkout's own repository. An unanswered file holds off its next edit
 *  lookup (`unansweredKey`). */
async function editLookups(payload, token, checkout, lookups, { key, unansweredKey }) {
  if (!lookups.length) return { answered: [], teamNamespace: "", own: false };
  const cwd = payload.cwd || process.cwd();
  const sessionId = payload.session_id;
  const root = checkout.root();
  const scope = checkout.scope();
  await renewRepoEntry(root);
  // Read where the request's ids are, not after the answer (as in afterRead).
  const emptyCounts = !repoLookupUnanswered(root);
  // The checkout's cached repo entry names the repository's primary code
  // namespace; its team file rules ride the same one request.
  const entry = root ? readCache(root) : null;
  const repoIds = checkoutRepoIds(scope, cwd);
  const ask = {
    scope,
    tokenBudget: TOKENS,
    entry,
    repoIds,
    documents: documentsAsked(sessionId),
    post: postBounded,
    bound: { token, serverUrl: resolveServerUrl(), headers: runLabelHeaders(sessionId) },
  };
  const asked = await Promise.all(
    lookups.map(async (t) => {
      const rel = relativeForLookup(root, t.path, cwd);
      // A file outside the checkout is asked by its bare name, which the
      // documents read as the repository root's file: it asks for memory only.
      const documents = pathUnder(root, t.abs) ? ask.documents : {};
      return { ...t, rel, answer: await lookupFileContext({ ...ask, rel, documents }) };
    }),
  );
  const answered = asked.filter((f) => f.answer);
  const { blocks, records } = unheld(
    sessionId,
    payload.agent_id,
    answered.map((f) => f.answer),
    TTL_MS,
  );
  // An empty answer is also an answer for this session, unless the request
  // may have lacked a repository id: the file's next edit or read asks again.
  const counted = answered.filter((f) => printsAny(f.answer) || emptyCounts).map(key);
  remember(sessionId, [...counted, ...asked.filter((f) => !f.answer).map(unansweredKey)], { records });
  return {
    answered: answered.map((f, i) => ({ ...f, rendered: blocks[i] })),
    teamNamespace: teamRulesNamespace(entry, scope),
    own: ownRepository(scope, repoIds),
  };
}

/** The first READ_FILES_PER_CALL files an edit tool call targets, each once by
 *  its path on disk, in the call's order: {path, paths, abs}, `paths` every
 *  spelling the call names it by (an apply_patch may name one file in two)
 *  and `path` the first. */
function editTargets(toolName, toolInput, cwd) {
  const byDisk = new Map();
  for (const p of targetPaths(toolName, toolInput)) {
    const abs = diskPath(path.resolve(cwd, p));
    const target = byDisk.get(abs);
    if (target) target.paths.push(p);
    else if (byDisk.size < READ_FILES_PER_CALL) byDisk.set(abs, { path: p, paths: [p], abs });
  }
  return [...byDisk.values()];
}

/** Before an edit: the block of each target file, without the lines and whole
 *  records this agent context was handed within the TTL, unless the context
 *  was shown the file within it; then the edit lines of every target, shown or
 *  not. An edit of seen files none of which may print an edit line
 *  (editMayPrint) costs no git call. `checkout`: the session's (hookCheckout). */
async function memoryBeforeEdit(payload, token, checkout) {
  const cwd = payload.cwd || process.cwd();
  const targets = editTargets(payload.tool_name, payload.tool_input, cwd);
  if (!targets.length) return;
  const sessionId = payload.session_id;
  const key = (t) => seenKey(payload.agent_id, t.abs);
  // An edit lookup the server did not answer is kept under its own key: it
  // holds off the file's next edit lookup, and the file stays unseen for a read.
  const unansweredKey = (t) => `unanswered-edit\n${key(t)}`;
  const state = readSessionState(STATE, sessionId);
  const now = Date.now();
  const due = targets.filter(
    (t) => decideInject(state, key(t), now, TTL_MS).inject && decideInject(state, unansweredKey(t), now, TTL_MS).inject,
  );
  const docState = DOCS.on ? readDocState(sessionId) : {};
  const mayPrint = (t) =>
    editMayPrint(t.abs, docState, { agentId: payload.agent_id, now, ttlMs: TTL_MS, settings: DOCS });
  if (!due.length && !targets.some(mayPrint)) return;
  const taken = new Set(takeLookups(sessionId, due.map(key), TTL_MS));
  const release = releaseOnce(sessionId, [...taken]);

  try {
    const root = checkout.root();
    const lookups = due.filter((t) => taken.has(key(t)));
    const { answered, teamNamespace, own } = await editLookups(payload, token, checkout, lookups, {
      key,
      unansweredKey,
    });
    const edit = { targets, toolName: payload.tool_name, toolInput: payload.tool_input };
    const probe = await documentsProbe(payload, root, answered, TTL_MS, {
      own,
      deadline: Date.now() + CHECKOUT_EDIT_MS,
      edit,
    });
    const docs = documentsPart(payload, root, probe.answered, TTL_MS, probe);
    return answerOf("PreToolUse", answered, teamNamespace, docs);
  } finally {
    release();
  }
}

/** Before an edit: the warning of other active runs on the files the edit
 *  changes (`intent`, firstEditIntent) and the files' memory and documents
 *  (`recall`, memoryBeforeEdit), asked side by side, as one context with the
 *  warning first. The two and their requests' line share one lookup of the
 *  checkout's root and scope (hookCheckout), made by the first that needs
 *  it. */
async function beforeEdit(payload, token, { intent, recall }) {
  const checkout = hookCheckout(payload);
  const [warning, files] = await Promise.all([
    intent ? firstEditIntent(payload, { token, checkout }) : "",
    recall ? memoryBeforeEdit(payload, token, checkout) : undefined,
  ]);
  if (!warning) return files;
  const context = files?.hookSpecificOutput?.additionalContext;
  const additionalContext = context ? `${warning}\n${context}` : warning;
  return { ...files, hookSpecificOutput: { hookEventName: "PreToolUse", additionalContext } };
}

async function answer(wait) {
  const firstEdit = INTENT && EVENT === "PreToolUse";
  if (!ENABLED && !firstEdit) return undefined;
  const token = resolveToken();
  if (!token) return undefined;
  const payload = await readStdinJson();
  // Off the record: nothing. A tool call of a `loom: no-recall` prompt: no
  // lookup, while the run still records what it edits.
  const view = offView(payload);
  if (view.off) return undefined;
  const recall = ENABLED && (EVENT === "PreCompact" || !noRecallNow(payload, view, EVENT));
  if (EVENT === "PostToolUse") return recall ? afterRead(payload, token, wait) : undefined;
  if (EVENT !== "PreCompact") return beforeEdit(payload, token, { intent: firstEdit, recall });
  // The blocks and the prompt's records go with the compacted context: every
  // file is unseen again and no record is held, nor any section or edit line,
  // and the files' anchored symbols go too. The session's counts stay.
  const { held, ...state } = readSessionState(STATE, payload.session_id);
  if (held || Object.keys(state.seen || {}).length)
    writeSessionState(STATE, payload.session_id, { ...state, seen: {} });
  const docState = readDocState(payload.session_id);
  if (Object.keys(docState).length) writeDocState(payload.session_id, afterCompaction(docState));
  return undefined;
}

async function main(wait) {
  try {
    return await answer(wait);
  } finally {
    scheduleExit(0);
  }
}

runHookMain(main);
