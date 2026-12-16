#!/usr/bin/env node
// Detached flusher of the code hook's events: posts the spool claims a job
// names to code.hook_events (lib/code-events.mjs holds the spool and the
// policy) and removes the job file. The code hook, the capture hook and the
// session-start hook start it, never the host, so the host waits on none of
// its requests. Each starts it only while the code plane runs, and it posts
// nothing otherwise: the claims wait for a later sweep. It runs in the
// environment of the hook that started it, so it resolves that hook's server.
//
// Usage: node loom-code-events-flush.mjs <job-file.json>

import { postClaims } from "../lib/code-events.mjs";
import { planeEnabled, runHookMain, scheduleExit } from "../lib/loom-client.mjs";
import { readPrivateFile, removeFile } from "../lib/tmp-state.mjs";

// Each post is bounded at 10 s; a flusher still running past this exits, and
// the claims it had not settled are taken over by a later sweep.
const FLUSH_DEADLINE_MS = 120_000;

async function main() {
  const jobPath = process.argv[2];
  if (!jobPath) return;
  scheduleExit(0, FLUSH_DEADLINE_MS);
  let job = null;
  try {
    job = JSON.parse(readPrivateFile(jobPath));
  } catch {
    /* unreadable or garbage: nothing to post */
  }
  if (planeEnabled("code") && job?.v === 1 && Array.isArray(job.claims)) await postClaims(job.claims.map(String));
  removeFile(jobPath);
}

runHookMain(main);
