import mermaid from "mermaid";
import { describe, expect, it } from "vitest";
import { repositoryFiles, repositoryText } from "../test/opNames";

// Mermaid's own parser reads every golden code.diagram writes (rendered by
// server/code/domain/mermaid.py and pinned by tests/unit/test_code_mermaid.py). The server
// checks each reply against its own subset of the grammar; this ties that subset to the
// grammar itself. `mermaid` is a test-only devDependency and never in the bundle.
const GOLDENS = "tests/fixtures/code_diagram";
// null in a frontend-only checkout, which has no tests tree.
const goldens = (await repositoryFiles(GOLDENS))?.filter((f) => f.endsWith(".mmd")) ?? null;
mermaid.initialize({ startOnLoad: false, securityLevel: "strict" });

describe("code.diagram goldens parse as Mermaid", () => {
  it("has the goldens", () => {
    if (goldens === null) return;
    expect(goldens.length).toBeGreaterThanOrEqual(8);
  });
  for (const name of goldens ?? []) {
    it(name, async () => {
      const text = await repositoryText(GOLDENS, name);
      await expect(mermaid.parse(text ?? "")).resolves.toMatchObject({ diagramType: "flowchart-v2" });
    });
  }
});
