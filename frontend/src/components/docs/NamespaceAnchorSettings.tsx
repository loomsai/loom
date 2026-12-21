import { type ReactNode, useId, useState } from "react";
import { Select } from "@clickhouse/click-ui/Select";
import { Switch } from "@clickhouse/click-ui/Switch";
import type { CodeRepoSummary, DocumentRulesOut } from "../../api";
import { docsText } from "../../lib/docsText";
import { notApplied, notAppliedLine } from "../../lib/notApplied";
import { NO_REPO, repoValue, useReadableRepos } from "../../lib/readableRepos";
import { Alert } from "../ui";

/** One anchor field of a place's document rules, as `namespace.register` and
 *  `collection.document_rules_set` take it. */
export type AnchorRulesPatch = { document_repo: string } | { document_auto_anchors: boolean };

export interface NamespaceAnchorSettingsProps {
  org: string;
  /** The rules `namespace.get` served; absent from a server without them, which shows none. */
  rules: DocumentRulesOut | null | undefined;
  locked: boolean;
  /** Why the fields are locked, for a caller who cannot manage the namespace. */
  lockedReason: string | null;
  /** Saves the one changed field; null when the save failed and the caller said so. */
  save: (patch: AnchorRulesPatch) => Promise<{ ignored_args?: string[] | null } | null>;
  /** The place's other document rules, shown first in the same section. */
  children?: ReactNode;
}

/** The words each anchor field's control shows, for a save an older server ignored. */
const ANCHOR_LABELS = {
  document_auto_anchors: docsText("ui.settings.auto_anchors"),
  document_repo: docsText("ui.settings.document_repo"),
};

/** The listed repository the rules name: by the reference written, else by its name. */
function chosenRepo(rules: DocumentRulesOut, repos: readonly CodeRepoSummary[]): CodeRepoSummary | null {
  if (!rules.document_repo) return null;
  return (
    repos.find((r) => r.repo_key && r.repo_key === rules.document_repo_ref) ??
    repos.find((r) => r.repo === rules.document_repo_name) ??
    null
  );
}

/**
 * A place's rules for its documents' anchors: Automatic anchors, and the repository its
 * documents describe when they name none, with that repository's exclusions read-only.
 * A namespace's Settings dialog and a collection's Document rules dialog both show it,
 * with the place's other rules as its children. Each change saves the one field; a
 * server a release behind that ignores it says so (FR-81) rather than reading as saved.
 */
export function NamespaceAnchorSettings({
  org,
  rules,
  locked,
  lockedReason,
  save,
  children,
}: NamespaceAnchorSettingsProps) {
  const id = useId();
  const [ignored, setIgnored] = useState("");
  // The repositories are read only from a server that serves the rules.
  const repos = useReadableRepos(org, !!rules);
  if (!rules) return null;
  const chosen = chosenRepo(rules, repos);
  const exclusions = chosen?.documents?.auto_anchor_exclude ?? [];
  const send = async (patch: AnchorRulesPatch) => {
    const answer = await save(patch);
    const missed = answer ? notApplied(answer, Object.keys(patch)) : [];
    setIgnored(missed.length ? notAppliedLine(missed, { labels: ANCHOR_LABELS }) : "");
  };
  // A repository named but not listed (the caller cannot read it) keeps its reference.
  const current = chosen ? repoValue(chosen) : rules.document_repo ? rules.document_repo_ref || NO_REPO : NO_REPO;
  const options = [
    { value: NO_REPO, label: docsText("ui.settings.none") },
    ...repos.map((r) => ({ value: repoValue(r), label: r.repo })),
    ...(current !== NO_REPO && !chosen ? [{ value: current, label: rules.document_repo_name || current }] : []),
  ];
  return (
    <section aria-labelledby={`${id}-title`} className="space-y-3 border-t border-border pt-4">
      <h3 id={`${id}-title`} className="m-0 text-xs font-medium text-text">
        {docsText("ui.settings.group")}
      </h3>
      {locked && lockedReason && <p className="m-0 text-xs text-text-muted">{lockedReason}</p>}
      {children}
      <div>
        <Switch
          checked={rules.document_auto_anchors}
          onCheckedChange={(on) => void send({ document_auto_anchors: on === true })}
          disabled={locked}
          aria-describedby={`${id}-auto`}
          label={docsText("ui.settings.auto_anchors")}
          orientation="horizontal"
          dir="start"
        />
        <p id={`${id}-auto`} className="mt-0.5 text-xs text-text-muted">
          {docsText("ui.settings.auto_anchors_hint")}
        </p>
      </div>
      <Select
        label={docsText("ui.settings.document_repo")}
        value={current}
        disabled={locked}
        onSelect={(v) => {
          if (v !== current) void send({ document_repo: v === NO_REPO ? "" : v });
        }}
        options={options}
      />
      {exclusions.length > 0 && (
        <div className="text-xs text-text-muted">
          <p className="m-0">{docsText("ui.settings.exclusions")}</p>
          <ul className="m-0 list-none p-0 font-mono">
            {exclusions.map((g) => (
              <li key={g}>{g}</li>
            ))}
          </ul>
        </div>
      )}
      {ignored && <Alert role="status" state="warning" text={ignored} />}
    </section>
  );
}
