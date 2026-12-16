import { afterEach, describe, expect, it, vi } from "vitest";

const post = vi.hoisted(() => vi.fn());
vi.mock("../api", async (orig) => ({ ...(await orig<typeof import("../api")>()), post }));

import { ApiError } from "../lib/errors";
import { downloadBundle, partClock, uploadBundle, type Transfer } from "./instance";

afterEach(() => vi.clearAllMocks());

describe("bundle parts", () => {
  it("uploads a file part by part, the first starting the upload and the last flagged", async () => {
    post.mockImplementation(async (_path: string, body: { seq: number }) => ({ id: "u1", parts: body.seq + 1 }));
    const bytes = new Uint8Array(11).map((_, i) => 250 - i);
    const sent: number[] = [];
    const t = await uploadBundle(new Blob([bytes]), (n) => sent.push(n), 4);
    expect(t.id).toBe("u1");
    const bodies = post.mock.calls.map(([path, body]) => {
      expect(path).toBe("/v1/instance.bundle.put_part");
      return body;
    });
    expect(bodies.map((b) => [b.transfer_id, b.seq, b.last])).toEqual([
      ["", 0, false],
      ["u1", 1, false],
      ["u1", 2, true],
    ]);
    const joined = bodies.flatMap((b) => Array.from(atob(b.data_b64), (c) => c.charCodeAt(0)));
    expect(new Uint8Array(joined)).toEqual(bytes);
    expect(sent).toEqual([4, 8, 11]);
  });

  it("refuses an empty file", async () => {
    await expect(uploadBundle(new Blob([]))).rejects.toThrow("empty");
    expect(post).not.toHaveBeenCalled();
  });

  it("downloads a stored bundle's parts in order, joined", async () => {
    post.mockImplementation(async (_path: string, body: { seq: number }) => ({
      data_b64: btoa(["ab", "cd", "e"][body.seq]),
    }));
    const blob = await downloadBundle({ id: "t1", parts: 3, size: 5 } as Transfer);
    expect(await blob.text()).toBe("abcde");
    expect(post.mock.calls.map(([, b]) => b)).toEqual([0, 1, 2].map((seq) => ({ transfer_id: "t1", seq })));
  });

  it("refuses a download that is not the size stored", async () => {
    post.mockResolvedValue({ data_b64: btoa("ab") });
    await expect(downloadBundle({ id: "t1", parts: 2, size: 5 } as Transfer)).rejects.toThrow("incomplete");
  });

  it("sends a part again after a cut connection or a retryable error, waiting as the server asks", async () => {
    const slept: number[] = [];
    vi.spyOn(partClock, "sleep").mockImplementation(async (ms) => void slept.push(ms));
    const busy = new ApiError({ status: 503, code: "OVERLOADED", detail: { retryable: true, retry_after_s: 30 } });
    post
      .mockRejectedValueOnce(new TypeError("Failed to fetch"))
      .mockRejectedValueOnce(busy)
      .mockResolvedValue({ id: "u1", parts: 1 });
    const t = await uploadBundle(new Blob([new Uint8Array([1, 2, 3])]));
    expect(t.id).toBe("u1");
    expect(post).toHaveBeenCalledTimes(3);
    expect(slept).toEqual([1000, 30000]);
  });

  it("sends a part again after a gateway's answer with no Loom body, as the server classes it", async () => {
    vi.spyOn(partClock, "sleep").mockImplementation(async () => {});
    post
      .mockRejectedValueOnce(new ApiError({ status: 502 }))
      .mockRejectedValueOnce(new ApiError({ status: 504 }))
      .mockResolvedValue({ id: "u1", parts: 1 });
    expect((await uploadBundle(new Blob([new Uint8Array([1])]))).id).toBe("u1");
    expect(post).toHaveBeenCalledTimes(3);
    post.mockReset().mockRejectedValue(new ApiError({ status: 500 }));
    await expect(uploadBundle(new Blob([new Uint8Array([1])]))).rejects.toBeInstanceOf(ApiError);
    expect(post).toHaveBeenCalledTimes(1);
  });

  it("does not send a part again after a refusal", async () => {
    post.mockRejectedValue(new ApiError({ status: 409, code: "PRECONDITION_FAILED", detail: { retryable: false } }));
    await expect(uploadBundle(new Blob([new Uint8Array([1])]))).rejects.toBeInstanceOf(ApiError);
    expect(post).toHaveBeenCalledTimes(1);
  });
});
