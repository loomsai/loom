/**
 * A repository's Markdown files as documents, on its card under the attached documents:
 * the option `code.repo.set_documents` stores on the repository's trunk code namespace, and
 * what the last ingest pass that brought the files over left.
 *
 * A maintainer sets the switch, the path globs and the link template, and saves; turning it
 * off asks first, because the pass then retires the documents it wrote. Everyone else who
 * reads the card sees the same state with the switch off-limits. A refusal is shown under
 * the form, which keeps what was typed. A stored save leaves the focus on the switch: Save
 * is disabled on the clean form and cannot hold it. A server that does not serve the op
 * sends no `documents` on its repository rows (the card then renders no section) or answers
 * the save as an absent op, which removes the section.
 *
 * Where the server serves the anchor options, a maintainer also sets Automatic anchors, the
 * excluded paths and how a body-only code change marks a section; a server without them
 * shows the form above unchanged. With the documents off, where the server words what
 * turning them on does (`enable_effects`) and the repository's files have an address (a
 * `repo_id`), the card states it: a maintainer turns them on with Turn on repository
 * documents, and anyone else is told who can.
 */
import { useEffect, useId, useRef, useState } from "react";
import { Button } from "@clickhouse/click-ui/Button";
import { Select } from "@clickhouse/click-ui/Select";
import { Switch } from "@clickhouse/click-ui/Switch";
import { TextAreaField } from "@clickhouse/click-ui/TextAreaField";
import { TextField } from "@clickhouse/click-ui/TextField";
import { setCodeRepoDocuments, type CodeRepoAnchorOptions, type CodeRepoDocuments } from "../api";
import { confirmAction } from "../components/ConfirmDialog";
import { enableEffects, turnOnDocuments } from "../components/docs/turnOnDocuments";
import { toast } from "../components/Toast";
import { Alert, fieldError } from "../components/ui";
import { needsMaintainer } from "../lib/callReason";
import { humanizeError } from "../lib/errorWords";
import { fmtInt } from "../lib/format";
import { isOpAbsent } from "../lib/opAbsent";
import { docsText } from "../lib/docsText";
import { notApplied } from "../lib/notApplied";

const MARKDOWN_DOCUMENTS = "Markdown files as documents";
const OFF_CONFIRM = "The documents made from this repository's files are removed from search.";
// The op's bound on the option's globs, and on the exclusion globs.
const MAX_PATHS = 20;
const MAX_EXCLUDE = 20;
const ANCHOR_FIELDS = ["auto_anchors", "auto_anchor_exclude", "body_marks"];

/** The option as the form holds it: the globs one per line. The anchor options are null
 *  where the server serves none. */
interface Option {
  enabled: boolean;
  paths: string;
  link_template: string;
  auto_anchors: boolean | null;
  exclude: string;
  body_marks: "demote" | "label" | null;
}

/** The option as the op stores it. */
export type StoredOption = Pick<CodeRepoDocuments, "enabled" | "paths" | "link_template"> & CodeRepoAnchorOptions;

const optionOf = (o: StoredOption): Option => ({
  enabled: o.enabled,
  paths: o.paths.join("\n"),
  link_template: o.link_template,
  auto_anchors: o.auto_anchors ?? null,
  exclude: (o.auto_anchor_exclude ?? []).join("\n"),
  body_marks: o.body_marks ?? null,
});

const sameForm = (x: Option, y: Option): boolean =>
  x.enabled === y.enabled &&
  x.paths === y.paths &&
  x.link_template === y.link_template &&
  x.auto_anchors === y.auto_anchors &&
  x.exclude === y.exclude &&
  x.body_marks === y.body_marks;

const globsOf = (text: string) =>
  text
    .split("\n")
    .map((p) => p.trim())
    .filter(Boolean);

/** The anchor options to send: none where the server serves none. */
const anchorOptions = (o: Option): CodeRepoAnchorOptions =>
  o.auto_anchors === null
    ? {}
    : { auto_anchors: o.auto_anchors, auto_anchor_exclude: globsOf(o.exclude), body_marks: o.body_marks ?? "demote" };

const storedOf = (out: StoredOption): StoredOption => ({
  enabled: out.enabled,
  paths: out.paths,
  link_template: out.link_template,
  ...(out.auto_anchors === undefined
    ? {}
    : { auto_anchors: out.auto_anchors, auto_anchor_exclude: out.auto_anchor_exclude, body_marks: out.body_marks }),
});

export function sameOption(a: StoredOption, b: StoredOption): boolean {
  return sameForm(optionOf(a), optionOf(b));
}

/** "1,234 files are documents, at commit 0123456789ab", then the files left out. */
function PassLine({ entry }: { entry: CodeRepoDocuments }) {
  if (!entry.head) return <p className="text-xs text-text-muted">The next ingest pass brings the files over.</p>;
  const count = entry.count === 1 ? "1 file is a document" : `${fmtInt(entry.count)} files are documents`;
  return (
    <p className="text-xs text-text-muted tabular-nums">
      {`${count}, at commit ${entry.head.slice(0, 12)}`}
      {entry.left_out > 0 && (
        <span>{` · ${fmtInt(entry.left_out)} left out: the paths select more files than one repository may hold as documents`}</span>
      )}
    </p>
  );
}

export function RepoMarkdownDocuments({
  org,
  namespace,
  repo,
  entry,
  editable,
  busy,
  onSaved,
}: {
  org: string;
  /** The repository's trunk code namespace, where the option and the documents live. */
  namespace: string;
  repo: string;
  entry: CodeRepoDocuments;
  /** The caller may call `code.repo.set_documents` there. */
  editable: boolean;
  /** Another write of the card is out. */
  busy: boolean;
  /** The option was stored: the op's answer. */
  onSaved: (stored: StoredOption) => void;
}) {
  // The stored option. The repositories listing serves it from a cached status, so after a
  // save the form keeps the op's answer instead of the row, and the card hands the answer
  // back in `entry` while the row says an option a save here replaced.
  const [saved, setSaved] = useState<Option>(() => optionOf(entry));
  const [draft, setDraft] = useState<Option>(saved);
  const [saving, setSaving] = useState(false);
  const [error, setError] = useState("");
  const [absent, setAbsent] = useState(false);
  const id = useId();
  const toggle = useRef<HTMLButtonElement>(null);
  // The op stored the option: read after the commit that clears `saving`, which is the one
  // that enables the switch again.
  const justStored = useRef(false);
  useEffect(() => {
    if (saving || !justStored.current) return;
    justStored.current = false;
    // Lost: on nothing, on the body, or still on the disabled Save. A focus the person
    // moved to an enabled control while the save ran stays there.
    const active = document.activeElement;
    if (!active || active === document.body || active.matches(":disabled")) toggle.current?.focus();
  }, [saving]);
  if (absent) return null;

  // The fields show only while the switch is on; off, the stored paths and template stand.
  const fields = draft.enabled ? draft : saved;
  const paths = globsOf(fields.paths);
  const link = fields.link_template.trim();
  const tooMany = paths.length > MAX_PATHS ? `At most ${MAX_PATHS} paths; this is ${paths.length}.` : "";
  const excluded = globsOf(draft.exclude);
  const tooManyExcluded = excluded.length > MAX_EXCLUDE ? docsText("ui.settings.excluded_too_many") : "";
  const anchors = saved.auto_anchors !== null;
  const dirty =
    draft.enabled !== saved.enabled ||
    paths.join("\n") !== saved.paths ||
    link !== saved.link_template ||
    draft.auto_anchors !== saved.auto_anchors ||
    excluded.join("\n") !== saved.exclude ||
    draft.body_marks !== saved.body_marks;
  const off = busy || saving;
  // With the documents off, the server says what turning them on does.
  const effects = saved.enabled ? "" : enableEffects(entry);

  // An untouched form follows the row: the listing serves the option from a cached status,
  // and the page reads the repositories again on a timer and after each write of the card.
  const listed = optionOf(entry);
  if (!dirty && !saving && !sameForm(listed, saved)) {
    setSaved(listed);
    setDraft(listed);
  }

  const save = async () => {
    if (
      saved.enabled &&
      !draft.enabled &&
      !(await confirmAction({
        title: `Turn off Markdown files as documents for ${repo}?`,
        message: OFF_CONFIRM,
        confirmLabel: "Turn off",
        danger: true,
      }))
    )
      return;
    await store(() =>
      setCodeRepoDocuments(org, namespace, {
        enabled: draft.enabled,
        paths,
        link_template: link,
        ...anchorOptions({ ...draft, exclude: excluded.join("\n") }),
      }),
    );
  };

  // Writes the option and takes the answer as stored; null from a turn-on the person
  // cancelled. A field the server ignored is said, and the answer is still what it stored.
  const store = async (write: () => Promise<(StoredOption & { ignored_args?: string[] }) | null>) => {
    setSaving(true);
    setError("");
    try {
      const out = await write();
      if (!out) return;
      justStored.current = true;
      const stored = storedOf(out);
      const next = optionOf(stored);
      setSaved(next);
      setDraft(next);
      const ignored = notApplied(out, ANCHOR_FIELDS);
      if (ignored.length) setError(docsText("ui.not_saved_write", { field: ignored[0] }));
      toast(
        next.enabled
          ? `The next ingest pass of ${repo} brings its Markdown files over as documents`
          : `The next ingest pass of ${repo} removes the documents made from its files`,
        "ok",
      );
      onSaved(stored);
    } catch (e) {
      if (isOpAbsent(e)) setAbsent(true);
      else setError(humanizeError(e));
    } finally {
      setSaving(false);
    }
  };

  return (
    <section
      aria-label={MARKDOWN_DOCUMENTS}
      aria-busy={saving || undefined}
      className="mt-3 space-y-2 border-t border-border pt-3"
    >
      <Switch
        ref={toggle}
        checked={draft.enabled}
        onCheckedChange={(on) => setDraft((d) => ({ ...d, enabled: on === true }))}
        disabled={!editable || off}
        aria-describedby={editable ? undefined : `${id}-why`}
        label={MARKDOWN_DOCUMENTS}
        orientation="horizontal"
        dir="start"
      />
      {!editable && (
        <p id={`${id}-why`} className="text-xs text-text-muted">
          {needsMaintainer(repo)}
        </p>
      )}
      {editable && draft.enabled && (
        <div className="max-w-2xl space-y-2">
          <div>
            <TextAreaField
              id={`${id}-paths`}
              label="Paths"
              rows={3}
              value={draft.paths}
              onChange={(v) => setDraft((d) => ({ ...d, paths: v }))}
              disabled={off}
              placeholder="**/*.md"
              aria-describedby={`${id}-paths-help`}
              {...fieldError(`${id}-paths-error`, tooMany)}
            />
            <p id={`${id}-paths-help`} className="mt-1 text-xs text-text-muted">
              One glob per line, at most {MAX_PATHS}, relative to the repository root; none selects every .md file. Only
              .md and .markdown files become documents.
            </p>
          </div>
          <div>
            <TextField
              id={`${id}-link`}
              label="Link template"
              value={draft.link_template}
              onChange={(v) => setDraft((d) => ({ ...d, link_template: v }))}
              disabled={off}
              placeholder="https://github.com/owner/name/blob/{commit}/{path}"
              aria-describedby={`${id}-link-help`}
            />
            <p id={`${id}-link-help`} className="mt-1 text-xs text-text-muted">
              An https URL. <code>{"{branch}"}</code>, <code>{"{path}"}</code> and <code>{"{commit}"}</code> stand for
              the branch, the file&apos;s path and the commit the file was read at. Empty: the documents carry no link.
            </p>
          </div>
        </div>
      )}
      {!editable && saved.enabled && (
        <p className="text-xs text-text-muted break-words">
          Paths: <span className="font-mono">{entry.paths.join(", ")}</span>
          {entry.link_template && (
            <>
              {" "}
              · link template: <span className="font-mono">{entry.link_template}</span>
            </>
          )}
        </p>
      )}
      {editable && anchors && (
        <div className="max-w-2xl space-y-2">
          <Switch
            checked={draft.auto_anchors === true}
            onCheckedChange={(on) => setDraft((d) => ({ ...d, auto_anchors: on === true }))}
            disabled={off}
            aria-describedby={`${id}-auto-help`}
            label={docsText("ui.settings.auto_anchors")}
            orientation="horizontal"
            dir="start"
          />
          <p id={`${id}-auto-help`} className="text-xs text-text-muted">
            {docsText("ui.settings.repo_auto_anchors_hint")}
          </p>
          <div>
            <TextAreaField
              id={`${id}-exclude`}
              label={docsText("ui.settings.excluded_paths")}
              rows={4}
              value={draft.exclude}
              onChange={(v) => setDraft((d) => ({ ...d, exclude: v }))}
              disabled={off}
              aria-describedby={`${id}-exclude-help`}
              {...fieldError(`${id}-exclude-error`, tooManyExcluded)}
            />
            <p id={`${id}-exclude-help`} className="mt-1 text-xs text-text-muted">
              {docsText("ui.settings.excluded_paths_hint")}
            </p>
          </div>
          <Select
            label={docsText("ui.settings.body_marks")}
            value={draft.body_marks ?? "demote"}
            disabled={off}
            onSelect={(v) => setDraft((d) => ({ ...d, body_marks: v === "label" ? "label" : "demote" }))}
            options={[
              { value: "demote", label: docsText("ui.settings.body_demote") },
              { value: "label", label: docsText("ui.settings.body_label") },
            ]}
          />
        </div>
      )}
      {!editable && anchors && saved.exclude && (
        <p className="text-xs text-text-muted break-words">
          {docsText("ui.settings.excluded_paths")}:{" "}
          <span className="font-mono">{globsOf(saved.exclude).join(", ")}</span>
        </p>
      )}
      {saved.enabled && <PassLine entry={entry} />}
      {effects && <p className="text-xs text-text-muted">{effects}</p>}
      {effects && !editable && <p className="text-xs text-text-muted">{docsText("ui.repo.ask_admin", { repo })}</p>}
      {error && <Alert role="alert" state="danger" size="small" text={error} />}
      {editable && (
        <div className="flex flex-wrap items-center gap-2">
          {effects && (
            <Button
              type="primary"
              htmlType="button"
              loading={saving}
              disabled={off}
              onClick={() => void store(() => turnOnDocuments(org, namespace, entry, effects))}
            >
              {docsText("ui.repo.enable")}
            </Button>
          )}
          <Button
            type="secondary"
            htmlType="button"
            loading={saving}
            disabled={off || !dirty || tooMany !== "" || tooManyExcluded !== ""}
            onClick={() => void save()}
          >
            Save
          </Button>
        </div>
      )}
    </section>
  );
}
