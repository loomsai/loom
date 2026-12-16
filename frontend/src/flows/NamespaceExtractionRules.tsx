import { useId, useState } from "react";
import { Button } from "@clickhouse/click-ui/Button";
import { getExtractionPolicy, type ExtractionPolicy } from "../api/guardrails";
import { ApiError } from "../lib/errors";
import { useAbortableEffect } from "../lib/hooks";
import { LoadingSkeleton } from "../components/ui";
import { SkeletonText } from "../components/Skeleton";

/** What the read answered: null while it is out, "refused" for a caller the server does
 *  not show the rules to, "failed" when it gave no answer. */
type Read = ExtractionPolicy | "refused" | "failed" | null;

function Rules({ label, text, none }: { label: string; text: string; none: string }) {
  return (
    <div>
      <dt className="text-xs font-medium text-text">{label}</dt>
      <dd className={`m-0 text-xs whitespace-pre-wrap ${text ? "text-text" : "text-text-muted"}`}>{text || none}</dd>
    </div>
  );
}

/** The extraction rules a namespace runs under, in the settings dialog, read-only: the
 *  org's, what was added for this namespace, and both as extraction follows them. The
 *  org's admin edits them on the Guardrails page. A caller the server refuses sees
 *  nothing, and a server that answers no `org_policy` shows no block for the org. */
export function NamespaceExtractionRules({ org, namespace }: { org: string; namespace: string }) {
  const [read, setRead] = useState<Read>(null);
  const [reads, setReads] = useState(0);
  const headingId = useId();

  useAbortableEffect(
    (signal, live) => {
      setRead(null);
      getExtractionPolicy({ org, namespace }, "namespace", { signal })
        .then((policy) => live() && setRead(policy))
        .catch((e) => live() && setRead(e instanceof ApiError && e.status === 403 ? "refused" : "failed"));
    },
    [org, namespace, reads],
  );

  if (read === "refused") return null;
  return (
    <section aria-labelledby={headingId} className="space-y-2">
      <h3 id={headingId} className="m-0 text-sm font-normal text-text">
        Extraction rules
      </h3>
      <p className="m-0 text-xs text-text-muted">
        What extraction never stores here. The org's admin sets these on the Guardrails page.
      </p>
      {read === null && (
        <LoadingSkeleton label="Loading extraction rules">
          <SkeletonText lines={2} />
        </LoadingSkeleton>
      )}
      {read === "failed" && (
        <div role="alert" className="flex flex-wrap items-center gap-2 text-sm">
          <span>Extraction rules could not be read.</span>
          <Button type="secondary" htmlType="button" onClick={() => setReads((n) => n + 1)}>
            Retry
          </Button>
        </div>
      )}
      {read !== null && read !== "failed" && (
        <dl className="m-0 space-y-2">
          {read.org_policy !== undefined && <Rules label="For the org" text={read.org_policy} none="None set." />}
          <Rules label="Added for this namespace" text={read.policy} none="None added." />
          <Rules label="In force" text={read.effective} none="No rules: extraction stores what it finds." />
        </dl>
      )}
    </section>
  );
}
