# Transcriber qualification records

Each `<profile>.json` here is the qualification record of one transcriber profile: what `bench/transcriber.py` measured
on held-out recordings with this build's pinned models, which decides the formats and capabilities the transcriber
declares (`../qualify.py`). A record is committed only from an approved run and never edited by hand. A model or pin
change ships with a new record, or that build declares nothing. With no record here, the transcriber declares no format
unless `LOOM_EXTRACTOR_STT_QUALIFICATION_FILE` names one. The floors and the rules are in
[transcriber qualification](../../../../docs/architecture/document-extraction.md#transcriber-qualification).
