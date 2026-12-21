import { useEffect, useId, useMemo, useState } from "react";
import { Select } from "@clickhouse/click-ui/Select";
import { TextAreaField } from "@clickhouse/click-ui/TextAreaField";
import { TextField } from "@clickhouse/click-ui/TextField";
import { tryOntology, type OntologyEntry, type SkippedTerm, type TriedTerm, type TryAnswer } from "../../api/structure";
import { docsCount, docsText, type DocsTextKey } from "../../lib/docsText";
import { ApiError } from "../../lib/errors";
import { humanizeError, refusalLine } from "../../lib/errorWords";
import { fmtInt } from "../../lib/format";
import { isOpAbsent } from "../../lib/opAbsent";
import { Alert, SectionHeading, Unavailable } from "../../components/ui";
import { BusyButton } from "../../components/ui/BusyButton";
import { described, fieldError } from "../../components/ui/fieldError";
import { namesakeRepos, refParts } from "./CodeRefChip";
import { codeForms } from "./LinePreview";

const t = docsText;

/** The try op's bound on a prompt. */
const PROMPT_MAX = 2000;
/** How a match's or a skip's `why` names an alias. */
const ALIAS = "alias:";

/** A skip's reason in a few words, for the summary line. */
const LEFT_OUT: Readonly<Record<string, DocsTextKey>> = {
  common_word_guard: "ui.structure.try.reason.common_word_guard",
  over_budget: "ui.structure.try.reason.over_budget",
  entry_cap: "ui.structure.try.reason.entry_cap",
};

/** A repository a file path can be in: its id, sent as `repo:<id>`, and the name it shows. */
interface TriedRepo {
  id: string;
  label: string;
}

/** The repositories the listed terms' readable refs point into, by name; one whose owner/name
 *  another shares carries its id, as its chips do. */
function refRepositories(entries: readonly OntologyEntry[]): TriedRepo[] {
  const names = new Map<string, string>();
  for (const e of entries)
    e.code_refs.forEach((shown, i) => {
      const id = refParts(e.code_refs_declared[i] ?? "").repo;
      if (id && !names.has(id)) names.set(id, refParts(shown).repo);
    });
  const namesakes = namesakeRepos(entries);
  return [...names]
    .map(([id, name]) => ({ id, label: namesakes.has(name) ? `${name} (repo:${id})` : name }))
    .sort((a, b) => a.label.localeCompare(b.label));
}

const listed = (terms: readonly { name: string }[]) => terms.map((x) => x.name).join(", ");

/** The one line said for an answer: what the prompt delivers, with the terms it leaves out,
 *  then what opening the file adds (or, with no prompt, which terms point at the file). */
function summaryLine(a: TryAnswer, prompted: boolean, path: string): string {
  if (!a.enabled) return t("ui.structure.try.off");
  if (!a.entries) return t("ui.structure.try.no_terms");
  const said: string[] = [];
  if (prompted) {
    const left = a.skipped.map((s) => `${s.name} (${LEFT_OUT[s.reason] ? t(LEFT_OUT[s.reason]) : s.reason})`);
    const leftOut = t("ui.structure.try.left_out", { n: fmtInt(left.length), left: left.join(", ") });
    if (a.matched.length) {
      const fields = { names: listed(a.matched), tokens: fmtInt(a.tokens), budget: fmtInt(a.budget_tokens) };
      const matched = docsCount("ui.structure.try.matched", a.matched.length, fields);
      said.push(left.length ? `${matched}; ${leftOut}.` : `${matched}.`);
    } else
      said.push(
        left.length ? t("ui.structure.try.none_delivered", { left_out: leftOut }) : t("ui.structure.try.no_match"),
      );
  }
  if (path) {
    const files = a.file_matched;
    const fields = { path, names: listed(files) };
    if (files.length)
      said.push(docsCount(prompted ? "ui.structure.try.adds" : "ui.structure.try.points", files.length, fields));
    else said.push(t(prompted ? "ui.structure.try.adds_none" : "ui.structure.try.points_none", fields));
  }
  return said.join(" ");
}

/** Why a skipped term is left out, naming it: a common word's names the key the guard held
 *  and, when no other name of the term matches plain prose, the remedy. */
function skipLine(s: SkippedTerm, budget: number): string {
  if (s.reason === "over_budget")
    return t("ui.structure.try.skip_over_budget", { name: s.name, budget: fmtInt(budget) });
  if (s.reason === "entry_cap") return t("ui.structure.try.skip_entry_cap", { name: s.name });
  // A reason a newer server adds, as it wrote it.
  if (s.reason !== "common_word_guard") return `${s.name}: ${s.reason}`;
  const key = s.why.startsWith(ALIAS) ? s.why.slice(ALIAS.length) : s.name;
  const words = { key, name: s.name, forms: codeForms(key) };
  if (!s.code_only) return t("ui.structure.try.skip_common_named", words);
  return t(
    s.id.startsWith("attribute/") ? "ui.structure.try.skip_common_attribute" : "ui.structure.try.skip_common",
    words,
  );
}

/** How a delivered term matched: its name, an alias, or a code ref pointing at the file. */
function how(why: string): string {
  if (why === "file") return t("ui.structure.try.by_file");
  return why.startsWith(ALIAS)
    ? t("ui.structure.try.by_alias", { alias: why.slice(ALIAS.length) })
    : t("ui.structure.try.by_name");
}

/** One delivery under its heading: the exact block an agent reads, or that it reads none, and
 *  the terms in it with how each came in and its tokens. */
function Delivery({
  heading,
  text,
  caption,
  none,
  terms,
}: {
  heading: string;
  text: string;
  caption: string;
  none: string;
  terms: TriedTerm[];
}) {
  const id = useId();
  return (
    <div>
      <SectionHeading label={heading} level={4} />
      {text ? (
        <figure className="m-0" aria-labelledby={id}>
          <figcaption id={id} className="text-xs text-text-muted">
            {caption}
          </figcaption>
          <pre className="m-0 mt-1 whitespace-pre-wrap break-words rounded bg-surface-2 p-2 font-mono text-xs">
            {text}
          </pre>
        </figure>
      ) : (
        <p className="m-0 text-xs text-text-muted">{none}</p>
      )}
      {terms.length > 0 && (
        <ul className="m-0 mt-1 list-none p-0 text-xs">
          {terms.map((x) => (
            <li key={x.id}>
              {t("ui.structure.try.term", { name: x.name, how: how(x.why), tokens: fmtInt(x.tokens) })}
            </li>
          ))}
        </ul>
      )}
    </div>
  );
}

/** What a try found, headed by its summary line: the prompt's block, then what opening the
 *  file adds, then the terms left out; or that delivery is off, or that no term delivers. */
function Results({ answer: a, prompted, path }: Tried) {
  const summary = <p className="m-0 text-sm">{summaryLine(a, prompted, path)}</p>;
  if (!a.enabled || !a.entries)
    return (
      <div className="space-y-2">
        {summary}
        <p className="m-0 text-xs text-text-muted">
          {t(a.enabled ? "ui.structure.try.no_terms_detail" : "ui.structure.try.off_detail")}
        </p>
      </div>
    );
  return (
    <div className="space-y-3">
      {summary}
      <p className="m-0 text-xs text-text-muted">
        {t(prompted ? "ui.structure.try.first_prompt" : "ui.structure.try.first_file")}
      </p>
      {prompted && (
        <Delivery
          heading={t("ui.structure.try.after_prompt")}
          text={a.text}
          caption={t("ui.structure.try.reads", { tokens: fmtInt(a.tokens), budget: fmtInt(a.budget_tokens) })}
          none={t("ui.structure.try.no_text")}
          terms={a.matched}
        />
      )}
      {path && (
        <Delivery
          heading={t(prompted ? "ui.structure.try.then_opens" : "ui.structure.try.opens", { path })}
          text={a.file_text}
          caption={t("ui.structure.try.reads_file", { tokens: fmtInt(a.file_tokens) })}
          none={t(prompted ? "ui.structure.try.no_file_text_after" : "ui.structure.try.no_file_text")}
          terms={a.file_matched}
        />
      )}
      {a.skipped.length > 0 && (
        <div>
          <SectionHeading label={t("ui.structure.try.left_out_heading")} level={4} />
          <ul className="m-0 list-none space-y-1 p-0 text-xs">
            {a.skipped.map((s) => (
              <li key={s.id}>{skipLine(s, a.budget_tokens)}</li>
            ))}
          </ul>
        </div>
      )}
    </div>
  );
}

/** An answer with what was sent for it. */
interface Tried {
  answer: TryAnswer;
  prompted: boolean;
  path: string;
}

/**
 * Settings → Structure → Try a prompt, under the team vocabulary, folded until opened: what
 * agents would be told for a prompt as the first of a session, and what opening a file then
 * adds, with the exact text. The Repository select shows only when the listed terms' refs
 * point into two or more repositories; with one it is sent without a control, and with none
 * File path is off. A polite live region says each answer's summary line, and only that, so
 * every Try is heard; a refusal of the file's repository shows on its field, which takes the
 * focus so its words are read, and any other failure on the panel's line. A server without
 * the try op (a 404, during an upgrade) hides the panel, and `onGone` takes the focus.
 */
export function TryPrompt({
  scope,
  entries,
  onGone,
}: {
  scope: { org: string; namespace: string };
  /** The listed terms, every status: their refs name the repositories. */
  entries: readonly OntologyEntry[];
  onGone: () => void;
}) {
  const id = useId();
  const [open, setOpen] = useState(false);
  const [prompt, setPrompt] = useState("");
  const [path, setPath] = useState("");
  const [chosen, setChosen] = useState("");
  const [busy, setBusy] = useState(false);
  const [tried, setTried] = useState<Tried | null>(null);
  // Emptied when a try starts, so the same line said again is heard again.
  const [said, setSaid] = useState("");
  const [failed, setFailed] = useState("");
  const [refused, setRefused] = useState<{ field: "path" | "repo"; words: string } | null>(null);
  const [gone, setGone] = useState(false);
  const repos = useMemo(() => refRepositories(entries), [entries]);
  // A refusal moves the focus to its field once the field carries the words, so they are read.
  useEffect(() => {
    if (refused) document.getElementById(`${id}${refused.field}`)?.focus();
  }, [refused, id]);
  if (gone) return null;

  const prompted = prompt.trim() !== "";
  const filePath = repos.length ? path.trim() : "";
  const repo = repos.length === 1 ? `repo:${repos[0].id}` : chosen && `repo:${chosen}`;
  const run = async () => {
    if (busy || (!prompted && !filePath)) return;
    setBusy(true);
    setSaid("");
    setFailed("");
    setRefused(null);
    try {
      const answer = await tryOntology(scope, { prompt: prompted ? prompt : "", filePath, repo: filePath && repo });
      setTried({ answer, prompted, path: filePath });
      setSaid(summaryLine(answer, prompted, filePath));
    } catch (e) {
      setTried(null);
      const reason = e instanceof ApiError && e.status === 422 ? String(e.detail.reason ?? "") : "";
      if (isOpAbsent(e)) {
        onGone();
        setGone(true);
      } else if (reason.startsWith("ref_repository_"))
        setRefused({
          field: repos.length > 1 ? "repo" : "path",
          words: reason === "ref_repository_required" ? t("ui.structure.try.repo_required") : refusalLine(e),
        });
      else setFailed(humanizeError(e, { read: true }));
    } finally {
      setBusy(false);
    }
  };
  const repoError = refused?.field === "repo" ? refused.words : null;

  return (
    <div className="mt-4 border-t border-border pt-3">
      <SectionHeading
        label={t("ui.structure.try.heading")}
        level={3}
        fold={{ open, onToggle: () => setOpen((o) => !o), controls: `${id}body` }}
      />
      {open && (
        <div id={`${id}body`} className="space-y-3">
          <form
            className="space-y-2"
            onSubmit={(event) => {
              event.preventDefault();
              void run();
            }}
          >
            <div>
              <TextAreaField
                id={`${id}prompt`}
                label={t("ui.structure.try.prompt")}
                value={prompt}
                onChange={setPrompt}
                rows={3}
                maxLength={PROMPT_MAX}
                aria-describedby={`${id}prompt-count`}
                aria-keyshortcuts="Control+Enter Meta+Enter"
                // Enter is a newline; Ctrl or Cmd with it tries.
                onKeyDown={(event) => {
                  if (event.key !== "Enter" || !(event.ctrlKey || event.metaKey)) return;
                  event.preventDefault();
                  void run();
                }}
              />
              <p id={`${id}prompt-count`} className="m-0 text-xs tabular-nums text-text-muted">
                {t("ui.structure.try.prompt_count", { n: String(prompt.length) })}
              </p>
            </div>
            <div className="flex flex-wrap items-start gap-2">
              <div className="min-w-0 flex-1">
                <TextField
                  id={`${id}path`}
                  label={t("ui.structure.try.path")}
                  value={path}
                  onChange={(text) => {
                    setPath(text);
                    setRefused(null);
                  }}
                  disabled={!repos.length}
                  {...described(
                    `${id}path-hint`,
                    fieldError(`${id}path-error`, refused?.field === "path" ? refused.words : null),
                  )}
                />
                <p id={`${id}path-hint`} className="m-0 mt-1 text-xs text-text-muted">
                  {t(repos.length ? "ui.structure.try.path_hint" : "ui.structure.try.path_none")}
                </p>
              </div>
              {repos.length > 1 && (
                <div className="w-64">
                  <Select
                    id={`${id}repo`}
                    label={t("ui.structure.try.repo")}
                    value={chosen || undefined}
                    placeholder={t("ui.structure.try.repo_choose")}
                    onSelect={(value) => {
                      setChosen(value);
                      setRefused(null);
                    }}
                    error={repoError ? <span id={`${id}repo-error`}>{repoError}</span> : undefined}
                    triggerProps={
                      repoError ? { "aria-invalid": true, "aria-describedby": `${id}repo-error` } : undefined
                    }
                  >
                    {repos.map((r) => (
                      <Select.Item key={r.id} value={r.id}>
                        {r.label}
                      </Select.Item>
                    ))}
                  </Select>
                </div>
              )}
            </div>
            <Unavailable reason={prompted || filePath ? null : t("ui.structure.try.empty")}>
              <BusyButton type="primary" htmlType="submit" busy={busy}>
                {t(busy ? "ui.structure.try.trying" : "ui.structure.try.try")}
              </BusyButton>
            </Unavailable>
          </form>
          <p role="status" className="sr-only">
            {said}
          </p>
          {failed && <Alert role="alert" state="danger" text={failed} />}
          {tried && <Results {...tried} />}
          <p className="m-0 text-xs text-text-muted">{t("ui.structure.try.footnote")}</p>
        </div>
      )}
    </div>
  );
}
