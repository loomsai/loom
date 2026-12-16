/**
 * `link` when it is one a reader may be sent to, else null: the server's rule for a link
 * it shows (`display_link`, server/knowledge/app/mcp_worker_live.py), checked again here
 * so that no `href` is built from a string nobody checked. https, a host, no user name,
 * and no backslash, space or control character.
 */
export function displayLink(link: string | null | undefined): string | null {
  // The scheme is matched whatever its case, as a URL parser reads it. U+0085 is a space
  // to the server's rule and not to `\s`.
  if (!link || !/^https:\/\//i.test(link) || /[\\\s\u0000-\u001f\u007f\u0085]/.test(link)) {
    return null;
  }
  // The authority as written: a parser drops an empty one and takes the path's first segment.
  const authority = link.slice("https://".length).split(/[/?#]/, 1)[0];
  if (!authority || authority.includes("@")) return null;
  try {
    return new URL(link).hostname ? link : null;
  } catch {
    return null;
  }
}
