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


def jsonable(v):
    """Make a tool result JSON-safe: game objects and enums become strings."""
    if v is None or isinstance(v, (bool, int, float, str)):
        return v
    if isinstance(v, dict):
        return {str(k): jsonable(x) for k, x in v.items()}
    if isinstance(v, (list, tuple, set)):
        return [jsonable(x) for x in v]
    return str(v)


def clean_markup(text: Optional[str]) -> Optional[str]:
    if not text:
        return text
    return re.sub(r"</?[^>]{1,20}>", "", text).strip()


async def window_text(window) -> Optional[str]:
    """Text of a UI window. wizwalker's maybe_text() uses fixed offsets that can
    drift with game patches, so if it finds nothing, also try the offsets near it."""
    try:
        t = await window.maybe_text()
        if t:
            return t
    except Exception:
        pass
    for off in (712, 736, 720, 728, 744, 752, 704, 696, 760, 768):
        try:
            t = await window.read_wide_string_from_offset(off)
            if t and t.isprintable() and len(t) < 2000:
                return t
        except Exception:
            continue
    return None


async def walk_ui(window, path: list, out: list, pattern, max_items: int, depth: int = 0,
                  stats: Optional[dict] = None, names_mode: bool = False):
    """Depth-first walk of the UI tree collecting visible windows with text.
    The root window is walked even if it doesn't report itself visible.
    names_mode: match `pattern` against window names and report every match
    (with its type and text, if any) instead of only windows that have text."""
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
    text = clean_markup(await window_text(window))
    if names_mode:
        if pattern is None or pattern.search(name or ""):
            try:
                tname = await window.maybe_read_type_name()
            except Exception:
                tname = None
            entry = {"path": here, "type": tname, "text": (text or "")[:300]}
            if text:
                try:
                    entry["maybe_text"] = await window.maybe_text()
                except Exception as e:
                    entry["maybe_text"] = f"<{type(e).__name__}>"
                hits_at = []
                for off in range(640, 800, 8):
                    try:
                        t = await window.read_wide_string_from_offset(off)
                        if t and t.isprintable() and len(t) < 2000:
                            hits_at.append(off)
                    except Exception:
                        pass
                entry["text_offsets"] = hits_at
            out.append(entry)
    elif text and (pattern is None or pattern.search(text) or pattern.search(name)):
        out.append({"path": here, "text": text[:300]})
    try:
        children = await window.children()
    except Exception:
        children = []
    for ch in children:
        await walk_ui(ch, here, out, pattern, max_items, depth + 1, stats, names_mode)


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
    out: dict[str, Any] = {"goal": None, "arrow_distance": None}
    try:
        if await is_visible_by_path(client, quest_name_path):
            w = await get_window_from_path(client.root_window, quest_name_path)
            out["goal"] = clean_markup(await window_text(w)) if w else None
            dist_path = quest_name_path[:-2] + ["ArrowWindow", "txtDistance"]
            d = await get_window_from_path(client.root_window, dist_path)
            out["arrow_distance"] = clean_markup(await window_text(d)) if d else None
        else:
            out["helper_hud_visible"] = False
    except Exception as e:
        out["error"] = f"{type(e).__name__}: {e}"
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
    return jsonable(out)


async def combat_state(c) -> dict:
    from wizwalker.memory.memory_objects.enums import HangingDisposition
    from wizwalker.extensions.wizsprinter.sprinty_combat import SprintyCombat

    if not await c.in_battle():
        return {"title": c.title, "in_battle": False}
    # Keep this read out of Deimos's combat trace logs (they're for Deimos's own decisions).
    from wizwalker.extensions.wizsprinter import sprinty_combat as _sc
    _quiet = _sc._dbg_quiet.set(True)
    try:
        return await _combat_state_inner(c, SprintyCombat, HangingDisposition)
    except Exception as e:
        import traceback
        return {"title": c.title, "error": f"{type(e).__name__}: {e}",
                "trace": traceback.format_exc()[-1500:]}
    finally:
        _sc._dbg_quiet.reset(_quiet)


async def _combat_state_inner(c, SprintyCombat, HangingDisposition) -> dict:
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
    return jsonable(out)


async def entities(c, name: str, mobs_only: bool, max_results: int) -> dict:
    """Loaded entities near this client: internal object name, shown name, position,
    distance. `name` filters (case-insensitive substring) on either name, also with
    spaces removed so "Soul Eater" matches "SoulEater"."""
    from src.sprinty_client import SprintyClient
    sc = SprintyClient(c)
    me = await safe(lambda: c.body.position(), None)
    ents = await (sc.get_mobs() if mobs_only else sc.get_base_entity_list())
    needle = (name or "").lower()
    needle_compact = needle.replace(" ", "")
    rows = []
    for e in ents:
        obj = await safe(e.object_name, None)
        shown = await safe(e.display_name, None)
        if needle:
            hay = " ".join(str(x) for x in (obj, shown) if isinstance(x, str)).lower()
            if needle not in hay and needle_compact not in hay.replace(" ", ""):
                continue
        pos = await safe(e.location, None)
        p = xyz(pos) if pos is not None and not isinstance(pos, str) else None
        dist = None
        if p and me is not None and not isinstance(me, str):
            dist = round(((p[0]-me.x)**2 + (p[1]-me.y)**2 + (p[2]-me.z)**2) ** 0.5)
        rows.append({"object_name": obj, "display_name": shown, "position": p, "distance": dist})
    rows.sort(key=lambda r: (r["distance"] is None, r["distance"] or 0))
    return {"count": len(rows), "entities": rows[:max_results]}


async def ui_text(c, pattern: Optional[str], max_results: int) -> dict:
    """pattern "names:<regex>" lists windows by NAME (with type/text) instead of
    searching text; "names:" alone lists every visible window."""
    names_mode = bool(pattern) and pattern.startswith("names:")
    if names_mode:
        pattern = pattern[len("names:"):]
    rx = re.compile(pattern, re.IGNORECASE) if pattern else None
    hits: list = []
    stats: dict = {}
    await walk_ui(c.root_window, [], hits, rx, max_results, 0, stats, names_mode)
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


# ---------------------------------------------------------------- status
# Deimos's toggles are mostly background tasks (combat_task, questing_task, ...)
# plus per-client flags, not the module-level *_status globals (combat_status is
# never updated). Read the real state from Deimos's __main__ module.

_TOGGLE_TASKS = {
    "questing": "questing_task",
    "combat": "combat_task",
    "sigil": "sigil_task",
    "dialogue": "dialogue_task",
    "speedhack": "speed_task",
}


def _task_running(t) -> bool:
    try:
        return t is not None and not t.done()
    except Exception:
        return False


def status() -> dict:
    import sys
    g = vars(sys.modules["__main__"])
    out = {name: _task_running(g.get(task)) for name, task in _TOGGLE_TASKS.items()}
    out["freecam"] = bool(g.get("freecam_status"))
    out["side_quests"] = bool(g.get("side_quest_status"))
    out["hitter_client"] = g.get("hitter_client")
    out["questing_leader_pid"] = g.get("questing_leader_pid")
    out["version"] = g.get("tool_version")
    per_client = {}
    for c in S._clients():
        per_client[getattr(c, "title", "?")] = {
            "account": getattr(c, "account_name", None),
            "combat_flag": getattr(c, "combat_status", None),
            "questing_flag": getattr(c, "questing_status", None),
            "combat_config_lines": len(str(getattr(c, "combat_config", "") or "").splitlines()),
        }
    out["per_client"] = per_client
    return out


# Swap the status callback the server calls (it was a closure in Deimos.py
# reading the wrong globals). Runs on every reload_tools.
S._state["get_status"] = status
