# Loom's MCP source worker: the process that holds upstream MCP source
# credentials. Built from the repository root
# (`docker build -f source_worker/Dockerfile .`).

# Base images are pinned by digest; Renovate (renovate.json) keeps the pins current.
FROM python:3.12-slim@sha256:a6e34c598f2467ed0e9a8d349809fcd8b5c603269512df273a0bb1784edc11b1 AS builder
COPY --from=ghcr.io/astral-sh/uv:0.12.2@sha256:069a51314a7bb6031777a9273205fe1b0b19e914ef418207d1338b268df641dd /uv /bin/uv
WORKDIR /build
# Dependencies come from source_worker/uv.lock exactly (--locked: the build
# fails when the lock no longer matches pyproject.toml; hashes checked). The
# build backend is pinned by version in pyproject.toml; its own dependencies
# resolve when the image builds.
ENV UV_PROJECT_ENVIRONMENT=/opt/venv UV_PYTHON_DOWNLOADS=never UV_COMPILE_BYTECODE=1 UV_LINK_MODE=copy
COPY source_worker/pyproject.toml source_worker/uv.lock ./
COPY source_worker/loom_source_worker ./loom_source_worker
RUN uv sync --locked --no-editable --no-cache

FROM python:3.12-slim@sha256:a6e34c598f2467ed0e9a8d349809fcd8b5c603269512df273a0bb1784edc11b1
COPY LICENSE NOTICE /usr/share/doc/loom-source-worker/
COPY --from=builder /opt/venv /opt/venv
ENV PATH=/opt/venv/bin:$PATH
# uid/gid 10001 owns no file in the image.
USER 10001:10001
ENTRYPOINT ["python", "-IBu", "-m", "loom_source_worker.main"]
