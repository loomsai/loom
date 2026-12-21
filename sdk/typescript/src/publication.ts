/**
 * `Publication` — a set of writes a reader sees whole or not at all.
 *
 * The parts go first, each through an idempotent op under a key built from the
 * publication id, the namespace and the part's name, so a part sent again after a
 * lost answer, a crash or a re-run is stored once and answers what it answered the
 * first time. Once every part has landed, one marker document tagged
 * `publication:<id>` lists each part's name, op and digest and, for a document, its
 * address, id and revision. A reader that finds parts without the marker, or a
 * document part at another revision than the marker names, treats the set as absent:
 *
 *     const pub = bot.publication("handbook-v3");
 *     await pub.add("handbook/intro", introText);
 *     await pub.add("handbook/setup", setupText);
 *     await pub.complete();
 *     const published = await bot.publication("handbook-v3").read();   // null until complete
 *     const hits = await bot.publishedOnly(reply.results);
 *
 * Re-run a publication from the session that started it: its keys replay only a body
 * sent again unchanged, and the Agent's identity is part of each body. A changed set
 * takes a new id. Mirrors the Python SDK's `loom.publication`.
 */

import type { Agent, Body } from "./agent.js";
import type { OpInput } from "./client.js";
import { sha256Hex } from "./digest.js";
import { classed, LoomError } from "./errors.js";
import { OP_BY_NAME, type OpName } from "./generated/ops.js";
import type { RetryOverride } from "./retry.js";
import type { CallResult } from "./transport.js";

/** A publication id: a lower-case letter or digit, then up to 99 lower-case letters, digits,
 *  `.`, `_` or `-`, so it is safe in a header and in a tag. */
export const PUBLICATION_ID = /^[a-z0-9][a-z0-9._-]{0,99}$/;
/** The longest part name, in characters: code points, as Python counts them. */
export const PART_NAME_MAX = 512;
/** The most parts one publication holds, so its manifest stays one small document. */
export const PARTS_MAX = 256;
/** The reads `read()` and `publishedOnly()` keep in flight at once. */
export const READ_CONCURRENCY = 8;
/** The version of the manifest a marker's metadata holds under `publication`. */
export const MANIFEST_VERSION = 1;
/** Every part and the marker of publication `<id>` carry the tag `publication:<id>`. */
export const TAG_PREFIX = "publication:";
/** The ops whose part is a document: its manifest entry names its address, id and revision. */
export const DOCUMENT_OPS: readonly string[] = ["knowledge.add", "knowledge.upsert"];
// The answers of a document write that stored the part or found it already live.
const STORED = new Set(["published", "unchanged"]);
// The identity fields a body's digest leaves out: the Agent fills them in.
const IDENTITY = new Set(["org", "namespace", "agent", "user_id", "session_id", "run_id"]);

/** One part as it landed. `replayed`: the server answered from its replay of an earlier send
 *  (always false when read back). */
export interface PartResult {
  part: string;
  op: string;
  sha256: string;
  /** Document parts only, as `docId` and `revision`; `""` and 0 otherwise. */
  sourceUri: string;
  docId: string;
  revision: number;
  replayed: boolean;
}

/** A complete publication: its marker's address and revision and its parts, sorted by part
 *  name. `replayed`: `complete()`'s marker write was answered from a replay. */
export interface PublicationSet {
  publicationId: string;
  namespace: string;
  markerUri: string;
  revision: number;
  parts: PartResult[];
  replayed: boolean;
}

export interface PublicationOptions {
  /** The namespace every write goes to; default the Agent's. */
  namespace?: string;
  /** The marker's address; default `publication/<id>`. */
  markerUri?: string;
  /** The retry policy of every write; default the transport's. */
  retry?: RetryOverride;
}

/** `add`'s options: the part name (default the address) and more `knowledge.add` fields. */
export type AddOptions = { part?: string; title?: string; tags?: string[]; metadata?: Record<string, unknown> } & Omit<
  Body<"knowledge.add">,
  "source_uri" | "content" | "title" | "tags" | "metadata"
>;

/**
 * The publication cannot be completed: a part was not stored live (its `outcome` is `draft`,
 * `conflict` or `unknown`), or its last write threw (`failed`). `part` names it, `""` for the
 * marker. Write a `failed` part again, then call `complete()` again. Any other outcome is an
 * answer the server keeps under the part's key and replays for 24 hours, so that set takes a
 * new publication id.
 */
export class PublicationError extends LoomError {
  constructor(
    readonly part: string,
    readonly outcome: string,
  ) {
    super(`${part ? "a part" : "the marker"} of the publication was not stored (${outcome})`, {
      code: "PUBLICATION_INCOMPLETE",
    });
    classed(this, "input", false);
  }
}

/** A refusal made before anything is sent. */
function misuse(message: string): LoomError {
  return classed(new LoomError(message), "input", false);
}

/** SHA-256 of `text` as UTF-8, in hex: without Web Crypto a publication has no keys. */
async function textSha256(text: string): Promise<string> {
  const hex = await sha256Hex(new TextEncoder().encode(text));
  if (hex === undefined) throw misuse("a publication needs Web Crypto (globalThis.crypto.subtle) for its keys");
  return hex;
}

/** A string's length in code points, as Python's `len` counts it. */
function codePoints(text: string): number {
  return Array.from(text).length;
}

/**
 * The `Idempotency-Key` of one write of a publication: `pub:<id>:` and 32 hex characters of
 * SHA-256 over the JSON array `["v1", kind, namespace, part]` (no spaces, UTF-8). The namespace
 * is hashed in because the server scopes a key by caller and op only; the hash keeps a part
 * name of any text header-safe. The marker's part is `""`.
 */
export async function idempotencyKey(
  kind: "part" | "marker",
  publicationId: string,
  namespace: string,
  part: string,
): Promise<string> {
  const hex = await textSha256(JSON.stringify(["v1", kind, namespace, part]));
  return `pub:${publicationId}:${hex.slice(0, 32)}`;
}

/** A document part's digest: SHA-256 of its content as UTF-8. */
export function contentSha256(content: string): Promise<string> {
  return textSha256(content);
}

/** Two strings in code point order, as the Python SDK sorts keys. */
function byCodePoint(a: string, b: string): number {
  const x = Array.from(a);
  const y = Array.from(b);
  for (let i = 0; i < Math.min(x.length, y.length); i++) {
    const d = (x[i]?.codePointAt(0) ?? 0) - (y[i]?.codePointAt(0) ?? 0);
    if (d !== 0) return d;
  }
  return x.length - y.length;
}

/** `value` as JSON with every object's keys in code point order and no spaces. */
function canonical(value: unknown): string {
  if (value !== null && typeof value === "object" && typeof (value as { toJSON?: unknown }).toJSON === "function") {
    return canonical((value as { toJSON: () => unknown }).toJSON());
  }
  if (Array.isArray(value)) return `[${value.map(canonical).join(",")}]`;
  if (value !== null && typeof value === "object") {
    const obj = value as Record<string, unknown>;
    const keys = Object.keys(obj)
      .filter((k) => obj[k] !== undefined)
      .sort(byCodePoint);
    return `{${keys.map((k) => `${JSON.stringify(k)}:${canonical(obj[k])}`).join(",")}}`;
  }
  return JSON.stringify(value) ?? "null";
}

/**
 * Any other part's digest: SHA-256 of the body's JSON with keys in code point order and no
 * spaces, as UTF-8, without the identity fields. A non-integer number may be spelled otherwise
 * by another SDK's JSON, so compare digests made by one SDK.
 */
export function bodySha256(body: Record<string, unknown>): Promise<string> {
  const kept = Object.fromEntries(Object.entries(body).filter(([k]) => !IDENTITY.has(k)));
  return textSha256(canonical(kept));
}

/** The address of a publication's marker unless its writer names another. */
export function defaultMarkerUri(publicationId: string): string {
  return `publication/${publicationId}`;
}

// A write's answer, read field by field.
type Answer = CallResult<Record<string, unknown>>;

/** A marker as a reader found it: its revision and the parts its manifest lists. */
type Marker = { revision: number; parts: PartResult[] };

/** One publication of an Agent: see the module doc. */
export class Publication {
  readonly namespace: string;
  readonly markerUri: string;
  private readonly tag: string;
  // Every part name a write started, the part that writes each document address, the parts
  // that landed, and the outcome of each part whose last write failed.
  private readonly names = new Set<string>();
  private readonly addresses = new Map<string, string>();
  private readonly parts = new Map<string, PartResult>();
  private readonly failed = new Map<string, string>();
  private inFlight = 0;
  // True while complete() sends the marker; the set once it landed.
  private sealing = false;
  private done: PublicationSet | undefined;

  constructor(
    readonly agent: Agent,
    readonly publicationId: string,
    private readonly opts: PublicationOptions = {},
  ) {
    if (typeof publicationId !== "string" || !PUBLICATION_ID.test(publicationId)) {
      throw misuse(
        "publicationId must be 1 to 100 lower-case letters, digits, '.', '_' or '-', starting with a letter or digit",
      );
    }
    this.namespace = opts.namespace ?? agent.namespace;
    this.markerUri = opts.markerUri || defaultMarkerUri(publicationId);
    this.tag = TAG_PREFIX + publicationId;
  }

  /**
   * Write one document part with `knowledge.add`, tagged `publication:<id>`. The part is named
   * `part`, by default its `sourceUri`; the other options are sent as more `knowledge.add`
   * fields. Calling it again with the same arguments resends the part, which the server stores
   * once.
   */
  add(sourceUri: string, content: string, opts: AddOptions = {}): Promise<PartResult> {
    const { part, title, tags, metadata, ...fields } = opts;
    const body: Record<string, unknown> = { source_uri: sourceUri, content, ...fields, tags: tags ?? [] };
    if (title) body.title = title;
    if (metadata !== undefined) body.metadata = metadata;
    return this.write("knowledge.add", body, { part: part ?? sourceUri });
  }

  /**
   * Write one part through `op`, an idempotent op that is not read-only and whose keyed answer
   * the server replays, in the publication's namespace. A document op's body gets the tag
   * `publication:<id>`.
   *
   * Rejects with a `LoomError` of category `input` before anything is sent for another op, a
   * part name that is empty or longer than 512 characters, a part past the 256th, a document
   * part at the marker's address or at one another part writes, or a write after `complete()`;
   * with `PublicationError` when a document write answered `draft` or `conflict`; with
   * `IdempotentConflict` when the part was sent before with another body; with any error of the
   * call itself.
   */
  async write(op: string, body: Record<string, unknown>, opts: { part: string }): Promise<PartResult> {
    const spec = OP_BY_NAME[op as OpName];
    // A resend of a part must be answered with its first answer, which an op of kind
    // `idempotent, no replay` does not keep.
    if (!spec?.idempotent || spec.readOnly || spec.replays === false)
      throw misuse(`${op}: a publication part goes through an idempotent write op the server replays`);
    const sent = { ...body };
    const content = DOCUMENT_OPS.includes(op) ? this.tagged(sent) : undefined;
    const { part } = opts;
    // Claimed and counted before the first await: a complete() called from here on refuses.
    this.reserve(part, content === undefined ? undefined : (sent.source_uri as string));
    this.inFlight++;
    let result: PartResult;
    try {
      const sha256 = await (content === undefined ? bodySha256(sent) : contentSha256(content));
      const key = await idempotencyKey("part", this.publicationId, this.namespace, part);
      result = landed(op, part, sha256, sent, await this.send(op, sent, key));
    } catch (e) {
      this.failed.set(part, e instanceof PublicationError ? e.outcome : "failed");
      throw e;
    } finally {
      this.inFlight--;
    }
    this.parts.set(part, result);
    this.failed.delete(part);
    this.agent.client.transport.log.info(
      `publication ${this.publicationId}: part ${op} ${result.replayed ? "replayed" : "stored"}`,
    );
    return result;
  }

  /**
   * Write the marker once every part has landed, and return the set; a second call returns it
   * again. Rejects with a `LoomError` of category `input` before anything is sent when no part
   * was written or a part write is in flight, and with `PublicationError` naming the part, and
   * its outcome, whose last write threw or was not stored, or the marker's outcome.
   */
  async complete(): Promise<PublicationSet> {
    if (this.done) return this.done;
    if (this.names.size === 0) throw misuse("a publication is completed after its parts are written");
    if (this.inFlight > 0) throw misuse("a part write is in flight: await it before complete()");
    const [failed] = this.failed;
    if (failed !== undefined) throw new PublicationError(...failed);
    const parts = [...this.parts.values()].sort((a, b) => byCodePoint(a.part, b.part));
    // Sealed before the first await: a write started from here on is refused.
    this.sealing = true;
    let res: Answer;
    try {
      const key = await idempotencyKey("marker", this.publicationId, this.namespace, "");
      res = await this.send("knowledge.add", this.markerBody(parts), key);
    } finally {
      this.sealing = false;
    }
    const revision = storedRevision("", res);
    this.done = {
      publicationId: this.publicationId,
      namespace: this.namespace,
      markerUri: this.markerUri,
      revision,
      parts,
      replayed: res.replayed === true,
    };
    this.agent.client.transport.log.info(`publication ${this.publicationId}: complete, ${parts.length} parts`);
    return this.done;
  }

  /**
   * The set as readers see it: null unless the marker exists, its manifest is one for this
   * publication and namespace, and every document part is live at the revision the manifest
   * names. Each document part is read with a whole `knowledge.get`, so the check downloads
   * every part's full text. An error of a read rejects: a caller that cannot read the marker is
   * never answered null.
   */
  async read(): Promise<PublicationSet | null> {
    const marker = await readMarker(this.agent, this.namespace, this.publicationId, this.markerUri);
    if (!marker) return null;
    const documents = marker.parts.filter((p) => DOCUMENT_OPS.includes(p.op));
    const live = await bounded(documents, (p) => liveRevision(this.agent, this.namespace, p));
    if (live.some((r, i) => r !== documents[i]?.revision)) return null;
    return {
      publicationId: this.publicationId,
      namespace: this.namespace,
      markerUri: this.markerUri,
      revision: marker.revision,
      parts: marker.parts,
      replayed: false,
    };
  }

  /** `op` with the Agent's identity in the publication's namespace, as `Agent.call` sends it. */
  private send(op: string, body: Record<string, unknown>, key: string): Promise<Answer> {
    const input = { ...this.agent.identity(), ...body, namespace: this.namespace } as OpInput<OpName>;
    const opts = { idempotencyKey: key, retry: this.opts.retry };
    return this.agent.client.callWithResponse(op as OpName, input, opts) as Promise<Answer>;
  }

  /** Claim `part`, and for a document part its address `uri`: a second part, or the marker, at
   *  one address would leave a manifest no reader can match. */
  private reserve(part: string, uri: string | undefined): void {
    if (this.done || this.sealing) throw misuse("the publication is complete: a changed set takes a new id");
    if (typeof part !== "string" || part.length === 0 || codePoints(part) > PART_NAME_MAX) {
      throw misuse(`a part name is 1 to ${PART_NAME_MAX} characters`);
    }
    if (!this.names.has(part) && this.names.size >= PARTS_MAX) {
      throw misuse(`a publication holds at most ${PARTS_MAX} parts`);
    }
    if (uri !== undefined) {
      if (uri === this.markerUri) throw misuse("a document part cannot be at the publication's marker address");
      const owner = this.addresses.get(uri) ?? part;
      if (owner !== part) throw misuse("another part of the publication writes that address");
      this.addresses.set(uri, part);
    }
    this.names.add(part);
  }

  /** Tag a document body with the publication, each tag once, and return its content. */
  private tagged(body: Record<string, unknown>): string {
    const { source_uri: uri, content, tags = [] } = body;
    if (typeof uri !== "string" || typeof content !== "string") {
      throw misuse("a document part needs a source_uri and a content, each a string");
    }
    if (!Array.isArray(tags)) throw misuse("a document part's tags are a list of strings");
    body.tags = [...new Set([...tags, this.tag])];
    return content;
  }

  private markerBody(parts: PartResult[]): Record<string, unknown> {
    const manifest = {
      publication: MANIFEST_VERSION,
      id: this.publicationId,
      namespace: this.namespace,
      parts: parts.map(entry),
    };
    const counted = `${parts.length} part${parts.length === 1 ? "" : "s"}`;
    return {
      source_uri: this.markerUri,
      title: `Publication ${this.publicationId}`,
      content: `Publication ${this.publicationId} is complete: ${counted}.`,
      tags: [this.tag],
      metadata: { publication: manifest },
    };
  }
}

/**
 * `hits`, in their order and as the same objects, less each one tagged `publication:<id>` that
 * its publication does not hold: one with no marker at `publication/<id>`, or a document hit
 * the manifest does not list at the hit's revision (a hit with no revision is matched by
 * address). A hit is an object with `tags`, `source_uri`, `namespace` and `revision`; one
 * without a namespace is read in `opts.namespace`, by default the Agent's. One marker read per
 * (namespace, id), `READ_CONCURRENCY` at once; a publication written with its own `markerUri` is
 * read with `Publication.read()` instead.
 */
export async function publishedOnly<H extends object>(
  agent: Agent,
  hits: readonly H[],
  opts: { namespace?: string } = {},
): Promise<H[]> {
  const home = opts.namespace ?? agent.namespace;
  const groups = hits.map((hit) => hitGroups(hit, home));
  const keys = [...new Set(groups.flat())];
  const found = await bounded(keys, (k) => {
    const [ns, id] = splitGroup(k);
    return readMarker(agent, ns, id, defaultMarkerUri(id));
  });
  const markers = new Map(keys.map((k, i) => [k, found[i] ?? null]));
  return hits.filter((hit, i) => (groups[i] ?? []).every((g) => holds(markers.get(g) ?? null, splitGroup(g)[1], hit)));
}

function landed(op: string, part: string, sha256: string, body: Record<string, unknown>, res: Answer): PartResult {
  const result = { part, op, sha256, sourceUri: "", docId: "", revision: 0, replayed: res.replayed === true };
  if (!DOCUMENT_OPS.includes(op)) return result;
  const revision = storedRevision(part, res);
  return { ...result, sourceUri: String(body.source_uri), docId: String(res.data.doc_id ?? ""), revision };
}

function entry(p: PartResult): Record<string, unknown> {
  const out: Record<string, unknown> = { part: p.part, op: p.op, sha256: p.sha256 };
  return DOCUMENT_OPS.includes(p.op) ? { ...out, source_uri: p.sourceUri, doc_id: p.docId, revision: p.revision } : out;
}

/** The revision a document write stored or found live; `PublicationError` naming its outcome
 *  when it did neither (a draft, a conflict, or a server that does not say). */
function storedRevision(part: string, res: Answer): number {
  const { outcome, revision } = res.data;
  if (typeof outcome !== "string" || !STORED.has(outcome) || !Number.isInteger(revision) || (revision as number) < 1) {
    throw new PublicationError(part, typeof outcome === "string" && outcome ? outcome : "unknown");
  }
  return revision as number;
}

/** `read` of each item, in order, `READ_CONCURRENCY` at most in flight. Once a read rejects, no
 *  other read starts, and the first rejection is the result. */
async function bounded<T, R>(items: readonly T[], read: (item: T) => Promise<R>): Promise<R[]> {
  const out: R[] = new Array(items.length);
  let next = 0;
  let failed = false;
  const worker = async () => {
    while (!failed && next < items.length) {
      const i = next++;
      try {
        out[i] = await read(items[i] as T);
      } catch (e) {
        failed = true;
        throw e;
      }
    }
  };
  await Promise.all(Array.from({ length: Math.min(READ_CONCURRENCY, items.length) }, worker));
  return out;
}

/** The marker at `uri` with the parts its manifest lists, or null when there is none or its
 *  manifest is not one of `publicationId` in `namespace`. */
async function readMarker(agent: Agent, namespace: string, publicationId: string, uri: string): Promise<Marker | null> {
  const got = await agent.call("knowledge.get", { source_uri: uri, namespace } as Body<"knowledge.get">);
  if (!got.found) return null;
  const parts = manifestParts(got.metadata?.publication, publicationId, namespace);
  return parts ? { revision: got.revision ?? 0, parts } : null;
}

function manifestParts(manifest: unknown, publicationId: string, namespace: string): PartResult[] | null {
  if (manifest === null || typeof manifest !== "object" || Array.isArray(manifest)) return null;
  const m = manifest as Record<string, unknown>;
  const entries = m.parts;
  if (
    m.publication !== MANIFEST_VERSION ||
    m.id !== publicationId ||
    m.namespace !== namespace ||
    !Array.isArray(entries) ||
    entries.length > PARTS_MAX
  ) {
    return null;
  }
  const parts: PartResult[] = [];
  for (const e of entries) {
    const p = manifestPart(e);
    if (!p) return null;
    parts.push(p);
  }
  return parts;
}

function manifestPart(e: unknown): PartResult | null {
  if (e === null || typeof e !== "object" || Array.isArray(e)) return null;
  const { part, op, sha256, source_uri: uri, doc_id: docId = "", revision } = e as Record<string, unknown>;
  if (typeof part !== "string" || typeof op !== "string" || typeof sha256 !== "string") return null;
  const result = { part, op, sha256, sourceUri: "", docId: "", revision: 0, replayed: false };
  if (!DOCUMENT_OPS.includes(op)) return result;
  if (typeof uri !== "string" || typeof docId !== "string" || !Number.isInteger(revision) || (revision as number) < 1) {
    return null;
  }
  return { ...result, sourceUri: uri, docId, revision: revision as number };
}

/** The revision live at a document part's address, null when none is. The read sends only
 *  fields every served build knows, so it answers during a rolling upgrade, and so it answers
 *  the part's whole text. */
async function liveRevision(agent: Agent, namespace: string, part: PartResult): Promise<number | null> {
  const got = await agent.call("knowledge.get", { source_uri: part.sourceUri, namespace } as Body<"knowledge.get">);
  return got.found && Number.isInteger(got.revision) ? (got.revision as number) : null;
}

function field(hit: object, name: string): unknown {
  return (hit as Record<string, unknown>)[name];
}

// A (namespace, publication id) group is one Map key: the JSON of the pair.
function splitGroup(key: string): [string, string] {
  return JSON.parse(key) as [string, string];
}

/** The (namespace, publication id) group of each well-formed `publication:<id>` tag of `hit`. */
function hitGroups(hit: object, home: string): string[] {
  const tags = field(hit, "tags");
  const namespace = (field(hit, "namespace") as string | undefined) || home;
  const ids = (Array.isArray(tags) ? tags : [])
    .filter((t): t is string => typeof t === "string" && t.startsWith(TAG_PREFIX))
    .map((t) => t.slice(TAG_PREFIX.length))
    .filter((id) => PUBLICATION_ID.test(id));
  return [...new Set(ids)].map((id) => JSON.stringify([namespace, id]));
}

/** Whether the publication's marker holds `hit`: the marker itself, or a document part at the
 *  hit's address and, when the hit names one, at its revision. */
function holds(marker: Marker | null, publicationId: string, hit: object): boolean {
  if (!marker) return false;
  const uri = field(hit, "source_uri");
  if (uri === defaultMarkerUri(publicationId)) return true;
  const revision = field(hit, "revision");
  return marker.parts.some(
    (p) => DOCUMENT_OPS.includes(p.op) && p.sourceUri === uri && (!revision || revision === p.revision),
  );
}
