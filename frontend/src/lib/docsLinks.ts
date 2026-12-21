export const DOCS_URL = "https://loom.clickhouse.com/docs";

/** A docs page (`guides/x.md`) on the site, at a section's anchor when given: the route
 *  drops `.md`, and an `index.md` is its folder (`publishedDocUrl` in
 *  docs/scripts/prepare-content.mjs). */
export function docsUrl(page: string, anchor = ""): string {
  const route = page.replace(/\.md$/, "").replace(/(^|\/)index$/, "");
  return `${DOCS_URL}${route ? `/${route}` : ""}${anchor ? `#${anchor}` : ""}`;
}

/** The docs-site page a bookmarked `/help?page=<page>#<anchor>` (or `/?view=help&page=…`)
 *  address names, or null for any other address. The server serves the `/help` path, so such
 *  a bookmark reaches the dashboard (docs/architecture/rolling-upgrades.md, rule 71). */
export function helpAddressDocs({ pathname, search, hash }: Pick<Location, "pathname" | "search" | "hash">) {
  const query = new URLSearchParams(search);
  const help = /^\/help(\/|$)/.test(pathname) || (pathname === "/" && query.get("view") === "help");
  if (!help) return null;
  return docsUrl(query.get("page") || "index.md", hash.slice(1));
}
