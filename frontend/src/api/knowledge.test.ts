import { afterEach, describe, expect, it, vi } from "vitest";
import {
  addKnowledge,
  checkQuote,
  deleteKnowledge,
  downloadKnowledge,
  fetchKnowledgePreview,
  ingestKnowledge,
  knowledgeFormats,
  listKnowledge,
  liveRevision,
  MOVE_MAX,
  moveKnowledge,
  PREVIEW_TEXT_BYTES,
  previewKind,
  searchKnowledge,
  searchKnowledgeLive,
  updateKnowledgeMetadata,
  uploadKnowledgeFile,
  vectorSearchSet,
  vectorSearchStatus,
} from "./knowledge";
import { ApiError } from "../lib/errors";

// knowledge.download is a GET the browser then saves; it rides the shared request path,
// so its failures come back as the same ApiError every post() throws: code and request
// id kept, and an object `detail` never stringified into the message.

const id = { org: "dev", namespace: "team" };

function stubFetch(status: number, body: string, headers: Record<string, string> = {}) {
  const fetchMock = vi.fn(async (_url: string, _init?: RequestInit) => new Response(body, { status, headers }));
  vi.stubGlobal("fetch", fetchMock);
  return fetchMock;
}

async function rejection(p: Promise<unknown>): Promise<ApiError> {
  const err: unknown = await p.then(
    () => undefined,
    (e: unknown) => e,
  );
  if (!(err instanceof ApiError)) throw new Error(`expected an ApiError, got ${String(err)}`);
  return err;
}

afterEach(() => {
  vi.unstubAllGlobals();
  vi.restoreAllMocks();
  vi.useRealTimers();
});

describe("fetchKnowledgePreview", () => {
  it("answers null when the document has no preserved blob", async () => {
    stubFetch(404, '{"detail":{"code":"NOT_FOUND","message":"no blob"}}');
    await expect(fetchKnowledgePreview(id, "doc://a")).resolves.toBeNull();
  });

  it("throws an ApiError carrying the code and request id of an object detail", async () => {
    stubFetch(403, '{"detail":{"code":"AUTH_INSUFFICIENT"}}', { "X-Request-Id": "req-1" });
    const err = await rejection(fetchKnowledgePreview(id, "doc://a"));
    expect(err.status).toBe(403);
    expect(err.code).toBe("AUTH_INSUFFICIENT");
    expect(err.requestId).toBe("req-1");
    expect(err.message).not.toContain("[object Object]");
  });
});

describe("downloadKnowledge", () => {
  it("throws an ApiError for an object detail with no message", async () => {
    stubFetch(403, '{"detail":{"code":"AUTH_INSUFFICIENT"}}', { "X-Request-Id": "req-2" });
    const err = await rejection(downloadKnowledge(id, "doc://a", "a.md"));
    expect(err.code).toBe("AUTH_INSUFFICIENT");
    expect(err.requestId).toBe("req-2");
    expect(err.message).not.toContain("[object Object]");
  });

  it("keeps the server's message when the detail has one", async () => {
    stubFetch(403, '{"detail":{"code":"AUTH_INSUFFICIENT","message":"principal cannot access dev/team"}}');
    const err = await rejection(downloadKnowledge(id, "doc://a", "a.md"));
    expect(err.message).toBe("principal cannot access dev/team");
  });

  it("throws an ApiError with the status for a proxy's HTML 502", async () => {
    stubFetch(502, "<html><body>Bad Gateway</body></html>", {
      "Content-Type": "text/html",
      "X-Request-Id": "req-3",
    });
    const err = await rejection(downloadKnowledge(id, "doc://a", "a.md"));
    expect(err.status).toBe(502);
    expect(err.code).toBe("");
    expect(err.requestId).toBe("req-3");
  });
});

describe("downloadKnowledge success", () => {
  function captureDownload() {
    const createObjectURL = vi.fn((_b: Blob) => "blob:doc-1");
    const revokeObjectURL = vi.fn((_u: string) => undefined);
    vi.stubGlobal(
      "URL",
      class extends URL {
        static createObjectURL = createObjectURL;
        static revokeObjectURL = revokeObjectURL;
      },
    );
    const saved: Array<{ href: string; download: string }> = [];
    vi.spyOn(HTMLAnchorElement.prototype, "click").mockImplementation(function (this: HTMLAnchorElement) {
      saved.push({ href: this.href, download: this.download });
    });
    return { createObjectURL, revokeObjectURL, saved };
  }

  it("saves under the server's Content-Disposition filename and revokes the blob URL", async () => {
    vi.useFakeTimers();
    const fetchMock = stubFetch(200, "# notes", { "Content-Disposition": 'attachment; filename="report.pdf"' });
    const { createObjectURL, revokeObjectURL, saved } = captureDownload();
    await downloadKnowledge(id, "doc://a", "a.md");
    expect(fetchMock.mock.calls[0][0]).toBe("/v1/knowledge.download?org=dev&namespace=team&source_uri=doc%3A%2F%2Fa");
    expect(createObjectURL).toHaveBeenCalledTimes(1);
    expect(saved).toEqual([{ href: "blob:doc-1", download: "report.pdf" }]);
    expect(revokeObjectURL).not.toHaveBeenCalled();
    vi.runAllTimers();
    expect(revokeObjectURL).toHaveBeenCalledWith("blob:doc-1");
  });

  it("falls back to the caller's filename when the server sends none", async () => {
    stubFetch(200, "# notes");
    const { saved } = captureDownload();
    await downloadKnowledge(id, "doc://a", "a.md");
    expect(saved.map((s) => s.download)).toEqual(["a.md"]);
  });
});

describe("previewKind", () => {
  it("previews only passive text and raster image types", () => {
    for (const t of ["text/plain", "text/plain; charset=utf-8", "TEXT/MARKDOWN", "text/csv", "application/json"])
      expect(previewKind(t)).toBe("text");
    for (const t of ["image/png", "image/jpeg", "image/gif", "image/webp"]) expect(previewKind(t)).toBe("image");
  });

  it("downloads active, unknown and document types", () => {
    for (const t of [
      "text/html",
      "image/svg+xml",
      "application/xhtml+xml",
      "application/xml",
      "text/xml",
      "application/pdf",
      "application/octet-stream",
      "text/javascript",
      "",
      "garbage",
    ])
      expect(previewKind(t)).toBe("download");
  });
});

describe("fetchKnowledgePreview keeps the bytes passive", () => {
  function captureBlobs() {
    const blobs: Blob[] = [];
    vi.stubGlobal(
      "URL",
      class extends URL {
        static createObjectURL = vi.fn((b: Blob) => {
          blobs.push(b);
          return `blob:p-${blobs.length}`;
        });
        static revokeObjectURL = vi.fn();
      },
    );
    return blobs;
  }

  it("reads text as a string and makes no URL for it", async () => {
    stubFetch(200, "<script>alert(1)</script>", { "Content-Type": "text/markdown" });
    const blobs = captureBlobs();
    const p = await fetchKnowledgePreview(id, "doc://a");
    expect(p).toMatchObject({ kind: "text", url: null, text: "<script>alert(1)</script>" });
    expect(blobs).toEqual([]);
  });

  it("reads no more than the preview's share of a long text file", async () => {
    stubFetch(200, "a".repeat(PREVIEW_TEXT_BYTES + 10), { "Content-Type": "text/plain" });
    const p = await fetchKnowledgePreview(id, "doc://a");
    expect(p?.text).toHaveLength(PREVIEW_TEXT_BYTES);
    expect(p?.size).toBe(PREVIEW_TEXT_BYTES + 10);
  });

  it("drops a character the cap cuts in two rather than showing a replacement mark", async () => {
    // "é" is two bytes; the cap falls between them.
    stubFetch(200, `${"a".repeat(PREVIEW_TEXT_BYTES - 1)}é`, { "Content-Type": "text/plain" });
    const p = await fetchKnowledgePreview(id, "doc://a");
    expect(p?.text).toHaveLength(PREVIEW_TEXT_BYTES - 1);
    expect(p?.text?.endsWith("\uFFFD")).toBe(false);
  });

  it("gives an image its own allowlisted type", async () => {
    stubFetch(200, "x", { "Content-Type": "image/png; foo=bar" });
    const blobs = captureBlobs();
    expect(await fetchKnowledgePreview(id, "doc://a")).toMatchObject({ kind: "image", url: "blob:p-1" });
    expect(blobs[0].type).toBe("image/png");
  });

  it("makes no URL for an active or unknown type", async () => {
    for (const t of ["text/html", "image/svg+xml", "application/pdf", "application/octet-stream"]) {
      stubFetch(200, "<svg onload=alert(1)>", { "Content-Type": t });
      const blobs = captureBlobs();
      expect(await fetchKnowledgePreview(id, "doc://a")).toMatchObject({ kind: "download", url: null });
      expect(blobs).toEqual([]);
    }
  });
});

describe("downloadKnowledge blob", () => {
  it("is application/octet-stream so the blob: URL never renders", async () => {
    stubFetch(200, "<html><script>alert(1)</script>", { "Content-Type": "text/html" });
    const blobs: Blob[] = [];
    vi.stubGlobal(
      "URL",
      class extends URL {
        static createObjectURL = vi.fn((b: Blob) => (blobs.push(b), "blob:d"));
        static revokeObjectURL = vi.fn();
      },
    );
    vi.spyOn(HTMLAnchorElement.prototype, "click").mockImplementation(() => undefined);
    await downloadKnowledge(id, "doc://a", "a.html");
    expect(blobs.map((b) => b.type)).toEqual(["application/octet-stream"]);
  });
});

describe("listKnowledge", () => {
  it("sends a uri prefix as uri_prefix, and none when unset", async () => {
    const fetchMock = stubFetch(200, '{"rows":[],"next_cursor":null}', { "Content-Type": "application/json" });
    await listKnowledge(id, { uriPrefix: ["docs/late.md"] });
    await listKnowledge(id);
    const bodies = fetchMock.mock.calls.map(([, init]) => JSON.parse(String(init?.body)));
    expect(bodies[0].uri_prefix).toEqual(["docs/late.md"]);
    expect(bodies[1]).not.toHaveProperty("uri_prefix");
  });

  it("sends the tags to leave out as tags_none, and no key when there are none", async () => {
    const fetchMock = stubFetch(200, '{"rows":[],"next_cursor":null}', { "Content-Type": "application/json" });
    await listKnowledge(id, { tagsNone: ["source-kind:repo_file"] });
    await listKnowledge(id, { tagsNone: [] });
    await listKnowledge(id);
    const bodies = fetchMock.mock.calls.map(([, init]) => JSON.parse(String(init?.body)));
    expect(bodies[0].tags_none).toEqual(["source-kind:repo_file"]);
    expect(bodies[1]).not.toHaveProperty("tags_none");
    expect(bodies[2]).not.toHaveProperty("tags_none");
  });
});

describe("uploading a file", () => {
  it("sends the file's bytes as they are, its name and type in the query, no consumer added", async () => {
    const fetchMock = stubFetch(201, '{"upload_id":"up-1","format":"pdf"}');
    const file = new File([new Uint8Array([0x25, 0x50, 0x00, 0xff])], "Q3 spec.pdf", { type: "application/pdf" });
    const up = await uploadKnowledgeFile(id, file);
    expect(up.upload_id).toBe("up-1");
    const [url, init] = fetchMock.mock.calls[0];
    const u = new URL(url, "http://loom.test");
    expect(u.pathname).toBe("/v1/knowledge.upload");
    expect(Object.fromEntries(u.searchParams)).toEqual({
      org: "dev",
      namespace: "team",
      filename: "Q3 spec.pdf",
      content_type: "application/pdf",
    });
    expect(init?.body).toBe(file);
    expect((init?.headers as Record<string, string>)["Content-Type"]).toBe("application/octet-stream");
  });

  it("names expected_revision on the ingest only when it is set", async () => {
    const fetchMock = stubFetch(200, '{"ingestion_id":"job-1","state":"pending","source_uri":"a"}');
    await ingestKnowledge(id, { upload_id: "up-1", source_uri: "a" });
    await ingestKnowledge(id, { upload_id: "up-1", source_uri: "a", expected_revision: 0 });
    const [first, second] = fetchMock.mock.calls.map(([, init]) => JSON.parse(String(init?.body)));
    expect(first).not.toHaveProperty("expected_revision");
    expect(second.expected_revision).toBe(0);
  });

  it("reads a server that predates knowledge.formats as listing nothing", async () => {
    stubFetch(404, '{"detail":{"code":"NOT_FOUND"}}');
    await expect(knowledgeFormats(id)).resolves.toBeNull();
  });
});

describe("guarded writes", () => {
  it("name expected_revision only when it is set, 0 included", async () => {
    const fetchMock = stubFetch(200, '{"outcome":"published"}');
    await addKnowledge(id, { source_uri: "a", content: "x" });
    await addKnowledge(id, { source_uri: "a", content: "x", expected_revision: 0 });
    await updateKnowledgeMetadata(id, "a", { title: "A", expected_revision: 4 });
    await deleteKnowledge(id, "a");
    await deleteKnowledge(id, "a", { expected_revision: 4 });
    const sent = fetchMock.mock.calls.map(([, init]) => JSON.parse(String(init?.body)).expected_revision);
    expect(sent).toEqual([undefined, 0, 4, undefined, 4]);
  });

  it("reads the live revision, its write time, title and tags with one line of the text, null when nothing is live", async () => {
    const fetchMock = stubFetch(
      200,
      '{"found":true,"source_uri":"a","title":"A","tags":["x"],"revision":6,"ingested_at":"2026-12-12T10:04:00","content":"# A"}',
    );
    await expect(liveRevision(id, "a")).resolves.toEqual({
      revision: 6,
      ingested_at: "2026-12-12T10:04:00",
      title: "A",
      tags: ["x"],
    });
    // As the dashboard: no agent read is counted.
    expect(JSON.parse(String(fetchMock.mock.calls[0][1]?.body))).toEqual({
      consumer: "loom-ui",
      org: "dev",
      namespace: "team",
      source_uri: "a",
      lines: { start: 1, end: 1 },
    });
    stubFetch(200, '{"found":false,"source_uri":"a"}');
    await expect(liveRevision(id, "a")).resolves.toBeNull();
  });
});

describe("searchKnowledge", () => {
  it("searches the namespace shown alone, for the hits asked, and answers its results", async () => {
    const hit = { source_uri: "docs/a.md", chunk_idx: 0, content: "x", section: "", score: 1 };
    const fetchMock = stubFetch(200, JSON.stringify({ results: [hit] }));
    const found = await searchKnowledge({ org: "acme", namespace: "team" }, "retention", 20);
    expect(found.results).toEqual([hit]);
    // A server older than the two fields sends neither.
    expect(found.vector_methods).toBeUndefined();
    expect(found.vector_index_skipped).toBeUndefined();
    const [url, init] = fetchMock.mock.calls[0];
    expect(String(url)).toMatch(/\/v1\/knowledge\.search$/);
    // "this", not the op's default: another namespace's hit would open nothing here.
    expect(JSON.parse(String(init?.body))).toMatchObject({
      org: "acme",
      namespace: "team",
      query: "retention",
      top_k: 20,
      namespace_scope: "this",
    });
  });

  // Fails when the client drops what the server said of the vector leg: the search page
  // would then label no method.
  it("answers the methods that ranked the vector leg and the namespaces scanned instead", async () => {
    const skipped = [{ namespace: "team", reason: "building" }];
    stubFetch(200, JSON.stringify({ results: [], vector_methods: ["brute_force"], vector_index_skipped: skipped }));
    const found = await searchKnowledge({ org: "acme", namespace: "team" }, "retention", 10);
    expect(found.vector_methods).toEqual(["brute_force"]);
    expect(found.vector_index_skipped).toEqual(skipped);
  });

  // Fails when a search that names no source sends a selection: the server would run a
  // live search nobody asked for.
  it("sends no live selection", async () => {
    const fetchMock = stubFetch(200, JSON.stringify({ results: [] }));
    await searchKnowledge({ org: "acme", namespace: "team" }, "retention", 10, { namespaces: ["ops"] });
    const body = JSON.parse(String(fetchMock.mock.calls[0][1]?.body));
    expect(body).toMatchObject({ namespace: "team", namespaces: ["ops"] });
    expect(body).not.toHaveProperty("live_sources");
  });

  // Fails when a filter goes under another name than the op's, or when a search with no
  // filter sends one: a server a release behind would name it among the fields it ignored.
  it("sends each filter set by the op's field name, and none when none is set", async () => {
    const fetchMock = stubFetch(200, JSON.stringify({ results: [], next_cursor: "c-2" }));
    const found = await searchKnowledge({ org: "acme", namespace: "team" }, "retention", 10, {
      filters: {
        since: "2026-03-01T00:00:00.000Z",
        until: "2026-03-31T23:59:59.999Z",
        tagsEvery: ["billing", "specs"],
        words: true,
        recent: true,
        allWords: true,
        contains: "ERR-4012",
        folder: "docs/guides/",
        cursor: "c-1",
      },
    });
    expect(found.next_cursor).toBe("c-2");
    expect(JSON.parse(String(fetchMock.mock.calls[0][1]?.body))).toMatchObject({
      since: "2026-03-01T00:00:00.000Z",
      until: "2026-03-31T23:59:59.999Z",
      tags: ["billing", "specs"],
      tags_every: true,
      search_mode: "lexical",
      order: "recent",
      match: "all",
      contains: "ERR-4012",
      // One prefix: the folder typed.
      uri_prefix: ["docs/guides/"],
      cursor: "c-1",
    });
    await searchKnowledge({ org: "acme", namespace: "team" }, "retention", 10, {
      filters: {
        since: "",
        until: "",
        tagsEvery: [],
        words: false,
        recent: false,
        allWords: false,
        contains: "",
        folder: "",
      },
    });
    expect(Object.keys(JSON.parse(String(fetchMock.mock.calls[1][1]?.body))).sort()).toEqual([
      "consumer",
      "namespace",
      "namespace_scope",
      "org",
      "query",
      "top_k",
    ]);
  });

  // Fails when the wrapper drops the callback (a report of the search could then name no
  // response), or sends it in the body.
  it("hears the response's request id", async () => {
    const heard: string[] = [];
    const onRequestId = (requestId: string) => heard.push(requestId);
    const fetchMock = stubFetch(200, JSON.stringify({ results: [] }), { "X-Request-Id": "req-9" });
    await searchKnowledge({ org: "acme", namespace: "team" }, "retention", 10, { onRequestId });
    expect(heard).toEqual(["req-9"]);
    expect(Object.keys(JSON.parse(String(fetchMock.mock.calls[0][1]?.body))).sort()).toEqual([
      "consumer",
      "namespace",
      "namespace_scope",
      "org",
      "query",
      "top_k",
    ]);
    // A response without the header is heard as "".
    stubFetch(200, JSON.stringify({ results: [] }));
    await searchKnowledge({ org: "acme", namespace: "team" }, "retention", 10, { onRequestId });
    expect(heard).toEqual(["req-9", ""]);
  });
});

describe("searchKnowledgeLive", () => {
  const picked = [
    { namespace: "ops", name: "drive" },
    { namespace: "team", name: "wiki" },
  ];

  // Fails when the selection changes order or is sent in a second call, or when the
  // search stops reading exactly the places named.
  it("posts what searchKnowledge posts plus the sources in the order given, and answers the live section", async () => {
    const live = { results: [], sources: [{ ...picked[0], status: "searched", hits: 0, reason: "" }], reason: "" };
    const fetchMock = stubFetch(200, JSON.stringify({ results: [], live }));
    const found = await searchKnowledgeLive({ org: "acme", namespace: "team" }, "retention", 10, {
      namespaces: ["ops"],
      liveSources: picked,
    });
    expect(found).toEqual({ results: [], live });
    expect(fetchMock).toHaveBeenCalledTimes(1);
    const [url, init] = fetchMock.mock.calls[0];
    expect(String(url)).toMatch(/\/v1\/knowledge\.search$/);
    // Every request names the dashboard as its consumer.
    const { consumer: _every, ...body } = JSON.parse(String(init?.body));
    expect(body).toEqual({
      org: "acme",
      namespace: "team",
      query: "retention",
      top_k: 10,
      namespace_scope: "this",
      namespaces: ["ops"],
      live_sources: picked,
    });
  });

  // Fails when an answer of a server that ignored the selection reads as a live search
  // that found nothing.
  it("answers a null live section for an answer that holds none", async () => {
    stubFetch(200, JSON.stringify({ results: [], ignored_args: ["live_sources"] }));
    const found = await searchKnowledgeLive({ org: "acme", namespace: "team" }, "retention", 10, {
      liveSources: picked.slice(0, 1),
    });
    expect(found.live).toBeNull();
  });

  // Fails when a search with live sources picked cannot be reported: its wrapper drops the
  // callback, or sends it in the body.
  it("hears the response's request id", async () => {
    const heard: string[] = [];
    const onRequestId = (requestId: string) => heard.push(requestId);
    const fetchMock = stubFetch(200, JSON.stringify({ results: [] }), { "X-Request-Id": "req-9" });
    await searchKnowledgeLive({ org: "acme", namespace: "team" }, "retention", 10, {
      liveSources: picked.slice(0, 1),
      onRequestId,
    });
    expect(heard).toEqual(["req-9"]);
    expect(Object.keys(JSON.parse(String(fetchMock.mock.calls[0][1]?.body))).sort()).toEqual([
      "consumer",
      "live_sources",
      "namespace",
      "namespace_scope",
      "org",
      "query",
      "top_k",
    ]);
    stubFetch(200, JSON.stringify({ results: [] }));
    await searchKnowledgeLive({ org: "acme", namespace: "team" }, "retention", 10, {
      liveSources: picked.slice(0, 1),
      onRequestId,
    });
    expect(heard).toEqual(["req-9", ""]);
  });
});

describe("the document vector search method", () => {
  const STATUS = {
    method: "brute_force",
    state: "off",
    serving: false,
    chunks_live: 250000,
    estimate: { storage_bytes: 1, memory_bytes: 1, build_seconds: 60 },
    reference: null,
    eligible: true,
    refusal: "",
  };

  it("reads the status of the namespace named", async () => {
    const fetchMock = stubFetch(200, JSON.stringify(STATUS));
    await expect(vectorSearchStatus({ org: "acme", namespace: "team" })).resolves.toEqual(STATUS);
    const [url, init] = fetchMock.mock.calls[0];
    expect(String(url)).toMatch(/\/v1\/knowledge\.vector_search_status$/);
    expect(JSON.parse(String(init?.body))).toMatchObject({ org: "acme", namespace: "team" });
  });

  // Fails when a set is sent as a dry run by default (nothing would be built), or a dry
  // run as a real call (a preview would build).
  it("sets the method, and changes nothing on a dry run", async () => {
    const fetchMock = stubFetch(200, JSON.stringify({ ...STATUS, method: "hnsw", state: "building", changed: true }));
    const after = await vectorSearchSet({ org: "acme", namespace: "team" }, "hnsw");
    expect(after.state).toBe("building");
    await vectorSearchSet({ org: "acme", namespace: "team" }, "brute_force", true);
    const sent = fetchMock.mock.calls.map(([url, init]) => [String(url), JSON.parse(String(init?.body))]);
    expect(sent).toMatchObject([
      [
        expect.stringMatching(/\/v1\/knowledge\.vector_search_set$/),
        { org: "acme", namespace: "team", method: "hnsw", dry_run: false },
      ],
      [
        expect.stringMatching(/\/v1\/knowledge\.vector_search_set$/),
        { org: "acme", namespace: "team", method: "brute_force", dry_run: true },
      ],
    ]);
  });
});

describe("moveKnowledge", () => {
  function moves(found: (sent: string[]) => boolean) {
    const sent: string[][] = [];
    vi.stubGlobal(
      "fetch",
      vi.fn(async (_url: string, init?: RequestInit) => {
        const uris = JSON.parse(String(init?.body)).source_uris as string[];
        sent.push(uris);
        const results = uris.map((u) => ({ source_uri: u, moved: true, reason: "" }));
        return new Response(JSON.stringify({ found: found(uris), to_namespace: "col-b", results }), { status: 200 });
      }),
    );
    return sent;
  }
  const uris = Array.from({ length: MOVE_MAX * 2 + 1 }, (_, i) => `doc://${i}`);

  it("sends a selection past the op's maximum in calls it takes, and merges the answers", async () => {
    const sent = moves(() => true);
    const r = await moveKnowledge(id, "col-b", uris);
    expect(sent.map((s) => s.length)).toEqual([MOVE_MAX, MOVE_MAX, 1]);
    expect(r.found).toBe(true);
    expect(r.results.map((x) => x.source_uri)).toEqual(uris);
  });

  it("hands each call's answers on as it lands, and none for one that failed", async () => {
    let calls = 0;
    vi.stubGlobal(
      "fetch",
      vi.fn(async (_url: string, init?: RequestInit) => {
        calls += 1;
        if (calls === 3) return new Response(JSON.stringify({ code: "INTERNAL_ERROR", message: "x" }), { status: 500 });
        const batch = JSON.parse(String(init?.body)).source_uris as string[];
        const results = batch.map((u) => ({ source_uri: u, moved: true, reason: "" }));
        return new Response(JSON.stringify({ found: true, results }), { status: 200 });
      }),
    );
    const seen: number[] = [];
    await moveKnowledge(id, "col-b", uris, undefined, (results) => seen.push(results.length));
    expect(seen).toEqual([MOVE_MAX, MOVE_MAX, 0]);
  });

  it("sends no further call once its signal is aborted", async () => {
    const controller = new AbortController();
    const sent = moves(() => {
      controller.abort();
      return true;
    });
    const r = await moveKnowledge(id, "col-b", uris, controller.signal);
    expect(sent).toHaveLength(1);
    expect(r.results).toHaveLength(MOVE_MAX);
    expect(r.error).toBeUndefined();
  });

  it("stops at a call that fails, with the answers before it and the error", async () => {
    let calls = 0;
    vi.stubGlobal(
      "fetch",
      vi.fn(async (_url: string, init?: RequestInit) => {
        calls += 1;
        if (calls === 2) return new Response(JSON.stringify({ code: "INTERNAL_ERROR", message: "x" }), { status: 500 });
        const batch = JSON.parse(String(init?.body)).source_uris as string[];
        const results = batch.map((u) => ({ source_uri: u, moved: true, reason: "" }));
        return new Response(JSON.stringify({ found: true, to_namespace: "col-b", results }), { status: 200 });
      }),
    );
    const r = await moveKnowledge(id, "col-b", uris);
    expect(calls).toBe(2);
    expect(r.found).toBe(true);
    expect(r.results).toHaveLength(MOVE_MAX);
    expect(r.error).toBeInstanceOf(ApiError);
  });

  it("stops at a call that finds the place closed, with the answers before it", async () => {
    const sent = moves((batch) => batch[0] !== uris[MOVE_MAX]);
    const r = await moveKnowledge(id, "col-b", uris);
    expect(sent).toHaveLength(2);
    expect(r.found).toBe(false);
    expect(r.results).toHaveLength(MOVE_MAX);
  });
});

describe("checkQuote", () => {
  it("sends one citation of the document at the revision given, and answers its verdict", async () => {
    const answer = { verdict: "found", reason: "", recheck: `7:27:${"0".repeat(64)}`, text_sha256: "1".repeat(64) };
    const fetchMock = stubFetch(200, JSON.stringify({ citations: [answer], verdict_counts: { found: 1 } }));
    await expect(checkQuote(id, "notes/billing.md", 4, "Invoices go out on Fridays.")).resolves.toEqual(answer);
    const [url, init] = fetchMock.mock.calls[0];
    expect(url).toBe("/v1/knowledge.citations.check");
    expect(JSON.parse(String(init?.body))).toMatchObject({
      org: "dev",
      namespace: "team",
      citations: [{ ref: { key: "notes/billing.md", version: 4 }, quote: "Invoices go out on Fridays." }],
    });
  });

  it("throws the server's refusal as an ApiError", async () => {
    stubFetch(429, '{"detail":{"code":"RATE_LIMITED","message":"slow down"}}', { "X-Request-Id": "req-9" });
    const err = await rejection(checkQuote(id, "notes/billing.md", 4, "Invoices go out on Fridays."));
    expect(err.code).toBe("RATE_LIMITED");
    expect(err.requestId).toBe("req-9");
  });
});
