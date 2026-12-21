"""A Windows Lite child drains on its supervisor's pipe closing, even without a console."""

from __future__ import annotations

import _thread
import os
import runpy
import sys
import threading
import time
from pathlib import Path

from server.cli._paths import write_private


def _wait_for_stop(target: str) -> None:
    # A pending synchronous read can stall native modules that inspect stdin.
    import win32api
    import win32pipe

    try:
        pipe = win32api.GetStdHandle(-10)  # STD_INPUT_HANDLE
        while not win32pipe.PeekNamedPipe(pipe, 0)[1]:
            time.sleep(0.25)
    except win32api.error as e:
        if e.winerror != 109:  # ERROR_BROKEN_PIPE is the normal stop.
            raise
    finally:
        if target == "server.embedding.local_models":
            # A blocked download cannot handle Ctrl-C until its read times out.
            # Only a verified file replaces the model on disk.
            os._exit(130)
        _thread.interrupt_main()


if __name__ == "__main__":
    target = sys.argv.pop(1)
    if target == "server.cli":
        if sys.argv[1:2] == ["--service-dir"]:
            from server.cli.lite import _lock

            # The actual server holds this descriptor until process exit, even
            # if its virtual environment launcher or supervisor exits first.
            del sys.argv[1]
            server_lock = _lock(Path(sys.argv.pop(1)), "server.lock")
            if server_lock is None:
                raise SystemExit("A Windows Lite server is still running")
        write_private(Path(os.environ["LOOM_CHDB_PATH"]) / "lite.pid", str(os.getpid()))
    threading.Thread(target=_wait_for_stop, args=(target,), daemon=True).start()
    if target == "server.embedding.local_models":
        from server.embedding import local_models

        raise SystemExit(local_models.main(sys.argv[2:], staging=Path(sys.argv[1])))
    runpy.run_module(target, run_name="__main__", alter_sys=True)
