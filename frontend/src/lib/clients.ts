// The MCP-client list — the picker labels and the config-block formatter. The
// first-run wizard and the token dialog import from here;
// server/identity/app/token_clients.py builds the same setups, held together by
// clientSetups.fixture.json.

/** A token made in this visit is polled for its first call this long, every 15 s (the
 *  Tokens page and the first-run checklist), so a never-used token is not polled forever. */
export const FIRST_CALL_WAIT_MS = 10 * 60_000;
export const FIRST_CALL_POLL_MS = 15_000;

export type ClientId =
  | "claude-desktop"
  | "claude-code"
  | "codex"
  | "cursor"
  | "vscode"
  | "cline"
  | "windsurf"
  | "devin"
  | "zed"
  | "gemini"
  | "opencode";

interface MCPClient {
  id: ClientId;
  label: string;
}

export const CLIENTS: MCPClient[] = [
  { id: "claude-desktop", label: "Claude Desktop" },
  { id: "claude-code", label: "Claude Code" },
  { id: "codex", label: "Codex" },
  { id: "cursor", label: "Cursor" },
  { id: "vscode", label: "VS Code" },
  { id: "cline", label: "Cline" },
  { id: "windsurf", label: "Windsurf" },
  { id: "devin", label: "Devin" },
  { id: "zed", label: "Zed" },
  { id: "gemini", label: "Gemini CLI" },
  { id: "opencode", label: "OpenCode" },
];

/** True for a value naming one of CLIENTS — a stored or picked id is checked, not cast. */
export function isClientId(v: string | null): v is ClientId {
  return CLIENTS.some((c) => c.id === v);
}

// Clients that speak MCP only over stdio — need the npx mcp-remote shim to
// bridge to a remote HTTP MCP server. Mirrors server/identity/app/token_clients.py.
const STDIO_VIA_NPX: ReadonlySet<ClientId> = new Set(["claude-desktop", "cline"]);

// Coding agents mount the `coding` toolset: the memory verbs they call plus the code
// tools, which the deployment default `core` lists only with LOOM_MCP_CODE_TOOLS.
// `?toolset=` rides the URL, so one server serves both.
const CODING_TOOLSET = "coding";
export const CODING_TOOLSET_CLIENTS: ReadonlySet<ClientId> = new Set([
  "claude-code",
  "codex",
  "cursor",
  "gemini",
  "opencode",
]);

// Codex reads the bearer from an environment variable it is told the NAME of;
// the token itself never sits in ~/.codex/config.toml.
const CODEX_TOKEN_ENV = "LOOM_API_KEY";

// Codex cuts an MCP tool's output to the model's default budget unless the tool's table
// sets `output_token_limit`; these tools' replies run to about 17,000 estimated tokens
// (server/code/domain/units.py LARGE_REPLY_TOOLS).
const CODEX_LARGE_REPLY_TOOLS = ["loom_code_read", "loom_code_rename_plan", "loom_op"];
const CODEX_OUTPUT_TOKEN_LIMIT = 25000;

/** Append `?toolset=<tier>` to an MCP URL unless it already names one. */
export function withToolset(mcpUrl: string, toolset: string): string {
  if (/[?&]toolset=/.test(mcpUrl)) return mcpUrl;
  return `${mcpUrl}${mcpUrl.includes("?") ? "&" : "?"}toolset=${toolset}`;
}

/** The complete endpoint Claude Code's plugin takes as `server_url`: the MCP URL
 *  with the coding toolset and the plugin schema profile, keeping a `toolset` or
 *  `schema_profile` the URL already names. */
export function claudePluginEndpoint(mcpUrl: string): string {
  const endpoint = withToolset(mcpUrl, CODING_TOOLSET);
  return /[?&]schema_profile=/.test(endpoint) ? endpoint : `${endpoint}&schema_profile=plugin`;
}

/** The one command that registers Loom in Claude Code: user scope, stored in
 *  ~/.claude.json. Claude Code does not read ~/.claude/mcp.json. */
export function claudeMcpAddCommand(args: { mcpUrl: string; token: string; name?: string }): string {
  const name = args.name ?? "loom";
  return `claude mcp add --transport http ${name} "${args.mcpUrl}" -H "Authorization: Bearer ${args.token}" -s user`;
}

/** The one command that registers Loom in Codex: stored as `[mcp_servers.<name>]` in
 *  ~/.codex/config.toml by Codex itself. */
export function codexMcpAddCommand(args: { mcpUrl: string; name?: string }): string {
  const name = args.name ?? "loom";
  return `codex mcp add ${name} --url "${args.mcpUrl}" --bearer-token-env-var ${CODEX_TOKEN_ENV}`;
}

/** The output limit of each tool that sends long replies, as config.toml tables, each
 *  after a blank line. `codex mcp add` sets none, so they follow that command too. */
export function codexToolTables(name = "loom"): string {
  return CODEX_LARGE_REPLY_TOOLS.map(
    (tool) => `\n[mcp_servers.${name}.tools.${tool}]\noutput_token_limit = ${CODEX_OUTPUT_TOKEN_LIMIT}\n`,
  ).join("");
}

/** The same Codex entry as TOML, for a hand edit of ~/.codex/config.toml, with the
 *  output limit of each tool that sends long replies. */
function codexConfigToml(args: { mcpUrl: string; name?: string }): string {
  const name = args.name ?? "loom";
  return `[mcp_servers.${name}]\nurl = "${args.mcpUrl}"\nbearer_token_env_var = "${CODEX_TOKEN_ENV}"\n${codexToolTables(name)}`;
}

function codexToolLimits(): Record<string, { output_token_limit: number }> {
  return Object.fromEntries(
    CODEX_LARGE_REPLY_TOOLS.map((tool) => [tool, { output_token_limit: CODEX_OUTPUT_TOKEN_LIMIT }]),
  );
}

interface FormattedMcpConfig {
  configKey: string;
  block: Record<string, unknown>;
  /** A one-line registration command, for the clients that have one. */
  command?: string;
  /** The block rendered in the client's own file format when it is not JSON. */
  fileText?: string;
  /** Shell lines the client needs before it can authenticate (Codex reads the
   *  bearer from an env var). */
  envLines?: string;
}

/** Build an MCP config block for a client. Built here as well as by the server's
 *  mint, because an answer from the previous build has no `clients`;
 *  `clientSetups.fixture.json` keeps the two alike.
 *  For Claude Code the block is the project-scoped `.mcp.json` form and
 *  `command` is the `claude mcp add` one-liner (user scope) — the two places
 *  Claude Code actually reads. For Codex the block is `[mcp_servers.loom]`,
 *  `fileText` is its TOML, `command` is `codex mcp add`, and `envLines` is the
 *  export the bearer env var needs. */
export function formatMcpConfig(args: { client: ClientId; token: string; mcpUrl: string }): FormattedMcpConfig {
  const configKey =
    args.client === "vscode"
      ? "servers"
      : args.client === "zed"
        ? "context_servers"
        : args.client === "codex"
          ? "mcp_servers"
          : args.client === "opencode"
            ? "mcp"
            : "mcpServers";

  const mcpUrl = CODING_TOOLSET_CLIENTS.has(args.client) ? withToolset(args.mcpUrl, CODING_TOOLSET) : args.mcpUrl;

  if (args.client === "codex") {
    return {
      configKey,
      block: {
        mcp_servers: { loom: { url: mcpUrl, bearer_token_env_var: CODEX_TOKEN_ENV, tools: codexToolLimits() } },
      },
      command: codexMcpAddCommand({ mcpUrl }),
      fileText: codexConfigToml({ mcpUrl }),
      envLines: `export ${CODEX_TOKEN_ENV}="${args.token}"`,
    };
  }

  const authHeader = `Authorization: Bearer ${args.token}`;
  const entry: Record<string, unknown> = STDIO_VIA_NPX.has(args.client)
    ? {
        command: "npx",
        args: ["-y", "mcp-remote", mcpUrl, "--allow-http", "--header", authHeader],
      }
    : (() => {
        // Gemini CLI reads a streamable-HTTP server from `httpUrl` (`url` means SSE there).
        const e: Record<string, unknown> = {
          [args.client === "gemini" ? "httpUrl" : "url"]: mcpUrl,
          headers: { Authorization: `Bearer ${args.token}` },
        };
        if (args.client === "claude-code" || args.client === "vscode") {
          e.type = "http";
        }
        if (args.client === "opencode") {
          // OpenCode 2.x: what `opencode mcp add --url … --header …` writes.
          return { type: "remote", url: mcpUrl, headers: e.headers };
        }
        return e;
      })();

  const out: FormattedMcpConfig = {
    configKey,
    // OpenCode 2.x keeps its servers under `mcp.servers`.
    block: {
      [configKey]: args.client === "opencode" ? { servers: { loom: entry } } : { loom: entry },
    },
  };
  if (args.client === "claude-code") {
    out.command = claudeMcpAddCommand({ mcpUrl, token: args.token });
  }
  return out;
}

/** What the token dialog shows in its config box: the client's own file text
 *  when the file is not JSON, else the JSON block. */
export function configPreviewText(cfg: FormattedMcpConfig): string {
  return cfg.fileText ?? JSON.stringify(cfg.block, null, 2);
}

/** The commands that install a client's Loom capture plugin (hooks +
 *  skills), or null for a client without one. Claude Code refreshes a
 *  marketplace added before, which may not list clickhouse-loom yet. */
export function pluginInstallLines(client: ClientId): string | null {
  if (client === "claude-code") {
    return "claude plugin marketplace add ClickHouse/loom\nclaude plugin marketplace update loom\nclaude plugin install clickhouse-loom@loom";
  }
  if (client === "codex") {
    return "codex plugin marketplace add ClickHouse/loom\ncodex plugin add loom@loom";
  }
  return null;
}
