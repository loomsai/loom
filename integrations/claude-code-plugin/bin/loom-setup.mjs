#!/usr/bin/env node
// Sets Loom up in the repository it is run from: writes the instruction block
// into CLAUDE.md (AGENTS.md under Codex, where CLAUDE.md imports it, and
// where the repository has AGENTS.md and no CLAUDE.md with text), between
// markers, creating the file when there is none. A second run changes
// nothing; a run after the block's wording changed replaces the block in
// place; nothing outside the markers is touched, but for two cases beside an
// AGENTS.md. A CLAUDE.md that holds only the block is deleted and the block
// goes into the AGENTS.md: Claude Code reads AGENTS.md only where it finds no
// CLAUDE.md. Where a CLAUDE.local.md, or a CLAUDE.md of the person's own in
// a folder above the checkout, keeps that AGENTS.md unread, the root's
// CLAUDE.md gets the line that imports it, which every machine reads.
//
//   node loom-setup.mjs            write or update the block, or remove it
//                                  where prompts get pointers
//   node loom-setup.mjs --remove   take the block out again
//
// The block names a code tool, so nothing is written for an install in
// memory mode (the mode the installed MCP endpoint selects, as the last
// session saved it, else LOOM_MODE) or in a checkout a session found
// unindexed. Nor is one written where prompts get the index's pointers (the
// `prompt_pack` option as the last session saved it, else LOOM_PROMPT_PACK):
// under `on`, and under `auto` where the hooks' last lookup found the
// checkout's own repository in an index of their server; under neither
// while that lookup's index is being built or after it stopped on an error,
// where the block is written. The pointers of a
// search answer say of themselves what the block would. A run there takes
// out the block the file holds, as `--remove` does, and then the block of
// the AGENTS.md Claude Code reads once a CLAUDE.md that held only the block
// is gone. A run after the option or the index changed writes the block or
// removes it. The `prompt_context` option changes neither. The only request
// is an agent token's exchange, at the hooks' server, where the saved one
// expired.
import {
  applyInstructions,
  noBlockReason,
  promptsGetPointers,
  setupPointers,
  unreadCause,
} from "../lib/agent-instructions.mjs";
import { gitToplevel } from "../lib/loom-client.mjs";
import { EndpointError } from "../lib/mcp-endpoint.mjs";
import { entryIsFixed, hooksServerUrl, installMode, installPointers, useHooksServer } from "../lib/plugin-options.mjs";
import { lastLookup } from "../lib/repo-scope.mjs";

const SAID = {
  written: "wrote the Loom block to",
  updated: "updated the Loom block in",
  unchanged: "the Loom block is already current in",
  moved:
    "deleted the CLAUDE.md that held only the Loom block, which kept Claude Code from reading " +
    "the repository's own instructions; the block is in",
  removed: "removed the Loom block from",
  absent: "no Loom block in",
};

/** What a run that added the import line says: the file that holds the line,
 *  why the block's file went unread (`unreadCause`), the CLAUDE.md it deleted
 *  when that is another file, and the block's file. */
const imported = (done) => {
  const { file, importer, line, deleted } = done;
  return (
    `${importer} now holds the line \`${line}\`: Claude Code does not read ${file} by itself ` +
    `while ${unreadCause(done)}` +
    `${deleted ? `; deleted ${deleted}, which held only the Loom block` : ""}; the block is in ${file}`
  );
};

/** What a run did, for its line: a removal that left the file empty deleted it. */
const lineFor = (done) => {
  if (done.action === "imported") return imported(done);
  if (done.deleted) return `deleted ${done.deleted}, which held only the Loom block`;
  return `${SAID[done.action]} ${done.file}`;
};

const args = process.argv.slice(2);
const remove = args.includes("--remove");
const root = gitToplevel(process.cwd()) || process.cwd();
// The token, its exchange and the lookup's cache key are the hooks' own, on
// their server. A saved invalid endpoint reads as mode null below.
try {
  useHooksServer();
} catch (error) {
  if (!(error instanceof EndpointError)) throw error;
}
const mode = installMode();
// The lookup the hooks cached: the one their server answered. An invalid
// endpoint (mode null) names no server.
const asked = mode === null ? {} : { serverUrl: hooksServerUrl() };
const reason = remove ? "" : noBlockReason(root, mode, asked);
if (args.some((a) => a !== "--remove")) {
  process.stderr.write("usage: loom-setup.mjs [--remove]\n");
  process.exitCode = 2;
} else if (reason) {
  process.stdout.write(`loom: ${reason}: nothing written\n`);
} else {
  try {
    const setting = setupPointers(process.env, installPointers());
    const lookup = remove ? null : lastLookup(root, undefined, asked);
    const pointers = !remove && promptsGetPointers(setting, lookup);
    const apply = () =>
      applyInstructions(root, { client: entryIsFixed() ? "codex" : "claude-code", remove: remove || pointers });
    // What setup read, not what a prompt gets: under `on` the choice depends
    // on the lookup only for an index that is not ready (one that found the
    // checkout in no index ended the run above), and `prompt_context` is not
    // read.
    const why = pointers
      ? `\`prompt_pack\` is \`${setting}\`` +
        (setting === "auto" ? " and Loom indexes this checkout's own repository" : "") +
        ", so setup writes no block: "
      : "";
    const report = (done) => process.stdout.write(`loom: ${why}${lineFor(done)}\n`);
    let done = apply();
    report(done);
    // A removal that deleted a CLAUDE.md leaves Claude Code reading the
    // AGENTS.md beside it: where that file holds a block too, it goes as well.
    while (pointers && done.action === "removed") {
      done = apply();
      if (done.action === "removed") report(done);
    }
    // The person's own text on the repository's Markdown files, from the
    // lookup the hooks cached: setup asks the server nothing.
    if (lookup?.documentsNotice) process.stdout.write(`loom: ${lookup.documentsNotice}\n`);
  } catch (e) {
    process.stderr.write(`loom: could not change the instruction file: ${e.message}\n`);
    process.exitCode = 1;
  }
}
