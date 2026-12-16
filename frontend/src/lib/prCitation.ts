// `pr:<host>/<owner>/<name>#<number>`, the citation of a decision read from a pull request's
// description. Each part is held to the characters a host and a repository name take, so the
// link built from it names nothing else.
const PR_CITATION = /^pr:([A-Za-z0-9.-]+(?::\d+)?)\/([A-Za-z0-9._-]+)\/([A-Za-z0-9._-]+)#([1-9]\d*)$/;

/** The pull request a `pr:` citation names: `/pull/<n>` on GitHub, `/pulls/<n>` on any other
 *  host (Forgejo); null for a citation that is not one. */
export function prCitationUrl(cited: string): string | null {
  const m = PR_CITATION.exec(cited);
  if (!m) return null;
  const [, host, owner, name, n] = m;
  return `https://${host}/${owner}/${name}/${host === "github.com" ? "pull" : "pulls"}/${n}`;
}
