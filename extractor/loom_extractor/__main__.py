"""`python -m loom_extractor`: the service on LOOM_EXTRACTOR_HOST (127.0.0.1)
and LOOM_EXTRACTOR_PORT (8790), configured by `service.Config.from_env`."""

from __future__ import annotations

import contextlib
import logging
import os
import platform
import subprocess
import sys
from collections.abc import Mapping
from dataclasses import replace
from pathlib import Path
from typing import TYPE_CHECKING

import uvicorn

from loom_extractor import ocr, service
from loom_extractor.child import (
    LINUX_READS,
    home_dir,
    import_roots,
    landlock_abi,
    module_roots,
    no_dump,
    no_new_privileges,
    socket_filter,
)
from loom_extractor.service import Config, create_app, number

if TYPE_CHECKING:
    from loom_extractor.stt.profiles import Declared

# CAP_SYS_ADMIN and CAP_SYS_RESOURCE: either lifts the limit on new processes.
_LIFTING_CAPS = (21, 24)
# The exit status of a start refused (sysexits' EX_CONFIG), its reason on stderr.
EXIT_REFUSED_TO_START = 78
# The request line and headers the service reads, past h11's 16 KiB (the image has no
# httptools, so uvicorn parses with h11): a transcriber's query may carry 100 vocabulary
# terms of 64 characters, up to 16 bytes a character once escaped and percent-encoded.
REQUEST_HEAD_MAX_BYTES = 256 * 1024


def permitted_capabilities(status: str | None = None) -> int:
    """This process's permitted capability set, from /proc/self/status: what it
    or a child could raise into effect, ambient ones included."""
    text = Path("/proc/self/status").read_text() if status is None else status
    for line in text.splitlines():
        if line.startswith("CapPrm:"):
            return int(line.split()[1], 16)
    raise SystemExit("cannot read this process's capabilities from /proc/self/status")


def refuse_root() -> None:
    """The kernel does not hold root, or a process with CAP_SYS_ADMIN or
    CAP_SYS_RESOURCE, to a child's limit on new processes, so a child of such
    a service could start one that outlives its extraction."""
    if sys.platform == "win32":
        return  # The job enforces process limits regardless of the service account.
    if os.getuid() == 0:
        raise SystemExit("the extractor does not run as root; run it as an unprivileged user")
    if sys.platform != "linux":
        return
    caps = permitted_capabilities()
    if any(caps >> bit & 1 for bit in _LIFTING_CAPS):
        raise SystemExit("the extractor does not run with CAP_SYS_ADMIN or CAP_SYS_RESOURCE")


def refuse_unfiltered_machine() -> None:
    """Every child confines itself (`child.confine`: on Linux a socket filter for
    its architecture, on macOS a Seatbelt profile) and refuses to run without it;
    a service that could start none should not start at all."""
    if sys.platform in ("darwin", "win32"):
        return
    if sys.platform != "linux":
        raise SystemExit(
            f"no confinement for {sys.platform}: the extractor runs on Linux, macOS or Windows"
        )
    try:
        socket_filter(platform.machine())
    except OSError as e:
        raise SystemExit(str(e)) from e


# sandbox_init's error runs over several lines; its first says why. A module not yet
# imported goes through the importer as an extraction's do, so a profile that applies
# but closes Python fails here, and a stdlib without sources or in a zip does not.
_SANDBOXED = """import sys
from loom_extractor.child import sandbox
try:
    sandbox(sys.argv[1])
    sys.modules.pop("colorsys", None)
    import colorsys
except (OSError, ImportError) as e:
    sys.exit(str(e).splitlines()[0])
"""


def refuse_unsandboxed(private: str) -> None:
    """macOS: a throwaway child applies the Seatbelt profile as each extraction's
    does (`child.sandbox`) and imports a module of the standard library under it. A
    system that refuses the profile (a rule its macOS does not know, a service
    already in a sandbox), or a profile that closes Python, would refuse every
    extraction, so the service does not start."""
    probe = subprocess.run(
        [sys.executable, "-B", "-s", "-P", "-c", _SANDBOXED, private],
        cwd="/",
        env={"PYTHONPATH": service._PACKAGE_ROOT, "PATH": os.defpath, "LC_ALL": "C.UTF-8"},
        capture_output=True,
        text=True,
        check=False,
    )
    if probe.returncode != 0:
        why = (probe.stderr.strip().splitlines() or ["no reason given"])[-1]
        raise SystemExit(
            f"a child cannot apply the Seatbelt profile or read Python under it, so none "
            f"could extract: {why}"
        )


def refuse_unconfinable(config: Config) -> None:
    """A private directory (a supervisor's data) may not hold a directory a child
    loads Python from (`child.import_roots`), which no child could then read. On
    macOS each child's Seatbelt profile must apply (`refuse_unsandboxed`). On Linux
    a private directory needs a kernel that can confine a child's reads
    (`child.restrict_reads`), and as Landlock only allows, it may not be at, above
    or under a directory every child reads (`child.LINUX_READS`), nor inside one it
    imports modules from (`child.read_roots` leaves out such a root). Inside a prefix
    alone is fine: no import reads a prefix outside its module directories."""
    if sys.platform == "win32":
        return  # The runtime checks each directory it copies and probes the container.
    roots = sorted(import_roots(service._PACKAGE_ROOT))
    if config.private_dir:
        private = os.path.realpath(config.private_dir)
        for root in roots:
            if os.path.commonpath([root, private]) == private:
                raise SystemExit(
                    f"LOOM_EXTRACTOR_PRIVATE_DIR ({config.private_dir}) holds {root}, which "
                    "every extraction loads Python from; put the private data elsewhere"
                )
    if sys.platform == "darwin":
        refuse_unsandboxed(config.private_dir)
        return
    if not config.private_dir or sys.platform != "linux":
        return
    if landlock_abi() < 1:
        raise SystemExit(
            "LOOM_EXTRACTOR_PRIVATE_DIR needs Landlock (Linux 5.13 or later, with landlock "
            "in the kernel's lsm= list) to keep a parser from reading your files"
        )
    private = os.path.realpath(config.private_dir)
    for root in sorted(module_roots(service._PACKAGE_ROOT)):
        if os.path.commonpath([root, private]) == root:
            raise SystemExit(
                f"LOOM_EXTRACTOR_PRIVATE_DIR ({config.private_dir}) lies inside {root}, which "
                "every extraction loads Python from: Landlock cannot open that directory and "
                "keep the private one closed; put the private data elsewhere"
            )
    for read in LINUX_READS:
        held = os.path.realpath(read)
        if os.path.commonpath([private, held]) in (private, held):
            raise SystemExit(
                f"LOOM_EXTRACTOR_PRIVATE_DIR ({config.private_dir}) overlaps {read}, which "
                "every extraction reads; put the private data in a directory of its own"
            )


# The model process's confinement, applied by a throwaway child: a thread must start
# under it and a process must not.
_CONFINED_AS_MODEL = """import os, sys, threading
from loom_extractor.child import confine
try:
    confine(landlock=True, reads=(sys.argv[1],), threads_only=True)
except OSError as e:
    sys.exit(str(e))
started = threading.Thread(target=lambda: None)
started.start()
started.join()
try:
    os.fork()
except OSError:
    sys.exit(0)
os._exit(1)
"""


def refuse_unconfinable_stt(config: Config) -> None:
    """The transcriber's children need Linux with Landlock and a socket filter for the
    machine, and a throwaway child must confine itself as the model process does
    (threads allowed, no process). As Landlock only allows, the models directory may
    not be or hold the home directory, which `child.read_roots` keeps closed; a job's
    files stay closed to its children only outside every directory they read
    (`child.import_roots`, `child.LINUX_READS`, the models directory), and a private
    directory stays closed only outside the models directory."""
    stt = config.stt
    assert stt is not None
    prefix = "the transcriber needs Linux with Landlock and seccomp"
    if sys.platform != "linux":
        raise SystemExit(f"{prefix}: this is {sys.platform}")
    if landlock_abi() < 1:
        raise SystemExit(f"{prefix}: the kernel has no Landlock")
    try:
        socket_filter(platform.machine())
    except OSError as e:
        raise SystemExit(f"{prefix}: {e}") from e
    models, home = os.path.realpath(stt.models_dir), home_dir()
    if os.path.commonpath([models, home]) == models:
        raise SystemExit(
            f"LOOM_EXTRACTOR_STT_MODELS_DIR ({stt.models_dir}) is or holds the home directory "
            f"{home}, which every model process would then read; put the models in a "
            "directory of their own"
        )
    work = os.path.realpath(stt.work_dir)
    for read in sorted({*import_roots(service._PACKAGE_ROOT), *LINUX_READS, str(stt.models_dir)}):
        held = os.path.realpath(read)
        if os.path.commonpath([work, held]) in (work, held):
            raise SystemExit(
                f"LOOM_EXTRACTOR_STT_WORK_DIR ({stt.work_dir}) overlaps {read}, which a job's "
                "children read; put the work directory in a directory of its own"
            )
    if config.private_dir:
        private = os.path.realpath(config.private_dir)
        if os.path.commonpath([private, models]) == models:
            raise SystemExit(
                f"LOOM_EXTRACTOR_PRIVATE_DIR ({config.private_dir}) lies inside "
                f"LOOM_EXTRACTOR_STT_MODELS_DIR ({stt.models_dir}), which every model process "
                "reads; put the private data elsewhere"
            )
    probe = subprocess.run(
        [sys.executable, "-B", "-s", "-P", "-c", _CONFINED_AS_MODEL, str(stt.models_dir)],
        cwd="/",
        env=service.child_env(),
        capture_output=True,
        text=True,
        check=False,
    )
    if probe.returncode != 0:
        why = (probe.stderr.strip().splitlines() or ["a child could still start a process"])[-1]
        raise SystemExit(f"{prefix}: {why}")


def _start_stt(config: Config) -> Declared:
    """The transcriber's checks, in order: its confinement, its model files, its working
    directory, what its qualification record lets it declare, then the bundled clip
    through every declared capability."""
    from loom_extractor.stt import models, qualify, startup

    stt = config.stt
    assert stt is not None
    refuse_unconfinable_stt(config)
    models.verify(stt.models_dir, stt.profile)
    startup.sweep(stt.work_dir)
    declared = qualify.declared(qualify.load(stt), stt)
    return startup.check_capabilities(config, declared)


def check_ocr(config: Config, env: Mapping[str, str]) -> None:
    """OCR that is on and cannot run: a language set for it whose model is not
    installed stops the service; an image without the libraries (built with
    OCR=off) is said once, as such pages are then reported not complete."""
    if not config.ocr:
        return
    missing, why = ocr.check(config.ocr_languages)
    if missing == "model" and "LOOM_EXTRACTOR_OCR_LANGUAGES" in env:
        raise SystemExit(f"LOOM_EXTRACTOR_OCR_LANGUAGES: {why}")
    if missing:
        logging.getLogger("loom_extractor").warning(
            "OCR cannot run (%s): scanned pages and large pictures are reported not complete", why
        )


def _start() -> tuple[Config, Declared | None]:
    """The service's settings and, for the transcriber, what it declares, once every
    check it starts behind passes; each that fails raises SystemExit with why."""
    refuse_root()
    refuse_unfiltered_machine()
    if sys.platform == "linux":
        # Every child inherits it: no setuid binary or file capability gives one privileges.
        no_new_privileges()
        # Before the token is read: a process of the same user cannot then read this
        # process's environment through /proc.
        no_dump()
    config = Config.from_env(os.environ)
    refuse_unconfinable(config)
    if config.stt is not None:
        logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s: %(message)s")
        return config, _start_stt(config)
    check_ocr(config, os.environ)
    return config, None


def main() -> None:
    try:
        config, declared = _start()
        port = number(os.environ, "LOOM_EXTRACTOR_PORT", 8790, int)
    except SystemExit as e:
        if not isinstance(e.code, str):
            raise
        # The privileges it runs with, the kernel or its settings: a start again
        # refuses the same way, so a supervisor does not restart it.
        print(e.code, file=sys.stderr)
        raise SystemExit(EXIT_REFUSED_TO_START) from None
    with contextlib.ExitStack() as stack:
        if sys.platform == "win32":
            from loom_extractor.windows_runtime import runtime

            try:
                root = stack.enter_context(runtime(config.private_dir))
            except (OSError, subprocess.SubprocessError) as e:
                print(f"Windows parser isolation failed: {e}", file=sys.stderr)
                raise SystemExit(EXIT_REFUSED_TO_START) from None
            config = replace(config, windows_runtime=root)
        _serve(config, port, declared)


def _serve(config: Config, port: int, declared: Declared | None) -> None:
    app = create_app(config, declared)
    uvicorn.run(
        app,
        host=os.environ.get("LOOM_EXTRACTOR_HOST", "127.0.0.1"),
        port=port,
        access_log=False,
        h11_max_incomplete_event_size=REQUEST_HEAD_MAX_BYTES,
    )


if __name__ == "__main__":
    main()
