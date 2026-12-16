import { readdirSync } from "node:fs";
import { join, relative, sep } from "node:path";
import { fileURLToPath } from "node:url";

const origin = "https://loom.clickhouse.com";
export const englishSections = ["use-cases", "reference", "operations"];

function walk(dir, docsRoot, routes) {
  for (const entry of readdirSync(dir, { withFileTypes: true })) {
    if (entry.name.startsWith(".")) continue;
    const path = join(dir, entry.name);
    if (entry.isDirectory()) {
      walk(path, docsRoot, routes);
      continue;
    }
    if (!entry.name.endsWith(".md")) continue;
    const rel = relative(docsRoot, path).split(sep).join("/");
    const stem = rel.endsWith("/index.md") ? rel.slice(0, -"/index.md".length) : rel.slice(0, -".md".length);
    routes.push(`/docs/${stem}`);
  }
}

/** English docs routes under use-cases, reference and operations, including each index. */
export function englishSectionRoutes(docsRoot = fileURLToPath(new URL("..", import.meta.url))) {
  const routes = [];
  for (const section of englishSections) walk(join(docsRoot, section), docsRoot, routes);
  return routes.sort();
}

function escapeRegExp(value) {
  return value.replace(/[.*+?^${}()|[\]\\]/g, "\\$&");
}

/**
 * Routes in `routes` whose sitemap entry is missing or has no `<lastmod>`.
 * `sitemap` is the built urlset (docs or site root).
 */
export function routesMissingFromSitemap(sitemap, routes) {
  return routes.filter((route) => {
    const loc = `${origin}${route}`;
    const entry = sitemap.match(new RegExp(`<loc>${escapeRegExp(loc)}</loc>([\\s\\S]*?)</url>`));
    return !entry || !/<lastmod>[^<]+<\/lastmod>/.test(entry[1]);
  });
}
