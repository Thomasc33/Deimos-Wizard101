"""Read-only MCP server inside Deimos, so an assistant can inspect live state.

Runs a streamable-HTTP MCP server on 127.0.0.1 (default port 8765, override
with DEIMOS_MCP_PORT; DEIMOS_MCP=0 disables it) in its own thread. Tools that
read game memory are run on Deimos's own asyncio loop (where the wizwalker
clients live) via run_coroutine_threadsafe, so they never race Deimos.

Tool logic lives in src/mcp_impl.py; the `reload_tools` tool reloads it while
Deimos keeps running. This file holds the long-lived state and the tool
signatures (changing those still needs a Deimos restart).

Nothing here sends input to the game or changes Deimos state.
"""

import asyncio
import importlib
import os
import re
import threading
from collections import deque
from typing import Callable, Optional

from loguru import logger

_state: dict = {
    "loop": None,          # Deimos's asyncio loop
    "get_clients": None,   # () -> list[Client]
    "get_status": None,    # () -> dict
    "log_folder": None,    # str
}

# pid -> wizard name seen as this client's own combatant in combat_state.
_learned_names: dict = {}

# Bounded in-memory copy of recent log lines, so recent_log works even when
# the files are large. Fed by a loguru sink added in start().
_recent = deque(maxlen=5000)


def _port() -> int:
    try:
        return int(os.environ.get("DEIMOS_MCP_PORT", "8765"))
    except ValueError:
        return 8765


def enabled() -> bool:
    return os.environ.get("DEIMOS_MCP", "1").lower() not in ("0", "false", "no")


def _impl():
    from src import mcp_impl
    return mcp_impl


async def _on_deimos(coro, timeout: float = 20.0):
    loop = _state["loop"]
    if loop is None:
        raise RuntimeError("Deimos backend loop not attached yet")
    fut = asyncio.run_coroutine_threadsafe(coro, loop)
    try:
        return await asyncio.wait_for(asyncio.wrap_future(fut), timeout)
    except asyncio.TimeoutError:
        fut.cancel()
        raise TimeoutError(f"Timed out after {timeout:.0f}s reading game state")


def _clients() -> list:
    get = _state["get_clients"]
    try:
        return list(get() or []) if get else []
    except Exception:
        return []


def _find_client(which: str):
    """Match by Deimos title (p1..), or by wizard/account name substring."""
    which_l = (which or "").strip().lower()
    clients = _clients()
    for c in clients:
        if str(getattr(c, "title", "")).lower() == which_l:
            return c
    for c in clients:
        names = [getattr(c, "wizard_name", None), getattr(c, "account_name", None),
                 _learned_names.get(getattr(c, "process_id", None))]
        if any(n and which_l in str(n).lower() for n in names):
            return c
    titles = [getattr(c, "title", "?") for c in clients]
    raise ValueError(f"No client matches {which!r}. Hooked clients: {titles}")


def _build_server():
    from mcp.server.mcpserver import Image, MCPServer

    server = MCPServer(
        name="deimos",
        instructions=(
            "View into a running Deimos (Wizard101 automation) session. "
            "Clients are addressed by Deimos title (p1, p2, ...), wizard name or account name. "
            "Everything is read-only except set_playstyle, which changes Deimos's combat "
            "playstyles (not the game). Nothing here sends input to the game."
        ),
        log_level="WARNING",
    )

    @server.tool(description="Deimos toggles (questing, combat, sigil, dialogue, speed, freecam), settings, hooked client titles and the current log folder.")
    async def deimos_status() -> dict:
        get = _state["get_status"]
        status = get() if get else {}
        status["clients"] = [getattr(c, "title", "?") for c in _clients()]
        status["log_folder"] = _state["log_folder"]
        return status

    @server.tool(description="Per-client snapshot: wizard/account name, zone, loading/battle/dialog flags, position, hp, mana, reference_level, quest text (helper HUD goal and quest bar), quest helper position, whether the helper has a target, and distance to it. Omit client for all clients (read in parallel). quest_text=false skips the slower UI read.")
    async def client_state(client: str = "", quest_text: bool = True) -> list:
        targets = [_find_client(client)] if client else _clients()

        async def one(c):
            try:
                return await asyncio.wait_for(_impl().client_summary(c, quest_text), 20)
            except Exception as e:
                return {"title": getattr(c, "title", "?"), "error": f"{type(e).__name__}: {e}"}

        async def gather():
            return list(await asyncio.gather(*(one(c) for c in targets)))
        return await _on_deimos(gather(), timeout=30)

    @server.tool(description="Live combat view for one client: round, hand (internal + shown card names), castable cards, and every combatant's hp, mana, pips, charms, wards, over-time effects and auras (what playstyle conditions see). Marks this client's own wizard with self=true.")
    async def combat_state(client: str) -> dict:
        c = _find_client(client)
        return await _on_deimos(_impl().combat_state(c))

    @server.tool(description="Screenshot of one client's game window. scale 0.1-1.0 (default 0.5), format 'jpeg' (default) or 'png'. The window must not be minimized.")
    async def screenshot(client: str, scale: float = 0.5, format: str = "jpeg") -> Image:
        c = _find_client(client)
        fmt = "png" if format.lower() == "png" else "jpeg"
        data = await asyncio.to_thread(_impl().screenshot_bytes, c.window_handle, scale, fmt)
        return Image(data=data, format=fmt)

    @server.tool(description="Search one client's visible game UI for text (window path + text). Optional regex on text or window name; max 100 results. Useful to read quest bars, dialogs, popups and buttons.")
    async def ui_text(client: str, pattern: str = "", max_results: int = 40) -> dict:
        c = _find_client(client)
        max_results = max(1, min(100, max_results))
        return await _on_deimos(_impl().ui_text(c, pattern or None, max_results), timeout=45)

    @server.tool(description="Entities loaded around one client, nearest first: internal object name, shown name, position, distance. name filters (substring, spaces ignored) on either name. mobs_only=true (default) lists only mobs.")
    async def entities(client: str, name: str = "", mobs_only: bool = True, max_results: int = 30) -> dict:
        c = _find_client(client)
        max_results = max(1, min(200, max_results))
        return await _on_deimos(_impl().entities(c, name, mobs_only, max_results), timeout=30)

    @server.tool(description="Recent Deimos log lines from memory (all levels, newest last). Optional regex filter and line count (max 2000).")
    async def recent_log(lines: int = 200, pattern: str = "") -> str:
        lines = max(1, min(2000, lines))
        items = list(_recent)
        if pattern:
            rx = re.compile(pattern, re.IGNORECASE)
            items = [x for x in items if rx.search(x)]
        return "\n".join(items[-lines:]) or "(no matching lines)"

    @server.tool(description="List the files in the current launch's log folder, with sizes.")
    async def log_files() -> list:
        folder = _state["log_folder"]
        if not folder or not os.path.isdir(folder):
            return []
        return [{"name": n, "bytes": os.path.getsize(os.path.join(folder, n))} for n in sorted(os.listdir(folder))]

    @server.tool(description="Tail of one file in the current launch's log folder (e.g. combat-p1.log, errors.log). Optional regex filter; max 2000 lines.")
    async def read_log(name: str, lines: int = 200, pattern: str = "") -> str:
        folder = _state["log_folder"]
        if not folder:
            return "(no log folder)"
        if os.path.basename(name) != name:
            raise ValueError("Give a file name from log_files, not a path")
        path = os.path.join(folder, name)
        lines = max(1, min(2000, lines))
        rx = re.compile(pattern, re.IGNORECASE) if pattern else None
        tail = deque(maxlen=lines)
        with open(path, encoding="utf-8", errors="replace") as f:
            for line in f:
                if rx is None or rx.search(line):
                    tail.append(line.rstrip("\n"))
        return "\n".join(tail) or "(no matching lines)"

    @server.tool(description="Set Deimos combat playstyles, like loading them in the Combat Config tab. Give text, or file (a path, or a name in Documents/Deimos Playstyles). Sections: ###storm/###life/... (school), ###<account>, ###<wizard>, ###p1, ###default; lines before any header are the default. Saved as the startup playstyle. Applies from each client's next fight. Returns what each client got.")
    async def set_playstyle(text: str = "", file: str = "") -> list:
        return await _on_deimos(_impl().set_playstyle(text, file))

    @server.tool(description="Current playstyle per client, with its school and account (what ###section it matches).")
    async def playstyles() -> list:
        return await _on_deimos(_impl().playstyles())

    @server.tool(description="Developer: reload src/mcp_impl.py (tool logic) from disk without restarting Deimos. Tool names and parameters don't change until a restart.")
    async def reload_tools() -> str:
        from src import mcp_impl
        importlib.reload(mcp_impl)
        logger.info("MCP tool logic reloaded")
        return "reloaded src/mcp_impl.py"

    return server


def start(loop, get_clients: Callable[[], list], get_status: Callable[[], dict], log_folder: Optional[str]) -> None:
    """Called from Deimos's main() once the backend loop is running."""
    if not enabled():
        logger.info("MCP server disabled (DEIMOS_MCP=0)")
        return
    _state.update(loop=loop, get_clients=get_clients, get_status=get_status, log_folder=log_folder)
    logger.add(lambda m: _recent.append(str(m).rstrip("\n")), level="DEBUG",
               format="{time:HH:mm:ss.SSS} | {level: <7} | {name}:{function} - {message}")

    port = _port()

    def run():
        try:
            server = _build_server()
            asyncio.run(server.run_streamable_http_async(host="127.0.0.1", port=port))
        except Exception as e:
            logger.opt(exception=e).error(f"MCP server stopped: {e}")

    threading.Thread(target=run, name="deimos-mcp", daemon=True).start()
    logger.info(f"MCP server listening on http://127.0.0.1:{port}/mcp")
