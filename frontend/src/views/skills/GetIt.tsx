// How a published skill reaches a client, and a file of a skill saved to disk. A session
// connected to this server is offered the skill; a client that only reads a skills folder
// gets its files from the command, which also records which revision they are. The page
// says what Loom serves and writes, never what a client loaded.
import { useId, useState } from "react";
import { getSkill, revisionText, type SkillKind } from "../../api";
import { SectionHeading } from "../../components/ui";
import { BusyButton } from "../../components/ui/BusyButton";
import { saveText } from "../../lib/download";
import { humanizeError } from "../../lib/errorWords";
import { useMounted } from "../../lib/hooks";
import { useIdentity } from "../../lib/state";
import { CodeBlock } from "../assistant/CodeBlock";

/** The two routes to a namespace's published skill. The server named is the one that
 *  served this page. */
export function GetItTab({ namespace, name }: { namespace: string; name: string }) {
  const connected = useId();
  const folder = useId();
  const commands = [
    "pip install clickhouse-loom",
    `python -m loom login --server ${window.location.origin}`,
    `python -m loom skill pull ${namespace}/${name} --to <dir>`,
  ].join("\n");
  return (
    <div className="space-y-4 text-sm">
      <section aria-labelledby={connected}>
        <SectionHeading id={connected} level={3} label="In a client connected to Loom" />
        <p className="m-0 wrap-anywhere">
          Nothing to run. A session that reads <span className="font-mono">{namespace}</span> on this server is offered
          this skill: <code className="code-inline">skill.list</code> names it and{" "}
          <code className="code-inline">skill.get</code> answers its text.
        </p>
      </section>
      <section aria-labelledby={folder} className="space-y-2">
        <SectionHeading
          id={folder}
          level={3}
          label="In a client that reads a skills folder and does not load Loom's context"
        />
        <p className="m-0">
          Write the published revision to <code className="code-inline">&lt;dir&gt;</code>, the folder the client reads
          skills from:
        </p>
        <CodeBlock testId="skill-pull">{commands}</CodeBlock>
        <p className="m-0">
          The command writes the files and a lock file that records the revision.{" "}
          <code className="code-inline">python -m loom skill status &lt;dir&gt;</code> says when that copy is behind the
          published revision.
        </p>
      </section>
      <p className="m-0 text-xs text-text-muted">
        Loom does not see which skills a client loads. Use one route per client: a connected client that also reads a
        pulled folder is offered the skill twice, and the folder&apos;s copy can be behind.
      </p>
    </div>
  );
}

/** Saves one file of a skill as the server stores it. With no `text` the file is read
 *  first, at the revision shown. The read is this page's, which the server does not count
 *  as a fetch of the skill, and the file carries no lock. */
export function DownloadFile({
  namespace,
  name,
  kind,
  revision,
  path,
  text,
}: {
  namespace: string;
  name: string;
  kind: SkillKind;
  revision: number;
  path: string;
  text?: string;
}) {
  const { org } = useIdentity();
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<unknown>(null);
  const mounted = useMounted();

  const download = async () => {
    setBusy(true);
    setError(null);
    try {
      let stored = text;
      if (stored === undefined) {
        const answer = await getSkill({ org, namespace }, { name, kind }, { path, revision });
        const file = answer.found ? revisionText(answer).files.find((f) => f.path === path) : undefined;
        if (!file) throw new Error("The skill no longer holds this file.");
        stored = file.text;
      }
      // A browser saves under a name, not a path: the file's own name.
      saveText(stored, path.slice(path.lastIndexOf("/") + 1));
    } catch (e) {
      if (mounted.current) setError(e);
    } finally {
      if (mounted.current) setBusy(false);
    }
  };

  return (
    <>
      <BusyButton
        type="empty"
        htmlType="button"
        iconLeft="download"
        busy={busy}
        aria-label={`Download ${path}`}
        onClick={() => void download()}
      >
        Download
      </BusyButton>
      {error !== null && (
        <span role="alert" className="text-xs text-danger">
          {humanizeError(error, { read: true })}
        </span>
      )}
    </>
  );
}
