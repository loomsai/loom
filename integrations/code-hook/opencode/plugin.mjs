// loom-code-hook — the code hook as an OpenCode server plugin. OpenCode loads
// it in its own process, and before each tool call its `execute.before` hook
// hands the call to lib/adapters/opencode.mjs and lib/code-policy.mjs, as the
// entry (hooks/loom-code-shunt.mjs) does for every other client. A refusal is
// the error it throws, which OpenCode gives the model as the call's result,
// its text written with what is not drawn as its escape (lib/host-text.mjs);
// anything else, a failure or a hang included, lets the call run.
//
// As in the entry, a call of a session off the record is neither judged nor
// recorded (offView, lib/session-switches.mjs).
//
// In the host's process the hook never exits the process and never starts
// its binary (process.execPath is OpenCode, not Node): an agent's token is
// renewed in this process (markHostProcess), and the spool posts in this
// process (startInlineFlush). Calls are judged one at a time, each once the
// judge before it has finished, because lib/loom-client.mjs keeps the call a
// judge's requests belong to in module state. No call waits past the entry's
// deadline, HOOK_DEADLINE_MS: one the policy has not judged by then runs, and
// one whose turn comes after the policy's own deadline, JUDGE_MARGIN_MS
// earlier, is not judged. An answer the policy has only after its deadline is
// recorded as none in time, since the call may have run. Git calls are
// synchronous and hold OpenCode's event loop while they run.

import { READ_CAPS, SHELL_PREFIX, mcpTool, parse, reply } from "../lib/adapters/opencode.mjs";
import { HOOK_DEADLINE_MS } from "../lib/code-contract.mjs";
import { parseBashBulkSegments } from "../lib/shell-command.mjs";

// The policy's deadline comes this much earlier, so that an answer it gives
// by then reaches the call before the call stops waiting.
const JUDGE_MARGIN_MS = 150;

// The judge of the call before this one, settled once it has finished.
let previous = Promise.resolve();

/** `promise`'s value, or null when it fails or has not settled by `deadline`
 *  (epoch ms). */
function byDeadline(promise, deadline) {
  let timer;
  const late = new Promise((resolve) => {
    timer = setTimeout(resolve, Math.max(0, deadline - Date.now()), null);
    timer.unref();
  });
  return Promise.race([promise, late])
    .catch(() => null)
    .finally(() => clearTimeout(timer));
}

export default {
  id: "loom-code-hook",
  async setup(ctx) {
    let policy;
    let offView;
    let hostText;
    try {
      [policy, { offView }, { hostText }] = await Promise.all([
        import("../lib/code-policy.mjs"),
        import("../lib/session-switches.mjs"),
        import("../lib/host-text.mjs"),
      ]);
    } catch {
      return; // no policy or no writer of its refusal, no hook: every call runs
    }
    policy.markHostProcess();
    const dispose = policy.startInlineFlush();
    const directory = ctx.location?.directory;
    await ctx.tool.hook("execute.before", async (event) => {
      const call = parse({ event, directory });
      if (!call) return;
      const segments = call.kind === "shell" ? parseBashBulkSegments(call.shell.command) : [];
      // A command that reads and searches nothing is not judged: OpenCode's
      // own reads and greps renew the repository entry.
      if (call.kind === "shell" && !segments.length) return;
      if (offView(call).off) return;
      const deadline = Date.now() + HOOK_DEADLINE_MS;
      const judgeCtx = {
        deadline: deadline - JUDGE_MARGIN_MS,
        segments,
        mcpTool,
        readCaps: READ_CAPS,
        shellPrefix: SHELL_PREFIX,
      };
      const judged = previous.then(() => (Date.now() < judgeCtx.deadline ? policy.judge(call, judgeCtx) : null));
      previous = judged.catch(() => {});
      const out = reply((await byDeadline(judged, deadline)) ?? policy.ALLOW);
      if (out.throw) throw new Error(hostText(out.throw));
    });
    return dispose;
  },
};
