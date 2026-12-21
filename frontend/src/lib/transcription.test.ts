/**
 * Add document's transcription options: an upload with every option at its default sends no
 * `transcription`, a changed option is sent alone, and a value past the server's bounds is
 * refused before anything is sent.
 */
import { describe, expect, it } from "vitest";
import {
  TRANSCRIPTION_DEFAULTS,
  transcriptionBody,
  transcriptionRefusals,
  VOCABULARY_MAX,
  VOCABULARY_WORD_MAX,
} from "./transcription";

const form = (more: Partial<typeof TRANSCRIPTION_DEFAULTS>) => ({ ...TRANSCRIPTION_DEFAULTS, ...more });

describe("transcriptionBody", () => {
  // Fails when a plain upload sends the field, which a server a release behind names as
  // ignored, so every media upload to it would be cancelled for nothing.
  it("is undefined at the defaults, `auto` and blank lines included", () => {
    expect(transcriptionBody(TRANSCRIPTION_DEFAULTS)).toBeUndefined();
    expect(transcriptionBody(form({ language: " auto ", words: "\n  \n" }))).toBeUndefined();
  });

  it("sends each changed option alone", () => {
    expect(transcriptionBody(form({ language: "pt-BR" }))).toEqual({ language: "pt-BR" });
    expect(transcriptionBody(form({ speakers: "on" }))).toEqual({ diarize: true });
    expect(transcriptionBody(form({ speakers: "off" }))).toEqual({ diarize: false });
    expect(transcriptionBody(form({ words: " Acme Cloud \nquorum\n\nAcme Cloud" }))).toEqual({
      vocabulary: ["Acme Cloud", "quorum"],
    });
  });
});

describe("transcriptionRefusals", () => {
  const words = (n: number) => Array.from({ length: n }, (_, i) => `term${i}`).join("\n");

  it("takes the defaults and the bounds themselves", () => {
    expect(transcriptionRefusals(TRANSCRIPTION_DEFAULTS)).toEqual({});
    const long = "x".repeat(VOCABULARY_WORD_MAX);
    expect(transcriptionRefusals(form({ language: "de", words: `${words(VOCABULARY_MAX - 1)}\n${long}` }))).toEqual({});
  });

  it("refuses a 101st word and a 65-character word", () => {
    expect(transcriptionRefusals(form({ words: words(VOCABULARY_MAX + 1) })).words).toBe(
      "At most 100 words; this lists 101.",
    );
    const long = "x".repeat(VOCABULARY_WORD_MAX + 1);
    expect(transcriptionRefusals(form({ words: `quorum\n${long}` })).words).toBe(
      `A word is at most 64 characters; "${long}" has 65.`,
    );
  });

  // Fails when a word's length is counted in UTF-16 units: the server counts characters.
  it("counts characters as the server does", () => {
    expect(transcriptionRefusals(form({ words: "🎙".repeat(VOCABULARY_WORD_MAX) }))).toEqual({});
  });

  it("refuses a language that is not a tag the server takes", () => {
    for (const language of ["en", "pt-BR", "zh-Hant-TW", "auto"])
      expect(transcriptionRefusals(form({ language })).language).toBeUndefined();
    for (const language of ["English", "EN", "e", "pt_BR"])
      expect(transcriptionRefusals(form({ language })).language).toBe(
        `${language} is not a language tag: type one such as en or pt-BR, or auto to detect it.`,
      );
  });
});
