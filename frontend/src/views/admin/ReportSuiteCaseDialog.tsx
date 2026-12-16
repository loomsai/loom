// The picker of an opened report's "Add a suite case…": the regression suites of the
// namespace the report was read in. Open suite moves to the chosen suite's page with the
// report's id in the address, where the Add case form opens on a new case that names it.
// Nothing is written here, and nothing of the report but its id leaves the dialog.
import { useState } from "react";
import { Button } from "@clickhouse/click-ui/Button";
import { Select } from "@clickhouse/click-ui/Select";
import { listSuites, type SuiteHead } from "../../api/suites";
import { PageLink } from "../../components/PageLink";
import { Loading } from "../../components/ui";
import { Modal, ModalFooter } from "../../components/ui/Modal";
import { errorLine } from "../../lib/errorWords";
import { useAbortableEffect } from "../../lib/hooks";
import { isOpAbsent } from "../../lib/opAbsent";
import {
  NO_SUITE,
  OPEN_SUITE,
  OPEN_SUITES_PAGE,
  SUITE_CASE_DESCRIPTION,
  SUITE_CASE_RELEASE_BEHIND,
  SUITE_CASE_TITLE,
  SUITE_FIELD,
  SUITES_UNREAD,
} from "../../lib/reportWords";
import { useStore } from "../../lib/state";

/** The list's answer, or its failure. */
interface SuitesRead {
  suites: SuiteHead[];
  error: unknown;
}

export function ReportSuiteCaseDialog({
  org,
  namespace,
  reportId,
  onClose,
}: {
  org: string;
  /** The namespace the report was read in: its suites are listed, and the suite's page
   *  opens in it. */
  namespace: string;
  reportId: string;
  onClose: () => void;
}) {
  const navigate = useStore((s) => s.navigate);
  const [retry, setRetry] = useState(0);
  const [read, setRead] = useState<SuitesRead | null>(null);
  // The suite picked in the select; until one is, the first listed.
  const [picked, setPicked] = useState<string | null>(null);
  useAbortableEffect(
    async (signal, live) => {
      try {
        const { suites } = await listSuites({ org, namespace }, { signal });
        if (live()) setRead({ suites, error: null });
      } catch (e) {
        if (live()) setRead({ suites: [], error: e });
      }
    },
    [org, namespace, retry],
  );
  const suites = read !== null && read.error === null ? read.suites : null;
  const suite = picked ?? suites?.[0]?.suite ?? null;
  return (
    <Modal
      open
      onOpenChange={(open) => !open && onClose()}
      title={SUITE_CASE_TITLE}
      description={SUITE_CASE_DESCRIPTION}
      className="w-full max-w-[520px]"
      // Over the report's own dialog.
      layer="confirm"
    >
      {read === null ? (
        <Loading label="Loading regression suites" />
      ) : read.error !== null ? (
        isOpAbsent(read.error) ? (
          <p role="alert" className="m-0 text-sm">
            {SUITE_CASE_RELEASE_BEHIND}
          </p>
        ) : (
          <div role="alert" className="space-y-3">
            <p className="m-0 text-sm">
              {SUITES_UNREAD} {errorLine(read.error, { read: true })}
            </p>
            <Button
              type="secondary"
              htmlType="button"
              onClick={() => {
                setRead(null);
                setRetry((n) => n + 1);
              }}
            >
              Retry
            </Button>
          </div>
        )
      ) : suite === null ? (
        <div className="space-y-2">
          <p className="m-0 text-sm">{NO_SUITE}</p>
          <PageLink view="admin:suites" query={{}} namespace={namespace} mono={false}>
            {OPEN_SUITES_PAGE}
          </PageLink>
        </div>
      ) : (
        <Select label={SUITE_FIELD} value={suite} onSelect={setPicked}>
          {(suites ?? []).map((s) => (
            <Select.Item key={s.suite} value={s.suite}>
              {s.suite}
            </Select.Item>
          ))}
        </Select>
      )}
      <ModalFooter>
        <Button type="secondary" htmlType="button" onClick={onClose}>
          Cancel
        </Button>
        {suite !== null && (
          <Button
            type="primary"
            htmlType="button"
            onClick={() => navigate("admin:suites", { query: { suite, from_report: reportId }, back: "Review queue" })}
          >
            {OPEN_SUITE}
          </Button>
        )}
      </ModalFooter>
    </Modal>
  );
}
