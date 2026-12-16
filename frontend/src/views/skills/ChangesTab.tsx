// What changed between two revisions of a skill: one line from the files' hashes, then one
// file that differs at a time. Both revisions are read with every file. A file is shown
// whole or as a diff, never in part.
import { memo, useState } from "react";
import { getSkill, revisionText, type SkillDetail } from "../../api";
import { DiffView } from "../../components/DiffView";
import { Alert, Loading } from "../../components/ui";
import { ListState } from "../../components/ui/ListState";
import { useAbortableEffect } from "../../lib/hooks";
import { isOpAbsent } from "../../lib/opAbsent";
import { useIdentity } from "../../lib/state";
import { CodeBlock } from "../assistant/CodeBlock";
import { NotServed } from "./NotServed";

/** The most lines a side of a diff holds: the table of a diff grows with the product of
 *  the two sides, and past this it holds the page. */
export const MAX_DIFF_LINES = 1500;
const SKILL_FILE = "SKILL.md";

/** One side as the tab reads it: `SKILL.md` and every other file, each with its text and
 *  with what says whether two sides hold the same file: the server's hash of it. */
interface Side {
  revision: number;
  description: string;
  texts: Map<string, { same: string; text: string }>;
}

function sideOf(detail: SkillDetail): Side {
  const { content, files } = revisionText(detail);
  const texts = new Map(files.map((f) => [f.path, { same: f.sha256, text: f.text }]));
  // The read answers no hash for `SKILL.md` alone: its text is compared.
  texts.set(SKILL_FILE, { same: content, text: content });
  return { revision: detail.revision ?? 0, description: detail.description, texts };
}

type Kind = "added" | "removed" | "changed" | "unchanged";

/** Each file of either side and what became of it, `SKILL.md` first, then by path. */
function fileChanges(from: Side, to: Side): { path: string; kind: Kind }[] {
  const paths = [...new Set([...from.texts.keys(), ...to.texts.keys()])].sort((a, b) =>
    a === SKILL_FILE ? -1 : b === SKILL_FILE ? 1 : a < b ? -1 : a > b ? 1 : 0,
  );
  return paths.map((path) => {
    const before = from.texts.get(path);
    const after = to.texts.get(path);
    const kind: Kind = !before ? "added" : !after ? "removed" : before.same === after.same ? "unchanged" : "changed";
    return { path, kind };
  });
}

/** Both sides, or why one is not there. A side of 0 is the published revision. */
type Read = { key: string } & ({ from: SkillDetail; to: SkillDetail } | { error: unknown });

/** Compares revision `from` with revision `to` of a namespace's skill; 0 names the
 *  published revision. */
export function ChangesTab({
  namespace,
  name,
  from,
  to,
}: {
  namespace: string;
  name: string;
  from: number;
  to: number;
}) {
  const { org } = useIdentity();
  const [retry, setRetry] = useState(0);
  const [read, setRead] = useState<Read | null>(null);
  const key = `${org}/${namespace}/${name}/${from}/${to}/${retry}`;

  useAbortableEffect(
    async (signal, live) => {
      const side = (revision: number) =>
        getSkill({ org, namespace }, { name, kind: "team" }, { revision, includeFiles: true, signal });
      try {
        const [older, newer] = await Promise.all([side(from), side(to)]);
        if (live()) setRead({ key, from: older, to: newer });
      } catch (e) {
        if (live()) setRead({ key, error: e });
      }
    },
    [org, namespace, name, from, to, retry],
  );
  const now = read?.key === key ? read : null;

  if (now === null) return <Loading label="Reading the two revisions" layout="inline" />;
  // A side that could not be read is an error, never a diff with nothing in it.
  if ("error" in now)
    return isOpAbsent(now.error) ? (
      <NotServed />
    ) : (
      <ListState kind="error" things="these revisions" error={now.error} onRetry={() => setRetry((n) => n + 1)} />
    );
  const gone = (asked: number) =>
    asked ? `Revision ${asked} is not there to compare: it may have been deleted.` : "No revision is published now.";
  if (!now.to.found || !now.to.revision) return <Alert role="status" state="info" text={gone(to)} />;
  const newer = sideOf(now.to);
  const names = [...newer.texts.keys()].sort((a, b) => (a === SKILL_FILE ? -1 : b === SKILL_FILE ? 1 : 0));
  // The published side of a skill that serves nothing answers the skill and no revision.
  const servesNone = from === 0 && now.from.found && !now.from.revision;
  // An archived skill had a published revision, so its files are not new: the history
  // names the revision readers last had.
  if (servesNone && now.from.state === "archived")
    return (
      <p className="m-0 text-sm text-text-muted">
        This skill is archived, so no revision is served now. History picks a revision to compare with revision{" "}
        {newer.revision}.
      </p>
    );
  if (servesNone)
    return (
      <div className="space-y-2 text-sm">
        <p className="m-0">Nothing is published yet: every file is new.</p>
        <ul aria-label="New files" className="m-0 space-y-0.5 font-mono text-xs">
          {names.map((path) => (
            <li key={path} className="break-all">
              {path}
            </li>
          ))}
        </ul>
      </div>
    );
  if (!now.from.found || !now.from.revision) return <Alert role="status" state="info" text={gone(from)} />;
  const older = sideOf(now.from);
  if (older.revision === newer.revision)
    return (
      <p className="m-0 text-sm text-text-muted">
        Revision {newer.revision} is the published revision: there is nothing to compare it with. History picks another
        revision.
      </p>
    );
  return <Compared key={key} namespace={namespace} name={name} older={older} newer={newer} />;
}

/** The summary line, the files that differ, and the one picked. */
function Compared({ namespace, name, older, newer }: { namespace: string; name: string; older: Side; newer: Side }) {
  const changes = fileChanges(older, newer);
  const differ = changes.filter((c) => c.kind !== "unchanged");
  const [picked, setPicked] = useState<string | null>(differ[0]?.path ?? null);
  // Every file opened stays drawn, hidden: coming back to one does not diff it again.
  const [opened, setOpened] = useState<string[]>(picked ? [picked] : []);
  const pick = (path: string) => {
    setPicked(path);
    setOpened((seen) => (seen.includes(path) ? seen : [...seen, path]));
  };
  const others = changes.filter((c) => c.path !== SKILL_FILE);
  const named = (kind: Kind) => others.filter((c) => c.kind === kind).map((c) => c.path);
  const groups: [string, string[]][] = [
    ["Added", named("added")],
    ["Removed", named("removed")],
    ["Changed", named("changed")],
    ["Unchanged", named("unchanged")],
  ];
  const mainChanged = changes.some((c) => c.path === SKILL_FILE && c.kind === "changed");

  return (
    <div className="space-y-3">
      <p data-testid="skill-changes-summary" className="m-0 text-sm wrap-anywhere">
        Revision {older.revision} to revision {newer.revision}.{" "}
        {older.description === newer.description ? "The description is the same." : "The description changed."}{" "}
        <span className="font-mono">{SKILL_FILE}</span> {mainChanged ? "changed." : "is the same."}
        {groups.map(
          ([label, paths]) =>
            paths.length > 0 && (
              <span key={label}>
                {" "}
                {label}: <span className="font-mono">{paths.join(", ")}</span>.
              </span>
            ),
        )}
      </p>
      {differ.length === 0 ? (
        <p className="m-0 text-sm text-text-muted">No file differs between these revisions.</p>
      ) : (
        <>
          <ul aria-label="Files that differ" className="m-0 flex flex-wrap gap-x-3 gap-y-1">
            {differ.map((c) => (
              <li key={c.path}>
                <button
                  type="button"
                  aria-pressed={picked === c.path}
                  onClick={() => pick(c.path)}
                  className={`cursor-pointer font-mono text-sm underline-offset-2 hover:underline pointer-coarse:min-h-11 ${
                    picked === c.path ? "text-text underline" : "text-text-muted"
                  }`}
                >
                  {c.path}
                </button>
              </li>
            ))}
          </ul>
          {opened.map((path) => (
            <div key={path} hidden={path !== picked}>
              <FilePair
                path={path}
                address={`${namespace}/${name}`}
                from={older.revision}
                to={newer.revision}
                before={older.texts.get(path)?.text ?? null}
                after={newer.texts.get(path)?.text ?? null}
              />
            </div>
          ))}
        </>
      )}
    </div>
  );
}

const lineCount = (text: string) => text.split("\n").length;

/** One file on both sides: a diff, or its text whole for a file one side lacks and for one
 *  too long to diff. Kept apart and memoised so the page drawing again diffs nothing. */
const FilePair = memo(function FilePair({
  path,
  address,
  from,
  to,
  before,
  after,
}: {
  path: string;
  address: string;
  from: number;
  to: number;
  before: string | null;
  after: string | null;
}) {
  if (before === null || after === null)
    return (
      <div className="space-y-1">
        <p className="m-0 text-sm">
          {before === null
            ? `${path} is new in revision ${to}.`
            : `${path} is in revision ${from} and not in revision ${to}.`}
        </p>
        <CodeBlock>{before ?? after ?? ""}</CodeBlock>
      </div>
    );
  if (lineCount(before) > MAX_DIFF_LINES || lineCount(after) > MAX_DIFF_LINES)
    return (
      <div className="space-y-2">
        <p className="m-0 text-sm">
          {path} holds more than {MAX_DIFF_LINES.toLocaleString()} lines in one of the two revisions, so the page shows
          both texts whole, with no line marked. This command compares them line by line:
        </p>
        <CodeBlock>{`loom skill diff ${address} --from ${from} --to ${to}`}</CodeBlock>
        <section aria-label={`${path} in revision ${from}`}>
          <p className="m-0 text-xs text-text-muted">Revision {from}</p>
          <CodeBlock side="from">{before}</CodeBlock>
        </section>
        <section aria-label={`${path} in revision ${to}`}>
          <p className="m-0 text-xs text-text-muted">Revision {to}</p>
          <CodeBlock side="to">{after}</CodeBlock>
        </section>
      </div>
    );
  return (
    <DiffView
      prev={before}
      next={after}
      prevLabel={`${path}, revision ${from}`}
      nextLabel={`${path}, revision ${to}`}
      tall
    />
  );
});
