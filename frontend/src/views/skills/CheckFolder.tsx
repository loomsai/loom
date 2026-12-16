// Check a folder: the browser reads a picked folder, sends its text files once, and draws
// the server's answer. The server stores nothing, and the answer says whether the folder is
// a package Loom accepts, never whether its text is safe to follow.
import { useEffect, useRef, useState } from "react";
import { Badge } from "@clickhouse/click-ui/Badge";
import { Button } from "@clickhouse/click-ui/Button";
import { checkSkill, type SkillCheckResponse, type SkillFile, type SkillNote, type SkillOperation } from "../../api";
import { Alert, ExternalLink, Loading, MetaList, MetaRow, SectionHeading, Unavailable } from "../../components/ui";
import { Modal, ModalFooter } from "../../components/ui/Modal";
import { callReason } from "../../lib/callReason";
import { docsUrl } from "../../lib/docsLinks";
import { humanizeError } from "../../lib/errorWords";
import { hiddenFolder } from "../../lib/folderUpload";
import { useNamespaceRoleRead } from "../../lib/namespaceRole";
import { isOpAbsent } from "../../lib/opAbsent";
import { IN_TOOLSETS, NOT_OVER_MCP, roleNeeded } from "../../lib/skillWords";
import { useIdentity, useStore } from "../../lib/state";
import { NotServed } from "./NotServed";

/** Whether this browser offers a folder to the file input. */
export const canPickFolder = "webkitdirectory" in document.createElement("input");

/** The most files one check or save takes (the server's bound on its input). */
const MAX_FILES = 256;
/** The most characters the server takes in one file. */
export const MAX_FILE_CHARS = 400_000;
/** A character is four bytes at most: a larger file can never pass, so it is not read. */
const MAX_FILE_BYTES = 4 * MAX_FILE_CHARS;

/** Whether the text holds more characters than `max`, as the server counts them: a
 *  character outside the basic plane is one, where a string's length counts it twice. */
export function longerThan(text: string, max: number): boolean {
  if (text.length <= max) return false;
  let chars = 0;
  for (const _ of text) if (++chars > max) return true;
  return false;
}

/** A folder that cannot be sent as it is: the message names what stopped the read. */
export class Stopped extends Error {}

/** A picked folder as a check or a save takes it: each file's path inside it and its text,
 *  and the paths left out. The Library's folder rule decides what is left out: a path with a
 *  part that starts with a dot, and a `__MACOSX` folder, each listed once at its topmost
 *  part (a folder ends in `/`). A file that cannot be read, is not UTF-8 text or holds more
 *  than the server takes stops the read. */
export async function readFolder(picked: File[]): Promise<{ files: SkillFile[]; leftOut: string[] }> {
  const kept: { file: File; path: string }[] = [];
  const leftOut = new Set<string>();
  for (const file of picked) {
    const parts = ((file as File & { webkitRelativePath?: string }).webkitRelativePath || file.name).split("/");
    // The picker's path starts with the picked folder's own name; a package's start inside it.
    if (parts.length > 1) parts.shift();
    const last = parts.length - 1;
    const at = parts.findIndex((part, i) => (i < last ? hiddenFolder(part) : part.startsWith(".")));
    if (at < 0) kept.push({ file, path: parts.join("/") });
    else leftOut.add(parts.slice(0, at + 1).join("/") + (at < last ? "/" : ""));
  }
  if (kept.length > MAX_FILES)
    throw new Stopped(
      `The folder holds ${kept.length.toLocaleString()} files, and a check takes ${MAX_FILES} at most. Nothing was sent.`,
    );
  const utf8 = new TextDecoder("utf-8", { fatal: true, ignoreBOM: true });
  const files: SkillFile[] = [];
  for (const { file, path } of kept) {
    const tooLarge = `${path} is larger than a skill's file can be. Nothing was sent.`;
    if (file.size > MAX_FILE_BYTES) throw new Stopped(tooLarge);
    // A read that fails and bytes that are not text are two stops: each names its own cause.
    let bytes: ArrayBuffer;
    try {
      bytes = await file.arrayBuffer();
    } catch {
      throw new Stopped(`${path} could not be read. Nothing was sent.`);
    }
    let text: string;
    try {
      text = utf8.decode(bytes);
    } catch {
      throw new Stopped(`${path} is not UTF-8 text. Nothing was sent.`);
    }
    if (longerThan(text, MAX_FILE_CHARS)) throw new Stopped(tooLarge);
    files.push({ path, text });
  }
  files.sort((a, b) => (a.path < b.path ? -1 : a.path > b.path ? 1 : 0));
  return { files, leftOut: [...leftOut].sort() };
}

type Check =
  | { phase: "reading" }
  | { phase: "stopped"; message: string }
  | { phase: "checking"; leftOut: string[] }
  | { phase: "failed"; error: unknown; leftOut: string[] }
  | { phase: "report"; report: SkillCheckResponse; leftOut: string[] };

/** The page's "Check a folder" button, its folder picker and the dialog that shows the
 *  answer. It stays in view with its reason for an account that cannot run the check. */
export function CheckFolder() {
  const identity = useIdentity();
  const whoami = useStore((s) => s.whoami);
  const roleRead = useNamespaceRoleRead(identity.namespace);
  const reason =
    callReason("skill.check", roleRead, whoami, identity.namespace) ??
    (canPickFolder ? null : "This browser cannot pick a folder.");
  const input = useRef<HTMLInputElement | null>(null);
  const [check, setCheck] = useState<Check | null>(null);
  // The check in flight: closing the dialog, or picking again, drops its answer.
  const run = useRef<AbortController | null>(null);
  useEffect(() => () => run.current?.abort(), []);

  const start = async (picked: File[]) => {
    run.current?.abort();
    const mine = new AbortController();
    run.current = mine;
    const live = () => run.current === mine && !mine.signal.aborted;
    setCheck({ phase: "reading" });
    let folder: Awaited<ReturnType<typeof readFolder>>;
    try {
      folder = await readFolder(picked);
    } catch (e) {
      if (live()) setCheck({ phase: "stopped", message: e instanceof Stopped ? e.message : humanizeError(e) });
      return;
    }
    if (!live()) return;
    setCheck({ phase: "checking", leftOut: folder.leftOut });
    try {
      const report = await checkSkill(identity, folder.files, { signal: mine.signal });
      if (live()) setCheck({ phase: "report", report, leftOut: folder.leftOut });
    } catch (e) {
      if (live()) setCheck({ phase: "failed", error: e, leftOut: folder.leftOut });
    }
  };
  const close = () => {
    run.current?.abort();
    setCheck(null);
  };

  return (
    <>
      <Unavailable reason={reason}>
        <Button type="secondary" htmlType="button" iconLeft="folder-open" onClick={() => input.current?.click()}>
          Check a folder
        </Button>
      </Unavailable>
      <input
        aria-label="Choose a folder to check"
        ref={(el) => {
          input.current = el;
          // React passes no `webkitdirectory`: set it on the element.
          el?.setAttribute("webkitdirectory", "");
        }}
        type="file"
        className="hidden"
        onChange={(e) => {
          const picked = Array.from(e.target.files ?? []);
          e.target.value = "";
          if (picked.length > 0) void start(picked);
        }}
      />
      <Modal
        open={check !== null}
        onOpenChange={(o) => {
          if (!o) close();
        }}
        title="Check a folder"
        className="max-w-[720px] w-full"
        initialFocus="dialog"
      >
        {/* Mounted with the dialog, so the verdict is said when the answer lands. */}
        <span role="status" className="sr-only">
          {check?.phase === "report" ? verdict(check.report) : ""}
        </span>
        {check?.phase === "reading" && <Loading label="Reading the folder" />}
        {check?.phase === "checking" && <Loading label="Checking the folder" />}
        {check?.phase === "stopped" && <Alert role="alert" state="danger" text={check.message} />}
        {/* A check that failed is an error, never a report with nothing in it. */}
        {check?.phase === "failed" &&
          (isOpAbsent(check.error) ? (
            <NotServed />
          ) : (
            <Alert
              role="alert"
              state="danger"
              text={
                <>
                  <strong>The folder was not checked.</strong> {humanizeError(check.error, { read: true })}
                </>
              }
            />
          ))}
        {check?.phase === "report" && <Report report={check.report} />}
        {check && "leftOut" in check && check.leftOut.length > 0 && <LeftOut paths={check.leftOut} />}
        <ModalFooter>
          <Button type="secondary" htmlType="button" onClick={close}>
            Close
          </Button>
        </ModalFooter>
      </Modal>
    </>
  );
}

/** Whether the answer accepts the folder: only when the server says so and names no refusal. */
export function accepts(report: SkillCheckResponse): boolean {
  return report.ok === true && (report.refusals ?? []).length === 0;
}

/** The answer's heading. It says what the package rules found, and nothing about whether
 *  the text is safe to follow. */
function verdict(report: SkillCheckResponse): string {
  return accepts(report) ? "This folder is a package Loom accepts" : "This folder is not a package Loom accepts";
}

/** The server's answer: the verdict, then its three lists, then what the folder declares. */
function Report({ report }: { report: SkillCheckResponse }) {
  return (
    <div className="space-y-4">
      <div>
        <SectionHeading level={3} label={verdict(report)} />
        <p className="m-0 text-sm text-text-muted">
          {accepts(report)
            ? "The package rules pass. The check reads the folder's shape, not what its text tells an agent to do."
            : "Each line under Refused is a package rule the folder breaks."}
        </p>
      </div>
      <CheckLists report={report} />
      <MetaList>
        <MetaRow label="Name" mono>
          {report.name || "—"}
        </MetaRow>
        <MetaRow label="Description">{report.description || "—"}</MetaRow>
        <MetaRow label="Hash" mono className="break-all">
          {report.content_sha256 || "—"}
        </MetaRow>
      </MetaList>
    </div>
  );
}

/** The check's three lists: the rules the text breaks, what a reviewer may want to read,
 *  and the operations it names. `refused` names the first list: beside a save, a rule that
 *  refuses is what blocks it. */
export function CheckLists({ report, refused = "Refused" }: { report: SkillCheckResponse; refused?: string }) {
  return (
    <section aria-labelledby="skill-check-checks">
      <SectionHeading id="skill-check-checks" level={3} label="Checks" />
      <div className="space-y-3">
        <Notes label={refused} notes={report.refusals ?? []} none="No package rule refuses it." />
        <Notes label="Worth a look" notes={report.findings ?? []} none="Nothing to look at." />
        <Operations operations={report.operations ?? []} />
      </div>
    </section>
  );
}

/** The level of a list's heading: 4 under the "Checks" heading, 3 where the list stands
 *  under a page's own section. */
type ListLevel = 3 | 4;

/** The section of docs/features/skills.md that says what to do about a finding, by the
 *  finding's code: its anchor on that page. A code without a section has no entry. */
export const FINDING_DOCS: Record<string, string> = {
  builtin_name: "add-a-skill-beside-a-built-in-skill",
  builtin_text: "add-a-skill-beside-a-built-in-skill",
  literal_namespace: "name-the-namespace-in-a-skill",
  unknown_argument: "an-argument-the-operation-does-not-take",
};

/** One list of the server's notes: each is its sentence, which names the file and the line,
 *  and the rule's code, then a link to the code's docs section when it has one. */
export function Notes({
  label,
  notes,
  none,
  level = 4,
}: {
  label: string;
  notes: SkillNote[];
  none: string;
  level?: ListLevel;
}) {
  return (
    <div>
      <SectionHeading level={level} label={label} count={notes.length} />
      {notes.length === 0 ? (
        <p className="m-0 text-sm text-text-muted">{none}</p>
      ) : (
        <ul aria-label={label} className="space-y-1 text-sm">
          {notes.map((n, i) => (
            <li key={`${n.code}:${n.path}:${n.line}:${i}`} className="wrap-anywhere">
              {n.message} <span className="font-mono text-xs text-text-muted">{n.code}</span>
              {Object.hasOwn(FINDING_DOCS, n.code) && (
                <>
                  {" "}
                  <ExternalLink size="sm" href={docsUrl("features/skills.md", FINDING_DOCS[n.code])}>
                    What to do
                  </ExternalLink>
                </>
              )}
            </li>
          ))}
        </ul>
      )}
    </div>
  );
}

/** The operations and tools the folder's text names, each at its first mention. A name the
 *  build holds is marked with the least role a call needs, with a badge when MCP does not
 *  serve it, and with the toolsets that list it; one the build does not hold is marked as
 *  such. A name stored with a saved revision has no place in the text, and shows without
 *  one. */
export function Operations({ operations, level = 4 }: { operations: SkillOperation[]; level?: ListLevel }) {
  const label = "Operations it names";
  return (
    <div>
      <SectionHeading level={level} label={label} count={operations.length} />
      {operations.length === 0 ? (
        <p className="m-0 text-sm text-text-muted">Its text names none.</p>
      ) : (
        <ul aria-label={label} className="space-y-1 text-sm">
          {operations.map((o) => (
            <li key={`${o.kind}:${o.name}`} className="flex flex-wrap items-center gap-x-2 gap-y-1">
              <span className="font-mono break-all">{o.name}</span>
              {o.required_role && <span className="text-xs text-text-muted">{roleNeeded(o.required_role)}</span>}
              {o.mcp === "none" && <Badge text={NOT_OVER_MCP} state="warning" size="sm" />}
              {(o.toolsets ?? []).length > 0 && (
                <span className="text-xs text-text-muted">
                  {IN_TOOLSETS}
                  <span className="font-mono">{(o.toolsets ?? []).join(", ")}</span>
                </span>
              )}
              {o.path && (
                <span className="font-mono text-xs text-text-muted break-all">
                  {o.path}:{o.line}
                </span>
              )}
              {!o.known && <Badge text="not held by this server's build" state="neutral" size="sm" />}
            </li>
          ))}
        </ul>
      )}
    </div>
  );
}

/** What the folder rule kept out of what was sent, so nothing is left out unsaid. */
export function LeftOut({ paths }: { paths: string[] }) {
  return (
    <div className="mt-4">
      <SectionHeading level={3} label="Not sent" count={paths.length} />
      <p className="m-0 mb-1 text-sm text-text-muted">
        A path with a part that starts with a dot, and an archive tool's own folder, is left out.
      </p>
      <ul aria-label="Not sent" className="space-y-0.5 text-xs">
        {paths.map((p) => (
          <li key={p} className="font-mono break-all">
            {p}
          </li>
        ))}
      </ul>
    </div>
  );
}
