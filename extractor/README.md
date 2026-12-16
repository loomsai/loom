# Loom reference extractor

The service the Loom server sends an original to and gets its extraction
artifact back from. Loom parses no original in its own process; this service
does, one extraction per child process under memory, CPU and time limits (on
Linux a non-dumpable one, on macOS one under a Seatbelt profile), and holds no
Loom or database credential. It runs on Linux and macOS.

It parses Markdown, HTML, plain text, SQL, TOML, CSV, PDF, DOCX, PPTX, XLSX
and, when pyarrow is installed, Parquet. Its capabilities declare `hidden_text`:
each DOCX, HTML and PDF artifact marks the text the file hides from its reader
(a vanished Word run, a `display:none` element, invisible PDF text) and says
whether it checked the whole file
([hidden text](../docs/architecture/document-extraction.md#hidden-text)).
Another extractor (for a format this one does not parse, or a utility an
operator prefers) serves the same wire contract:
[extractor contract](../docs/reference/extractor-contract.md).
The design is in [document extraction](../docs/architecture/document-extraction.md).

The service logs startup diagnostics, with HTTP access logs disabled. It drains
child stderr without logging it and returns request failures through the coded
HTTP response. Per-request log records could expose source names, content or
the number of files extracted.

Run it as a user of its own, and install it where that user cannot write, since
a file of that user's on `sys.path` would change what every later extraction
imports ([what an extraction can do](../docs/architecture/document-extraction.md#the-service-boundary)).
The token goes in a file only root reads and reaches the service through its
environment, never a command line, which any local user can read:

```bash
sudo useradd --system --no-create-home --shell /usr/sbin/nologin loom-extractor
sudo python3 -m venv /usr/local/lib/loom-extractor && sudo /usr/local/lib/loom-extractor/bin/pip install ./extractor
sudo sh -c 'umask 077 && openssl rand -hex 24 > /etc/loom-extractor.token'
sudo sh -c 'export LOOM_EXTRACTOR_TOKEN="$(cat /etc/loom-extractor.token)" LOOM_EXTRACTOR_HOST=0.0.0.0 &&
  exec setpriv --reuid=loom-extractor --regid=loom-extractor --init-groups /usr/local/lib/loom-extractor/bin/loom-extractor'
```

On macOS, with a Python 3.12 or later as `python3` (Homebrew's), the user is a
role account (a name starting with `_`, a free UID from 450 to 499) and `sudo`
starts the service as it:

```bash
sudo sysadminctl -addUser _loomextractor -UID 471 -shell /usr/bin/false -home /var/empty -roleAccount
sudo python3 -m venv /usr/local/lib/loom-extractor && sudo /usr/local/lib/loom-extractor/bin/pip install ./extractor
sudo sh -c 'umask 077 && openssl rand -hex 24 > /etc/loom-extractor.token'
sudo sh -c 'export LOOM_EXTRACTOR_TOKEN="$(cat /etc/loom-extractor.token)" LOOM_EXTRACTOR_HOST=0.0.0.0 &&
  exec sudo --preserve-env=LOOM_EXTRACTOR_TOKEN,LOOM_EXTRACTOR_HOST -u _loomextractor /usr/local/lib/loom-extractor/bin/loom-extractor'
```

| Variable                            | Default     | Meaning                                                         |
| ----------------------------------- | ----------- | --------------------------------------------------------------- |
| `LOOM_EXTRACTOR_TOKEN`              | (required)  | the bearer token every `/v1` call must carry, 16+ chars         |
| `LOOM_EXTRACTOR_HOST`               | `127.0.0.1` | the address to listen on                                        |
| `LOOM_EXTRACTOR_PORT`               | `8790`      | the port to listen on                                           |
| `LOOM_EXTRACTOR_TIMEOUT_S`          | `120`       | wall-clock and CPU seconds one extraction may take              |
| `LOOM_EXTRACTOR_MEMORY_MB`          | `1024`      | one extraction's address space (macOS: physical footprint)      |
| `LOOM_EXTRACTOR_CONCURRENCY`        | `1`         | sources read and extracted at once, the rest waiting; see below |
| `LOOM_EXTRACTOR_MAX_BYTES`          | `67108864`  | the largest original accepted                                   |
| `LOOM_EXTRACTOR_MAX_ARTIFACT_BYTES` | `67108864`  | the largest artifact an extraction may write                    |
| `LOOM_EXTRACTOR_OCR`                | `on`        | `off` reads no image with OCR, though the image installs it     |
| `LOOM_EXTRACTOR_OCR_LANGUAGES`      | `eng`       | Tesseract models joined by `+` (`eng+deu`), each installed      |
| `LOOM_EXTRACTOR_OCR_MAX_IMAGES`     | `30`        | the images OCR reads in one file; past them a page is partial   |
| `LOOM_EXTRACTOR_PRIVATE_DIR`        | (none)      | a directory of the user's that no extraction reads; see below   |

The image (`extractor/Dockerfile`, built from the repository root; released as
`ghcr.io/clickhouse/loom-extractor`) does this for you: the venv is root's, the
service runs as uid 10001, it holds Tesseract's and Leptonica's libraries and
English model for OCR (`docker build --build-arg OCR=off` leaves them out, about
44 MB unpacked), and Loom's compose stack and Helm chart run it with no route out and the
token alone
([deployment](../docs/operations/deployment.md#container-images)):

```bash
sudo sh -c 'umask 077 && printf "LOOM_EXTRACTOR_TOKEN=%s\n" "$(openssl rand -hex 24)" > /etc/loom-extractor.env'
sudo docker run --read-only --cap-drop ALL --security-opt no-new-privileges \
  -p 127.0.0.1:8790:8790 --env-file /etc/loom-extractor.env ghcr.io/clickhouse/loom-extractor:X.Y.Z
```

with `X.Y.Z` the server's version, as the compose stack and the chart run it,
and `/etc/loom-extractor.env` root's alone (the `docker` command reads it, hence
`sudo`), for a server on the same host at `http://127.0.0.1:8790`. Unlike the
compose stack and the chart, this leaves the service's own process a route out;
an extraction can make no socket either way (with one at a time, the default:
see below).

Point the server at it with `LOOM_DOCUMENT_EXTRACTOR_URL` and the token
(`/etc/loom-extractor.token`, or the value in `/etc/loom-extractor.env`) in
`LOOM_DOCUMENT_EXTRACTOR_TOKEN`.

Run one extraction at a time per service and scale with replicas. A child is
readable by other processes of the same user for the moment between its start
and the point it makes itself non-dumpable; with `LOOM_EXTRACTOR_CONCURRENCY`
above 1, a child that a hostile source has taken over could open a concurrent
child's source in that moment. The service refuses to start as root or with
`CAP_SYS_RESOURCE` or `CAP_SYS_ADMIN` permitted, as the kernel does not hold such
a process to a child's limit on new processes, and on an architecture other than
x86_64 and aarch64, which its socket filter does not cover. It sets
no-new-privileges, so no setuid binary or file capability gives a child one, and
each child sets a seccomp filter under which it can make no socket, so it reaches
no address, and cannot use `ptrace`, `process_vm_*` or System V IPC on another
process. A concurrent sibling is still writable through `/proc/<pid>/mem` until
it makes itself non-dumpable, which is one more reason to keep one extraction at
a time.

On macOS each child applies a Seatbelt profile to itself instead: it reaches no
address, starts no process, writes no file, signals no other process, reads no
other process's environment, and reads only what Python loads it from and the
system's own files. The service holds it to `LOOM_EXTRACTOR_MEMORY_MB` by its
physical footprint
([document extraction](../docs/architecture/document-extraction.md#the-service-boundary)).

Run as a user with files of their own, as Loom Lite runs
it, `LOOM_EXTRACTOR_PRIVATE_DIR` names the directory that holds their data and
keeps each extraction to reading what Python loads it from and the system's own
files: a Landlock ruleset on Linux, under which the service refuses to start on
a kernel without Landlock or with that directory inside one Python loads from
(site-packages, the standard library, the package), which the ruleset could then
not open, and on macOS the Seatbelt profile, which also refuses that directory.
