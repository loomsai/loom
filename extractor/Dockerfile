# Loom's reference extractor: the document parsers, as a service of their own.
#
# Built from the repository root (`docker build -f extractor/Dockerfile .`).
# The service runs as an unprivileged user that owns nothing in the image: the
# venv on every child's sys.path is root's, so an extraction a hostile source
# has taken over cannot change what the next one imports. Beyond the base image,
# only the Tesseract and Leptonica libraries and Tesseract's English model, for
# OCR a child runs in its own process through ctypes: no program, as a child may
# start no process. A build with OCR=off leaves them out (about 44 MB).

# Base images are pinned by digest; Renovate (renovate.json) keeps the pins current.
FROM python:3.12-slim@sha256:a6e34c598f2467ed0e9a8d349809fcd8b5c603269512df273a0bb1784edc11b1 AS builder
COPY --from=ghcr.io/astral-sh/uv:0.12.2@sha256:069a51314a7bb6031777a9273205fe1b0b19e914ef418207d1338b268df641dd /uv /bin/uv
WORKDIR /build
# Dependencies come from extractor/uv.lock exactly (--locked: the build fails
# when the lock no longer matches pyproject.toml; hashes checked).
ENV UV_PROJECT_ENVIRONMENT=/opt/venv UV_PYTHON_DOWNLOADS=never UV_COMPILE_BYTECODE=1 UV_LINK_MODE=copy
COPY extractor/pyproject.toml extractor/uv.lock extractor/README.md ./
COPY extractor/loom_extractor ./loom_extractor
RUN uv sync --locked --no-editable --no-cache

# The transcriber (`--target stt`, LOOM_EXTRACTOR_STT=on): the stages below come before
# the default one, so a build without --target is the document extractor. Its decoder is
# PyAV built from source on an FFmpeg of audio decoders and demuxers alone, configured
# without --enable-gpl: no video decoder, no encoder, no network protocol and no external
# library. PyAV's own wheels link GPL encoders, so the image never installs them.
FROM python:3.12-slim@sha256:a6e34c598f2467ed0e9a8d349809fcd8b5c603269512df273a0bb1784edc11b1 AS stt-ffmpeg
ARG FFMPEG_VERSION=9.1
ARG FFMPEG_SHA256=1a4d394ae63d190a526cd052eb4415c156b5c5e2df37efab41a7de0b8fde2433
RUN apt-get update && apt-get install -y --no-install-recommends build-essential ca-certificates curl nasm pkg-config xz-utils \
    && rm -rf /var/lib/apt/lists/*
WORKDIR /src
RUN curl -fsSLo ffmpeg.tar.xz "https://ffmpeg.org/releases/ffmpeg-${FFMPEG_VERSION}.tar.xz" \
    && echo "${FFMPEG_SHA256}  ffmpeg.tar.xz" | sha256sum -c - \
    && tar -xJf ffmpeg.tar.xz \
    && mkdir -p /out/doc && cp ffmpeg.tar.xz "/out/doc/ffmpeg-${FFMPEG_VERSION}.tar.xz"
# The decoders are decode.AUDIO_DECODERS; the demuxers, decode.CONTAINERS; the filters,
# those PyAV's resampler builds its graph from.
RUN cd "ffmpeg-${FFMPEG_VERSION}" \
    && ./configure --prefix=/usr/local --enable-shared --disable-static \
        --disable-programs --disable-doc --disable-network --disable-autodetect --disable-everything \
        --enable-decoder=mp3float,mp3,aac,opus,vorbis,flac,alac,pcm_s16le,pcm_s24le,pcm_s32le,pcm_f32le,pcm_u8,pcm_mulaw,pcm_alaw \
        --enable-demuxer=mp3,aac,wav,flac,ogg,matroska,mov \
        --enable-parser=aac,mpegaudio,opus,vorbis,flac \
        --enable-filter=abuffer,abuffersink,aformat,aresample \
    && make -j"$(nproc)" && make install DESTDIR=/out/root \
    && cp COPYING.LGPLv2.1 /out/doc/ \
    && grep '#define FFMPEG_CONFIGURATION' config.h > /out/doc/CONFIGURATION

FROM python:3.12-slim@sha256:a6e34c598f2467ed0e9a8d349809fcd8b5c603269512df273a0bb1784edc11b1 AS stt-builder
COPY --from=ghcr.io/astral-sh/uv:0.12.2@sha256:069a51314a7bb6031777a9273205fe1b0b19e914ef418207d1338b268df641dd /uv /bin/uv
RUN apt-get update && apt-get install -y --no-install-recommends build-essential pkg-config \
    && rm -rf /var/lib/apt/lists/*
COPY --from=stt-ffmpeg /out/root/usr/local/ /usr/local/
RUN ldconfig
WORKDIR /build
ENV UV_PROJECT_ENVIRONMENT=/opt/venv UV_PYTHON_DOWNLOADS=never UV_COMPILE_BYTECODE=1 UV_LINK_MODE=copy
COPY extractor/pyproject.toml extractor/uv.lock extractor/README.md ./
COPY extractor/loom_extractor ./loom_extractor
RUN uv sync --locked --no-editable --no-cache --extra stt --no-binary-package av

# Network at build time only: the service never fetches, and refuses to start on a file
# that differs from its pin.
FROM stt-builder AS stt-models
RUN /opt/venv/bin/python -m loom_extractor.stt.models fetch cpu --dest /models

FROM python:3.12-slim@sha256:a6e34c598f2467ed0e9a8d349809fcd8b5c603269512df273a0bb1784edc11b1 AS stt
COPY LICENSE NOTICE THIRD_PARTY_NOTICES /usr/share/doc/loom-extractor/
# FFmpeg's licence, its configuration and its source, beside its shared libraries.
COPY --from=stt-ffmpeg /out/doc/ /usr/share/doc/loom-extractor/ffmpeg/
COPY --from=stt-ffmpeg /out/root/usr/local/lib/ /usr/local/lib/
RUN rm -rf /usr/local/lib/pkgconfig && ldconfig
COPY --from=stt-builder /opt/venv /opt/venv
# Root's, read-only to the service.
COPY --from=stt-models /models /models
# uid/gid 10001 owns /work alone, where each job's directory lives for one call.
RUN groupadd -r -g 10001 extractor && useradd -r -u 10001 -g extractor -d / -s /usr/sbin/nologin extractor \
    && install -d -m 0700 -o 10001 -g 10001 /work
USER 10001:10001
ENV PATH=/opt/venv/bin:$PATH \
    PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    LOOM_EXTRACTOR_HOST=0.0.0.0 \
    LOOM_EXTRACTOR_PORT=8790 \
    LOOM_EXTRACTOR_STT=on \
    LOOM_EXTRACTOR_STT_MODELS_DIR=/models \
    LOOM_EXTRACTOR_STT_WORK_DIR=/work
EXPOSE 8790
# The service listens once its startup check has transcribed the bundled clip.
HEALTHCHECK --interval=10s --timeout=3s --start-period=600s --retries=3 \
    CMD ["python", "-c", "import urllib.request, sys; sys.exit(0 if urllib.request.urlopen('http://127.0.0.1:8790/healthz', timeout=2).status == 200 else 1)"]
CMD ["loom-extractor"]

FROM python:3.12-slim@sha256:a6e34c598f2467ed0e9a8d349809fcd8b5c603269512df273a0bb1784edc11b1
ARG OCR=on
RUN if [ "$OCR" = on ]; then \
        apt-get update && apt-get install -y --no-install-recommends libtesseract5 tesseract-ocr-eng \
        && rm -rf /var/lib/apt/lists/*; \
    fi
COPY LICENSE NOTICE THIRD_PARTY_NOTICES /usr/share/doc/loom-extractor/
COPY --from=builder /opt/venv /opt/venv
# uid/gid 10001 owns no file in the image and no home directory.
RUN groupadd -r -g 10001 extractor && useradd -r -u 10001 -g extractor -d / -s /usr/sbin/nologin extractor
USER 10001:10001

# The service listens on every interface of its container; the compose file and
# the chart keep that network to the Loom server alone.
ENV PATH=/opt/venv/bin:$PATH \
    PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    LOOM_EXTRACTOR_HOST=0.0.0.0 \
    LOOM_EXTRACTOR_PORT=8790

EXPOSE 8790
HEALTHCHECK --interval=10s --timeout=3s --start-period=10s --retries=3 \
    CMD ["python", "-c", "import urllib.request, sys; sys.exit(0 if urllib.request.urlopen('http://127.0.0.1:8790/healthz', timeout=2).status == 200 else 1)"]

CMD ["loom-extractor"]
