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
 *
 * Where the server serves the placement fields, a maintainer also picks where the documents
 * go: the repository's code namespace or a collection they administer (the only ones
 * offered), how the link's `{doc_path}` names a file on a rendered documentation site, and
 * how many directories become `path:` facets. The card says while a collection takes no
 * documents, and while documents still leave a collection the option no longer names: the
 * repository can be removed only once they are gone.
 */
import { useEffect, useId, useRef, useState } from "react";
import { Button } from "@clickhouse/click-ui/Button";
import { Select } from "@clickhouse/click-ui/Select";
import { Switch } from "@clickhouse/click-ui/Switch";
import { TextAreaField } from "@clickhouse/click-ui/TextAreaField";
import { TextField } from "@clickhouse/click-ui/TextField";
import {
  listCollections,
  setCodeRepoDocuments,
  type CodeRepoAnchorOptions,
  type CodeRepoDocuments,
  type CodeRepoPlacement,
  type CollectionEntry,
} from "../api";
import { confirmAction } from "../components/ConfirmDialog";
import { enableEffects, turnOnDocuments } from "../components/docs/turnOnDocuments";
import { toast } from "../components/Toast";
import { Alert, fieldError } from "../components/ui";
import { needsMaintainer } from "../lib/callReason";
import { useStore } from "../lib/state";
import { humanizeError } from "../lib/errorWords";
import { fmtInt } from "../lib/format";
import { isOpAbsent } from "../lib/opAbsent";
import { docsText } from "../lib/docsText";
import { notApplied, notAppliedLine } from "../lib/notApplied";
import { COLLECTIONS_PAGES, collectionTitle } from "../lib/collections";

const MARKDOWN_DOCUMENTS = "Markdown files as documents";
const OFF_CONFIRM = "The documents made from this repository's files are removed from search.";
// The op's bound on the option's globs, and on the exclusion globs.
const MAX_PATHS = 20;
const MAX_EXCLUDE = 20;
// The op's bounds on the link rules and the path facets.
const MAX_INDEX_NAMES = 8;
const MAX_PATH_SEGMENTS = 8;
const EXTENSION = /^(keep|\.[A-Za-z0-9]{1,16}|)$/;
// The select's value for the repository's own code namespace: no collection is named so.
const CODE_NAMESPACE = ":code";
const LEAVING = "Leaving a collection: the next ingest pass removes the documents from the collection they left.";
// Only with the documents off: while the option names a collection, removal is refused.
const LEAVING_OFF = " Then the repository can be removed.";
const UNAVAILABLE =
  "The collection takes no documents now (deleted, inactive or a person's own): the ingest pass writes and removes none until it is back, or another target is saved.";
// The words each field's control shows, for a save an older server ignored.
const FIELD_LABELS = {
  auto_anchors: docsText("ui.settings.auto_anchors"),
  auto_anchor_exclude: docsText("ui.settings.excluded_paths"),
  body_marks: docsText("ui.settings.body_marks"),
  collection: "Collection",
  link_strip_prefix: "Strip prefix",
  link_extension: "Link extension",
  link_index_names: "Index names",
  path_tag_segments: "Path facets",
};
// The key of the form that holds each field the server may not serve.
const FIELD_KEYS = {
  auto_anchors: "auto_anchors",
  auto_anchor_exclude: "exclude",
  body_marks: "body_marks",
  collection: "collection",
  link_strip_prefix: "strip",
  link_extension: "extension",
  link_index_names: "index",
  path_tag_segments: "segments",
} as const satisfies Record<keyof CodeRepoAnchorOptions | keyof CodeRepoPlacement, keyof Option>;

/** The option as the form holds it: the globs one per line, the index names comma
 *  separated. The anchor options, and the collection, are null where the server serves
 *  none. */
interface Option {
  enabled: boolean;
  paths: string;
  link_template: string;
  auto_anchors: boolean | null;
  exclude: string;
  body_marks: "demote" | "label" | null;
  collection: string | null;
  strip: string;
  extension: string;
  index: string;
  segments: string;
}

/** The option as the op stores it. */
export type StoredOption = Pick<CodeRepoDocuments, "enabled" | "paths" | "link_template"> &
  CodeRepoAnchorOptions &
  CodeRepoPlacement;

const optionOf = (o: StoredOption): Option => ({
  enabled: o.enabled,
  paths: o.paths.join("\n"),
  link_template: o.link_template,
  auto_anchors: o.auto_anchors ?? null,
  exclude: (o.auto_anchor_exclude ?? []).join("\n"),
  body_marks: o.body_marks ?? null,
  collection: o.collection ?? null,
  strip: o.link_strip_prefix ?? "",
  extension: o.link_extension ?? "keep",
  index: (o.link_index_names ?? []).join(", "),
  segments: String(o.path_tag_segments ?? 0),
});

const sameForm = (x: Option, y: Option): boolean =>
  x.enabled === y.enabled &&
  x.paths === y.paths &&
  x.link_template === y.link_template &&
  x.auto_anchors === y.auto_anchors &&
  x.exclude === y.exclude &&
  x.body_marks === y.body_marks &&
  x.collection === y.collection &&
  x.strip === y.strip &&
  x.extension === y.extension &&
  x.index === y.index &&
  x.segments === y.segments;

const globsOf = (text: string) =>
  text
    .split("\n")
    .map((p) => p.trim())
    .filter(Boolean);

const namesOf = (text: string) =>
  text
    .split(",")
    .map((n) => n.trim())
    .filter(Boolean);

/** The anchor options to send: none where the server serves none. */
const anchorOptions = (o: Option): CodeRepoAnchorOptions =>
  o.auto_anchors === null
    ? {}
    : { auto_anchors: o.auto_anchors, auto_anchor_exclude: globsOf(o.exclude), body_marks: o.body_marks ?? "demote" };

/** The placement to send: none where the server serves none. The collection only when the
 *  person changed it: a save of anything else keeps the stored one. */
const placementOf = (o: Option, saved: Option): CodeRepoPlacement =>
  o.collection === null
    ? {}
    : {
        ...(o.collection === saved.collection ? {} : { collection: o.collection }),
        link_strip_prefix: o.strip.trim(),
        link_extension: o.extension.trim(),
        link_index_names: namesOf(o.index),
        path_tag_segments: Number(o.segments),
      };

/** Why the link rules or the path facets are not ones the op stores; "" when they are. */
function placementProblem(o: Option): { extension: string; index: string; segments: string } {
  const names = namesOf(o.index);
  const segments = Number(o.segments);
  return {
    extension: EXTENSION.test(o.extension.trim())
      ? ""
      : "keep, empty, or a dot and 1-16 letters or digits, such as .html",
    index:
      names.length > MAX_INDEX_NAMES || names.some((n) => n.length > 64 || n.includes("/"))
        ? `At most ${MAX_INDEX_NAMES} names of at most 64 characters, with no "/".`
        : "",
    segments:
      o.segments.trim() !== "" && Number.isInteger(segments) && segments >= 0 && segments <= MAX_PATH_SEGMENTS
        ? ""
        : `A whole number from 0 to ${MAX_PATH_SEGMENTS}.`,
  };
}

const storedOf = (out: StoredOption): StoredOption => ({
  enabled: out.enabled,
  paths: out.paths,
  link_template: out.link_template,
  ...(out.auto_anchors === undefined
    ? {}
    : { auto_anchors: out.auto_anchors, auto_anchor_exclude: out.auto_anchor_exclude, body_marks: out.body_marks }),
  ...(out.collection === undefined
    ? {}
    : {
        collection: out.collection,
        link_strip_prefix: out.link_strip_prefix,
        link_extension: out.link_extension,
        link_index_names: out.link_index_names,
        path_tag_segments: out.path_tag_segments,
      }),
});

export function sameOption(a: StoredOption, b: StoredOption): boolean {
  return sameForm(optionOf(a), optionOf(b));
}

/** "1,234 files are documents in col-handbook, at commit 0123456789ab", then the files left
 *  out. The collection is named when it holds them and the caller reads it. */
function PassLine({ entry, trunk }: { entry: CodeRepoDocuments; trunk: string }) {
  if (!entry.head) return <p className="text-xs text-text-muted">The next ingest pass brings the files over.</p>;
  if (!entry.namespace)
    return <p className="text-xs text-text-muted">The documents are in a collection you cannot read.</p>;
  const count = entry.count === 1 ? "1 file is a document" : `${fmtInt(entry.count)} files are documents`;
  const where = entry.namespace && entry.namespace !== trunk ? ` in ${entry.namespace}` : "";
  return (
    <p className="text-xs text-text-muted tabular-nums">
      {`${count}${where}, at commit ${entry.head.slice(0, 12)}`}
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
  focus = 0,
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
  /** Changes each time the page asks to bring the section into view and focus it. */
  focus?: number;
}) {
  const whoami = useStore((s) => s.whoami);
  // The stored option. The repositories listing serves it from a cached status, so after a
  // save the form keeps the op's answer instead of the row, and the card hands the answer
  // back in `entry` while the row says an option a save here replaced.
  const [saved, setSaved] = useState<Option>(() => optionOf(entry));
  const [draft, setDraft] = useState<Option>(saved);
  const [saving, setSaving] = useState(false);
  const [error, setError] = useState("");
  // A save an older server answered without an anchor field: that field stays as edited.
  const [unapplied, setUnapplied] = useState("");
  const [absent, setAbsent] = useState(false);
  const id = useId();
  const toggle = useRef<HTMLButtonElement>(null);
  // The op stored the option: read after the commit that clears `saving`, which is the one
  // that enables the switch again.
  const justStored = useRef(false);
  const section = useRef<HTMLElement>(null);
  useEffect(() => {
    if (!focus) return;
    section.current?.scrollIntoView?.({ block: "nearest" });
    section.current?.focus();
  }, [focus]);
  // The collections the person may write the documents into: those they administer, read
  // once the form offers the choice, through as many pages as the Library reads. Null
  // until read; none when the read failed.
  const placing = editable && draft.enabled && draft.collection !== null;
  const [collections, setCollections] = useState<CollectionEntry[] | null>(null);
  useEffect(() => {
    if (!placing || collections !== null) return;
    const ctrl = new AbortController();
    void (async () => {
      // Pages read from replicas that disagree can list a collection twice: once here.
      const administered = new Map<string, CollectionEntry>();
      let cursor: string | null = null;
      for (let page = 0; page < COLLECTIONS_PAGES; page++) {
        const r = await listCollections(org, { cursor, signal: ctrl.signal });
        for (const c of r.collections) if (c.role === "admin" && !c.personal) administered.set(c.namespace, c);
        cursor = r.next_cursor;
        if (!cursor) break;
      }
      return [...administered.values()];
    })()
      .then((rows) => {
        if (!ctrl.signal.aborted) setCollections(rows);
      })
      .catch(() => {
        if (!ctrl.signal.aborted) setCollections([]);
      });
    return () => ctrl.abort();
  }, [placing, collections, org]);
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
  const placed = saved.collection !== null;
  const problem = placementProblem(draft);
  const invalid = placed && (problem.extension !== "" || problem.index !== "" || problem.segments !== "");
  const dirty =
    draft.enabled !== saved.enabled ||
    paths.join("\n") !== saved.paths ||
    link !== saved.link_template ||
    draft.auto_anchors !== saved.auto_anchors ||
    excluded.join("\n") !== saved.exclude ||
    draft.body_marks !== saved.body_marks ||
    draft.collection !== saved.collection ||
    draft.strip.trim() !== saved.strip ||
    draft.extension.trim() !== saved.extension ||
    namesOf(draft.index).join(", ") !== saved.index ||
    draft.segments.trim() !== saved.segments;
  // The targets offered: the code namespace, the collections the person administers, and
  // the stored one, which a save keeps without asking again.
  const targets = [
    { value: CODE_NAMESPACE, label: "Code namespace" },
    ...(collections ?? []).map((c) => ({ value: c.namespace, label: collectionTitle(c) })),
    ...(saved.collection && !(collections ?? []).some((c) => c.namespace === saved.collection)
      ? [{ value: saved.collection, label: saved.collection }]
      : []),
  ];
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
    const anchor = anchorOptions({ ...draft, exclude: excluded.join("\n") });
    const placement = placementOf(draft, saved);
    await store(
      () =>
        setCodeRepoDocuments(org, namespace, {
          enabled: draft.enabled,
          paths,
          link_template: link,
          ...anchor,
          ...placement,
        }),
      [...Object.keys(anchor), ...Object.keys(placement)],
    );
  };

  // Writes the option and takes the answer as stored; null from a turn-on the person
  // cancelled. An answer that names a field of `sent` (the anchor fields the write carried)
  // as ignored is no success: the server stored the other fields, which the form and the
  // card take, and kept the ignored ones as they were, which the form keeps as edited, so
  // Save sends them again. The form says what was not applied, and no toast says saved.
  const store = async (
    write: () => Promise<(StoredOption & { ignored_args?: string[] }) | null>,
    sent: readonly string[] = [],
  ) => {
    setSaving(true);
    setError("");
    setUnapplied("");
    try {
      const out = await write();
      if (!out) return;
      justStored.current = true;
      const missed = notApplied(out, sent) as (keyof typeof FIELD_KEYS)[];
      const stored: StoredOption = Object.assign(storedOf(out), Object.fromEntries(missed.map((f) => [f, entry[f]])));
      const next = optionOf(stored);
      const edited = Object.fromEntries(missed.map((f) => [FIELD_KEYS[f], draft[FIELD_KEYS[f]]]));
      setSaved(next);
      setDraft({ ...next, ...edited });
      onSaved(stored);
      if (missed.length) {
        setUnapplied(notAppliedLine(missed, { labels: FIELD_LABELS }));
        return;
      }
      toast(
        next.enabled
          ? `The next ingest pass of ${repo} brings its Markdown files over as documents`
          : `The next ingest pass of ${repo} removes the documents made from its files`,
        "ok",
      );
    } catch (e) {
      if (isOpAbsent(e)) setAbsent(true);
      else setError(humanizeError(e));
    } finally {
      setSaving(false);
    }
  };

  return (
    <section
      ref={section}
      tabIndex={-1}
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
          {needsMaintainer(repo, whoami)}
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
              the branch, the file&apos;s path and the commit the file was read at
              {placed && (
                <>
                  ; <code>{"{doc_path}"}</code> for the path on a rendered documentation site, under the link rules
                  below
                </>
              )}
              . Empty: the documents carry no link.
            </p>
          </div>
          {placed && (
            <>
              <div>
                <Select
                  label="Collection"
                  value={draft.collection || CODE_NAMESPACE}
                  disabled={off}
                  onSelect={(v) => setDraft((d) => ({ ...d, collection: v === CODE_NAMESPACE ? "" : v }))}
                  options={targets}
                  triggerProps={{ "aria-describedby": `${id}-collection-help` }}
                />
                <p id={`${id}-collection-help`} className="mt-1 text-xs text-text-muted">
                  Where the documents go: this repository&apos;s code namespace, or a collection you administer. The
                  next ingest pass moves them. Automatic anchors and marks read none of the documents in a collection.
                </p>
              </div>
              <div className="grid gap-2 sm:grid-cols-2">
                <TextField
                  id={`${id}-strip`}
                  label="Strip prefix"
                  value={draft.strip}
                  onChange={(v) => setDraft((d) => ({ ...d, strip: v }))}
                  disabled={off}
                  placeholder="docs/src/"
                  aria-describedby={`${id}-rules-help`}
                />
                <TextField
                  id={`${id}-extension`}
                  label="Link extension"
                  value={draft.extension}
                  onChange={(v) => setDraft((d) => ({ ...d, extension: v }))}
                  disabled={off}
                  placeholder="keep"
                  aria-describedby={`${id}-rules-help`}
                  {...fieldError(`${id}-extension-error`, problem.extension)}
                />
                <TextField
                  id={`${id}-index`}
                  label="Index names"
                  value={draft.index}
                  onChange={(v) => setDraft((d) => ({ ...d, index: v }))}
                  disabled={off}
                  placeholder="README"
                  aria-describedby={`${id}-rules-help`}
                  {...fieldError(`${id}-index-error`, problem.index)}
                />
                <TextField
                  id={`${id}-segments`}
                  label="Path facets"
                  value={draft.segments}
                  onChange={(v) => setDraft((d) => ({ ...d, segments: v }))}
                  disabled={off}
                  inputMode="numeric"
                  aria-describedby={`${id}-rules-help`}
                  {...fieldError(`${id}-segments-error`, problem.segments)}
                />
              </div>
              <p id={`${id}-rules-help`} className="text-xs text-text-muted">
                <code>{"{doc_path}"}</code> is the file&apos;s path without the strip prefix, with <code>.md</code>{" "}
                replaced by the link extension (<code>keep</code> keeps it; empty drops it) and each index name, comma
                separated, written as <code>index</code>: <code>docs/src/a/README.md</code> reads{" "}
                <code>a/index.html</code>. Path facets: how many directories under the strip prefix become{" "}
                <code>path:</code> tags.
              </p>
            </>
          )}
        </div>
      )}
      {!editable && saved.enabled && entry.collection && (
        <p className="text-xs text-text-muted break-words">
          Collection: <span className="font-mono">{entry.collection}</span>
        </p>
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
      {saved.enabled && <PassLine entry={entry} trunk={namespace} />}
      {entry.unavailable === "collection_unavailable" && (
        <Alert role="status" state="warning" size="small" text={UNAVAILABLE} />
      )}
      {entry.leaving && (
        <p className="text-xs text-text-muted">
          {LEAVING}
          {!saved.enabled && LEAVING_OFF}
        </p>
      )}
      {effects && <p className="text-xs text-text-muted">{effects}</p>}
      {effects && !editable && <p className="text-xs text-text-muted">{docsText("ui.repo.ask_admin", { repo })}</p>}
      {unapplied && <Alert role="status" state="warning" size="small" text={unapplied} />}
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
            disabled={off || !dirty || tooMany !== "" || tooManyExcluded !== "" || invalid}
            onClick={() => void save()}
          >
            Save
          </Button>
        </div>
      )}
    </section>
  );
}
