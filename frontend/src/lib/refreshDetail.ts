/** A `code.refresh` caller line without the fields the caller left empty (`expected_head=`).
 *  Its own module: only the Code view reads it, so the shell's chunk does not carry it. */
export function refreshDetail(detail: string): string {
  return (detail || "")
    .split(/\s+/)
    .filter((part) => part && !part.endsWith("="))
    .join(" ");
}
