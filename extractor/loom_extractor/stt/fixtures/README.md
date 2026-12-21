# The transcriber's bundled clip

The transcriber transcribes `two_speakers_60s.opus` at start and checks the result against `two_speakers_60s.json`
(`../startup.py`).

- **What it is.** One minute of two synthesized voices taking turns over public-domain text, as Opus in Ogg, and its
  reference transcript in the transcript upload form with each word's start. No recorded person's voice is in it.
- **Source.** The text is the English passage of "The Principles of the International Phonetic Association" (1912) and
  Aesop's "The Ant and the Grasshopper" as Joseph Jacobs retold it (1894). The voices are speakers 3 and 16 of the
  Kokoro-82M v1.0 speech synthesis model, as the `kokoro-int8-multi-lang-v1_0` archive of the sherpa-onnx `tts-models`
  release packages it, under the Apache License 2.0.
- **Licence.** Apache License 2.0, as the rest of this repository.
- **Generator.** `tests/fixtures/media/make_clips.py` writes both files and the test media beside it; its
  [README](../../../../tests/fixtures/media/README.md) says how to run it.
