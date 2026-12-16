// The tracker shunt: a GitHub issue search (`gh issue list --search`, `gh
// search issues`) from an indexed checkout is answered by the tracker record
// first. Asked "is this already reported?", a model otherwise spends several
// searches (often empty: GitHub's search wants the exact phrase) while
// tracker.duplicate_check has the calibrated answer in about a second.
//
// It asks tracker.duplicate_check, which is no code op, and names `loom_op`,
// which the listing of code tools alone leaves out: it runs in a session with
// both planes only, and LOOM_TRACKER_SHUNT=off turns it off. Its refusals are
// not code reads or searches: it records no hook event.

import crypto from "node:crypto";
import { capBudgetSpent, spendCapBudget } from "./code-shunt.mjs";
import {
  ALLOW,
  SHUNT_CONSUMER,
  indexedCheckout,
  readCapCounts,
  sessionKey,
  shuntOn,
  timeLeft,
  writeCapCounts,
} from "./code-policy.mjs";
import { envSwitch, planeEnabled, postBounded, redactSecrets } from "./loom-client.mjs";
import { recalledDataBlock } from "./prompt-recall.mjs";
import { repoLookupOutcome } from "./repo-scope.mjs";

/** How many times one search query is denied per session before it passes:
 *  the model saw the QA answer once; a repeat is a deliberate GitHub search. */
export const TRACKER_SEARCH_DENIALS_PER_QUERY = 1;

const TRACKER_SEARCH_TIMEOUT_MS = Math.max(500, Number(process.env.LOOM_TRACKER_SHUNT_TIMEOUT_MS || 3000) || 3000);

/** Whether a GitHub issue search is judged here: the code hook runs, the
 *  memory plane runs, and LOOM_TRACKER_SHUNT is not off. */
function trackerShuntOn() {
  return shuntOn() && planeEnabled("memory") && envSwitch("LOOM_TRACKER_SHUNT", true);
}

/**
 * The verdict on a shell call whose command is one GitHub issue search
 * (`search`, from ghIssueSearchInCommand): one bounded tracker.duplicate_check
 * on this checkout's namespace (the server binds it to the tracker namespace
 * it may read). Denied once per query with the verdict and the closest items;
 * the same command passes on the next try, and anything the record cannot
 * answer (unbound, unauthorized, timeout) passes at once. null when the
 * tracker shunt does not apply (off, the hook off for the repository by `git
 * config loom.codeShunt`, outside an indexed checkout, no namespace): the code
 * rules judge the command then. `ctx.deadline` bounds every request.
 */
export async function judgeTracker(call, search, ctx) {
  if (!trackerShuntOn()) return null;
  const repo = await indexedCheckout(call, ctx.deadline);
  if (!repo || repo.off || !repo.namespace) return null;
  const sessionId = sessionKey(call);
  const key = `qa:${crypto.createHash("sha1").update(String(search.query)).digest("hex").slice(0, 16)}`;
  const counts = readCapCounts(sessionId);
  if (capBudgetSpent(counts, key, TRACKER_SEARCH_DENIALS_PER_QUERY)) return ALLOW;
  try {
    // `gh … --repo ClickHouse/ClickHouse` from a loom checkout asks
    // ClickHouse's tracker; the check and the hint name the namespace of the
    // repository the command names. One it cannot read or that is not
    // indexed is not this record's question: gh runs.
    let target = repo;
    const other = otherSearchRepo(search, repo.repo);
    if (other) {
      const reposMs = timeLeft(ctx.deadline, TRACKER_SEARCH_TIMEOUT_MS);
      const repos =
        reposMs && (await postBounded("code.repos", { consumer: SHUNT_CONSUMER, repo: other }, { timeoutMs: reposMs }));
      // `gh` names a GitHub repository: an index of the same owner and name on another host is not it.
      const hit = repos && repoLookupOutcome(repos, other, "", `github.com/${other}`).hit;
      target = hit ? { ...repo, org: hit.org, namespace: hit.namespace } : null;
    }
    const checkMs = target ? timeLeft(ctx.deadline, TRACKER_SEARCH_TIMEOUT_MS) : 0;
    const res =
      checkMs &&
      (await postBounded(
        "tracker.duplicate_check",
        {
          org: target.org || "",
          namespace: target.namespace,
          title: redactSecrets(search.query),
          frames: search.frames || [],
          top_k: 5,
        },
        { timeoutMs: checkMs },
      ));
    const answer = res ? trackerAnswerText(res, { query: search.query, namespace: target.namespace }) : "";
    // A denial is given only when its spend was written (readCapCounts).
    if (answer && writeCapCounts(sessionId, spendCapBudget(counts, key))) {
      return {
        action: "deny",
        text: denyGhSearchWithAnswer({ namespace: target.namespace }, answer),
        events: [],
        scope: { org: repo.org || "", namespace: repo.namespace },
      };
    }
  } catch {
    /* the search runs */
  }
  // A search the record could not answer runs.
  return ALLOW;
}

/** The repository a gh search asks about when it is not the checkout's own:
 *  its slug, else "" (no `--repo`, or the checkout's repository). */
export function otherSearchRepo(search, checkoutRepo) {
  const named = String((search && search.repo) || "").toLowerCase();
  return named && named !== String(checkoutRepo || "").toLowerCase() ? named : "";
}

/** One line per tracker item: `#123 title (state, 0.71)`; items are the
 *  duplicate-check output's `items[]` (number, title, state, score, url) or
 *  its `nearest[]` (the same, with `confidence` in place of `score`).
 *  Up to `max` lines. */
function trackerItemLines(items, max = 5) {
  const out = [];
  for (const it of (Array.isArray(items) ? items : []).slice(0, max)) {
    if (!it || typeof it !== "object") continue;
    const n = it.number;
    const title = String(it.title || "").trim();
    if (!n && !title) continue;
    const state = it.state ? String(it.state) : "";
    const score = Number(it.score ?? it.confidence);
    const tail = [state, Number.isFinite(score) ? score.toFixed(2) : ""].filter(Boolean).join(", ");
    // A check spans every tracker record the caller may read, so
    // an item names its record — #35677 of the public repo is not #35677 of
    // the private one.
    const ns = it.namespace ? `[${it.namespace}] ` : "";
    out.push(`- ${ns}#${n ?? "?"} ${title}${tail ? ` (${tail})` : ""}${it.url ? ` ${it.url}` : ""}`);
  }
  return out;
}

/** Item lines as recalled data: anyone who can file an issue writes its title. */
function fencedItems(lines) {
  return lines.length ? [recalledDataBlock(lines.join("\n"))] : [];
}

/** The tracker record's answer to an issue search, or "" when the record could
 *  not answer (tracker_unavailable, an error shape, no verdict): then gh runs.
 *  The heads are the plugin's; the item lines go inside recalled-data blocks. */
export function trackerAnswerText(result, { query = "", namespace = "" } = {}) {
  if (!result || typeof result !== "object" || result.tracker_unavailable || !result.verdict) return "";
  const verdict = String(result.verdict);
  const items = Array.isArray(result.items) ? result.items : [];
  const lines = trackerItemLines(items);
  const read = Array.isArray(result.namespaces) && result.namespaces.length > 1 ? result.namespaces.join(" + ") : "";
  const where = read ? ` (${read})` : namespace ? ` of ${namespace}` : "";
  const q = JSON.stringify(String(query));
  let head;
  // The nearest on-topic issues under the related line —
  // for the reader to check by eye, never presented as matches.
  const nearest = trackerItemLines(Array.isArray(result.nearest) ? result.nearest : []);
  const nearestHead = "nearest reported issues, below the related line (NOT duplicates — check by eye):";
  if (verdict === "duplicate_of" || verdict === "duplicate") {
    head = `tracker record${where}: ${q} IS already reported — ${lines.length ? `the same defect (${lines.length}):` : "a duplicate exists."}`;
  } else if (lines.length) {
    head = `tracker record${where}: ${q} has no likely duplicate (verdict ${verdict}); the closest reported items (${lines.length}):`;
  } else if (nearest.length) {
    return [
      `tracker record${where}: ${q} has no likely duplicate (verdict ${verdict}, ${result.epistemic || "calibrated"}); ${nearestHead}`,
      ...fencedItems(nearest),
    ].join("\n");
  } else {
    head = `tracker record${where}: ${q} has no likely duplicate in the tracker index (verdict ${verdict}, ${result.epistemic || "calibrated"}${result.undecided ? ", undecided" : ""}).`;
  }
  return [head, ...fencedItems(lines), ...(nearest.length ? [nearestHead, ...fencedItems(nearest)] : [])].join("\n");
}

/** The gh-search denial when the tracker record answered: the answer, then the
 *  calibrated follow-up, then the way to GitHub for a deliberate search. The
 *  follow-up is a `loom_op` call: a plugin's listing carries no tracker tool. */
export function denyGhSearchWithAnswer(ctx, answer) {
  const scope = ctx && ctx.namespace ? `, "namespace": ${JSON.stringify(String(ctx.namespace))}` : "";
  return (
    `loom-code-shunt: this GitHub search is answered by Loom's tracker record — the issues and PRs of this ` +
    `repository, searched by meaning, stack frames and words, not by exact phrase.\n${answer}\n` +
    `For the calibrated verdict on a draft report call loom_op with {"op": "tracker.duplicate_check", ` +
    `"arguments": {"title": …, "body": …, "frames": […]${scope}}}; the op tracker.similar ranks more ` +
    `candidates. Re-run this exact gh command to search GitHub anyway ` +
    `(it passes on the next try), or set LOOM_TRACKER_SHUNT=off.`
  );
}
