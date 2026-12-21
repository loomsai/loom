"""The reference extractor's transcriber mode (`LOOM_EXTRACTOR_STT=on`, image target
`stt`): an `audio` or `video` body into a transcript artifact.

The service spools the body to a per-job working directory (`pipeline`). A decode
child (`decode`) probes the duration and decodes the first audio stream to mono
16 kHz PCM, under the document children's confinement and limits, and never opens a
video decoder. A separate model process per job (`model`) runs voice activity
detection, whole-file speaker clustering, recognition and word times on that PCM,
threads allowed and no process. The service assembles the turns (`transcript`) and
answers the artifact. It declares a format or a capability only when its profile's
qualification record passes the floors (`qualify`), and at startup checks each
declared capability on a bundled two-speaker clip (`startup`).

Nothing but `os` is imported here, so the document mode never loads numpy, the
decoder or the model runtimes.
"""

import os

# ONNX Runtime reports usage to its vendor unless this is set before it loads. Every
# module that loads it is in this package, and a model process starts with an
# environment built from nothing, so the package sets it for itself.
os.environ["ORT_DISABLE_TELEMETRY"] = "1"
