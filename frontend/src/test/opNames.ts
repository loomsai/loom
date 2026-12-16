import { PAGE_OP_MIN_ROLE } from "../lib/callReason";
import { OP_MIN_ROLE } from "../lib/canCall";

// Every op the registry serves: the SDK's generated table
// (`sdk/typescript/src/generated/ops.ts`, written by `scripts/codegen/sdk_ts_gen.py` from
// `server.operations.registry`), together with the ops the dashboard gates on
// (`OP_MIN_ROLE` and `PAGE_OP_MIN_ROLE`), which is all a frontend-only checkout has.

// Vite serves a file outside the project's root under `/@fs/`, URL-encoded, which is not a
// path on disk.
const onDisk = (rel: string) => decodeURIComponent(new URL(rel, import.meta.url).pathname).replace(/^\/@fs\//, "/");

/** The text of `file` in `tree`, a directory named from the repository's root, or null in a
 *  checkout without that tree (a frontend-only one). A checkout with the tree must have the
 *  file: without it a check passes against a partial list, or against the test's own copy. */
export async function repositoryText(tree: string, file: string): Promise<string | null> {
  // vitest runs on node; the frontend tsconfig carries no node types, so the module is
  // reached through a computed specifier, and the cast names the two calls used here.
  type Fs = { existsSync(p: string): boolean; readFileSync(p: string, enc: "utf8"): string };
  const fs = (await import(/* @vite-ignore */ "node:" + "fs")) as Fs;
  const path = onDisk(`../../../${tree}/${file}`);
  if (fs.existsSync(path)) return fs.readFileSync(path, "utf8");
  if (fs.existsSync(onDisk(`../../../${tree}`))) throw new Error(`${tree} is here but ${path} is not`);
  return null;
}

/** The sorted file names in `dir`, a directory named from the repository's root, or null in a
 *  checkout without its top-level tree (a frontend-only one). A checkout with that tree must
 *  have the directory, as `repositoryText` requires of a file. */
export async function repositoryFiles(dir: string): Promise<string[] | null> {
  type Fs = { existsSync(p: string): boolean; readdirSync(p: string): string[] };
  const fs = (await import(/* @vite-ignore */ "node:" + "fs")) as Fs;
  const path = onDisk(`../../../${dir}`);
  if (fs.existsSync(path)) return fs.readdirSync(path).sort();
  const tree = dir.split("/")[0];
  if (fs.existsSync(onDisk(`../../../${tree}`))) throw new Error(`${tree} is here but ${path} is not`);
  return null;
}

/** The generated op table's source, or null in a frontend-only checkout. */
export const generatedOpsText = () => repositoryText("sdk/typescript", "src/generated/ops.ts");

export async function opNames(): Promise<{ names: Set<string>; fromRegistry: boolean }> {
  const names = new Set(Object.keys({ ...OP_MIN_ROLE, ...PAGE_OP_MIN_ROLE }).filter((op) => op.includes(".")));
  const text = await generatedOpsText();
  if (text === null) return { names, fromRegistry: false };
  for (const m of text.matchAll(/\{ name: "([a-z0-9_.]+)",/g)) names.add(m[1]);
  return { names, fromRegistry: true };
}

export const escapeRegExp = (s: string) => s.replace(/[.*+?^${}()|[\]\\]/g, "\\$&");
