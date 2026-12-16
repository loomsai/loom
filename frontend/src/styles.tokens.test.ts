import { describe, expect, it } from "vitest";

// The dashboard draws its elements from Click UI's variables, in styles.css and in Tailwind's
// `-(--x)` classes. A variable Click UI renames or drops in a release resolves to nothing, and
// the border or fill it gave goes without a sound.

const SOURCES = import.meta.glob<string>(["./**/*.{ts,tsx}", "!./**/*.test.{ts,tsx}"], {
  query: "?raw",
  import: "default",
  eager: true,
});

// vitest blanks CSS imports (`css: false`), so the stylesheets are read from disk; the frontend
// tsconfig carries no node types, hence the computed specifier and the cast.
async function text(rel: string): Promise<string> {
  const fs = (await import(/* @vite-ignore */ "node:" + "fs")) as { readFileSync(p: URL, enc: "utf8"): string };
  return fs.readFileSync(new URL(rel, import.meta.url), "utf8");
}

// Click UI's variable families. Fixed here, not taken from the theme, so a release that drops
// or renames a whole family fails on every read of it.
const FAMILIES = new Set([
  "click",
  "global",
  "palette",
  "spaces",
  "sizes",
  "typography",
  "border",
  "shadow",
  "transition",
  "grid",
  "breakpoint",
]);

const names = (css: string) => new Set([...css.matchAll(/(--[\w-]+)\s*:/g)].map((m) => m[1]));
const head = (name: string) => name.slice(2).split("-")[0];

describe("the dashboard", () => {
  it("reads only Click UI variables the loaded dark theme defines", async () => {
    const theme = "../node_modules/@clickhouse/click-ui/dist/esm/theme/styles/";
    const defined = names((await text(`${theme}tokens-dark.css`)) + (await text(`${theme}global.css`)));
    const styles = await text("./styles.css");
    const own = names(styles);
    const read = [styles, ...Object.values(SOURCES)]
      .flatMap((source) => [...source.matchAll(/(?:var\(|-\()(--[\w-]+)/g)].map((m) => m[1]))
      .filter((name) => FAMILIES.has(head(name)) && !own.has(name));
    expect(read.length).toBeGreaterThan(100);
    expect([...new Set(read)].filter((name) => !defined.has(name))).toEqual([]);
  });
});
