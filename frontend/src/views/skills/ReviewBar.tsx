// The decision on the revision a skill's page shows: Publish and Send back on a draft that
// waits, or the one reason neither is offered. The server decides who may publish. The
// reasons here only spare a call it would refuse, and its refusal is shown when the two
// disagree.
import { Fragment, lazy, Suspense, useState } from "react";
import { Button } from "@clickhouse/click-ui/Button";
import { Link } from "@clickhouse/click-ui/Link";
import { TextAreaField } from "@clickhouse/click-ui/TextAreaField";
import {
  ApiError,
  decideSkill,
  getNamespace,
  getSkill,
  heldRevisions,
  type NamespaceInfo,
  SKILL_NOTE_MAX,
  type SkillDetail,
  type SkillOperation,
  type WhoAmI,
} from "../../api";
import { confirmAction } from "../../components/ConfirmDialog";
import { toast } from "../../components/Toast";
import { Alert, SectionHeading, Unavailable } from "../../components/ui";
import { BusyButton } from "../../components/ui/BusyButton";
import { Modal, ModalFooter } from "../../components/ui/Modal";
import { ACCESS_LOADING } from "../../lib/callReason";
import { humanizeError } from "../../lib/errorWords";
import { useAbortableEffect, useMounted } from "../../lib/hooks";
import { notOverMcpLine } from "../../lib/skillWords";
import { useIdentity, useStore } from "../../lib/state";
import { useOpReason } from "../../lib/useOpReason";
import { inline } from "../assistant/AnswerText";
import { isAvailable } from "./EvidencePanel";
import { ReachPanel } from "./ReachPanel";
import { lineageLine, noPublisherLine, signInOff, singleUser, sourceLine, STAYS_DRAFT } from "./revision";

// The members and settings dialogs pull in their forms; each chunk loads on its first open.
const MembersDialog = lazy(() => import("../../flows/MembersDialog").then((m) => ({ default: m.MembersDialog })));
const NamespaceSettingsDialog = lazy(() =>
  import("../../flows/NamespaceSettingsDialog").then((m) => ({ default: m.NamespaceSettingsDialog })),
);

/** The id of the section's heading, which the page focuses after a decision. */
export const DECISION_HEADING_ID = "skill-decision";

/** Whether a revision's page holds a Decision section: on a draft, and on any revision
 *  of an archived skill. */
export const hasDecision = (detail: SkillDetail) => detail.revision_state === "draft" || detail.state === "archived";

/** The refusals that say the skill is no longer as the page drew it: the revision moved
 *  or is gone, or the caller may not decide on it. */
const ABOUT_THE_SKILL = new Set(["PRECONDITION_FAILED", "RESOURCE_NOT_FOUND", "AUTH_INSUFFICIENT"]);

/** Why the caller is no person who can publish, or null: a publish is recorded under a
 *  signed-in person's own name, or as the single user of a server only this machine
 *  reaches, whose whoami carries no subject. */
function personReason(whoami: WhoAmI | null, signInOffLine: string): string | null {
  if (!whoami) return ACCESS_LOADING;
  if (singleUser(whoami)) return null;
  // The server's sentence for this draft when it answered one, so the page says it once.
  if (signInOff(whoami)) return signInOffLine || STAYS_DRAFT;
  if (!whoami.subject) return "Publishing needs an administrator signed in as a person.";
  if (whoami.is_service_account !== false)
    return "This token is a service account's. Publishing needs an administrator signed in as a person.";
  return null;
}

/** The caller's own part in the revision: "author", "contributor" or null. Only the
 *  subject is compared here; the server also compares the caller's other names in the
 *  org's directory, and its answer says when a publish was the caller's own. */
function ownPart(whoami: WhoAmI | null, detail: SkillDetail): "author" | "contributor" | null {
  const me = whoami?.subject?.toLowerCase();
  if (!me) return null;
  const author = (detail.author ?? "").replace(/^(human|process):/, "").toLowerCase();
  if (author === me) return "author";
  return (detail.contributors ?? []).some((name) => name.toLowerCase() === me) ? "contributor" : null;
}

/** A namespace's review rule as the page read it: on, off, or null while unread, after a
 *  failed read, and from a server that answers no rule. */
type Rule = "on" | "off" | null;

/** The rule of a namespace.get answer: a namespace with no record holds none, and every
 *  stored word but `off` turns it on (server/memory/domain/review_policy.py). */
function ruleOf(info: NamespaceInfo | null): Rule {
  if (info === null) return "off";
  const word = info.review_policy;
  if (word === undefined || word === null) return null;
  return word === "" || word === "off" ? "off" : "on";
}

/** Why the caller's own part in the revision (`part`) keeps them from publishing it, or
 *  null. An administrator signed in as a person (`adminPerson`) publishes their own where
 *  the review rule is off: the server answers it for a draft (`self_publish`), and the
 *  page reads the rule for the rest, such as an archived skill's latest revision. Where
 *  the rule is on the reason names it. Where it is unknown, and for anyone else, who
 *  publishes nothing of their own whatever the rule, it says only that another
 *  administrator publishes it. */
function contributorReason(
  part: "author" | "contributor" | null,
  detail: SkillDetail,
  namespace: string,
  adminPerson: boolean,
  rule: Rule,
): string | null {
  if (part === null || detail.self_publish || (adminPerson && rule === "off")) return null;
  const who =
    part === "author" ? "You wrote this revision" : "Written by a token you created, or on top of a draft you saved";
  return adminPerson && rule === "on"
    ? `${who}, and ${namespace} requires independent review: another administrator publishes it.`
    : `${who}. Another administrator publishes it.`;
}

/** The operations and tools of a report that the server does not serve, in the order answered. */
const unserved = (operations: SkillOperation[] | undefined) => (operations ?? []).filter((o) => !o.known);

/** "1 operation" or "N operations": how many names the server does not serve. */
const counted = (n: number) => `${n} ${n === 1 ? "operation" : "operations"}`;

/** The published revision's declared source, read for the notice: its line ("" for none),
 *  or that it could not be read. */
type Served = { key: string } & ({ source: string } | { error: unknown });

/**
 * `detail` is the answer the page drew, from a read with its history: a publish approves
 * that answer's hash and no other. `reviewing` says the person asked to review an archived
 * skill's latest revision; `onReview` asks for it. `onDecided` and `onRefused` make the
 * page read again, the second with the server's refusal. The page hands that refusal back
 * as `refused`, shown under the heading: the focus goes there, and the page scrolls with it.
 * `onDialogClosed` makes the page read again once the members or the settings dialog
 * closes: a grant or a review rule changed there may change who publishes the draft. `evidenceGone` says the usage report
 * marks the skill's open draft as naming evidence that no longer exists.
 */
export function ReviewBar({
  namespace,
  detail,
  reviewing,
  refused,
  evidenceGone,
  onReview,
  onDecided,
  onRefused,
  onDialogClosed,
}: {
  namespace: string;
  detail: SkillDetail;
  reviewing: boolean;
  refused: unknown;
  evidenceGone: boolean;
  onReview: (revision: number) => void;
  onDecided: () => void;
  onRefused: (error: unknown) => void;
  onDialogClosed: () => void;
}) {
  const { org } = useIdentity();
  const whoami = useStore((s) => s.whoami);
  const roleReason = useOpReason("skill.decide", namespace);
  const [busy, setBusy] = useState(false);
  const [sendingBack, setSendingBack] = useState(false);
  const [note, setNote] = useState("");
  // Why the last send back did not land while the skill stayed as drawn: shown in the dialog.
  const [notSent, setNotSent] = useState<unknown>(null);
  const [served, setServed] = useState<Served | null>(null);
  const [membersOpen, setMembersOpen] = useState(false);
  const [settingsOpen, setSettingsOpen] = useState(false);
  // The namespace's review rule, with the namespace it was read for.
  const [ruleRead, setRuleRead] = useState<{ key: string; rule: Rule } | null>(null);
  const mounted = useMounted();

  const name = detail.name;
  const revision = detail.revision ?? 0;
  const latest = heldRevisions(detail).at(-1) ?? 0;
  const draft = detail.revision_state === "draft";
  // The draft that waits is the skill's open draft; a draft with a newer revision saved
  // after it waits for nothing.
  const waiting = draft && detail.open_draft?.revision === revision;
  const archived = detail.state === "archived";
  const decides = draft || (archived && revision === latest && reviewing);
  // A draft saved over a published revision is compared with that revision's source.
  const compares = decides && detail.state === "published";
  const servedKey = `${org}/${namespace}/${name}`;

  useAbortableEffect(
    async (signal, live) => {
      if (!compares) return;
      try {
        const published = await getSkill({ org, namespace }, { name, kind: "team" }, { signal });
        const source = published.found ? sourceLine(published.origin?.source) : "";
        if (live()) setServed({ key: servedKey, source });
      } catch (e) {
        if (live()) setServed({ key: servedKey, error: e });
      }
    },
    [org, namespace, name, compares],
  );

  // Why the draft may have nobody to publish it, as the server read it from the grants. It
  // is a hint: Publish and Send back are offered as without it.
  const noPublisher = noPublisherLine(detail.no_publisher, namespace);
  const noOtherAdmin = detail.no_publisher === "no_other_admin" ? noPublisher : "";
  const notAPerson = personReason(whoami, detail.no_publisher === "sign_in_off" ? noPublisher : "");
  const adminPerson = notAPerson === null && roleReason === null;
  // The rule decides only for an administrator, signed in as a person, who saved part of
  // the latest revision: the one a publish serves. It is read where the server did not
  // already answer that they may publish it themselves.
  const part = singleUser(whoami) ? null : ownPart(whoami, detail);
  const ownsPart = part !== null;
  const readsRule = ownsPart && adminPerson && revision === latest;
  const fetchesRule = readsRule && !detail.self_publish;
  const ruleKey = `${org}/${namespace}`;
  useAbortableEffect(
    async (signal, live) => {
      if (!fetchesRule) return;
      try {
        const info = await getNamespace({ org, namespace }, { signal });
        if (live()) setRuleRead({ key: ruleKey, rule: ruleOf(info) });
      } catch {
        // Unknown: the reasons say only that another administrator publishes it.
        if (live()) setRuleRead({ key: ruleKey, rule: null });
      }
    },
    [org, namespace, fetchesRule],
  );
  const rule = ruleRead?.key === ruleKey ? ruleRead.rule : null;

  const stale =
    draft && !waiting ? `Revision ${latest} was saved after this one, so this draft no longer waits for review.` : null;
  const contributed = contributorReason(part, detail, namespace, adminPerson, rule);
  // The review rule keeps this administrator from publishing their own revision: said in
  // view, with the settings that hold it, as a disabled button's reason holds no control.
  // The reason names the rule; where it is Publish's description, the rule has a line of
  // its own, and where it is a line, the settings stand beside it.
  const ruleOn = readsRule && !detail.self_publish && rule === "on";
  const ruleLine = ruleOn && waiting;
  const settings = ruleOn && (
    <Button type="secondary" htmlType="button" onClick={() => setSettingsOpen(true)}>
      Settings…
    </Button>
  );
  // An administrator who publishes a revision they saved part of, where the rule is off.
  const ownPublish = readsRule && (!!detail.self_publish || rule === "off");
  const servedNow = served?.key === servedKey ? served : null;
  // A draft a newer revision replaced waits for nothing, whoever saved it: that comes
  // before who may publish it.
  const publishReason =
    notAPerson ??
    stale ??
    contributed ??
    roleReason ??
    (compares && servedNow === null ? "Still reading the published revision." : null);
  // Only the draft that waits is sent back, and a service account may send it back.
  const sendBackReason = roleReason ?? stale;
  // The server refuses a publish of a revision that names evidence which is gone: an entry
  // it answered as gone, or, for the open draft, the usage report's code, which also
  // counts the entries this reader is not answered. A warning and no reason: Publish
  // stays live, and the server is the judge.
  const evidenceBlocks = (detail.evidence ?? []).some((e) => !isAvailable(e)) || (evidenceGone && waiting);
  // The server's refusal for evidence says the same in its own words: the fact is said once.
  const refusedForEvidence = refused instanceof ApiError && refused.detail.reason === "evidence_unavailable";

  const publish = async () => {
    if (busy || publishReason) return;
    // A publish serves the revision to every session at once and is not undone, so a
    // stray click asks first.
    const yes = await confirmAction({
      title: `Publish revision ${revision} of ${name}?`,
      message: `Sessions are served this revision from now on. A publish is not undone: a later revision replaces it.${
        ownPublish
          ? ` You contributed to this revision, and ${namespace} does not require independent review: no other administrator reviews it, and the audit log marks the publish as self-published.`
          : ""
      }`,
      confirmLabel: "Publish",
    });
    if (!yes || !mounted.current) return;
    setBusy(true);
    try {
      // The hash of the answer drawn: never one read at the press, or taken from a refusal.
      const answer = await decideSkill({ org, namespace }, name, {
        decision: "publish",
        revision,
        approvedSha256: detail.content_sha256 ?? "",
      });
      // The publish answer's own report: the build that published judged the names.
      const missing = unserved(answer.operations).length;
      const names = missing ? `. It names ${counted(missing)} this server does not serve.` : "";
      // The server's word on whether the publish was the caller's own, also where only an
      // alias in the org's directory names them among the contributors.
      const own = answer.self_published ? " as your own, with no other administrator's review" : "";
      toast(`Published revision ${revision} of ${name}${own}${names}`, "ok");
      onDecided();
    } catch (e) {
      onRefused(e);
    } finally {
      if (mounted.current) setBusy(false);
    }
  };

  const sendBack = async () => {
    const why = note.trim();
    if (busy || !why) return;
    setBusy(true);
    setNotSent(null);
    try {
      await decideSkill({ org, namespace }, name, { decision: "reject", revision, note: why });
      toast(`Sent revision ${revision} of ${name} back`, "ok");
      onDecided();
    } catch (e) {
      // A refusal about the skill makes the page read it again. Any other failure (a note
      // the server refuses, a namespace busy with another write, a lost connection) leaves
      // the skill as drawn: the dialog stays, with the note typed, to send again.
      if (e instanceof ApiError && ABOUT_THE_SKILL.has(e.code)) onRefused(e);
      else if (mounted.current) setNotSent(e);
    } finally {
      if (mounted.current) setBusy(false);
    }
  };

  const neverPublished = !(detail.history ?? []).some((h) => h.act === "publish" && h.revision === latest);
  const published = servedNow && "source" in servedNow ? servedNow.source : "";
  const drafted = sourceLine(detail.origin?.source);
  // Of the revision drawn: the report the page read with it.
  const unknown = unserved(detail.operations);
  // How many names the build holds that a session on MCP cannot call. An unknown name has
  // its own line, and an answer that says nothing of MCP counts none.
  const offMcp = (detail.operations ?? []).filter((o) => o.known && o.mcp === "none").length;
  // A draft forked from another namespace's skill and edited since is no longer that text.
  const lineage = draft ? lineageLine(detail) : null;
  const edited = lineage?.changed ? lineage.original : null;
  return (
    <section aria-labelledby={DECISION_HEADING_ID} className="space-y-3 rounded border border-border p-3">
      <SectionHeading id={DECISION_HEADING_ID} level={2} label="Decision" focusable />
      {refused !== null && <Alert role="alert" state="danger" text={<span>{inline(humanizeError(refused))}</span>} />}
      {noOtherAdmin && (
        <div className="flex flex-wrap items-center gap-x-3 gap-y-2">
          <p className="m-0 text-sm text-text-muted">{noOtherAdmin}</p>
          <Unavailable reason={roleReason ? `Only an administrator of ${namespace} grants roles.` : null}>
            <Button type="secondary" htmlType="button" onClick={() => setMembersOpen(true)}>
              Members…
            </Button>
          </Unavailable>
        </div>
      )}
      {ruleLine && (
        <div className="flex flex-wrap items-center gap-x-3 gap-y-2">
          <p className="m-0 text-sm text-text-muted">
            {namespace} requires independent review: an administrator who saved no part of a revision publishes it.
            Independent review is in the namespace's settings.
          </p>
          {settings}
        </div>
      )}
      {archived && (
        <p className="m-0 text-sm">
          This skill is archived: no revision of it is served.
          {neverPublished && ` Revision ${latest} was never published.`}
        </p>
      )}
      {!decides ? (
        // An archived skill is served again by a review of its latest revision, never by a
        // control that restores it unread.
        revision === latest && contributed ? (
          <div className="flex flex-wrap items-center gap-x-3 gap-y-2">
            <p className="m-0 text-sm text-text-muted">{contributed}</p>
            {settings}
          </div>
        ) : (
          <Button type="secondary" htmlType="button" onClick={() => onReview(latest)}>
            Review revision {latest} to publish
          </Button>
        )
      ) : publishReason && (!waiting || sendBackReason) ? (
        <div className="flex flex-wrap items-center gap-x-3 gap-y-2">
          <p className="m-0 text-sm text-text-muted">
            {publishReason}
            {stale === publishReason && (
              <>
                {" "}
                <Link component="button" type="button" onClick={() => onReview(latest)}>
                  Open revision {latest}
                </Link>
              </>
            )}
          </p>
          {settings}
        </div>
      ) : (
        <>
          <ReachPanel namespace={namespace} />
          {servedNow && "error" in servedNow && (
            <p className="m-0 text-sm text-text-muted">
              The published revision could not be read, so its declared source is not compared with this draft's.
            </p>
          )}
          {!!published !== !!drafted && servedNow && "source" in servedNow && (
            <Alert
              state="warning"
              text={
                drafted
                  ? "This draft declares a source and the published revision declares none: publishing it replaces text that was edited in Loom."
                  : `The published revision declares a source (${published}) and this draft declares none: publishing it makes the skill Loom-managed, and the declared repository no longer matches it.`
              }
            />
          )}
          {edited && (
            <Alert
              state="warning"
              text={`Changed since it was forked from ${edited.namespace}/${edited.name}, revision ${edited.revision}. Review it as this namespace's own text.`}
            />
          )}
          {unknown.length > 0 && (
            // Information, and Publish stays live: a skill may name an operation of another
            // server version, or a tool of its host.
            <Alert
              state="info"
              text={
                <span>
                  {`Names ${counted(unknown.length)} this server does not serve: `}
                  {unknown.map((o, i) => (
                    <Fragment key={`${o.kind}:${o.name}`}>
                      {i > 0 && ", "}
                      <code className="code-inline break-all">{o.name}</code>
                    </Fragment>
                  ))}
                  {`. A session that follows this skill is told to call ${unknown.length === 1 ? "it" : "them"}. `}
                  The Checks tab lists every operation it names.
                </span>
              }
            />
          )}
          {/* A warning, and Publish stays live: the Checks tab names each one. */}
          {offMcp > 0 && <Alert state="warning" text={notOverMcpLine(offMcp)} />}
          {evidenceBlocks && !refusedForEvidence && (
            <Alert
              state="warning"
              text="This draft cannot be published: evidence it names no longer exists. Save it again without that evidence."
            />
          )}
          <div className="flex flex-wrap items-center gap-2">
            <Unavailable reason={publishReason}>
              <BusyButton type="primary" htmlType="button" busy={busy && !sendingBack} onClick={() => void publish()}>
                Publish
              </BusyButton>
            </Unavailable>
            {waiting && (
              <Unavailable reason={sendBackReason}>
                <Button
                  type="secondary"
                  htmlType="button"
                  disabled={busy}
                  onClick={() => {
                    setNotSent(null);
                    setSendingBack(true);
                  }}
                >
                  Send back
                </Button>
              </Unavailable>
            )}
          </div>
        </>
      )}
      {membersOpen && (
        <Suspense fallback={null}>
          <MembersDialog
            open
            onOpenChange={(open) => {
              setMembersOpen(open);
              // A grant made there may give the draft someone to publish it.
              if (!open) onDialogClosed();
            }}
            org={org}
            namespace={namespace}
          />
        </Suspense>
      )}
      {settingsOpen && (
        <Suspense fallback={null}>
          <NamespaceSettingsDialog
            open
            onOpenChange={(open) => {
              setSettingsOpen(open);
              // A review rule changed there changes who publishes the draft. The page reads
              // the skill again and draws a new bar, which reads the rule again.
              if (!open) onDialogClosed();
            }}
            org={org}
            namespace={namespace}
          />
        </Suspense>
      )}
      {sendingBack && (
        <Modal
          open
          onOpenChange={(o) => {
            if (!o && !busy) setSendingBack(false);
          }}
          title={`Send revision ${revision} of ${name} back?`}
          className="w-full max-w-[520px]"
        >
          <form
            onSubmit={(e) => {
              e.preventDefault();
              void sendBack();
            }}
          >
            <div className="space-y-3 text-sm">
              <p className="m-0">
                The revision stays, marked Sent back, and what readers are served does not change. The namespace's
                writers read your note.
              </p>
              <TextAreaField
                id="skill-send-back-note"
                label="Why it is sent back"
                value={note}
                onChange={setNote}
                rows={4}
                maxLength={SKILL_NOTE_MAX}
              />
              {notSent !== null && (
                <Alert role="alert" state="danger" text={<span>{inline(humanizeError(notSent))}</span>} />
              )}
            </div>
            <ModalFooter>
              <Button type="secondary" htmlType="button" disabled={busy} onClick={() => setSendingBack(false)}>
                Cancel
              </Button>
              <Unavailable reason={note.trim() ? null : "Say why: a revision is sent back with a note."}>
                <BusyButton type="primary" htmlType="submit" busy={busy}>
                  Send back
                </BusyButton>
              </Unavailable>
            </ModalFooter>
          </form>
        </Modal>
      )}
    </section>
  );
}
