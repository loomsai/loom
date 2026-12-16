/**
 * Instance transfers (`instance.*`, a platform admin's): whole orgs exported from this
 * deployment as a bundle, or a bundle uploaded and imported here. The server's worker runs
 * each; a bundle moves in 4 MiB parts.
 */
import { post } from "../api";
import type { RequestOpts } from "../api";
import { ApiError } from "../lib/errors";

export type TransferStatus = "receiving" | "queued" | "running" | "ready" | "expired" | "done" | "failed" | "deleted";

/** One transfer (`server/identity/api/models_instance.py`). */
export interface Transfer {
  id: string;
  kind: "export" | "upload" | "import";
  status: TransferStatus;
  requested_by: string;
  orgs: string[];
  namespaces: string[];
  bundle_id: string;
  map_yaml: string;
  apply: boolean;
  expect_plan: string;
  parts: number;
  size: number;
  sha256: string;
  /** An export's or upload's manifest summary; an import's `plan` lines, `digest` and
   *  `receipt`. Empty, as `map_yaml` is, in a list: `getTransfer` has them. */
  result: { plan?: string[]; digest?: string; receipt?: unknown; [k: string]: unknown };
  error: string;
  attempts: number;
  created_at: string;
  updated_at: string;
  expires_at: string;
}

/** The statuses of a transfer that has not ended. */
export const OPEN_TRANSFER: ReadonlySet<TransferStatus> = new Set(["receiving", "queued", "running"]);

/** The server takes a part of at most 4 MiB. */
export const PART_BYTES = 4 * 1024 * 1024;

export async function listTransfers(opts: RequestOpts = {}): Promise<Transfer[]> {
  const out = await post<{ transfers: Transfer[] }>("/v1/instance.transfer.list", { limit: 100 }, opts.signal);
  return out.transfers;
}

export function getTransfer(id: string, signal?: AbortSignal): Promise<Transfer> {
  return post<Transfer>("/v1/instance.transfer.get", { transfer_id: id }, signal);
}

export function exportOrgs(orgs: string[], namespaces: string[]): Promise<Transfer> {
  return post<Transfer>("/v1/instance.export", { orgs, namespaces: namespaces.length ? namespaces : null });
}

/** Plan an import of a stored bundle, or with `expectPlan` write the plan reviewed. */
export function importBundle(bundleId: string, mapYaml: string, expectPlan = ""): Promise<Transfer> {
  return post<Transfer>("/v1/instance.import", {
    bundle_id: bundleId,
    map_yaml: mapYaml,
    apply: expectPlan !== "",
    expect_plan: expectPlan,
  });
}

export function deleteTransfer(id: string): Promise<Transfer> {
  return post<Transfer>("/v1/instance.transfer.delete", { transfer_id: id });
}

function toBase64(bytes: Uint8Array): string {
  let s = "";
  for (let i = 0; i < bytes.length; i += 0x8000) s += String.fromCharCode(...bytes.subarray(i, i + 0x8000));
  return btoa(s);
}

function fromBase64(b64: string): Uint8Array {
  const s = atob(b64);
  const out = new Uint8Array(s.length);
  for (let i = 0; i < s.length; i++) out[i] = s.charCodeAt(i);
  return out;
}

/** The wait between sends of a part: a seam for the tests. */
export const partClock = { sleep: (ms: number) => new Promise<void>((done) => setTimeout(done, ms)) };

const SENDS = 5;
/** A refusal with no Loom body (a proxy's or a load balancer's) is retried by its status,
 *  as `error_class` on the server classes it. */
const RETRIED_STATUSES = new Set([408, 429, 502, 503, 504]);

/** `send`, made up to five times while the connection is cut or times out, the server
 *  says the same request may succeed later, or a gateway answers for it, after the wait
 *  named: a resent part replaces its copy, and the last part of an upload that ended
 *  answers with it. */
async function resent<T>(send: () => Promise<T>): Promise<T> {
  for (let n = 1; ; n++) {
    try {
      return await send();
    } catch (e) {
      const named = typeof e === "object" && e !== null && "name" in e ? e.name : "";
      const said = e instanceof ApiError ? e.detail["retryable"] : undefined;
      const again =
        e instanceof ApiError
          ? typeof said === "boolean"
            ? said
            : RETRIED_STATUSES.has(e.status)
          : named === "TypeError" || named === "TimeoutError";
      if (!again || n === SENDS) throw e;
      const asked = e instanceof ApiError ? Number(e.detail["retry_after_s"]) || e.retryAfter : 0;
      await partClock.sleep(Math.max(asked * 1000, 1000 * 2 ** (n - 1)));
    }
  }
}

/** Send a bundle's tar in parts; the upload, queued for the server's check (a bundle checks
 *  its files against its manifest, so the tar's own hash is left to the server). */
export async function uploadBundle(
  file: Blob,
  onPart?: (sent: number) => void,
  partBytes = PART_BYTES,
): Promise<Transfer> {
  if (file.size === 0) throw new Error("The file is empty");
  let transfer: Transfer | undefined;
  for (let seq = 0, at = 0; at < file.size; seq++, at += partBytes) {
    const bytes = new Uint8Array(await file.slice(at, at + partBytes).arrayBuffer());
    const body = {
      transfer_id: transfer ? transfer.id : "",
      seq,
      data_b64: toBase64(bytes),
      last: at + partBytes >= file.size,
    };
    const sent: Transfer = await resent(() => post<Transfer>("/v1/instance.bundle.put_part", body));
    transfer = sent;
    onPart?.(Math.min(at + partBytes, file.size));
  }
  return transfer as Transfer;
}

/** A stored bundle's tar, joined from its parts; refused when it is not the size stored. */
export async function downloadBundle(t: Transfer, onPart?: (got: number) => void): Promise<Blob> {
  // Each part a Blob of its own: the browser may keep it out of the page's memory.
  const parts: Blob[] = [];
  for (let seq = 0; seq < t.parts; seq++) {
    const body = { transfer_id: t.id, seq };
    const part = await resent(() => post<{ data_b64: string }>("/v1/instance.bundle.get_part", body));
    parts.push(new Blob([fromBase64(part.data_b64) as BlobPart]));
    onPart?.(seq + 1);
  }
  const tar = new Blob(parts, { type: "application/x-tar" });
  if (tar.size !== t.size) throw new Error("The bundle arrived incomplete: download it again");
  return tar;
}
