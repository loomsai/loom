import type { ReactNode } from "react";
import { Checkbox } from "@clickhouse/click-ui/Checkbox";
import { NumberField } from "@clickhouse/click-ui/NumberField";
import { PasswordField } from "@clickhouse/click-ui/PasswordField";
import { Select } from "@clickhouse/click-ui/Select";
import { Switch } from "@clickhouse/click-ui/Switch";
import { TextAreaField } from "@clickhouse/click-ui/TextAreaField";
import { TextField } from "@clickhouse/click-ui/TextField";
import type { CodeRepoSummary } from "../api/code";
import { ChoiceGroup } from "../components/ui/ChoiceGroup";
import { needsMaintainer, PAGE_OP_MIN_ROLE } from "../lib/callReason";
import { docsText } from "../lib/docsText";
import {
  accessRuleWords,
  allDocumentsOnly,
  ASSIGN_WORDS,
  credentialLabel,
  INCLUDE_OPTIONS,
  keptWithoutRetention,
  KIND_OPTIONS,
  MAX_BACKFILL_DAYS,
  MAX_GDRIVE_ITEMS,
  MINE_DECISIONS_HELP,
  MINE_DECISIONS_LABEL,
  PRIVACY_WORDS,
  RECORDING_LINKS_HELP,
  RECORDING_LINKS_LABEL,
  retentionNotReady,
  sharedOnlyKind,
  slackChannelCap,
  STORE_WORDS,
  toggleInclude,
  WAITING_HEADING,
  type PlaceNoun,
  type SourceForm,
} from "../lib/knowledgeSources";
import { needsRole } from "../lib/namespaceRole";
import { useStore } from "../lib/state";
import { NO_REPO, repoValue } from "../lib/readableRepos";
import type { SourceDestination } from "./KnowledgeSourceDialog";
import { FollowPatterns } from "./FollowPatterns";
import { RetentionFields } from "./RetentionFields";
import { SourceAuthorTags } from "./SourceAuthorTags";
import { SourceComments } from "./SourceComments";
import { SourceAccountField, type useSourceAccount } from "./SourceAccountField";

export type SetField = <K extends keyof SourceForm>(key: K, value: SourceForm[K]) => void;

function SourceIncludes({ form, set }: { form: SourceForm; set: SetField }) {
  return (
    <fieldset>
      <legend className="mb-1.5 block text-xs font-medium text-text-muted">File kinds to pull</legend>
      <div className="flex flex-wrap gap-4">
        {INCLUDE_OPTIONS.map((o) => (
          <Checkbox
            key={o.value}
            label={o.label}
            checked={form.include.includes(o.value)}
            onCheckedChange={() => set("include", toggleInclude(form.include, o.value))}
          />
        ))}
      </div>
    </fieldset>
  );
}

/** The chosen kind's ids and filters, as the server's config for that kind takes them. */
function SourceFields({ form, set }: { form: SourceForm; set: SetField }) {
  switch (form.kind) {
    case "gdrive":
      return (
        <>
          <TextAreaField
            id="ksrc-folders"
            label="Folders (ids or folder links, one per line)"
            rows={3}
            className="font-mono"
            value={form.folders}
            onChange={(v) => set("folders", v)}
          />
          <SourceIncludes form={form} set={set} />
        </>
      );
    case "linear":
      return (
        <TextAreaField
          id="ksrc-projects"
          label="Projects (project ids, UUIDs, one per line)"
          rows={3}
          className="font-mono"
          value={form.projects}
          onChange={(v) => set("projects", v)}
        />
      );
    case "notion":
      return (
        <>
          <TextAreaField
            id="ksrc-pages"
            label="Pages (ids or page links, one per line)"
            rows={2}
            className="font-mono"
            value={form.pages}
            onChange={(v) => set("pages", v)}
          />
          <TextAreaField
            id="ksrc-databases"
            label="Databases (ids or database links, one per line; 20 pages and databases in all)"
            rows={2}
            className="font-mono"
            value={form.databases}
            onChange={(v) => set("databases", v)}
          />
        </>
      );
    case "recording":
      return (
        <>
          <TextAreaField
            id="ksrc-meetings"
            label="Meetings (meeting ids, one per line)"
            rows={3}
            className="font-mono"
            value={form.meetings}
            onChange={(v) => set("meetings", v)}
          />
          <div>
            <Switch
              label={RECORDING_LINKS_LABEL}
              checked={form.recordingLinks}
              onCheckedChange={(on) => set("recordingLinks", on === true)}
              aria-describedby="ksrc-recording-links-help"
            />
            <p id="ksrc-recording-links-help" className="mt-1 text-xs text-text-muted">
              {RECORDING_LINKS_HELP}
            </p>
          </div>
        </>
      );
    case "slack":
      return <SlackFields form={form} set={set} />;
  }
}

/** The Follow channels switch's label and what the form says under it. */
export const FOLLOW_CHANNELS_LABEL =
  "Follow channels: read every public channel the app is in, each after its notice is confirmed";
export const FOLLOW_NOTHING_READ = `Nothing is read until you confirm each channel's notice under ${WAITING_HEADING}.`;

/** A slack source's channels, its follow patterns, its window of earlier threads, and a
 *  contact the notice carries, which stays in the form. */
function SlackFields({ form, set }: { form: SourceForm; set: SetField }) {
  return (
    <>
      <div>
        <Switch
          label={FOLLOW_CHANNELS_LABEL}
          checked={form.follow}
          onCheckedChange={(on) => set("follow", on === true)}
          aria-describedby="ksrc-follow-note"
        />
        <p id="ksrc-follow-note" className="mt-1 text-xs text-text-muted">
          {FOLLOW_NOTHING_READ}
        </p>
      </div>
      {form.follow && (
        <FollowPatterns
          idPrefix="ksrc"
          include={form.followInclude}
          exclude={form.followExclude}
          onInclude={(v) => set("followInclude", v)}
          onExclude={(v) => set("followExclude", v)}
        />
      )}
      <div>
        <TextAreaField
          id="ksrc-channels"
          label={form.follow ? "Channels (optional)" : "Channels"}
          rows={3}
          className="font-mono"
          value={form.channels}
          onChange={(v) => set("channels", v)}
          aria-describedby="ksrc-channels-help"
        />
        <p id="ksrc-channels-help" className="mt-1 text-xs text-text-muted">
          Links or ids, one per line; up to {slackChannelCap(form.follow)}
          {form.follow && " beside the follow item"}. Link a channel, not a message.
        </p>
      </div>
      <div>
        <div className="flex flex-wrap items-center gap-2 text-sm">
          <span>Also read threads started in the last</span>
          <div className="w-24">
            <NumberField
              value={form.backfillDays}
              onChange={(v: string) => set("backfillDays", v)}
              min={0}
              max={MAX_BACKFILL_DAYS}
              aria-label="Days of earlier threads to read, 0 to 3,650"
              aria-describedby="ksrc-backfill-help"
            />
          </div>
          <span>days</span>
        </div>
        <p id="ksrc-backfill-help" className="mt-1 text-xs text-text-muted">
          Also used for channels added later and for Read again; you can change it. A thread started earlier is never
          read, even if people reply to it later.
        </p>
      </div>
      <div>
        <TextField
          label="Contact for removal requests (optional)"
          placeholder="privacy@example.com"
          autoComplete="off"
          value={form.contact}
          onChange={(v) => set("contact", v)}
          aria-describedby="ksrc-contact-help"
        />
        <p id="ksrc-contact-help" className="mt-1 text-xs text-text-muted">
          An email address or a channel. It is added to the notice; Loom does not store it.
        </p>
      </div>
    </>
  );
}

/** A shared source's retention from its first sync: off unless switched on; a kind this
 *  build applies none to stays off, with why. */
function SourceRetention({ form, set }: { form: SourceForm; set: SetField }) {
  const notReady = retentionNotReady(form.kind);
  const on = form.retentionOn && !notReady;
  return (
    <div className="space-y-3">
      <div>
        <Switch
          label={PRIVACY_WORDS.deleteAutomatically}
          checked={on}
          disabled={!!notReady}
          onCheckedChange={(v) => set("retentionOn", v === true)}
          aria-describedby={on ? undefined : "ksrc-retention-help"}
        />
        {!on && (
          <p id="ksrc-retention-help" className="mt-1 text-xs text-text-muted">
            {notReady || keptWithoutRetention(form.kind, form.followStore)}
          </p>
        )}
      </div>
      {on && (
        <RetentionFields
          kind={form.kind}
          days={form.retentionDays}
          scope={allDocumentsOnly(form.kind) ? "all" : form.retentionScope}
          onDays={(v) => set("retentionDays", v)}
          onScope={(v) => set("retentionScope", v)}
        />
      )}
      {/* A new source holds nothing to check: deleting what Zoom deleted is on from its first sync. */}
      {form.kind === "recording" && (
        <div>
          <Switch
            label={STORE_WORDS.label}
            checked={form.followStore}
            onCheckedChange={(v) => set("followStore", v === true)}
            aria-describedby="ksrc-follow-help"
          />
          <p id="ksrc-follow-help" className="mt-1 text-xs text-text-muted">
            {STORE_WORDS.help}
          </p>
        </div>
      )}
    </div>
  );
}

/** The repository a shared source's documents describe: each document it writes is tagged
 *  with it, so the names it writes as code become anchors there. */
function SourceRepository({
  form,
  set,
  repos,
}: {
  form: SourceForm;
  set: SetField;
  repos: readonly CodeRepoSummary[];
}) {
  return (
    <div>
      <Select
        label={docsText("ui.source.repo")}
        value={form.repo || NO_REPO}
        onSelect={(v) => set("repo", v === NO_REPO ? "" : v)}
        options={[
          { value: NO_REPO, label: docsText("ui.settings.none") },
          ...repos.map((r) => ({ value: repoValue(r), label: r.repo })),
        ]}
        aria-describedby="ksrc-repo-help"
      />
      <p id="ksrc-repo-help" className="mt-1 text-xs text-text-muted">
        {docsText("ui.source.repo_hint")}
      </p>
    </div>
  );
}

export function SourceRegistrationFields({
  form,
  set,
  label,
  noun,
  account,
  busy,
  allowShared,
  destination,
  repos,
  slackPrivate,
}: {
  form: SourceForm;
  set: SetField;
  label: string;
  /** What the copy calls the place the source is added to. */
  noun: PlaceNoun;
  account: ReturnType<typeof useSourceAccount>;
  busy: boolean;
  allowShared: boolean;
  /** The person picks the place: its field stands where the fixed lines do. */
  destination?: SourceDestination;
  /** The repositories the person reads, which a shared source's documents may describe. */
  repos: readonly CodeRepoSummary[];
  /** A shared slack source's Private channels section, under its channels. */
  slackPrivate?: ReactNode;
}) {
  const whoami = useStore((s) => s.whoami);
  const connected = form.credentialMode === "connected";
  const worker = form.credentialMode === "worker";
  // Where the place is picked, a shared credential, a recording and a slack source, which its admins alone
  // add, stay listed, unavailable, with the role they need on the pick. With no pick there
  // is no place to name, so no reason is given.
  const unavailable = !!destination && !allowShared;
  const adminOnly =
    unavailable && destination.namespace !== null ? needsRole("admin", destination.title, whoami) : undefined;
  // A worker subject's connection is listed wherever an account is chosen. A caller who
  // does not administer the place sees it unavailable, with the role its two calls need
  // there; with no pick yet there is no place to name, and it says what the choice is.
  const assignRole = PAGE_OP_MIN_ROLE["knowledge.source.worker_assign"];
  const workerHint =
    allowShared || (destination && destination.namespace === null)
      ? ASSIGN_WORDS.hint
      : destination
        ? needsRole(assignRole, destination.title, whoami)
        : noun === "repository"
          ? needsMaintainer(label, whoami)
          : needsRole(assignRole, label, whoami);
  return (
    <>
      {!destination && (
        <>
          <p className="text-sm">
            Destination: <strong>{label}</strong>
          </p>
          <p className="text-xs text-text-muted">
            The source is added here. To add it somewhere else, close this dialog and open Add a source from that place.
          </p>
        </>
      )}
      {/* Locked while a call runs, so its answer lands on the form it was sent for. */}
      <fieldset disabled={busy} aria-label="Source details" className="space-y-4">
        {destination?.field}
        <TextField
          label="Name (2-32 lower-case letters, digits, - or _, starting with a letter)"
          value={form.name}
          autoComplete="off"
          placeholder="design-docs"
          onChange={(v) => set("name", v)}
          autoFocus
        />
        {/* A worker subject's connection takes the assignment's form in place of a kind,
            an account field, the rule sentence, content and the mining switch. The Kind
            group leaves in place, so the Account group below keeps its focus. */}
        {!worker && (
          <ChoiceGroup
            label="Kind"
            inline
            value={form.kind}
            onChange={(v) => set("kind", v)}
            options={
              destination
                ? KIND_OPTIONS.map((option) =>
                    sharedOnlyKind(option.value) && unavailable
                      ? { ...option, disabled: true, hint: adminOnly }
                      : option,
                  )
                : KIND_OPTIONS.filter((option) => allowShared || !sharedOnlyKind(option.value))
            }
          />
        )}
        {!sharedOnlyKind(form.kind) && (
          <ChoiceGroup
            label="Account"
            value={form.credentialMode}
            onChange={(value) => set("credentialMode", value)}
            options={[
              { value: "connected", label: "My connected account" },
              ...(allowShared || destination
                ? [{ value: "shared" as const, label: "Shared credential", disabled: !allowShared, hint: adminOnly }]
                : []),
              { value: "worker" as const, label: ASSIGN_WORDS.choice, disabled: !allowShared, hint: workerHint },
            ]}
          />
        )}
        {!worker && (
          <>
            {connected && form.kind !== "recording" && form.kind !== "slack" ? (
              <>
                <SourceAccountField kind={form.kind} account={account} />
                {destination?.hint && <p className="text-xs text-text-muted">{destination.hint}</p>}
              </>
            ) : (
              <PasswordField
                label={credentialLabel(form.kind)}
                value={form.credential}
                autoComplete="new-password"
                onChange={(v) => set("credential", v)}
              />
            )}
            {/* A shared credential has one rule, whatever is added; a connected account's rule
                follows the provider and the account, so only Check's answer states it. A worker
                subject's connection states its rule in its review. */}
            <p className="text-xs text-text-muted">
              {connected
                ? "Who can read the copies depends on the provider and on this account. Check states it."
                : accessRuleWords({ reader_policy: "collection_wide" }, noun).policy}
            </p>
            {!sharedOnlyKind(form.kind) && (
              <ChoiceGroup
                label="Select content"
                value={form.inputMode}
                onChange={(value) => set("inputMode", value)}
                options={[
                  { value: "links", label: "Paste links" },
                  { value: "ids", label: "Enter IDs" },
                ]}
              />
            )}
            {form.inputMode === "links" && !sharedOnlyKind(form.kind) ? (
              <>
                <TextAreaField
                  id="ksrc-links"
                  label="Content links (one per line)"
                  rows={4}
                  value={form.links}
                  onChange={(value) => set("links", value)}
                  aria-describedby="ksrc-link-help"
                />
                <p id="ksrc-link-help" className="text-xs text-text-muted">
                  {form.kind === "gdrive"
                    ? `Paste Drive folders, files, Docs or Slides links. Up to ${MAX_GDRIVE_ITEMS} links.`
                    : form.kind === "notion"
                      ? "Paste up to 20 Notion page or database links."
                      : "Paste up to 20 Linear project links. This imports project documents; issues and comments are not imported."}
                </p>
                {form.kind === "gdrive" && <SourceIncludes form={form} set={set} />}
              </>
            ) : (
              <SourceFields form={form} set={set} />
            )}
            {form.kind === "slack" && form.credentialMode === "shared" && slackPrivate}
            {/* A connected account's copies are mirrored, which are never mined: no switch. */}
            {form.credentialMode === "shared" && (
              <div>
                <Switch
                  label={MINE_DECISIONS_LABEL}
                  checked={form.mineDecisions}
                  onCheckedChange={(on) => set("mineDecisions", on === true)}
                  aria-describedby="ksrc-mining-help"
                />
                <p id="ksrc-mining-help" className="mt-1 text-xs text-text-muted">
                  {MINE_DECISIONS_HELP}
                </p>
              </div>
            )}
            {/* Only a source whose copies live here takes retention. */}
            {form.credentialMode === "shared" && <SourceRetention form={form} set={set} />}
          </>
        )}
        {form.credentialMode === "shared" && repos.length > 0 && (
          <SourceRepository form={form} set={set} repos={repos} />
        )}
        {/* A connected account's source takes no kind options. */}
        {form.credentialMode === "shared" && (
          <SourceAuthorTags value={form.authorTags} onChange={(v) => set("authorTags", v)} id="ksrc-author-tags" />
        )}
        {form.credentialMode === "shared" && form.kind === "gdrive" && (
          <SourceComments checked={form.comments} onChange={(v) => set("comments", v)} id="ksrc-comments" />
        )}
      </fieldset>
    </>
  );
}
