import { useState } from "react";
import { Button } from "@clickhouse/click-ui/Button";
import { Link } from "@clickhouse/click-ui/Link";
import { Title } from "@clickhouse/click-ui/Title";
import type { Identity } from "../api";
// From its own module, not the `api.ts` barrel: the drawer is a lazy chunk and only it and
// the Review queue's Definitions tab make this read.
import { listDefinitionDisputes, type DefinitionDisputes } from "../api/definitions";
import { callReason } from "../lib/callReason";
import { ApiError } from "../lib/errors";
import { errorLine } from "../lib/errorWords";
import { useAbortableEffect } from "../lib/hooks";
import { useNamespaceRoleRead } from "../lib/namespaceRole";
import { isOpAbsent } from "../lib/opAbsent";
import { useStore } from "../lib/state";
import { appliesTo, DefinitionsTabLink, DisputeStateBadge } from "./GuidanceLabel";
import { SkeletonText } from "./Skeleton";
import { LoadingSkeleton } from "./ui/Loading";

/** The longest text of another definition the section shows; a longer one ends with an ellipsis. */
const BODY_CHARS = 600;

type Read =
  | { status: "loading" }
  | { status: "refused" }
  | { status: "failed"; line: string }
  | { status: "done"; answer: DefinitionDisputes };

/**
 * The drawer's "Definitions of this name" section, for a namespace-wide definition: the
 * other live definitions that hold one of its names with different text, read when the
 * drawer opens on the row and again when a memory changes. It shows nothing when the
 * caller's role does not reach the read (no call is made), when the server refuses it or
 * does not serve it, and when no other definition holds the name. No definition is marked
 * as the right one.
 */
export function DefinitionsOfName({
  identity,
  memoryKey,
  term,
  onOpen,
}: {
  identity: Pick<Identity, "org" | "namespace">;
  memoryKey: string;
  term: string;
  onOpen: (key: string) => void;
}) {
  const { org, namespace } = identity;
  const memoriesVersion = useStore((s) => s.memoriesVersion);
  const whoami = useStore((s) => s.whoami);
  const roleRead = useNamespaceRoleRead(namespace);
  const reason = callReason("memory.definitions.disputes", roleRead, whoami, namespace);
  const [retry, setRetry] = useState(0);
  const [read, setRead] = useState<Read>({ status: "loading" });
  // The read asked for, and the one `read` answers: compared in render, so a row opened
  // over another never shows the other's definitions.
  const asked = `${org}/${namespace}/${term}/${memoriesVersion}/${retry}`;
  const [answered, setAnswered] = useState("");

  useAbortableEffect(
    async (signal, live) => {
      if (reason) return;
      try {
        const answer = await listDefinitionDisputes({ org, namespace }, { term, signal });
        if (live()) setRead({ status: "done", answer });
      } catch (err) {
        if (!live()) return;
        const refused = (err instanceof ApiError && (err.status === 401 || err.status === 403)) || isOpAbsent(err);
        setRead(refused ? { status: "refused" } : { status: "failed", line: errorLine(err, { read: true }) });
      }
      if (live()) setAnswered(asked);
    },
    [asked, reason],
  );

  if (reason) return null;
  const shown: Read = answered === asked ? read : { status: "loading" };
  if (shown.status === "refused") return null;
  const heading = (
    <Title type="h3" size="sm" className="mb-2">
      Definitions of this name
    </Title>
  );
  if (shown.status === "loading")
    return (
      <section>
        {heading}
        <LoadingSkeleton label="Loading definitions of this name">
          <SkeletonText lines={1} />
        </LoadingSkeleton>
      </section>
    );
  if (shown.status === "failed")
    return (
      <section>
        {heading}
        <div role="alert" className="flex flex-wrap items-center gap-2 text-xs text-text-muted">
          <span>{shown.line}</span>
          <Button type="secondary" htmlType="button" onClick={() => setRetry((n) => n + 1)}>
            Retry
          </Button>
        </div>
      </section>
    );
  const dispute = shown.answer.disputes.find((d) => d.claims.some((c) => c.memory_key === memoryKey));
  if (!dispute) {
    if (shown.answer.unread_names.length === 0) return null;
    return (
      <section>
        {heading}
        <p className="mb-1 text-xs text-text-muted">
          Other definitions hold this name; their text was too long to compare here.
        </p>
        <DefinitionsTabLink term={term} />
      </section>
    );
  }
  const others = dispute.claims.filter((c) => c.memory_key !== memoryKey);
  return (
    <section>
      <div className="mb-2 flex flex-wrap items-center gap-2">
        <Title type="h3" size="sm">
          Definitions of this name
        </Title>
        <DisputeStateBadge state={dispute.state} />
      </div>
      <ul className="mb-2 flex flex-col gap-2 text-xs text-text-muted">
        {others.map((claim) => (
          <li key={claim.memory_key} className="flex flex-col gap-1">
            <span className="text-text wrap-anywhere">{claim.term}</span>
            <Link
              component="button"
              type="button"
              size="sm"
              weight="mono"
              aria-label={`Open ${claim.memory_key}`}
              onClick={() => onOpen(claim.memory_key)}
            >
              {claim.memory_key}
            </Link>
            <span>Applies to: {appliesTo(claim.applies_to)}</span>
            {claim.body !== null && (
              <span className="whitespace-pre-wrap wrap-anywhere text-text">
                {claim.body.length > BODY_CHARS ? `${claim.body.slice(0, BODY_CHARS)}…` : claim.body}
              </span>
            )}
          </li>
        ))}
      </ul>
      <DefinitionsTabLink term={dispute.names[0] ?? term} />
    </section>
  );
}
