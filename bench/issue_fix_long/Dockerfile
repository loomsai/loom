# The sandbox of bench/issue_fix_long/run.py: one Python, the agent CLI, git and what the
# repositories' installs compile against. Every session of both arms runs in this image.
FROM node:22-bookworm-slim@sha256:c88745c2d38bc82ba20d2bdfdb18423b1d2b8968dbcfc6dbae140044ed14b31e AS cli
COPY agent-cli/package.json agent-cli/package-lock.json agent-cli/bind-native.cjs /opt/agent-cli/
RUN npm ci --prefix /opt/agent-cli --ignore-scripts --no-audit --no-fund --loglevel=error
RUN node /opt/agent-cli/bind-native.cjs /opt/agent-cli claude

FROM python:3.12-bookworm@sha256:1881c05f01b230414fa4b1fc23f0ac4890a34d1ebdfddbf8e06324dc0bf02ff3
RUN apt-get update \
 && apt-get install -y --no-install-recommends gfortran libopenblas-dev pkg-config libfreetype6-dev \
 && rm -rf /var/lib/apt/lists/*
COPY --from=cli /usr/local/bin/node /usr/local/bin/node
COPY --from=cli /opt/agent-cli /opt/agent-cli
COPY pip-requirements.txt /opt/pip-requirements.txt
RUN ln -s /opt/agent-cli/node_modules/.bin/claude /usr/local/bin/claude \
 && useradd --create-home --uid 1000 --shell /bin/bash agent \
 && mkdir -p /work \
 && python -m venv /opt/venv \
 && /opt/venv/bin/pip install --no-cache-dir --quiet --require-hashes \
      -r /opt/pip-requirements.txt \
 && chown -R agent:agent /work /opt/venv
USER agent
WORKDIR /work
ENV HOME=/home/agent \
    VIRTUAL_ENV=/opt/venv \
    PATH=/opt/venv/bin:/usr/local/bin:/usr/bin:/bin \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1 \
    DISABLE_AUTOUPDATER=1 \
    CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC=1 \
    GIT_TERMINAL_PROMPT=0 \
    LANG=C.UTF-8
