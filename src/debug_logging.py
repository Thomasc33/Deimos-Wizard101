"""Per-launch log folder with separate files.

Every launch gets its own folder: logs/<tool> - <timestamp>/
  main.log           everything except the verbose combat trace
  errors.log         WARNING and above only
  combat.log         combat trace for all clients   (debug mode only)
  combat-<client>.log  combat trace for one client  (debug mode only)

Debug mode is on when the env var DEIMOS_COMBAT_DEBUG is 1/true/yes.
Combat trace records are loguru records bound with combat_debug=True and
client=<client title> (see wizsprinter's sprinty_combat._dbg).
"""

import os
import re
import sys
import threading

from loguru import logger

FORMAT = "{time:YYYY-MM-DD HH:mm:ss.SSS} | {level: <8} | {name}:{function}:{line} - {message}"
current_folder = None  # absolute path of this launch's log folder, set by setup_logging

TRACE_FORMAT ="{time:HH:mm:ss.SSS} | {extra[client]: <4} | {message}"


def debug_enabled() -> bool:
    return os.environ.get("DEIMOS_COMBAT_DEBUG", "").lower() in ("1", "true", "yes")


def _is_trace(record) -> bool:
    return bool(record["extra"].get("combat_debug"))


class _PerClientSink:
    """Writes each trace record to combat-<client>.log, opening files lazily."""

    def __init__(self, folder: str):
        self.folder = folder
        self.files = {}
        self.lock = threading.Lock()

    def write(self, message):
        client = str(message.record["extra"].get("client") or "unknown")
        safe = re.sub(r"[^A-Za-z0-9_-]", "_", client)
        with self.lock:
            f = self.files.get(safe)
            if f is None:
                f = open(os.path.join(self.folder, f"combat-{safe}.log"), "a", encoding="utf-8")
                self.files[safe] = f
            f.write(message)
            f.flush()

    def close(self):
        with self.lock:
            for f in self.files.values():
                f.close()
            self.files.clear()


def setup_logging(tool_name: str, timestamp: str) -> list:
    """Adds the file sinks and returns their ids (pass to teardown_logging)."""
    folder = os.path.join("logs", f"{tool_name} - {timestamp}")
    os.makedirs(folder, exist_ok=True)
    global current_folder
    current_folder = os.path.abspath(folder)

    # Keep the terminal (loguru's default stderr sink) free of the combat trace.
    try:
        logger.remove(0)
    except ValueError:
        pass
    ids = []
    if sys.stderr is not None:  # None in a windowed (no console) build
        ids.append(logger.add(sys.stderr, level="INFO", filter=lambda r: not _is_trace(r)))

    ids += [
        logger.add(
            os.path.join(folder, "main.log"),
            format=FORMAT,
            filter=lambda r: not _is_trace(r),
            encoding="utf-8",
            enqueue=True,
            backtrace=True,
            rotation="50 MB",
        ),
        logger.add(
            os.path.join(folder, "errors.log"),
            format=FORMAT,
            level="WARNING",
            filter=lambda r: not _is_trace(r),
            encoding="utf-8",
            enqueue=True,
            backtrace=True,
            rotation="20 MB",
        ),
    ]

    if debug_enabled():
        # wizwalker/__init__.py calls logger.disable("wizwalker"), which also
        # silences the combat module (it lives in that namespace). Re-enable
        # just that module so its trace reaches the files below.
        logger.enable("wizwalker.extensions.wizsprinter.sprinty_combat")
        ids.append(
            logger.add(
                os.path.join(folder, "combat.log"),
                format=TRACE_FORMAT,
                filter=_is_trace,
                encoding="utf-8",
                enqueue=True,
                rotation="50 MB",
            )
        )
        per_client = _PerClientSink(folder)
        ids.append(logger.add(per_client.write, format=TRACE_FORMAT, filter=_is_trace, enqueue=True))
        logger.info(f"Combat debug mode ON. Logs: {os.path.abspath(folder)}")
    else:
        logger.info(f"Logs: {os.path.abspath(folder)}")

    return ids


def teardown_logging(ids: list) -> None:
    for i in ids:
        try:
            logger.remove(i)
        except ValueError:
            pass
