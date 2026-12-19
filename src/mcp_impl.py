"""Tool implementations for src/mcp_server.py.

Kept separate so the `reload_tools` MCP tool can importlib.reload() this file
while Deimos keeps running (no restart, no re-hooking). Keep long-lived state
in mcp_server (it is never reloaded); everything here should be stateless.
All coroutines here run on Deimos's asyncio loop.
"""

import io
import re
from typing import Any, Optional

from src import mcp_server as S


async def safe(coro_fn, default=None):
    try:
        return await coro_fn()
    except Exception as e:
        return default if default is not None else f"<{type(e).__name__}: {e}>"


def xyz(p) -> Optional[list]:
    try:
        return [round(p.x, 1), round(p.y, 1), round(p.z, 1)]
    except Exception:
        return None


def clean_markup(text: Optional[str]) -> Optional[str]:
    if not text:
        return text
    return re.sub(r"</?[^>]{1,20}>", "", text).strip()


async def walk_ui(window, path: list, out: list, pattern, max_items: int, depth: int = 0,
                  stats: Optional[dict] = None):
    """Depth-first walk of the UI tree collecting visible windows with text.
    The root window is walked even if it doesn't report itself visible."""
    if len(out) >= max_items or depth > 40:
        return
    if stats is not None:
        stats["visited"] = stats.get("visited", 0) + 1
    if depth > 0:
        try:
            if not await window.is_visible():
                return
        except Exception:
            return
    try:
        name = await window.name()
    except Exception:
        name = "?"
    here = path + [name]
    try:
        text = clean_markup(await window.maybe_text())
    except Exception:
        text = None
    if text and (pattern is None or pattern.search(text) or pattern.search(name)):
        out.append({"path": here, "text": text[:300]})
    try:
        children = await window.children()
    except Exception:
        children = []
    for ch in children:
        await walk_ui(ch, here, out, pattern, max_items, depth + 1, stats)


_OBJECTIVE_RX = re.compile(
    r"^(defeat|talk|collect|go to|explore|find|use|speak|meet|return|visit|enter|win|destroy|interact|"
    r"purchase|buy|equip|learn|fish|craft|place|survive)\b", re.I)


async def quest_texts(client) -> dict:
    """Quest text from both places the game shows it, without blocking.
    Deimos's own get_quest_name() waits forever when the tracker is hidden.
    - helper_goal: quest helper HUD goal (empty when the helper has no target)
    - bar: first other visible text that reads like an objective (bottom quest bar)."""
    from src.paths import quest_name_path
    from src.utils import get_window_from_path, is_visible_by_path
    out: dict[str, Any] = {"helper_goal": None, "bar": None}
    try:
        if await is_visible_by_path(client, quest_name_path):
            w = await get_window_from_path(client.root_window, quest_name_path)
            out["helper_goal"] = clean_markup(await w.maybe_text()) if w else None
    except Exception as e:
        out["helper_goal_error"] = type(e).__name__
    try:
        hits: list = []
        await walk_ui(client.root_window, [], hits, _OBJECTIVE_RX, 5)
        bar = [h for h in hits if "QuestHelperHud" not in h["path"]]
        if bar:
            out["bar"] = bar[0]["text"]
            out["bar_path"] = bar[0]["path"]
    except Exception as e:
        out["bar_error"] = type(e).__name__
    return out


async def client_summary(c, with_quest_text: bool = True) -> dict:
    out: dict[str, Any] = {"title": getattr(c, "title", "?"), "pid": getattr(c, "process_id", None)}
    # The player object has no template display name, so wizard_name comes from
    # Deimos (character screen) or is learned from combat_state; account from the vault launch.
    out["wizard"] = getattr(c, "wizard_name", None) or S._learned_names.get(getattr(c, "process_id", None))
    out["account"] = getattr(c, "account_name", None)
    out["zone"] = await safe(c.zone_name, None)
    out["loading"] = await safe(c.is_loading, None)
    out["in_battle"] = await safe(c.in_battle, None)
    out["in_dialog"] = await safe(c.is_in_dialog, None)
    pos = await safe(lambda: c.body.position(), None)
    out["position"] = xyz(pos) if pos is not None and not isinstance(pos, str) else None
    out["hp"] = [await safe(c.stats.current_hitpoints, None), await safe(c.stats.max_hitpoints, None)]
    out["mana"] = [await safe(c.stats.current_mana, None), await safe(c.stats.max_mana, None)]
    # stats.reference_level is what Deimos itself uses as "character_level".
    out["reference_level"] = await safe(c.stats.reference_level, None)
    if with_quest_text:
        out["quest"] = await safe(lambda: quest_texts(c), None)
    qpos = await safe(lambda: c.quest_position.position(), None)
    out["quest_helper_position"] = xyz(qpos) if qpos is not None and not isinstance(qpos, str) else None
    helper = out["quest_helper_position"]
    out["quest_helper_has_target"] = bool(helper) and any(abs(v) > 0.5 for v in helper)
    if out["position"] and out["quest_helper_has_target"]:
        a, b = out["position"], helper
        out["distance_to_quest"] = round(((a[0]-b[0])**2 + (a[1]-b[1])**2 + (a[2]-b[2])**2) ** 0.5)
    out["quest_id"] = await safe(c.quest_id, None)
    return out


async def combat_state(c) -> dict:
    from wizwalker.memory.memory_objects.enums import HangingDisposition
    from wizwalker.extensions.wizsprinter.sprinty_combat import SprintyCombat

    if not await c.in_battle():
        return {"title": c.title, "in_battle": False}
    combat = SprintyCombat(c, None)
    out: dict[str, Any] = {"title": c.title, "in_battle": True}
    out["round"] = await safe(combat.round_number, None)
    hand = []
    for card in await safe(combat.get_cards, []) or []:
        hand.append({"name": await safe(card.name, None), "display": await safe(card.display_name, None)})
    out["hand"] = hand
    out["castable"] = [await safe(x.name, None) for x in (await safe(combat.get_castable_cards, []) or [])]
    me = await safe(lambda: combat.get_client_member(retries=2, sleep_time=0.2), None)
    me_owner = await safe(me.owner_id, None) if me is not None and not isinstance(me, str) else None
    members = []
    for m in await safe(combat.get_members, []) or []:
        is_self = me_owner is not None and await safe(m.owner_id, None) == me_owner
        mname = await safe(m.name, None)
        if is_self and isinstance(mname, str) and not mname.startswith("<"):
            S._learned_names[getattr(c, "process_id", None)] = mname
        info: dict[str, Any] = {
            "name": mname,
            "self": is_self,
            "player": await safe(m.is_player, None),
            "boss": await safe(m.is_boss, None),
            "dead": await safe(m.is_dead, None),
            "stunned": await safe(m.is_stunned, None),
            "hp": [await safe(m.health, None), await safe(m.max_health, None)],
            "mana": [await safe(m.mana, None), await safe(m.max_mana, None)],
            "pips": {"normal": await safe(m.normal_pips, None), "power": await safe(m.power_pips, None),
                     "shadow": await safe(m.shadow_pips, None)},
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


async def ui_text(c, pattern: Optional[str], max_results: int) -> dict:
    rx = re.compile(pattern, re.IGNORECASE) if pattern else None
    hits: list = []
    stats: dict = {}
    await walk_ui(c.root_window, [], hits, rx, max_results, 0, stats)
    return {"windows_visited": stats.get("visited", 0), "results": hits}


def screenshot_bytes(hwnd: int, scale: float, fmt: str) -> bytes:
    """Capture a window's client area with PrintWindow(PW_RENDERFULLCONTENT),
    which works for DirectX windows even when covered (not when minimized).
    Runs in a worker thread, not on Deimos's loop."""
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
