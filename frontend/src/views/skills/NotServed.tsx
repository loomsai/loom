/** What the Skills page says in place of its content on a server that does not serve skills
 *  yet (a replica of the build before this one, during a rolling upgrade): one line, with
 *  no Retry and no action. */
export function NotServed() {
  return <p className="m-0 text-sm text-text-muted">Skills are not available on this deployment yet.</p>;
}
