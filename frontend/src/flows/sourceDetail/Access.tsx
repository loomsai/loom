import type { ReactNode } from "react";
import { Badge } from "@clickhouse/click-ui/Badge";
import { Button } from "@clickhouse/click-ui/Button";
import { Link } from "@clickhouse/click-ui/Link";
import type { LegalHold } from "../../api/legalHolds";
import { LegalHoldBadge } from "../../components/LegalHoldBadge";
import {
  BLOCKED_LINE,
  DELETED_FOR_GOOD_CHIP,
  deletedForGoodCount,
  effectiveRetentionLine,
  EXCLUDED_HEADING,
  EXCLUSIONS_UNREADABLE_LINE,
  exclusionsUnreadable,
  NONE_EXCLUDED,
  OPEN_THE_RULE,
  OPEN_THE_SETTING,
  optoutRow,
  pendingChangeLine,
  PRIVACY_AND_RETENTION,
  PRIVACY_WORDS,
  RESTORABLE_CHIP,
  retentionSummary,
  ruleCountLine,
  ruleLabel,
  takesControls,
  type AccessRuleWords,
  type KnowledgeSourceDetail,
  type KnowledgeSourceExclusion,
  type SourceCaller,
} from "../../lib/knowledgeSources";
import { cascadeLine } from "../../lib/deletedDocuments";
import { waitingDeletions } from "../../lib/legalHolds";
import { documentRulesNewestFirst, documentRuleWhen, rulesInOrder } from "../../lib/sourceRules";
import { useStore } from "../../lib/state";
import { MetaList, MetaRow, SectionHeading } from "../../components/ui";
import { CutList } from "./CutList";
import { ExplainAccess } from "./ExplainAccess";
import { Retirements } from "./Retirements";

/** A served source's retention, read-only: what keeps or deletes its copies, the deletions
 *  that wait, what removals did to the decisions mined from them, and the way to change it. */
function PrivacySummary({ detail, onEdit }: { detail: KnowledgeSourceDetail; onEdit: () => void }) {
  const pending = detail.pending_changes ?? [];
  const summary = retentionSummary(detail);
  const effective = effectiveRetentionLine(detail.effective_retention);
  const cascade = cascadeLine(detail.cascade);
  return (
    <section>
      <SectionHeading label={PRIVACY_WORDS.title} level={4} />
      <div className="space-y-1 text-sm">
        {detail.retention_unreadable ? <p>{BLOCKED_LINE.retention_unreadable}</p> : summary && <p>{summary}</p>}
        {effective && <p className="text-text-muted">{effective}</p>}
        {pending.map((c) => (
          <p key={c.id}>{pendingChangeLine(c, detail.kind)}</p>
        ))}
        {cascade && <p className="text-text-muted">{cascade}</p>}
        <Link component="button" type="button" size="sm" onClick={onEdit}>
          {PRIVACY_AND_RETENTION}
        </Link>
      </div>
    </section>
  );
}

/**
 * Who reads a source and what keeps it out, for the place's administrator and a caller who
 * may change its exclusion list: the legal holds that name it, who reads its copies, its
 * retention with the way to change it, and the one list of what it excludes, with each
 * exclusion rule and the opt-out reaction a Slack source has, then how its documents were
 * retired when the server answers it. Where the source keeps an exclusion list, an
 * excluded document is let back in through `letInButton`. The place's administrator, and a
 * platform administrator, ask there why a person can or cannot read an item (`ExplainAccess`).
 */
export function Access({
  org,
  namespace,
  caller,
  detail,
  exclusions,
  rule,
  holdFacts,
  written,
  excludedId,
  letInButton,
  onEditPrivacy,
  onOpenRule,
  onOpenOptout,
}: {
  org: string;
  namespace: string;
  caller: SourceCaller;
  detail: KnowledgeSourceDetail;
  /** The source's exclusion list; undefined where it keeps none (a mirrored source, a
   *  source worker's registration) or the server answers none. */
  exclusions: KnowledgeSourceExclusion[] | undefined;
  rule: AccessRuleWords;
  /** The list's read of the namespace's holds, for the badge's tooltip. */
  holdFacts?: ReadonlyMap<string, LegalHold>;
  /** The server took a change of the exclusion list since the details opened. */
  written: boolean;
  /** The Excluded heading's id, where the focus goes after a change empties the list. */
  excludedId: string;
  letInButton: (uri: string, title: string) => ReactNode;
  onEditPrivacy: () => void;
  onOpenRule: (ruleId: string) => void;
  onOpenOptout: () => void;
}) {
  const navigate = useStore((s) => s.navigate);
  // Answered to a namespace admin alone: the deletions of its documents that wait on holds.
  const waiting = waitingDeletions(detail.deferred_deletions, detail.kind);
  // The server answers an unreadable list as an empty one: it is never shown as empty. A
  // change the server took wrote the list again, so it reads from then on, whatever the
  // sync block read when the details opened says.
  const unreadable = !written && !!exclusions && exclusions.length === 0 && exclusionsUnreadable(detail.sync);
  // Excluded lists every rule beside the restorable exclusions: each rule by number with
  // what it deleted, then each document deleted for good under its title, newest first,
  // all with Open the rule. A server that sends no rule text is told how many there are.
  const rules = detail.rules
    ? [...rulesInOrder(detail.rules.filter((r) => r.kind !== "document")), ...documentRulesNewestFirst(detail.rules)]
    : null;
  const ruleTotal = rules ? rules.length : Object.values(detail.rule_counts ?? {}).reduce((n, c) => n + c, 0);
  // A Slack source's opt-out reaction is Excluded's last row: the notice posted in each
  // channel names it.
  const optout = detail.kind === "slack" ? (detail.optout_reaction ?? "") : "";
  const excludesNothing = !unreadable && (exclusions?.length ?? 0) === 0 && ruleTotal === 0 && !optout;
  const cascade = cascadeLine(detail.cascade);
  return (
    <div className="space-y-4">
      <MetaList>
        {/* Answered to a namespace admin alone: the holds that name the source, and its
            documents any hold preserves. */}
        {detail.on_hold || detail.documents_on_hold || waiting.total ? (
          <MetaRow label="Legal hold">
            {detail.on_hold && detail.hold_ids?.length ? (
              <div>
                <LegalHoldBadge holdIds={detail.hold_ids} namespace={namespace} facts={holdFacts} />
              </div>
            ) : null}
            {detail.documents_on_hold ? (
              <div>
                {detail.documents_on_hold.toLocaleString()} of its documents{" "}
                {detail.documents_on_hold === 1 ? "is" : "are"} preserved
              </div>
            ) : null}
            {waiting.total ? (
              <div>
                {waiting.total.toLocaleString()} {waiting.total === 1 ? "deletion waits" : "deletions wait"} on legal
                holds ({waiting.byCause}){" "}
                <Button type="empty" htmlType="button" onClick={() => navigate("admin:legal_holds")}>
                  Legal holds
                </Button>
              </div>
            ) : null}
          </MetaRow>
        ) : null}
        <MetaRow label="Who reads">
          {[rule.policy, ...rule.limits, rule.bound, rule.token].filter(Boolean).map((line) => (
            <div key={line}>{line}</div>
          ))}
        </MetaRow>
      </MetaList>
      <ExplainAccess place={{ org, namespace }} caller={caller} />
      {takesControls(detail) ? (
        <PrivacySummary detail={detail} onEdit={onEditPrivacy} />
      ) : (
        cascade && <p className="text-sm text-text-muted">{cascade}</p>
      )}
      {exclusions && (
        <section>
          <SectionHeading
            label={EXCLUDED_HEADING}
            level={4}
            count={unreadable ? undefined : exclusions.length + ruleTotal + (optout ? 1 : 0)}
            id={excludedId}
            focusable
          />
          {excludesNothing && <p className="text-sm text-text-muted">{NONE_EXCLUDED}</p>}
          {unreadable ? (
            <p className="text-sm text-text-muted">{EXCLUSIONS_UNREADABLE_LINE}</p>
          ) : (
            exclusions.length > 0 && (
              <CutList
                items={exclusions}
                keyOf={(e) => e.source_uri}
                className="mt-1 max-h-64 overflow-y-auto divide-y divide-border"
                rowClassName="flex items-center gap-2 py-1.5 text-xs"
              >
                {(e) => (
                  <>
                    <span className="min-w-0 flex-1">
                      <span className="block break-words">{e.title || e.document_id}</span>
                      {e.title && <span className="block break-all font-mono text-text-muted">{e.document_id}</span>}
                    </span>
                    <Badge text={RESTORABLE_CHIP} state="neutral" size="sm" />
                    {letInButton(e.source_uri, e.title || e.document_id)}
                  </>
                )}
              </CutList>
            )
          )}
          {rules && rules.length > 0 && (
            <ul className="mt-1 divide-y divide-border">
              {rules.map((r) => {
                // A document rule's note is the document's title; a rule added from the
                // CLI may have none, and shows its address.
                const label = r.kind === "document" ? ruleLabel(r) : "";
                return (
                  <li key={r.rule_id} className="flex items-center gap-2 py-1.5 text-xs">
                    {r.kind === "document" ? (
                      <>
                        <span className={`min-w-0 flex-1 ${r.note ? "break-words" : "break-all font-mono"}`}>
                          {label}
                        </span>
                        <Badge text={DELETED_FOR_GOOD_CHIP} state="neutral" size="sm" />
                        {/* A held copy's words wrap here rather than crowd out the title. */}
                        <span className="max-w-[40%] text-text-muted">{documentRuleWhen(r)}</span>
                      </>
                    ) : (
                      <>
                        <span className="min-w-0 flex-1 break-words">
                          Rule {r.rule_id} · {ruleLabel(r)}
                        </span>
                        <Badge text={deletedForGoodCount(r.removed)} state="neutral" size="sm" />
                      </>
                    )}
                    <Button
                      type="secondary"
                      htmlType="button"
                      className="shrink-0"
                      aria-label={`${OPEN_THE_RULE}: ${label || r.rule_id}`}
                      onClick={() => onOpenRule(r.rule_id)}
                    >
                      {OPEN_THE_RULE}
                    </Button>
                  </li>
                );
              })}
            </ul>
          )}
          {!rules && ruleTotal > 0 && <p className="mt-1 text-sm">{ruleCountLine(ruleTotal)}</p>}
          {optout && (
            <ul className="mt-1 divide-y divide-border">
              <li className="flex items-center gap-2 py-1.5 text-xs">
                <span className="min-w-0 flex-1 break-words">{optoutRow(optout)}</span>
                {/* Offered where the server sent the rules, as Open the rule is. */}
                {rules && (
                  <Button
                    type="secondary"
                    htmlType="button"
                    className="shrink-0"
                    aria-label={`${OPEN_THE_SETTING}: ${optoutRow(optout)}`}
                    onClick={onOpenOptout}
                  >
                    {OPEN_THE_SETTING}
                  </Button>
                )}
              </li>
            </ul>
          )}
        </section>
      )}
      {/* Answered to a namespace admin alone (a platform admin for a mirrored source). */}
      {detail.retirements && <Retirements retirements={detail.retirements} kind={detail.kind} />}
    </div>
  );
}
