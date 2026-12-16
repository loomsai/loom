import { afterEach, describe, expect, it, vi } from "vitest";
import { saveJson, saveText } from "./download";

// What a download saves: the bytes of the Blob handed to the temporary link.

/** The Blob and the file name of the one download `run` starts. */
function captured(run: () => void): { blob: Blob; name: string } {
  let blob: Blob | null = null;
  let name = "";
  vi.spyOn(URL, "createObjectURL").mockImplementation((made) => {
    blob = made as Blob;
    return "blob:test";
  });
  vi.spyOn(HTMLAnchorElement.prototype, "click").mockImplementation(function (this: HTMLAnchorElement) {
    name = this.download;
  });
  run();
  if (blob === null) throw new Error("no download was started");
  return { blob, name };
}

const bytes = (blob: Blob) =>
  new Promise<Uint8Array>((resolve, reject) => {
    const reader = new FileReader();
    reader.onload = () => resolve(new Uint8Array(reader.result as ArrayBuffer));
    reader.onerror = () => reject(reader.error);
    reader.readAsArrayBuffer(blob);
  });

describe("download", () => {
  afterEach(() => vi.restoreAllMocks());

  // Fails if a saved text file differs from the text by one byte: a line ending rewritten,
  // a byte-order mark added, or a character re-encoded.
  it("saves text as its UTF-8 bytes", async () => {
    const text = "one\r\ntwo\n\ttab caf\u00e9 \u{1F600} {{loom.skill_namespace}} ";
    const { blob, name } = captured(() => saveText(text, "steps.md"));
    expect(name).toBe("steps.md");
    expect(Array.from(await bytes(blob))).toEqual(Array.from(new TextEncoder().encode(text)));
  });

  it("saves JSON indented", async () => {
    const { blob, name } = captured(() => saveJson({ a: [1] }, "a.json"));
    expect(name).toBe("a.json");
    expect(new TextDecoder().decode(await bytes(blob))).toBe(JSON.stringify({ a: [1] }, null, 2));
  });
});
