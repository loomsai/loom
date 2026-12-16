// What a session's context lists a skill by: the line the server answers for a skill, how
// much of its description that line carries, and the namespaces whose skills the reader's
// sessions are not listed. The line is the server's, drawn as it is sent: the page cuts none.
import { useState } from "react";
import { countListedSkills, type SkillCheckResponse, type SkillDetail } from "../../api";
import { Alert, SectionHeading } from "../../components/ui";
import { useAbortableEffect } from "../../lib/hooks";

/** How many characters of a description the server puts on a listing line.
 *  `tests/unit/test_skill_listing.py` holds it to the server's constant. */
export const LISTING_DESCRIPTION_CHARS = 96;

const NOT_LISTED = "Not listed: reached by name only";
const LABEL = "m-0 text-xs text-text-muted";

/** How much of a description a listing line carries. The server joins the description's
 *  lines with one space before it cuts, and counts characters, not UTF-16 units. */
export function reachText(description: string): string {
  const said = [...description.trim().split(/\s+/).join(" ")].length;
  return `${Math.min(said, LISTING_DESCRIPTION_CHARS)} of ${said} description characters reach a session's listing`;
}

/** Whether the read answered a listing line: a namespace's skill, on a server that sends one. */
export function hasListing(detail: SkillDetail): boolean {
  return detail.kind === "team" && detail.listing_line !== undefined;
}

/** The line and how much of the description it carries; without a line, that the skill is
 *  reached by name only. */
function ListingLine({ line, description }: { line: string; description: string }) {
  if (!line) return <p className="m-0 text-sm">{NOT_LISTED}</p>;
  return (
    <>
      <p data-testid="skill-listing-line" className="m-0 font-mono text-sm wrap-anywhere">
        {line}
      </p>
      <p className={LABEL}>{reachText(description)}</p>
    </>
  );
}

/** The top of a namespace's skill page: the line a session is listed the revision by, then
 *  the whole description, then when a listing holds the skill. */
export function SessionListing({ detail, org, namespace }: { detail: SkillDetail; org: string; namespace: string }) {
  const listed = useListedCount(org, namespace);
  const line = detail.listing_line ?? "";
  return (
    <section aria-labelledby="skill-listing" className="space-y-1">
      <SectionHeading id="skill-listing" level={2} label="In the session listing" />
      {line && (
        <p className={LABEL}>
          {detail.revision_state === "published"
            ? "Sessions that can read this namespace see this line"
            : "Once this revision is published, sessions that can read this namespace see this line"}
        </p>
      )}
      <ListingLine line={line} description={detail.description} />
      <p className={`${LABEL} pt-2`}>Read when a session lists or loads the skill</p>
      <p className="m-0 text-sm wrap-anywhere">{detail.description || "—"}</p>
      <p className={`${LABEL} pt-2`}>
        Loom can list it in the context a session starts with; it is cut when more are listed than fit. A listing takes
        one skill of each namespace in turn, the session's own namespace first, and each namespace's skills by name.
        {listed !== null &&
          ` ${listed === 1 ? "1 published skill" : `${listed.toLocaleString()} published skills`} of ${namespace} can be listed.`}
      </p>
    </section>
  );
}

/** How many published skills of the namespace a listing can hold; null until it is read,
 *  and when the read failed: the page says nothing of a number it does not have. */
function useListedCount(org: string, namespace: string): number | null {
  const key = `${org}/${namespace}`;
  const [read, setRead] = useState<{ key: string; count: number } | null>(null);
  useAbortableEffect(
    async (signal, live) => {
      const count = await countListedSkills({ org, namespace }, { signal });
      if (live()) setRead({ key, count });
    },
    [org, namespace],
  );
  return read?.key === key ? read.count : null;
}

/** Under the editor's text: the line the checked text would be listed by. Nothing for a
 *  text without a name or a description, which the check's own lists name, and for a
 *  server that answers no line. */
export function CheckedListing({ report }: { report: SkillCheckResponse }) {
  if (report.listing_line === undefined || !report.name || !report.description) return null;
  return (
    <section aria-label="In the session listing" className="space-y-1">
      {report.listing_line && <p className={LABEL}>A session's listing shows this line</p>}
      <ListingLine line={report.listing_line} description={report.description} />
    </section>
  );
}

/** The namespaces the reader may read whose skills no session of theirs is listed, and how
 *  to take one up. Nothing when there are none. */
export function NotListedNamespaces({ namespaces }: { namespaces: string[] }) {
  if (namespaces.length === 0) return null;
  return (
    <div className="mb-3">
      <Alert
        state="info"
        text={
          <span>
            Your sessions are not listed the skills of{" "}
            {namespaces.map((namespace, at) => (
              <span key={namespace}>
                {at > 0 && ", "}
                <span className="font-mono">{namespace}</span>
              </span>
            ))}
            : you can read {namespaces.length === 1 ? "it" : "them"} and have not opened{" "}
            {namespaces.length === 1 ? "it" : "them"}. Pick {namespaces.length === 1 ? "it" : "one"} in the namespace
            picker to have its skills listed.
          </span>
        }
      />
    </div>
  );
}
