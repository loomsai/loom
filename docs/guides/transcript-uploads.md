---
title: Upload a meeting transcript
description: Upload a speech-to-text transcript as a .vtt or .transcript.json file, or audio or video for Loom to transcribe, so Loom cites who spoke and when and reports the words heard with low confidence.
---

# Upload a meeting transcript

A meeting transcript from a speech-to-text service goes into a namespace as a `.vtt` file
or as a `.transcript.json` file, Loom's JSON form, which keeps the confidence the service
gave each word. Loom converts either one itself, so no extractor service is needed. The
document reads like a meeting synced from a recording source: one section per five
minutes, a paragraph per speaker turn, and a turn map. Search hits, `knowledge.get` and
`context.pack` use the map to say who spoke and where in the recording
([discussion contract](../architecture/discussion-contract.md)). Words heard with low
confidence are listed beside the text and never changed in it.

## Upload the file

Any way of ingesting a file works ([ingesting files](../features/knowledge.md#ingesting-files)):

- Dashboard: **Documents** > **Add**, then pick or drop the file. The dialog shows
  its format as `transcript`.
- Python SDK: `await agent.knowledge.ingest_file("standup.transcript.json")`.
- HTTP: `POST /v1/knowledge.upload?org=&namespace=&filename=standup.vtt` with the file as
  the body, then `knowledge.ingest` with the `upload_id` it answers.

The format is `options.format` when the ingest gives one, else the file name's (`.vtt`,
`.transcript.json`, in any case), else the media type's (`text/vtt`), so a `call.vtt`
ingested with `options.format: "text"` is stored as plain text. The document's title is
the one the ingest gives, else the JSON file's `title`, else the file name. The dashboard,
the ingest CLI and the SDKs' `ingest_file` give a `.vtt` file its name less the extension
unless you set a title, and give a `.transcript.json` file none, so its own `title` is
used. A file that breaks the format fails the job with `transcript_invalid`, and
`error_message` names the field first, for example `turns[3].end: the end is before the
start`.

## Audio and video

A deployment with a transcriber ([the
transcriber](../architecture/document-extraction.md#the-transcriber)) transcribes an audio or
video file itself (`.mp3`, `.m4a`, `.wav`, `.flac`, `.ogg`, `.opus`, `.mp4`, `.mov`, `.webm`
and the other names `knowledge.formats` lists), then ingests the transcript as a
`.transcript.json` upload. Upload the file as above and give the speech-to-text options in
`transcription`; the Python SDK's `ingest_file` also takes `language`, `diarize`,
`vocabulary` and `participants` as keywords:

```python
status = await agent.knowledge.ingest_file(
    "standup.m4a",
    language="en",
    vocabulary=["Acme", "Loom"],
    participants=[{"name": "Ana Silva", "email": "ana@example.com"}],
    transcription={"started_at": "2026-03-02T09:30:00+00:00"},
)
print(status["media"])  # {'seconds': 1830.4, 'transcribed_by': {...}}
```

`ingest_file` sends these options only when the upload's format is `audio` or `video`;
on any other file `transcription` has no effect, and `knowledge.ingest` names it in
`ignored_args`. Unless `timeout_s` is given, it waits for an audio or video job twice the
deployment's `max_media_seconds` plus 600 seconds (7,200 seconds stand in when
`knowledge.formats` names no bound), polling less often while the job is in its
`transcribe` stage. A job that waits for quota or spend may outlast any wait: the
`TimeoutError` names the job's state and stage, and the job goes on on the server.

`language` is a tag such as `en` or `pt-BR`, or `auto` (the default) to detect it; a
transcriber that does not know it detects it. `diarize` labels speakers, on by default
where the transcriber declares `speakers`. `vocabulary` holds at most 100 names or terms
to prefer. `participants` fill the transcript's participants; Loom never guesses which
speaker label is which person, so the turns read `Speaker 1`, `Speaker 2`.
`recording_link` and `started_at` are kept as a `.transcript.json` file's are. Options the
transcriber does not take are left out of its call.

`knowledge.formats` answers whether this deployment transcribes each format (`available`)
and the longest media it takes (`max_media_seconds`). The upload itself is bound first by
`LOOM_KNOWLEDGE_UPLOAD_MAX_BYTES` (64 MiB by default, held in memory while it is written),
so about an hour of compressed audio fits but most video does not: export the audio track
alone (`ffmpeg -i call.mp4 -vn -c:a copy call.m4a`). A replica holds up to about five times
the cap in memory at once, so raising it for long recordings costs that much memory.

While the job waits, `knowledge.ingest_status` answers `pending` with the reason in
`error_code` and the next try in `next_attempt_at`: `over_quota` (the namespace's daily
audio seconds are spent), `over_budget` (its share of the spend cap), `extractor_busy`
(every transcriber slot is taken) or `extractor_unavailable`. A wait spends no attempt. It
ends `failed` with `too_long` past the length bound, `too_large`, `no_speech`,
`no_extractor` when this deployment has no transcriber for the format, or `stt_unpriced`
when its transcriber is a remote endpoint with no price set. `error_message` says which
bound held. A transcript that lacks something (`media.transcribed_by.lost`: every video's
picture, or the speaker labels, word times or word scores a transcriber does not give)
ends `partial` rather than `ready`, whatever `allow_partial` says, and is searchable all
the same. The media itself is not kept: the document's original is its transcript, and a
job's end releases the upload, so `knowledge.ingest` refuses that upload (409) and
ingesting the file again takes a new upload.

## The `.transcript.json` format

A UTF-8 JSON object; a byte order mark is allowed. Keys the format does not name are
ignored, so a converter may keep a vendor's extra fields.

| Field                    | Rule                                                                                                                                                           |
| ------------------------ | -------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `title`                  | Optional string of at most 1,024 characters. A title given with the ingest wins.                                                                               |
| `started_at`             | Optional RFC 3339 time with an offset, such as `2026-11-03T14:00:00Z`. A time without an offset is refused. It dates the document and each turn.               |
| `recording_link`         | Optional `https` link to the recording. A passcode in its query (`pwd=`) is removed before it is stored.                                                       |
| `participants`           | Optional list of at most 1,000 `{"name": ..., "email": ...}`. A name has 1 to 200 characters; the email is optional and stored in lower case.                  |
| `turns`                  | 1 to 50,000 turns, in the order they were said.                                                                                                                |
| `turns[i].speaker`       | String of at most 200 characters; may be empty.                                                                                                                |
| `turns[i].speaker_email` | Optional. It names the participant who spoke, and is added to the participants when they do not list it.                                                       |
| `turns[i].start`, `.end` | Seconds from the start of the recording: numbers from 0 to 172,800 (48 hours), the end not before the start. A value in milliseconds must be divided by 1,000. |
| `turns[i].text`          | The words of the turn; runs of whitespace become one space. A turn with no text is dropped, and the job's warnings count the dropped turns.                    |
| `turns[i].confidence`    | Optional score from 0 to 1, or `null`: the service's confidence for the whole turn.                                                                            |
| `turns[i].words`         | Optional list of at most 5,000 `{"text", "start", "end", "confidence"}`, in order. `start` and `end` are optional seconds; `confidence` is 0 to 1 or `null`.   |

A minimal file:

```json
{
  "title": "Pricing review",
  "started_at": "2026-11-03T14:00:00Z",
  "participants": [{ "name": "Ana Ruiz", "email": "ana@example.com" }],
  "turns": [
    {
      "speaker": "Ana Ruiz",
      "speaker_email": "ana@example.com",
      "start": 754.0,
      "end": 760.0,
      "text": "We ship on Friday.",
      "words": [
        { "text": "We", "start": 754.0, "confidence": 0.98 },
        { "text": "ship", "start": 754.4, "confidence": 0.97 },
        { "text": "on", "start": 754.8, "confidence": 0.99 },
        { "text": "Friday.", "start": 755.1, "confidence": 0.31 }
      ]
    }
  ]
}
```

A turn's speaker names a participant by `speaker_email`, else by name when exactly one
participant has that name. Two people with one name are told apart only by email.

## `.vtt` files

A WebVTT file is read exactly as a recording source reads a meeting store's transcript,
so the same file gives the same text and turns either way:

- A cue's speaker is its `<v Name>` span, or a leading `Name: ` when most cues start that
  way.
- A cue with no text is dropped and counted in the job's warnings; a cue whose timing
  cannot be read is skipped.
- A cue's times are its offsets in the recording. The file gives no meeting start, so
  turns have no UTC time, and no confidence.

## Low-confidence words

`LOOM_KNOWLEDGE_TRANSCRIPT_LOW_CONFIDENCE` (0.6 by default, a
[live setting](../reference/configuration.md)) is the score below which a word is
reported. A word at the threshold is not. Each word is found in its turn's text, as
written or ignoring case. A word the text does not hold is skipped, never guessed. Words
with only spaces between them are one report, with the lowest score and the time of the
first word. A turn scored as a whole, with no words, is reported over its whole text
when its score is below the threshold. A word with no letter or digit, such as a
punctuation mark a service scores, is never reported.

What reads them:

- A search hit's `discussion.low_confidence_spans`: each report's char range in the hit's
  `content`, its score and `offset_ms`, the time from the recording's start.
- Agent text (`context.pack`, `loom_search`): a line after the passage,
  `Low-confidence words, check the recording: Friday. at 12:35 into the recording`.
- `loom docs cat --turns`: a `low confidence: Friday. (0.31)` line under the turn.
- The Documents page: the words are underlined in the turn list and in passage rows, with a line
  under the text that lists them.
- Each turn's `asr_confidence`: the mean of its scored words.

The score is the service's own, and Loom does not recalibrate it: services differ in how
their scores spread, so pick the threshold for the service you use. The reports are made
when the transcript is stored. A new threshold applies to transcripts ingested after it;
ingest a file again to report it at the new threshold.

## Convert a service's output

Each recipe reads the service's JSON result and writes a `.transcript.json` file. Check
the field names against the version of the service you use.

### Deepgram

With `utterances=true` and diarization on, `results.utterances[]` holds each turn, with
times in seconds and `words[].confidence`.

```python
import json


def deepgram(result: dict, title: str) -> dict:
    turns = [
        {
            "speaker": f"Speaker {u.get('speaker', 0)}",
            "start": u["start"],
            "end": u["end"],
            "text": u["transcript"],
            "confidence": u.get("confidence"),
            "words": [
                {
                    "text": w.get("punctuated_word", w["word"]),
                    "start": w["start"],
                    "end": w["end"],
                    "confidence": w.get("confidence"),
                }
                for w in u.get("words", [])
            ],
        }
        for u in result["results"]["utterances"]
    ]
    return {"title": title, "turns": turns}


with open("standup.transcript.json", "w") as f:
    json.dump(deepgram(json.load(open("deepgram.json")), "Standup"), f)
```

### AssemblyAI

With speaker labels on, `utterances[]` holds each turn. Its times are milliseconds, so
divide them by 1,000; `words[].confidence` is the word's score.

```python
def assemblyai(result: dict, title: str) -> dict:
    turns = [
        {
            "speaker": f"Speaker {u['speaker']}",
            "start": u["start"] / 1000,
            "end": u["end"] / 1000,
            "text": u["text"],
            "confidence": u.get("confidence"),
            "words": [
                {
                    "text": w["text"],
                    "start": w["start"] / 1000,
                    "end": w["end"] / 1000,
                    "confidence": w.get("confidence"),
                }
                for w in u.get("words", [])
            ],
        }
        for u in result["utterances"]
    ]
    return {"title": title, "turns": turns}
```

### WhisperX

After alignment and diarization, `segments[]` holds each turn, with times in seconds. A
word's `score` is the probability of its alignment to the audio, not a recognition
confidence, so this recipe sends no confidence: a low alignment score marks a word placed
badly in time, not a word heard wrongly. A word whose time could not be aligned, such as
a number, has no `start`.

```python
def whisperx(result: dict, title: str) -> dict:
    turns = [
        {
            "speaker": s.get("speaker", ""),
            "start": s["start"],
            "end": s["end"],
            "text": s["text"],
            "words": [{"text": w["word"], "start": w.get("start")} for w in s.get("words", [])],
        }
        for s in result["segments"]
    ]
    return {"title": title, "turns": turns}
```
