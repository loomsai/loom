// Which coding agent is running the hook. No imports: the code hook's entry
// loads this before anything that could fail or hang.
//
// The Claude Code and Codex plugins ship these scripts byte for byte; each
// plugin's hooks.json names its client as the hook's third argument
// (`node loom-capture.mjs PostToolUse codex`). The name becomes the default
// agent, the run-id prefix, the `source:` tag and the consumer label, so the
// server can tell the two apart without either plugin carrying its own copy
// of the scripts. LOOM_CLIENT is the env-var form for
// hand-wired clients; an unnamed client is Claude Code. Only a hook names its
// client there, after its event: a script run from the agent's shell takes the
// user's arguments (`loom-brief.mjs get <key>`), never a client.
const _CLIENT_RE = /^[a-z][a-z0-9-]{1,31}$/;
const _HOOK_EVENT_RE = /^[A-Z][A-Za-z]+$/;

export function hookClient(argv = process.argv, env = process.env) {
  const fromArgv = _HOOK_EVENT_RE.test(String(argv[2] || ""))
    ? String(argv[3] || "")
        .trim()
        .toLowerCase()
    : "";
  if (_CLIENT_RE.test(fromArgv)) return fromArgv;
  const fromEnv = String(env.LOOM_CLIENT || "")
    .trim()
    .toLowerCase();
  if (_CLIENT_RE.test(fromEnv)) return fromEnv;
  return "claude-code";
}
