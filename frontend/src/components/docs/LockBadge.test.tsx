/** The lock a protected document shows: who protected it and when, or the prefix that
 *  covers it, and Remove protection for a document protected one by one; and a
 *  repository's document, which is protected in the repository. */
import { afterEach, expect, it, vi } from "vitest";
import { cleanup, fireEvent, render, screen } from "../../test/rtl";
import { axeViolations } from "../../test/axe";
import type { KnowledgeEntry } from "../../api";
import { isRepositoryDocument, LockBadge, protectionWords } from "./LockBadge";

afterEach(cleanup);

it("tells a repository's document by its address and its tag", () => {
  const doc = (source_uri: string, tags: string[] = []): Pick<KnowledgeEntry, "source_uri" | "tags"> => ({
    source_uri,
    tags,
  });
  expect(isRepositoryDocument(doc("repo-doc:r/README.md", ["source-kind:repo_file"]))).toBe(true);
  expect(isRepositoryDocument(doc("repo-doc:r/README.md"))).toBe(false);
  expect(isRepositoryDocument(doc("notes/a.md", ["source-kind:repo_file"]))).toBe(false);
});

it("says what protects the document", () => {
  const year = new Date().getFullYear();
  // The day in the reader's locale's order.
  expect(protectionWords({ protected_by: "human:dana", protected_at: `${year}-12-03T10:00:00Z` })).toMatch(
    /^Protected by dana \(person\), (3 Dec|Dec 3)$/,
  );
  expect(protectionWords({ protected_by: "process:ci-bot" })).toBe("Protected by ci-bot (agent)");
  expect(protectionWords({ protected_by: "", protected_prefix: "rfc/" })).toBe("Under rfc/ (protected)");
  expect(protectionWords({ protected_by: "", protected_prefix: "" })).toBe("Every document here is protected");
  expect(protectionWords({ protected_by: "", protected_prefix: null })).toBe("");
});

it("offers Remove protection only for a document protected one by one", async () => {
  const remove = vi.fn();
  const { container, rerender } = render(
    <LockBadge protection={{ protected_by: "human:dana", protected_at: null }} onRemove={remove} />,
  );
  expect(screen.getByTestId("lock-badge")).toHaveTextContent("Protected by dana (person)");
  expect(await axeViolations(container)).toEqual([]);
  fireEvent.click(screen.getByRole("button", { name: "Remove protection" }));
  expect(remove).toHaveBeenCalledTimes(1);
  rerender(<LockBadge protection={{ protected_by: "", protected_prefix: "rfc/" }} onRemove={remove} />);
  expect(screen.queryByRole("button", { name: "Remove protection" })).toBeNull();
});

it("in a row, shows the lock with its words for a screen reader, and nothing when unprotected", async () => {
  const { container, rerender } = render(<LockBadge compact protection={{ protected_prefix: "" }} />);
  expect(screen.getByText("Every document here is protected")).toHaveClass("sr-only");
  expect(await axeViolations(container)).toEqual([]);
  rerender(<LockBadge compact protection={{}} />);
  expect(screen.queryByTestId("lock-badge")).toBeNull();
});
