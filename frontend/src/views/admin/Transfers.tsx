import { useRef, useState } from "react";
import { Badge, type BadgeState } from "@clickhouse/click-ui/Badge";
import { Button } from "@clickhouse/click-ui/Button";
import { Table } from "@clickhouse/click-ui/Table";
import { TextAreaField } from "@clickhouse/click-ui/TextAreaField";
import { TextField } from "@clickhouse/click-ui/TextField";
import {
  OPEN_TRANSFER,
  deleteTransfer,
  downloadBundle,
  exportOrgs,
  getTransfer,
  importBundle,
  listTransfers,
  uploadBundle,
  type Transfer,
} from "../../api/instance";
import { useStore } from "../../lib/state";
import { hasPlatformAdminClaim } from "../../lib/role";
import { useAbortableEffect } from "../../lib/hooks";
import { formatBytesShort } from "../../lib/format";
import { humanizeError } from "../../lib/errorWords";
import { saveBlob } from "../../lib/download";
import { EmptyState } from "../../components/EmptyState";
import { ListState } from "../../components/ui/ListState";
import { RowMenu, type RowMenuItem } from "../../components/ui/RowMenu";
import { ListTime } from "../../components/ui/ListTime";
import { Modal, ModalFooter } from "../../components/ui/Modal";
import { TableSkeleton } from "../../components/Skeleton";
import { confirmAction } from "../../components/ConfirmDialog";
import { toast, toastError } from "../../components/Toast";
import { Alert, PageHeader } from "../../components/ui";
import { PageContainer } from "../../layout/PageContainer";

const STATUS_STATE: Partial<Record<Transfer["status"], BadgeState>> = {
  ready: "success",
  done: "success",
  expired: "warning",
  failed: "danger",
};

// How often the list is read again while a transfer runs.
const POLL_MS = 3000;

// Split on commas only: an org or namespace name may hold spaces.
const names = (text: string) =>
  text
    .split(",")
    .map((s) => s.trim())
    .filter(Boolean);

/**
 * A platform admin's instance transfers: export orgs from this deployment as a bundle,
 * download it, upload one exported elsewhere, and import it here (a plan first, then the
 * plan reviewed). The server's worker runs each export and import.
 */
export function Transfers() {
  const whoami = useStore((s) => s.whoami);
  const allowed = hasPlatformAdminClaim(whoami);
  const [rows, setRows] = useState<Transfer[] | null>(null);
  const [error, setError] = useState<unknown>(null);
  const [reads, setReads] = useState(0);
  const [dialog, setDialog] = useState<"export" | Transfer | null>(null);
  const [shown, setShown] = useState<string | null>(null);
  const [progress, setProgress] = useState<string | null>(null);
  const fileInput = useRef<HTMLInputElement>(null);
  const reload = () => setReads((n) => n + 1);
  const running = (rows ?? []).some((r) => OPEN_TRANSFER.has(r.status));

  useAbortableEffect(
    (signal, live) => {
      if (!allowed) return;
      listTransfers({ signal })
        .then((r) => {
          if (!live()) return;
          setRows(r);
          setError(null);
        })
        .catch((e) => live() && setError(e));
    },
    [allowed, reads],
  );
  useAbortableEffect(
    (signal) => {
      if (!running) return;
      const timer = setTimeout(reload, POLL_MS);
      signal.addEventListener("abort", () => clearTimeout(timer));
    },
    [running, reads],
  );

  if (!allowed) {
    return (
      <PageContainer>
        <EmptyState
          icon="secure"
          title="Platform admins only"
          description="An instance transfer moves whole orgs between deployments, so only a platform admin token may run one."
        />
      </PageContainer>
    );
  }

  const busy = progress !== null;
  const upload = async (file: File) => {
    setProgress(`Uploading ${file.name}`);
    try {
      await uploadBundle(file, (sent) =>
        setProgress(`Uploading ${file.name}: ${formatBytesShort(sent)} of ${formatBytesShort(file.size)}`),
      );
      toast("Uploaded; the server checks the bundle before it can be imported", "ok");
    } catch (e) {
      toastError("Upload failed", e);
    } finally {
      setProgress(null);
      reload();
    }
  };
  const download = async (t: Transfer) => {
    setProgress(`Downloading ${t.id}`);
    try {
      const blob = await downloadBundle(t, (got) => setProgress(`Downloading ${t.id}: part ${got} of ${t.parts}`));
      saveBlob(blob, `loom-bundle-${t.orgs.join("-") || t.id}.tar`);
    } catch (e) {
      toastError("Download failed", e);
    } finally {
      setProgress(null);
    }
  };
  const remove = async (t: Transfer) => {
    const ok = await confirmAction({
      title: "Delete this transfer?",
      message:
        t.kind === "import"
          ? "Its map and plan are deleted, and it leaves the list."
          : "Its stored bundle is deleted and cannot be imported.",
      confirmLabel: "Delete",
      danger: true,
    });
    if (!ok) return;
    try {
      await deleteTransfer(t.id);
    } catch (e) {
      toastError("Delete failed", e);
    }
    reload();
  };

  let body: React.ReactNode;
  if (error && rows === null) {
    body = <ListState kind="error" things="transfers" error={error} onRetry={reload} />;
  } else if (rows !== null && rows.length === 0) {
    body = (
      <ListState
        kind="empty"
        icon="share-network"
        title="No transfers yet"
        description="Export orgs to move them to another deployment, or upload a bundle exported elsewhere to import it here."
      />
    );
  } else {
    body = (
      <Table
        aria-label="Instance transfers"
        aria-busy={rows === null || undefined}
        noDataMessage={rows === null ? <TableSkeleton label="Loading transfers" /> : undefined}
        size="sm"
        headers={[
          { label: "Kind", width: "80px" },
          { label: "Orgs" },
          { label: "Status", width: "110px" },
          { label: "Size", width: "90px" },
          { label: "Created", width: "120px" },
          { label: <span className="sr-only">Actions</span>, width: "56px" },
        ]}
        rows={(rows ?? []).map((t) => {
          const stored = t.status === "ready" && t.kind !== "import";
          const actions: RowMenuItem[] = [{ label: "Details", icon: "information", onSelect: () => setShown(t.id) }];
          if (stored) {
            actions.push(
              { label: "Download", icon: "download", disabled: busy, onSelect: () => void download(t) },
              { label: "Import", icon: "upload", onSelect: () => setDialog(t) },
            );
          }
          // A `running` row too: a live run refuses the delete (the toast names it), and a run
          // cut off, its process dead, ends.
          actions.push({ label: "Delete", icon: "trash", danger: true, onSelect: () => void remove(t) });
          return {
            id: t.id,
            items: [
              { label: t.kind },
              { label: <span className="font-mono text-xs">{t.orgs.join(", ") || "—"}</span> },
              { label: <Badge text={t.status} state={STATUS_STATE[t.status] ?? "neutral"} size="sm" /> },
              { label: t.size ? <span className="tabular">{formatBytesShort(t.size)}</span> : "—" },
              { label: <ListTime time={t.created_at} quiet /> },
              { label: <RowMenu name={`${t.kind} ${t.id}`} items={actions} /> },
            ],
          };
        })}
      />
    );
  }

  return (
    <PageContainer>
      <div className="mb-6">
        <PageHeader
          title="Instance transfers"
          description="Move whole orgs between Loom deployments: export them here and import the bundle on the target, or upload a bundle and import it here."
          actions={
            <span className="inline-flex gap-2">
              <Button type="secondary" htmlType="button" disabled={busy} onClick={() => fileInput.current?.click()}>
                Upload bundle
              </Button>
              <Button type="primary" htmlType="button" onClick={() => setDialog("export")}>
                Export orgs
              </Button>
            </span>
          }
        />
        <input
          ref={fileInput}
          type="file"
          accept=".tar,application/x-tar"
          className="hidden"
          aria-label="Bundle file"
          onChange={(e) => {
            const file = e.target.files?.[0];
            e.target.value = "";
            if (file) void upload(file);
          }}
        />
      </div>
      {progress && <Alert role="status" state="info" text={progress} />}
      {body}
      {dialog === "export" && <ExportDialog onClose={() => (setDialog(null), reload())} />}
      {dialog !== null && dialog !== "export" && (
        <ImportDialog bundle={dialog} onClose={() => (setDialog(null), reload())} />
      )}
      {shown && <TransferDetails id={shown} reads={reads} onClose={() => setShown(null)} onApplied={reload} />}
    </PageContainer>
  );
}

function ExportDialog({ onClose }: { onClose: () => void }) {
  const [orgs, setOrgs] = useState("");
  const [namespaces, setNamespaces] = useState("");
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const submit = async () => {
    setBusy(true);
    setError(null);
    try {
      await exportOrgs(names(orgs), names(namespaces));
      toast("Export queued; download the bundle once it is ready", "ok");
      onClose();
    } catch (e) {
      setError(humanizeError(e));
      setBusy(false);
    }
  };
  return (
    <Modal open onOpenChange={(v) => !v && !busy && onClose()} title="Export orgs" className="w-full max-w-[520px]">
      <form
        onSubmit={(e) => {
          e.preventDefault();
          void submit();
        }}
      >
        <div className="space-y-4">
          <p className="text-sm text-text-muted leading-relaxed">
            Writes every namespace, grant, account, memory and document of the orgs to one bundle, stored here for
            download. Code repositories and knowledge sources are listed in it to register again on the target.
          </p>
          <TextField id="export-orgs" label="Orgs (comma separated)" value={orgs} onChange={setOrgs} />
          <TextField
            id="export-namespaces"
            label="Only these namespaces carry content (optional, comma separated)"
            value={namespaces}
            onChange={setNamespaces}
          />
          {error && <Alert role="alert" state="danger" text={error} />}
        </div>
        <ModalFooter>
          <Button type="secondary" htmlType="button" disabled={busy} onClick={onClose}>
            Cancel
          </Button>
          <Button type="primary" htmlType="submit" disabled={busy || names(orgs).length === 0} loading={busy}>
            Export
          </Button>
        </ModalFooter>
      </form>
    </Modal>
  );
}

function ImportDialog({ bundle, onClose }: { bundle: Transfer; onClose: () => void }) {
  const [mapYaml, setMapYaml] = useState("");
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const submit = async () => {
    setBusy(true);
    setError(null);
    try {
      await importBundle(bundle.id, mapYaml);
      toast("Planning the import; open its details to review the plan", "ok");
      onClose();
    } catch (e) {
      setError(humanizeError(e));
      setBusy(false);
    }
  };
  return (
    <Modal open onOpenChange={(v) => !v && !busy && onClose()} title="Import a bundle" className="w-full max-w-[600px]">
      <form
        onSubmit={(e) => {
          e.preventDefault();
          void submit();
        }}
      >
        <div className="space-y-4">
          <p className="text-sm text-text-muted leading-relaxed">
            Plans the import of {bundle.orgs.join(", ")} into this deployment and writes nothing. Review the plan in the
            transfer's details, then apply it.
          </p>
          <TextAreaField
            id="import-map"
            label="Map file (YAML, optional): where orgs, namespaces and subjects land"
            value={mapYaml}
            onChange={setMapYaml}
            rows={8}
            placeholder={"orgs:\n  acme: acme-eu\nnamespaces:\n  acme/shared: {merge: shared}"}
          />
          {error && <Alert role="alert" state="danger" text={error} />}
        </div>
        <ModalFooter>
          <Button type="secondary" htmlType="button" disabled={busy} onClick={onClose}>
            Cancel
          </Button>
          <Button type="primary" htmlType="submit" disabled={busy} loading={busy}>
            Plan import
          </Button>
        </ModalFooter>
      </form>
    </Modal>
  );
}

/** A transfer's details, read whole (a list leaves out maps and results) and again each
 *  time the list is: what it holds or planned, and for a reviewed plan the apply. */
function TransferDetails({
  id,
  reads,
  onClose,
  onApplied,
}: {
  id: string;
  reads: number;
  onClose: () => void;
  onApplied: () => void;
}) {
  const [t, setT] = useState<Transfer | null>(null);
  const [error, setError] = useState<unknown>(null);
  const [busy, setBusy] = useState(false);
  useAbortableEffect(
    (signal, live) => {
      getTransfer(id, signal)
        .then((got) => live() && (setT(got), setError(null)))
        .catch((e) => live() && setError(e));
    },
    [id, reads],
  );
  if (t === null) {
    return (
      <Modal open onOpenChange={(v) => !v && onClose()} title="Transfer" className="w-full max-w-[720px]">
        {error ? (
          <Alert role="alert" state="danger" text={humanizeError(error)} />
        ) : (
          <p className="text-sm text-text-muted" role="status">
            Loading the transfer…
          </p>
        )}
      </Modal>
    );
  }
  const plan = t.result.plan;
  const digest = t.result.digest;
  const appliable = t.kind === "import" && t.status === "done" && !t.apply && !!digest;
  const apply = async () => {
    const ok = await confirmAction({
      title: "Apply this plan?",
      message: "The import writes the plan shown into this deployment.",
      confirmLabel: "Apply",
    });
    if (!ok || !digest) return;
    setBusy(true);
    try {
      await importBundle(t.bundle_id, t.map_yaml, digest);
      toast("Import queued", "ok");
      onApplied();
      onClose();
    } catch (e) {
      toastError("Import failed", e);
      setBusy(false);
    }
  };
  const summary = { ...t.result };
  delete summary.plan;
  return (
    <Modal open onOpenChange={(v) => !v && onClose()} title={`${t.kind} ${t.id}`} className="w-full max-w-[720px]">
      <div className="space-y-3">
        {t.error && <Alert role="alert" state="danger" text={t.error} />}
        {plan && (
          <pre className="max-h-[360px] text-xs font-mono bg-surface-2 rounded-lg p-3 overflow-auto whitespace-pre-wrap">
            {plan.join("\n")}
          </pre>
        )}
        {Object.keys(summary).length > 0 && (
          <pre className="max-h-[240px] text-xs font-mono bg-surface-2 rounded-lg p-3 overflow-auto whitespace-pre-wrap">
            {JSON.stringify(summary, null, 2)}
          </pre>
        )}
        <p className="text-sm text-text-muted">
          Requested by {t.requested_by}; {t.attempts} run(s)
          {(t.status === "ready" || (t.kind === "upload" && t.status === "receiving")) && (
            <>
              ; the stored bundle expires <ListTime time={t.expires_at} />
            </>
          )}
          {t.status === "expired" && (
            <>
              ; the bundle expired <ListTime time={t.expires_at} />
            </>
          )}
          .
        </p>
      </div>
      <ModalFooter>
        <Button type="secondary" htmlType="button" onClick={onClose}>
          Close
        </Button>
        {appliable && (
          <Button type="primary" htmlType="button" disabled={busy} loading={busy} onClick={() => void apply()}>
            Apply this plan
          </Button>
        )}
      </ModalFooter>
    </Modal>
  );
}
