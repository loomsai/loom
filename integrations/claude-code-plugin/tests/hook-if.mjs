// Whether the host starts a hook handler for a tool call: Claude Code's
// documented rule for a handler's `if`, for the two shapes this plugin wires,
// `Bash(<program> *)` and `Bash(*<word>*)`. The handler starts when one of
// the command's subcommands (the parts between `;`, `&&`, `||`, `|` and line
// ends, each with its leading `VAR=value` words taken off) starts with the
// program, or holds the word anywhere. A handler with no `if` starts for
// every call its group's matcher takes.
import { splitOutsideQuotes } from "../lib/shell-command.mjs";

export function hostStarts(handler, tool, input = {}) {
  if (!handler.if) return true;
  const rule = /^(\w+)\((?:(\S+) \*|\*(\w+)\*)\)$/.exec(handler.if);
  if (!rule) throw new Error(`an \`if\` this helper does not read: ${handler.if}`);
  if (rule[1] !== tool) return false;
  return splitOutsideQuotes(String(input.command || ""), [";", "&&", "||", "|", "\n"]).some((part) => {
    const words = part.trim().split(/\s+/);
    while (/^\w+=/.test(words[0] || "")) words.shift();
    return rule[2] ? words[0] === rule[2] : words.join(" ").includes(rule[3]);
  });
}
