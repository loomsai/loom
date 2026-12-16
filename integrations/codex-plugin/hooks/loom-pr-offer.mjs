#!/usr/bin/env node
// loom-pr-offer: PostToolUse on a shell command that ran `gh pr create` or `gh pr edit`.
//
// After a PR of the session's repository is opened or edited, this hook asks the server
// for the PR's Loom decisions block (decision.pr_block, with the PR's changed paths gh
// lists and the session's run when it holds the PR) and, once per change of the block's
// decisions, adds the offer to the tool result as additionalContext: the decisions, and
// the command that adds or updates the block at the end of the PR description
// (bin/loom-pr-decisions.mjs), with --apply on a private repository and as a dry run the
// user approves on a public repository or one whose visibility gh does not report. A
// `gh pr edit` of the PR whose head is the checkout's branch reports the PR on the
// session's run first (run.progress). lib/pr-offer.mjs has the rules.
//
// Five seconds at most, and silence on every error. Claude Code runs it in loom-record,
// only after a `gh pr create` or `gh pr edit`; Codex starts it after every shell command,
// and it returns at once for any other.
//
//   LOOM_PR_DECISIONS=off   no offers (or `pr_decisions` in ~/.loom/config.json, or the
//                           `pr_decisions` install option)

import { planeEnabled, readStdinJson, runHookMain, scheduleExit } from "../lib/loom-client.mjs";
import { offerFor } from "../lib/pr-offer.mjs";
import { reportContext } from "../lib/test-report.mjs";

// The run's PRs are the ledger's: offers come in every mode.
const ENABLED = planeEnabled("ledger");

async function main() {
  if (!ENABLED) return null;
  const payload = await readStdinJson();
  const { text } = await offerFor(process.argv[2] || "PostToolUse", payload);
  scheduleExit(0);
  return text ? reportContext(payload, text) : null;
}

runHookMain(main);
