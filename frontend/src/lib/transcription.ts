/**
 * Add document's transcription options for an audio or video file, as `knowledge.ingest`
 * takes them in `transcription`. The bounds and the tag pattern are the server's
 * (tests/unit/test_dashboard_media_codes.py), so a value it would refuse is said before
 * anything is sent.
 */
import type { KnowledgeIngestTranscription } from "../api";
import { fmtInt } from "./format";

/** The most words a transcription takes, and the most characters in one. */
export const VOCABULARY_MAX = 100;
export const VOCABULARY_WORD_MAX = 64;

/** A language tag the server takes: `auto`, or a tag such as `en` or `pt-BR`. */
export const LANGUAGE_TAG = /^(auto|[a-z]{2,3}(-[A-Za-z0-9]{2,8}){0,3})$/;

/** The language the transcriber detects for itself. */
const AUTO = "auto";

/** How speakers are labelled: as the transcriber does by default, or set either way. */
export type SpeakerLabels = "default" | "on" | "off";

/** The options as the form holds them. */
export interface TranscriptionForm {
  /** A language tag, or "" or `auto` to detect it. */
  language: string;
  speakers: SpeakerLabels;
  /** Words and names to recognise, one per line. */
  words: string;
}

export const TRANSCRIPTION_DEFAULTS: TranscriptionForm = { language: "", speakers: "default", words: "" };

/** Why the server would refuse a field of the form, by field; empty when it takes them all. */
export type TranscriptionRefusals = Partial<Record<"language" | "words", string>>;

/** The words field's entries: each line trimmed, blank and repeated lines dropped. */
function wordsOf(text: string): string[] {
  return [...new Set(text.split("\n").map((w) => w.trim()))].filter(Boolean);
}

/** Characters as the server counts them: code points, not UTF-16 units. */
const chars = (text: string): number => [...text].length;

export function transcriptionRefusals(form: TranscriptionForm): TranscriptionRefusals {
  const refusals: TranscriptionRefusals = {};
  const language = form.language.trim();
  if (language && !LANGUAGE_TAG.test(language))
    refusals.language = `${language} is not a language tag: type one such as en or pt-BR, or auto to detect it.`;
  const words = wordsOf(form.words);
  const long = words.find((w) => chars(w) > VOCABULARY_WORD_MAX);
  if (words.length > VOCABULARY_MAX)
    refusals.words = `At most ${fmtInt(VOCABULARY_MAX)} words; this lists ${fmtInt(words.length)}.`;
  else if (long)
    refusals.words = `A word is at most ${fmtInt(VOCABULARY_WORD_MAX)} characters; "${long}" has ${fmtInt(chars(long))}.`;
  return refusals;
}

/** The `transcription` an upload sends: only the options changed from their defaults, and
 *  undefined when none is, so an upload with untouched options sends no field a server a
 *  release behind would name as ignored. */
export function transcriptionBody(form: TranscriptionForm): KnowledgeIngestTranscription | undefined {
  const language = form.language.trim();
  const vocabulary = wordsOf(form.words);
  const body: KnowledgeIngestTranscription = {
    ...(language && language !== AUTO ? { language } : {}),
    ...(form.speakers === "default" ? {} : { diarize: form.speakers === "on" }),
    ...(vocabulary.length ? { vocabulary } : {}),
  };
  return Object.keys(body).length ? body : undefined;
}
