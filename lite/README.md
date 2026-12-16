# Loom Lite

[ClickHouse Loom](https://github.com/ClickHouse/loom) for one user on this machine:
long-term memory, document search and a code index for AI agents, with the dashboard,
the HTTP API and the MCP endpoint. It runs on an embedded ClickHouse engine (chDB): no
Docker, no database to run, and no API key needed to start.

## Run it

It installs once the chdb-core release it pins is on PyPI; Loom publishes this package
only then.

```bash
uvx --python 3.13 clickhouse-loom-lite
```

or install it once and run it whenever you need it:

```bash
pipx install --python 3.13 clickhouse-loom-lite
clickhouse-loom-lite
```

It runs on Python 3.12 or 3.13, which `--python` names whatever Python the machine
runs by default. Lite needs a machine with at least 4 GiB of memory. Loom answers on
`http://127.0.0.1:7777`: the dashboard at `/`, the API at `/v1/<op>` and MCP at `/mcp`.
Its data stays in `~/.loom/lite` (or `LOOM_CHDB_PATH`); to back it up, stop Lite and
copy the directory and the settings it starts with
([backup and recovery](https://github.com/ClickHouse/loom/blob/main/docs/operations/backup-and-recovery.md#loom-lite)).
`--path` names another directory, `--port` another port, and `--open` opens the
dashboard once Loom is up. A second start on the same directory prints the running
one's URL; a port where another Loom answers is refused.

Connect Claude Code:

```bash
claude mcp add --transport http loom http://127.0.0.1:7777/mcp -s user
```

## Models

Loom Lite embeds on the CPU with a local model, `bge-small-en-v1.5` (384 dimensions),
downloaded once into `~/.loom/models`. Memory extraction and reranking use an LLM: set
`OPENAI_API_KEY` or `ANTHROPIC_API_KEY` before you start, run a local model through an
OpenAI-compatible server with `LOOM_LLM_PROVIDER=local`, or save a key under Settings →
Models & keys in the dashboard. Without one, Loom stores and searches what agents
write; extracting memories from conversations needs the LLM, and `/v1/health` lists
the missing key as a problem until one is set.

Everything is a setting, from the environment, `loom.env` in the data directory
(`~/.loom/lite/loom.env`) or the dashboard; Ask AI's provider, model and local model
server change while it runs, under Admin → Settings. To change
the embedder, choose it under Settings → Models & keys: `local:bge-base` (768
dimensions) or `local:minilm` on your machine, or a hosted model such as
`text-embedding-3-large` with its key. Loom rebuilds the stored vectors, and requests
wait until the rebuild finishes. `LOOM_EMBEDDING_MODEL` chooses the embedder of a new
data directory, and `LOOM_LLM_MODEL` the LLM.

Ask AI, the dashboard's chat, runs `qwen3:8b` on [Ollama](https://ollama.com) on your
machine, free: install Ollama and run `ollama pull qwen3:8b` (a 5.2 GB download, about
9.5 GB of memory while it answers). `LOOM_ASSISTANT_PROVIDER` and `LOOM_ASSISTANT_MODEL`
choose another model, hosted or local.

## Platforms

macOS 14 or later on Apple silicon, and Linux on x86_64 or arm64 with glibc 2.28 or
later and Landlock (which the document extractor's sandbox needs), with Python 3.12 or
3.13. On Windows, run it in WSL 2. Scanned pages are read once Tesseract is installed
(`apt install libtesseract5 tesseract-ocr-eng`, or `brew install tesseract`).

[Loom Lite](https://github.com/ClickHouse/loom/blob/main/docs/architecture/loom-lite.md)
covers its settings, the document extractor, sign-in and telemetry.
