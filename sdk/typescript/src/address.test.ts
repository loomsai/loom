import { describe, expect, it } from "vitest";
import { checkBaseUrl, SERVER_PLACEHOLDER, serverShown } from "./address.js";
import { LoomError } from "./errors.js";

const S = "https://loom.example/base";

describe("serverShown", () => {
  it.each([
    [S, S],
    ["https://ci:made-up@loom.example/base", S],
    ["https://made-up@loom.example/base", S],
    ["https://me@corp:made-up@loom.example/base", S],
    ["https://loom.example/base?key=word", S],
    ["https://loom.example/base#frag", S],
    ["https://loom.example/base?", S],
    ["https://loom.example/base#", S],
    ["https://ci:made-up@loom.example/base?key=word#frag", S],
    ["not a url", "not a url"],
    ["https://loom.example/%40team", "https://loom.example/%40team"],
    ["https://ci:made-up@LOOM.example:443/Base", "https://LOOM.example:443/Base"],
    ["HTTPS://ci:made-up@loom.example/base", "HTTPS://loom.example/base"],
  ])("shows %s without user:password@, query or fragment", (given, shown) => {
    expect(serverShown(given)).toBe(shown);
  });

  it.each([
    "https://loom.example/@team",
    "https://ci:8443/made-up@loom.example",
    "https://ci:made-up@loom.example:port",
    "ci:made-up@loom.example",
    "not a url?x",
    "https://ci:made-up@loom.example/base?to=a@b",
    // `URL` ends the authority of an http(s) address at a backslash: the host stands before it.
    "https://one.example\\@two.example",
    "https://a.example\\b@c.example/base",
    "https://CORP\\ci:made-up@loom.example",
  ])("shows the placeholder for %s, which it cannot tell an address in", (given) => {
    expect(serverShown(given)).toBe(SERVER_PLACEHOLDER);
  });

  it("answers the same when applied to its own answer", () => {
    for (const given of [
      S,
      "https://ci:made-up@loom.example/base?key=word#frag",
      "https://loom.example/@team",
      "https://ci:made-up@LOOM.example:443/Base",
      "not a url",
    ])
      expect(serverShown(serverShown(given))).toBe(serverShown(given));
  });
});

describe("checkBaseUrl", () => {
  const refusal = (baseUrl: string, who?: string): LoomError => {
    try {
      checkBaseUrl(baseUrl, who);
    } catch (e) {
      return e as LoomError;
    }
    throw new Error(`${baseUrl} was not refused`);
  };

  it("takes an http(s) address that is shown as given", () => {
    for (const baseUrl of [S, "http://localhost:7777", "https://loom.example/%40team"])
      expect(() => checkBaseUrl(baseUrl)).not.toThrow();
  });

  it.each([
    ["https://ci:made-up@loom.example/base", ""],
    ["https://loom.example/base?key=word", ""],
    ["https://loom.example/base#frag", ""],
    ["not a url", ""],
    ["ftp://loom.example", ""],
    ["http://", ""],
    // The placeholder itself is no address, and holds no @ to write as %40.
    [SERVER_PLACEHOLDER, ""],
    // A value with no @ has none to write as %40.
    ["not a url?x", ""],
    ["localhost:7777?x=1", ""],
    ["https://loom.example/@team", "; an @ in its path is written %40"],
    ["https://ci:8443/made-up@loom.example", "; an @ in its path is written %40"],
    ["https://one.example\\@two.example", "; an @ in its path is written %40"],
  ])("refuses %s with a text that holds no part of it", (baseUrl, advice) => {
    const err = refusal(baseUrl);
    expect(err).toBeInstanceOf(LoomError);
    expect(err.message).toBe(
      `Transport: baseUrl must be an http(s) URL without user:password@, query or fragment${advice}`,
    );
    expect([err.category, err.retryable]).toEqual(["input", false]);
  });

  it("names the class that was given the address", () => {
    expect(refusal("https://loom.example/base?key=word", "MachineLogin").message).toBe(
      "MachineLogin: baseUrl must be an http(s) URL without user:password@, query or fragment",
    );
  });
});
