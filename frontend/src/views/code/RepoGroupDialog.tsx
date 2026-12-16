/**
 * Create or edit a repository group: its name, which is fixed once the group exists (the
 * name is its key), its description and its branches. Every branch the caller reads is
 * offered. The server needs maintainer on every member, so a chosen branch the caller does
 * not maintain holds Save back and offers "Ask to maintain" through the page's join dialog.
 * Save sends the version the list read, or 0 to create only, so an edit made meanwhile
 * answers 409 instead of being overwritten.
 */
import { useDeferredValue, useMemo, useState } from "react";
import { Button } from "@clickhouse/click-ui/Button";
import { Checkbox } from "@clickhouse/click-ui/Checkbox";
import { Link } from "@clickhouse/click-ui/Link";
import { SearchField } from "@clickhouse/click-ui/SearchField";
import { TextAreaField } from "@clickhouse/click-ui/TextAreaField";
import { TextField } from "@clickhouse/click-ui/TextField";
import { ApiError, type CodeRepoSummary } from "../../api";
import { GROUP_DESCRIPTION_MAX, MAX_GROUP_MEMBERS, setRepoGroup, type RepositoryGroup } from "../../api/repoGroups";
import { toast } from "../../components/Toast";
import { Alert, fieldError, Unavailable } from "../../components/ui";
import { Modal, ModalFooter } from "../../components/ui/Modal";
import { humanizeError } from "../../lib/errorWords";
import { choices, groupNameProblem, membersProblem } from "../../lib/repoGroups";

/** More branches than this get a filter field. */
const FILTER_FROM = 8;

export function RepoGroupDialog({
  org,
  repos,
  group,
  taken,
  onClose,
  onSaved,
  onStale,
  onRequestMaintainer,
}: {
  org: string;
  /** Every `code.repos` row the caller may see. */
  repos: CodeRepoSummary[];
  /** The group to edit, or null to create one. */
  group: RepositoryGroup | null;
  /** The names of the groups the caller sees. */
  taken: ReadonlySet<string>;
  onClose: () => void;
  /** After a save: the panel closes the dialog and reads the list again. */
  onSaved: () => void;
  /** The group changed since the list was read: the panel reads the list again. */
  onStale: () => void;
  onRequestMaintainer: (row: CodeRepoSummary) => void;
}) {
  const creating = group === null;
  const [name, setName] = useState(group?.repo_group ?? "");
  const [touched, setTouched] = useState(false);
  const [description, setDescription] = useState(group?.description ?? "");
  // In the order chosen: an edit keeps the stored order and appends.
  const [chosen, setChosen] = useState<string[]>(group?.members ?? []);
  const [query, setQuery] = useState("");
  const [busy, setBusy] = useState(false);
  // The server's 409 on create: the name is taken, maybe by a group the caller cannot see.
  const [nameTaken, setNameTaken] = useState<string | null>(null);
  const [error, setError] = useState<string | null>(null);

  const byNs = useMemo(() => new Map(repos.map((r) => [r.namespace, r])), [repos]);
  const rows = useMemo(() => choices(repos, group?.members ?? []), [repos, group]);
  const filter = useDeferredValue(query).trim().toLocaleLowerCase();
  const shown = filter
    ? rows.filter(
        (v) => v.label.toLocaleLowerCase().includes(filter) || v.namespace.toLocaleLowerCase().includes(filter),
      )
    : rows;
  const trimmed = name.trim();
  const nameProblem = creating ? (nameTaken ?? groupNameProblem(trimmed, taken)) : null;
  const problem = nameProblem ?? membersProblem(chosen, byNs);

  const toggle = (namespace: string, on: boolean) =>
    setChosen((c) => (!on ? c.filter((x) => x !== namespace) : c.includes(namespace) ? c : [...c, namespace]));

  const submit = async () => {
    if (problem || busy) return;
    setBusy(true);
    setError(null);
    try {
      const out = await setRepoGroup(org, {
        repo_group: trimmed,
        members: chosen,
        description: description.trim(),
        if_version: group?.version ?? 0,
      });
      toast(`Saved ${trimmed} · ${out.group.members.length} branches`, "ok");
      onSaved();
    } catch (e) {
      if (e instanceof ApiError && e.status === 409 && creating) {
        setNameTaken(`A group named ${trimmed} already exists, possibly one you cannot see. Choose another name.`);
      } else if (e instanceof ApiError && e.status === 409) {
        setError(`${trimmed} changed since you opened it. Close this and open it again.`);
        onStale();
      } else {
        setError(humanizeError(e, { bare: true }));
      }
    } finally {
      setBusy(false);
    }
  };

  const dropped = group?.not_indexed ?? 0;
  return (
    <Modal
      open
      onOpenChange={(v) => {
        if (!v) onClose();
      }}
      title={creating ? "New repository group" : `Edit ${group.repo_group}`}
      description="A search or a caller lookup on the group reads every branch in it. You need to maintain each branch you choose."
      className="max-w-[560px] w-full"
    >
      <form
        className="space-y-4"
        onSubmit={(e) => {
          e.preventDefault();
          void submit();
        }}
      >
        <TextField
          id="repo-group-name"
          label="Name"
          value={name}
          readOnly={!creating}
          onChange={(v) => {
            setName(v);
            setNameTaken(null);
          }}
          onBlur={() => setTouched(true)}
          // Enter clicks Save, and an unavailable Save cancels the click without a word
          // (Unavailable): Enter shows the name's problem as leaving the field does.
          onKeyDown={(e) => {
            if (e.key === "Enter") setTouched(true);
          }}
          placeholder="checkout"
          {...fieldError("repo-group-name-error", (touched || nameTaken) && nameProblem)}
        />
        <div>
          <TextAreaField
            id="repo-group-description"
            label="Description (optional)"
            value={description}
            onChange={setDescription}
            maxLength={GROUP_DESCRIPTION_MAX}
            rows={2}
            aria-describedby="repo-group-description-count"
          />
          <p id="repo-group-description-count" className="mt-1 text-xs text-text-muted tabular-nums">
            {`${description.length} / ${GROUP_DESCRIPTION_MAX}`}
          </p>
        </div>
        <div>
          <div className="mb-1.5 flex items-center justify-between gap-3">
            <span id="repo-group-branches" className="text-xs font-medium text-text-muted">
              Branches
            </span>
            <span className="text-xs text-text-muted tabular-nums">{`${chosen.length} of ${MAX_GROUP_MEMBERS} chosen`}</span>
          </div>
          {rows.length > FILTER_FROM && (
            <div className="mb-2">
              <SearchField
                value={query}
                onChange={setQuery}
                placeholder="Filter branches"
                aria-label="Filter branches"
                // Enter would submit the form, saving the members as they stand.
                onKeyDown={(e) => {
                  if (e.key === "Enter") e.preventDefault();
                }}
              />
            </div>
          )}
          {/* biome-ignore lint/a11y/useSemanticElements: the checklist of branches, named for assistive technology; its checkboxes carry their own labels */}
          <div role="group" aria-labelledby="repo-group-branches">
            {shown.length === 0 ? (
              <p className="m-0 text-xs text-text-muted">{`No branch matches ${query.trim()}.`}</p>
            ) : (
              <div className="max-h-72 overflow-y-auto rounded-xl border border-border divide-y divide-border">
                {shown.map((v) => {
                  const on = chosen.includes(v.namespace);
                  const row = v.row;
                  return (
                    <div key={v.namespace} className="flex flex-wrap items-center gap-x-3 gap-y-1 px-3 py-2 text-sm">
                      <div className="min-w-0 flex-1">
                        <Checkbox
                          checked={on}
                          onCheckedChange={(x) => toggle(v.namespace, x === true)}
                          label={v.label}
                        />
                      </div>
                      {on && row && !v.maintainer && (
                        <Link
                          component="button"
                          type="button"
                          size="sm"
                          aria-label={`Ask to maintain ${v.label}`}
                          onClick={() => onRequestMaintainer(row)}
                        >
                          Ask to maintain
                        </Link>
                      )}
                      <span className="text-xs text-text-muted">
                        {v.maintainer ? "you maintain it" : v.readable ? "you read it" : ""}
                      </span>
                    </div>
                  );
                })}
              </div>
            )}
          </div>
          {dropped > 0 && (
            <p className="mt-1.5 mb-0 text-xs text-text-muted">
              {`Saving drops ${dropped === 1 ? "the member" : `the ${dropped} members`} no longer indexed.`}
            </p>
          )}
        </div>
        {error && <Alert role="alert" state="danger" text={error} />}
        <ModalFooter>
          <Button type="secondary" htmlType="button" onClick={onClose}>
            Cancel
          </Button>
          <Unavailable reason={problem}>
            <Button type="primary" htmlType="submit" loading={busy}>
              {creating ? "Create group" : "Save"}
            </Button>
          </Unavailable>
        </ModalFooter>
      </form>
    </Modal>
  );
}
