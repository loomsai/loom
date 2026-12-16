import { describe, expect, it } from "vitest";
import { must } from "./must";
import { repositoryText } from "./opNames";

// A dashboard test reads a file of the repository through `repositoryText` or `repositoryFiles`:
// Vite turns a literal address in a test file into one that is never on disk, so a probe misses.

// The form Vite rewrites: `new URL(<string literal>, import.meta.url)`.
const LITERAL_ADDRESS = /\bnew\s+URL\s*\(\s*(?:'[^']+'|"[^"]+"|`[^`]+`)\s*,\s*import\.meta\.url/;

describe("reading a file of the repository in a dashboard test", () => {
  // Fails when the helper's paths stop naming files: every guard that reads through it would
  // then take its tree for absent and pass without comparing.
  it("reads a file of this checkout from disk", async () => {
    expect(await repositoryText("frontend", "src/test/opNames.ts")).toContain("export async function repositoryText");
  });

  // Fails when a test file, or a support module beside this one, looks for a file on its own.
  it("no dashboard test probes for a repository file itself", async () => {
    // A lazy glob: it lists the files and imports none.
    const paths = Object.keys(import.meta.glob(["../**/*.test.{ts,tsx}", "./*.{ts,tsx}"]));
    expect(paths.length).toBeGreaterThan(300);
    const probing: string[] = [];
    for (const path of paths) {
      if (path === "./opNames.ts" || path === "./opNames.test.ts") continue;
      const text = must(await repositoryText("frontend", `src/test/${path}`), path);
      if (text.includes("existsSync") || LITERAL_ADDRESS.test(text)) probing.push(path);
    }
    expect(
      probing,
      "read the file through repositoryText or repositoryFiles (src/test/opNames.ts): " +
        "Vite turns a literal address into one that is never on disk",
    ).toEqual([]);
  });
});
