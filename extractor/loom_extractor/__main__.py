"""`python -m loom_extractor`: the service on LOOM_EXTRACTOR_HOST (127.0.0.1)
and LOOM_EXTRACTOR_PORT (8790), configured by `service.Config.from_env`."""

from __future__ import annotations

import logging
import os
import platform
import subprocess
import sys
from collections.abc import Mapping
from pathlib import Path

import uvicorn

from loom_extractor import ocr, service
from loom_extractor.child import (
    LINUX_READS,
    import_roots,
    landlock_abi,
    module_roots,
    no_dump,
    no_new_privileges,
    socket_filter,
)
from loom_extractor.service import Config, create_app, number

# CAP_SYS_ADMIN and CAP_SYS_RESOURCE: either lifts the limit on new processes.
_LIFTING_CAPS = (21, 24)
# The exit status of a start refused (sysexits' EX_CONFIG), its reason on stderr.
EXIT_REFUSED_TO_START = 78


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
    if sys.platform == "darwin":
        return
    if sys.platform != "linux":
        raise SystemExit(f"no confinement for {sys.platform}: the extractor runs on Linux or macOS")
    try:
        socket_filter(platform.machine())
    except OSError as e:
        raise SystemExit(str(e)) from e


# sandbox_init's error runs over several lines; its first says why.
_SANDBOXED = """import sys
from loom_extractor.child import sandbox
try:
    sandbox(sys.argv[1])
except OSError as e:
    sys.exit(str(e).splitlines()[0])
"""


def refuse_unsandboxed(private: str) -> None:
    """macOS: a throwaway child applies the Seatbelt profile as each extraction's
    does (`child.sandbox`). A system that refuses it (a rule its macOS does not
    know, a service already in a sandbox) would refuse every extraction, so the
    service does not start."""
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
        raise SystemExit(f"a child cannot apply the Seatbelt profile, so none could extract: {why}")


def refuse_unconfinable(config: Config) -> None:
    """A private directory (a supervisor's data) may not hold a directory a child
    loads Python from (`child.import_roots`), which no child could then read. On
    macOS each child's Seatbelt profile must apply (`refuse_unsandboxed`). On Linux
    a private directory needs a kernel that can confine a child's reads
    (`child.restrict_reads`), and as Landlock only allows, it may not be at, above
    or under a directory every child reads (`child.LINUX_READS`), nor inside one it
    imports modules from (`child.read_roots` leaves out such a root). Inside a prefix
    alone is fine: no import reads a prefix outside its module directories."""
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


def _start() -> Config:
    """The service's settings, once every check it starts behind passes; each that
    fails raises SystemExit with why."""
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
    check_ocr(config, os.environ)
    return config


def main() -> None:
    try:
        config = _start()
        port = number(os.environ, "LOOM_EXTRACTOR_PORT", 8790, int)
    except SystemExit as e:
        if not isinstance(e.code, str):
            raise
        # The privileges it runs with, the kernel or its settings: a start again
        # refuses the same way, so a supervisor does not restart it.
        print(e.code, file=sys.stderr)
        raise SystemExit(EXIT_REFUSED_TO_START) from None
    app = create_app(config)
    uvicorn.run(
        app,
        host=os.environ.get("LOOM_EXTRACTOR_HOST", "127.0.0.1"),
        port=port,
        access_log=False,
    )


if __name__ == "__main__":
    main()
