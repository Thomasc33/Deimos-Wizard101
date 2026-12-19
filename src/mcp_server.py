"""Read-only MCP server inside Deimos, so an assistant can inspect live state.

Runs a streamable-HTTP MCP server on 127.0.0.1 (default port 8765, override
with DEIMOS_MCP_PORT; DEIMOS_MCP=0 disables it) in its own thread. Tools that
read game memory are run on Deimos's own asyncio loop (where the wizwalker
clients live) via run_coroutine_threadsafe, so they never race Deimos.

Nothing here sends input to the game or changes Deimos state.
"""

import asyncio
import io
import os
import re
import threading
from collections import deque
from typing import Any, Callable, Optional

from loguru import logger

_state: dict = {
    "loop": None,          # Deimos's asyncio loop
    "get_clients": None,   # () -> list[Client]
    "get_status": None,    # () -> dict
    "log_folder": None,    # str
}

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


# ----------------------------------------------------------------- helpers

async def _on_deimos(coro, timeout: float = 15.0):
    loop = _state["loop"]
    if loop is None:
        raise RuntimeError("Deimos backend loop not attached yet")
    fut = asyncio.run_coroutine_threadsafe(coro, loop)
    return await asyncio.wait_for(asyncio.wrap_future(fut), timeout)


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
        for attr in ("wizard_name", "account_name"):
            v = getattr(c, attr, None)
            if v and which_l in str(v).lower():
                return c
    titles = [getattr(c, "title", "?") for c in clients]
    raise ValueError(f"No client matches {which!r}. Hooked clients: {titles}")


async def _safe(coro_fn, default=None):
    try:
        return await coro_fn()
    except Exception as e:
        return default if default is not None else f"<{type(e).__name__}: {e}>"


def _xyz(p) -> Optional[list]:
    try:
        return [round(p.x, 1), round(p.y, 1), round(p.z, 1)]
    except Exception:
        return None


async def _quest_objective(client) -> Optional[str]:
    """Non-blocking read of the quest tracker text (None if not visible).
    Deimos's own get_quest_name() waits forever when the tracker is hidden."""
    from src.paths import quest_name_path
    from src.utils import get_window_from_path, is_visible_by_path
    if not await is_visible_by_path(client, quest_name_path):
        return None
    w = await get_window_from_path(client.root_window, quest_name_path)
    text = await w.maybe_text() if w else None
    if text:
        text = text.replace("<center>", "").replace("</center>", "")
    return text


async def _client_summary(c) -> dict:
    out: dict[str, Any] = {"title": getattr(c, "title", "?"), "pid": getattr(c, "process_id", None)}
    out["wizard"] = await _safe(lambda: c.client_object.display_name(), None)
    out["zone"] = await _safe(c.zone_name, None)
    out["loading"] = await _safe(c.is_loading, None)
    out["in_battle"] = await _safe(c.in_battle, None)
    out["in_dialog"] = await _safe(c.is_in_dialog, None)
    pos = await _safe(lambda: c.body.position(), None)
    out["position"] = _xyz(pos) if pos is not None and not isinstance(pos, str) else None
    out["hp"] = [await _safe(c.stats.current_hitpoints, None), await _safe(c.stats.max_hitpoints, None)]
    out["mana"] = [await _safe(c.stats.current_mana, None), await _safe(c.stats.max_mana, None)]
    out["level"] = await _safe(c.stats.reference_level, None)
    out["quest_objective"] = await _safe(lambda: _quest_objective(c), None)
    qpos = await _safe(lambda: c.quest_position.position(), None)
    out["quest_helper_position"] = _xyz(qpos) if qpos is not None and not isinstance(qpos, str) else None
    if out["position"] and out["quest_helper_position"]:
        a, b = out["position"], out["quest_helper_position"]
        out["distance_to_quest"] = round(((a[0]-b[0])**2 + (a[1]-b[1])**2 + (a[2]-b[2])**2) ** 0.5)
    out["quest_id"] = await _safe(c.quest_id, None)
    return out


async def _combat_state(c) -> dict:
    from wizwalker.memory.memory_objects.enums import HangingDisposition
    from wizwalker.extensions.wizsprinter.sprinty_combat import SprintyCombat

    if not await c.in_battle():
        return {"title": c.title, "in_battle": False}
    combat = SprintyCombat(c, None)
    out: dict[str, Any] = {"title": c.title, "in_battle": True}
    out["round"] = await _safe(combat.round_number, None)
    hand = []
    for card in await _safe(combat.get_cards, []) or []:
        hand.append({"name": await _safe(card.name, None), "display": await _safe(card.display_name, None)})
    out["hand"] = hand
    out["castable"] = [await _safe(x.name, None) for x in (await _safe(combat.get_castable_cards, []) or [])]
    members = []
    for m in await _safe(combat.get_members, []) or []:
        info: dict[str, Any] = {
            "name": await _safe(m.name, None),
            "player": await _safe(m.is_player, None),
            "boss": await _safe(m.is_boss, None),
            "dead": await _safe(m.is_dead, None),
            "stunned": await _safe(m.is_stunned, None),
            "hp": [await _safe(m.health, None), await _safe(m.max_health, None)],
            "mana": [await _safe(m.mana, None), await _safe(m.max_mana, None)],
            "pips": {"normal": await _safe(m.normal_pips, None), "power": await _safe(m.power_pips, None),
                     "shadow": await _safe(m.shadow_pips, None)},
        }
        hang = {}
        for cat in ("charms", "wards", "over_time", "auras"):
            try:
                hang[cat] = {
                    "beneficial": await combat._count_hanging_effects(m, cat, HangingDisposition.beneficial),
                    "harmful": await combat._count_hanging_effects(m, cat, HangingDisposition.harmful),
                }
            except Exception as e:
                hang[cat] = f"<{type(e).__name__}>"
        info["hanging"] = hang
        members.append(info)
    out["members"] = members
    return out


def _screenshot_png_or_jpeg(hwnd: int, scale: float, fmt: str) -> bytes:
    """Capture a window's client area with PrintWindow(PW_RENDERFULLCONTENT),
    which works for DirectX windows even when covered (not when minimized)."""
    import ctypes
    import win32gui
    import win32ui
    from PIL import Image as PILImage

    if win32gui.IsIconic(hwnd):
        raise RuntimeError("Window is minimized; restore it to capture")
    left, top, right, bottom = win32gui.GetClientRect(hwnd)
    w, h = right - left, bottom - top
    if w <= 0 or h <= 0:
        raise RuntimeError("Window has no client area")
    hwnd_dc = win32gui.GetWindowDC(hwnd)
    mfc_dc = win32ui.CreateDCFromHandle(hwnd_dc)
    save_dc = mfc_dc.CreateCompatibleDC()
    bmp = win32ui.CreateBitmap()
    try:
        bmp.CreateCompatibleBitmap(mfc_dc, w, h)
        save_dc.SelectObject(bmp)
        PW_CLIENTONLY, PW_RENDERFULLCONTENT = 0x1, 0x2
        ok = ctypes.windll.user32.PrintWindow(hwnd, save_dc.GetSafeHdc(), PW_CLIENTONLY | PW_RENDERFULLCONTENT)
        if not ok:
            raise RuntimeError("PrintWindow failed")
        info = bmp.GetInfo()
        bits = bmp.GetBitmapBits(True)
        img = PILImage.frombuffer("RGB", (info["bmWidth"], info["bmHeight"]), bits, "raw", "BGRX", 0, 1)
    finally:
        win32gui.DeleteObject(bmp.GetHandle())
        save_dc.DeleteDC()
        mfc_dc.DeleteDC()
        win32gui.ReleaseDC(hwnd, hwnd_dc)
    scale = max(0.1, min(1.0, scale))
    if scale < 1.0:
        img = img.resize((max(1, int(img.width * scale)), max(1, int(img.height * scale))))
    buf = io.BytesIO()
    if fmt == "png":
        img.save(buf, "PNG", optimize=True)
    else:
        img.save(buf, "JPEG", quality=80)
    return buf.getvalue()


# ----------------------------------------------------------------- server

def _build_server():
    from mcp.server.mcpserver import Image, MCPServer

    server = MCPServer(
        name="deimos",
        instructions=(
            "Read-only view into a running Deimos (Wizard101 automation) session. "
            "Clients are addressed by Deimos title (p1, p2, ...) or by wizard name. "
            "Nothing here sends input to the game."
        ),
    )

    @server.tool(description="Deimos toggles (questing, combat, sigil, dialogue, speed, freecam), settings, hooked client titles and the current log folder.")
    async def deimos_status() -> dict:
        get = _state["get_status"]
        status = get() if get else {}
        status["clients"] = [getattr(c, "title", "?") for c in _clients()]
        status["log_folder"] = _state["log_folder"]
        return status

    @server.tool(description="Per-client snapshot: wizard name, zone, loading/battle/dialog flags, position, hp, mana, level, quest tracker text, quest helper position and distance to it. Omit client for all clients.")
    async def client_state(client: str = "") -> list:
        targets = [_find_client(client)] if client else _clients()

        async def gather():
            return [await _client_summary(c) for c in targets]
        return await _on_deimos(gather())

    @server.tool(description="Live combat view for one client: round, hand (internal + shown card names), castable cards, and every combatant's hp, mana, pips, charms, wards, over-time effects and auras (what playstyle conditions see).")
    async def combat_state(client: str) -> dict:
        c = _find_client(client)
        return await _on_deimos(_combat_state(c))

    @server.tool(description="Screenshot of one client's game window. scale 0.1-1.0 (default 0.5), format 'jpeg' (default) or 'png'. The window must not be minimized.")
    async def screenshot(client: str, scale: float = 0.5, format: str = "jpeg") -> Image:
        c = _find_client(client)
        fmt = "png" if format.lower() == "png" else "jpeg"
        data = await asyncio.to_thread(_screenshot_png_or_jpeg, c.window_handle, scale, fmt)
        return Image(data=data, format=fmt)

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
