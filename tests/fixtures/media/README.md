# Media fixtures

Media for the transcriber's tests (`tests/unit/test_transcriber_*.py`) and its image smoke check
(`scripts/gates/docker_transcriber_smoke.py`). `make_clips.py` writes every file here and the bundled clip the
transcriber checks itself on at start (`extractor/loom_extractor/stt/fixtures/`).

| File                   | What it is                                                                                           |
| ---------------------- | ---------------------------------------------------------------------------------------------------- |
| `talk_with_frames.mp4` | the dialogue as AAC beside an MPEG-4 video stream of one frame a second, 60 s                        |
| `music_10min.opus`     | ten minutes of plucked tones over held chords, generated: sound with no speech in it                 |
| `truncated.m4a`        | twenty seconds of AAC in an MP4 whose index sits at the end, cut before it                           |
| `mislabelled.wav`      | a text file named as a WAV recording                                                                 |
| bundled clip           | `two_speakers_60s.opus`, the dialogue alone, and `two_speakers_60s.json`, its reference transcript |

The dialogue is two synthesized voices taking turns over public-domain text: the English passage of "The Principles of
the International Phonetic Association" (1912) and Aesop's "The Ant and the Grasshopper" as Joseph Jacobs retold it
(1894). No clip holds a recorded person's voice. The reference transcript gives each turn's speaker, start, end and
text; each word's start is placed within its sentence's synthesized span in proportion to its characters, so word times
are checked against it by their median error, not one by one.

The voices are speakers 3 and 16 of the Kokoro-82M v1.0 speech synthesis model (Apache License 2.0), as the
`kokoro-int8-multi-lang-v1_0.tar.bz2` archive of the sherpa-onnx `tts-models` release packages it: `model.int8.onnx`,
`voices.bin`, `tokens.txt`, `espeak-ng-data/` and `lexicon-us-en.txt`. The clips are Apache License 2.0, as the rest of
this repository ([the bundled clip's note](../../../extractor/loom_extractor/stt/fixtures/README.md)).

To write them again, unpack that archive, install the `transcriber` extra, and run:

```bash
python tests/fixtures/media/make_clips.py --voices <the unpacked directory>
```

The output depends on the model and on the encoder build, so a rewrite changes every file.
