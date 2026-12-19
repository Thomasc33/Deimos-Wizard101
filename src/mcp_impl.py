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


async def duel_probe(c) -> dict:
    """Raw dump of the current duel struct around the fields wizwalker reads
    (phase @196, round @192, planning timer @144), to spot offset drift."""
    from wizwalker import Primitive
    out: dict[str, Any] = {}
    try:
        base = await c.duel.read_base_address()
    except Exception as e:
        return {"error": f"{type(e).__name__}: {e}"}
    out["base"] = hex(base) if base else 0
    if not base:
        return out
    ints, floats = {}, {}
    for off in range(120, 240, 4):
        try:
            ints[off] = await c.duel.read_typed(base + off, Primitive.int32)
            f = await c.duel.read_typed(base + off, Primitive.float32)
            if 0.01 < abs(f) < 1000:
                floats[off] = round(f, 2)
        except Exception:
            pass
    out["int32"] = ints
    out["float32_small"] = floats
    try:
        out["wizwalker_phase"] = str(await c.duel.duel_phase())
        out["wizwalker_round"] = await c.duel.round_num()
        out["wizwalker_timer"] = await c.duel.planning_timer()
    except Exception as e:
        out["wizwalker_error"] = f"{type(e).__name__}: {e}"
    return out


async def window_offset_probe(c) -> dict:
    """Find where CombatantControl/SpellCheckBox windows now keep their data
    pointers (wizwalker reads participant @1888, graphical spell @1104)."""
    from wizwalker import Primitive
    from wizwalker.memory.memory_objects.combat_participant import DynamicCombatParticipant
    out: dict[str, Any] = {}
    rw = c.root_window
    ctrls = await rw.get_windows_with_name("CombatantControl")
    out["combatant_controls"] = len(ctrls)
    parts = []
    for w in ctrls[:8]:
        row = {}
        for off in range(1864, 1928, 8):
            try:
                addr = await w.read_value_from_offset(off, Primitive.int64)
                if not addr or addr < 0x10000:
                    continue
                part = DynamicCombatParticipant(c.hook_handler, addr)
                stats = await part.game_stats()
                hp = await stats.current_hitpoints() if stats else None
                mhp = await stats.max_hitpoints() if stats else None
                row[off] = [hp, mhp]
            except Exception as e:
                row[off] = type(e).__name__
        parts.append(row)
    out["participant_by_offset"] = parts
    boxes = await rw.get_windows_with_type("SpellCheckBox")
    out["spellcheckboxes"] = len(boxes)
    vis = 0
    spells = []
    for b in boxes:
        try:
            if await b.is_visible():
                vis += 1
        except Exception:
            pass
    out["spellcheckboxes_visible"] = vis
    for b in boxes[:3]:
        row = {}
        for off in range(1088, 1136, 8):
            try:
                addr = await b.read_value_from_offset(off, Primitive.int64)
                if not addr or addr < 0x10000:
                    continue
                from wizwalker.memory.memory_objects.spell import DynamicGraphicalSpell
                gs = DynamicGraphicalSpell(c.hook_handler, addr)
                tmpl = await gs.spell_template()
                row[off] = await tmpl.name() if tmpl else None
            except Exception as e:
                row[off] = type(e).__name__
        spells.append(row)
    out["spell_by_offset"] = spells
    return out


KNOWN_HP = {8214, 8781, 7545, 9690, 10848, 12568, 11677, 14247}


async def participant_hp_search(c) -> list:
    """For each CombatantControl, follow candidate participant pointers, then
    every pointer inside the participant, looking for an int32 equal to a known
    team HP. Reports (window_off, participant_off, value_off, value)."""
    from wizwalker import Primitive
    rw = c.root_window
    hits = []
    for w in (await rw.get_windows_with_name("CombatantControl"))[:8]:
        for woff in range(1872, 1920, 8):
            try:
                part = await w.read_value_from_offset(woff, Primitive.int64)
            except Exception:
                continue
            if not part or part < 0x10000 or part > 0x7FFFFFFFFFFF:
                continue
            for poff in range(0, 0x300, 8):
                try:
                    ptr = await w.read_typed(part + poff, Primitive.int64)
                except Exception:
                    continue
                if not ptr or ptr < 0x10000 or ptr > 0x7FFFFFFFFFFF:
                    continue
                try:
                    blob = await w.read_bytes(ptr, 0x200)
                except Exception:
                    continue
                for voff in range(0, 0x200, 4):
                    v = int.from_bytes(blob[voff:voff+4], "little", signed=True)
                    if v in KNOWN_HP:
                        hits.append([woff, poff, voff, v])
            if len(hits) > 60:
                return hits
    return hits


async def participant_field_probe(c) -> dict:
    """For our own participant (window@1896 -> participant), check which offset
    holds known values: owner id, pip-count ptr, hand ptr, stats ptr."""
    from wizwalker import Primitive
    rw = c.root_window
    gid = await c.client_object.global_id_full()
    out: dict[str, Any] = {"global_id": gid}
    for w in await rw.get_windows_with_name("CombatantControl"):
        try:
            part = await w.read_value_from_offset(1896, Primitive.int64)
            if not part:
                continue
            ids = {}
            for off in range(96, 160, 8):
                ids[off] = await w.read_typed(part + off, Primitive.uint64)
            if gid not in ids.values():
                continue
            out["owner_id_at"] = [o for o, v in ids.items() if v == gid]
            out["u64_96_160"] = {o: v for o, v in ids.items()}
            i32 = {}
            for off in range(140, 260, 4):
                i32[off] = await w.read_typed(part + off, Primitive.int32)
            out["i32_140_260"] = i32
            ptrs = {}
            for off in range(150, 340, 8):
                ptrs[off] = hex(await w.read_typed(part + off, Primitive.int64))
            out["ptrs"] = ptrs
            return out
        except Exception as e:
            out.setdefault("errors", []).append(f"{type(e).__name__}: {e}")
    return out


async def verify_patched_offsets(c) -> dict:
    """Load the on-disk (patched) combat_participant module under a private name
    and read our members with it, without touching Deimos's loaded classes."""
    import importlib.util, pathlib
    from wizwalker import Primitive
    import wizwalker.memory.memory_objects as mo
    path = pathlib.Path(mo.__file__).parent / "combat_participant.py"
    spec = importlib.util.spec_from_file_location(
        "wizwalker.memory.memory_objects._patched_cp", path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    rows = []
    for w in await c.root_window.get_windows_with_name("CombatantControl"):
        addr = await w.read_value_from_offset(1896, Primitive.int64)
        if not addr:
            continue
        part = mod.DynamicCombatParticipant(c.hook_handler, addr)
        r = {}
        for f in ("is_player", "team_id", "primary_magic_school_id", "player_health",
                  "max_player_health", "stunned", "rounds_dead", "boss_mob",
                  "max_hand_size", "num_pips", "num_power_pips", "num_shadow_pips"):
            r[f] = await safe(getattr(part, f), None)
        st = await safe(part.game_stats, None)
        if st:
            r["stats_hp"] = [await safe(st.current_hitpoints, None), await safe(st.max_hitpoints, None)]
            r["stats_mana"] = [await safe(st.current_mana, None), await safe(st.max_mana, None)]
        hand = await safe(part.hand, None)
        if hand:
            r["hand_spells"] = len(await safe(hand.spell_list, []) or [])
        r["hanging"] = len(await safe(part.hanging_effects, []) or [])
        rows.append(r)
    return {"members": rows}


async def _combat_state_inner(c, SprintyCombat, HangingDisposition) -> dict:
    # Diagnostics kept for the next client patch: window_offset_probe,
    # participant_hp_search, participant_field_probe, verify_patched_offsets.
    probe = await duel_probe(c)
    probe.pop("int32", None)
    probe.pop("float32_small", None)
    combat = SprintyCombat(c, None)
    out: dict[str, Any] = {"title": c.title, "in_battle": True, "duel_probe": probe}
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


# ---------------------------------------------------------------- task dump
def dump_task_stacks(filter_text: str = "combat") -> str:
    """Stacks of Deimos's asyncio tasks whose stack mentions filter_text."""
    import asyncio, io
    loop = S._state.get("loop")
    out = io.StringIO()
    for t in asyncio.all_tasks(loop):
        buf = io.StringIO()
        try:
            t.print_stack(limit=40, file=buf)
        except Exception as e:
            buf.write(f"<{e}>")
        s = buf.getvalue()
        if filter_text.lower() in s.lower():
            out.write(f"=== {t.get_name()}\n{s}\n")
    return out.getvalue() or "(no matching tasks)"


import os as _os
if _os.environ.get("DEIMOS_MCP_DUMP_ON_RELOAD", "0") == "1":
    try:
        from loguru import logger as _lg
        _lg.info("[mcp task dump]\n" + dump_task_stacks(_os.environ.get("DEIMOS_MCP_DUMP_FILTER", "Deimos.py")))
    except Exception as _e:
        pass


def dead_task_report() -> str:
    """Exception of Deimos's finished toggle tasks (combat_task etc.)."""
    import sys, traceback
    g = vars(sys.modules["__main__"])
    out = []
    for name in ("combat_task", "questing_task", "dialogue_task", "sigil_task", "speed_task"):
        t = g.get(name)
        if t is None:
            out.append(f"{name}: None")
            continue
        if not t.done():
            out.append(f"{name}: running")
            continue
        if t.cancelled():
            out.append(f"{name}: cancelled")
            continue
        e = t.exception()
        out.append(f"{name}: done, exception={e!r}\n" + "".join(traceback.format_exception(e)) if e else f"{name}: done cleanly")
    return "\n".join(out)


try:
    from loguru import logger as _lg2
    _lg2.info("[mcp dead tasks]\n" + dead_task_report())
except Exception as _e2:
    from loguru import logger as _lg2
    _lg2.info(f"[mcp dead tasks] failed: {_e2!r}")


# ------------------------------------------------- one-shot cursor repair
async def _repair_cursor(c) -> str:
    """Undo a half-installed mouseless hook: put user32!GetCursorPos's original
    first bytes back (copied from our own process; system DLLs share addresses
    within a boot). Only touches it if it currently starts with a JMP."""
    import ctypes
    hh = c.hook_handler
    addr = await hh.get_address_from_symbol("user32.dll", "GetCursorPos")
    cur = await hh.read_bytes(addr, 8)
    k32 = ctypes.windll.kernel32
    k32.GetModuleHandleW.restype = ctypes.c_void_p
    k32.GetProcAddress.restype = ctypes.c_void_p
    k32.GetProcAddress.argtypes = [ctypes.c_void_p, ctypes.c_char_p]
    local_addr = k32.GetProcAddress(k32.GetModuleHandleW("user32.dll"), b"GetCursorPos")
    local = ctypes.string_at(local_addr, 8)
    msg = f"{c.title}: GetCursorPos@{addr:#x} cur={cur.hex()} orig={local.hex()} same_addr={addr == local_addr}"
    from wizwalker.memory.hooks import MouselessCursorMoveHook
    active = MouselessCursorMoveHook in getattr(hh, "_active_hooks", {})
    msg += f" registered_hook={active}"
    if cur[0] == 0xE9 and not active and addr == local_addr and local[0] != 0xE9:
        await hh.write_bytes(addr, local[:5])
        msg += " -> RESTORED"
    return msg


async def _scan_bool_two(c) -> str:
    hh = c.hook_handler
    out = []
    for pat in (rb"\x00\xFF\x50\x18\x66\xC7",
                rb"\xC6\x86...\x00\x00\x33\xFF\x89",
                rb"\xC6\x86...\x00\x00\x33",
                rb"\xC6[\x80-\x87]...\x00\x00\x33[\xC0-\xFF]\x89",
                rb"\xC6[\x80-\x87]...\x00\x00\x45\x33",
                rb"\xC6[\x80-\x87]...\x00\x00\x33\xFF"):
        try:
            r = await hh.pattern_scan(pat, module="WizardGraphicalClient.exe", return_multiple=True)
            hits = r if isinstance(r, list) else [r]
            det = []
            for a in hits[:6]:
                det.append(f"{a:#x}:{(await hh.read_bytes(a - 8, 28)).hex()}")
            out.append(f"{pat!r}: {len(hits)} hit(s) {det}")
        except Exception as e:
            out.append(f"{pat!r}: {type(e).__name__}")
    return "\n".join(out)


async def _cursor_fix_all():
    from loguru import logger as _l
    for c in S._clients():
        try:
            _l.info("[cursor repair] " + await _repair_cursor(c))
        except Exception as e:
            _l.info(f"[cursor repair] {c.title}: failed {e!r}")
    try:
        cs = S._clients()
        if cs:
            _l.info("[bool_two scan]\n" + await _scan_bool_two(cs[0]))
    except Exception as e:
        _l.info(f"[bool_two scan] failed {e!r}")


if _os.environ.get("DEIMOS_MCP_CURSOR_FIX", "0") == "1":
    import asyncio as _aio
    _loop = S._state.get("loop")
    if _loop is not None:
        _aio.run_coroutine_threadsafe(_cursor_fix_all(), _loop)


# ------------------------------------------------- bool_two candidate disasm
async def _disasm_candidates():
    from loguru import logger as _l
    try:
        await _disasm_inner(_l)
    except Exception as e:
        import traceback
        _l.info("[disasm] failed: " + traceback.format_exc())


async def _disasm_inner(_l):
    import iced_x86
    c = S._clients()[0]
    hh = c.hook_handler
    out = []
    pats = [rb"\xC6[\x80-\x87]...\x00\x00\x33\xFF\x89", rb"\xC6\x43\x2D[\x00\x01]\xFF\x50\x18\x66\xC7"]
    for pat in pats:
        try:
            r = await hh.pattern_scan(pat, module="WizardGraphicalClient.exe", return_multiple=True)
        except Exception as e:
            out.append(f"--- {pat!r}: {e!r}")
            continue
        for a in (r if isinstance(r, list) else [r]):
            start = a - 0x60
            data = await hh.read_bytes(start, 0xA0)
            dec = iced_x86.Decoder(64, data, ip=start)
            fmt = iced_x86.Formatter(iced_x86.FormatterSyntax.INTEL)
            lines = []
            for ins in dec:
                mark = " <==" if ins.ip <= a < ins.ip + ins.len else ""
                lines.append(f"  {ins.ip:#x}: {fmt.format(ins)}{mark}")
            out.append(f"--- {pat!r} @ {a:#x}\n" + "\n".join(lines))
    _l.info("[disasm]\n" + "\n".join(out))


if _os.environ.get("DEIMOS_MCP_DISASM", "0") == "1":
    import asyncio as _aio2
    if S._state.get("loop") is not None:
        _aio2.run_coroutine_threadsafe(_disasm_candidates(), S._state["loop"])


async def _apply_bool_two_live():
    from loguru import logger as _l
    for c in S._clients():
        try:
            hh = c.hook_handler
            a = await hh.pattern_scan(
                rb"\x66\xC7\x81..\x00\x00\x00\x00\xC6\x81...\x00\x00\x33\xFF\x89",
                module="WizardGraphicalClient.exe", return_multiple=True)
            hits = a if isinstance(a, list) else [a]
            if len(hits) != 1:
                _l.info(f"[bool_two live] {c.title}: {len(hits)} hits, not touching")
                continue
            addr = hits[0] + 9 + 6
            before = await hh.read_bytes(addr, 1)
            await hh.write_bytes(addr, b"\x01")
            _l.info(f"[bool_two live] {c.title}: {addr:#x} {before.hex()} -> 01")
        except Exception as e:
            _l.info(f"[bool_two live] {c.title}: failed {e!r}")


if _os.environ.get("DEIMOS_MCP_BOOL_TWO_LIVE", "0") == "1" and not globals().get("_BOOL_TWO_DONE"):
    import asyncio as _aio3
    if S._state.get("loop") is not None:
        _aio3.run_coroutine_threadsafe(_apply_bool_two_live(), S._state["loop"])


# one-shot: slower clicks on the running clients
for _c in S._clients():
    try:
        _c.mouse_handler.click_predelay = 0.3
        _c.mouse_handler.click_hold = 0.05
    except Exception:
        pass


async def _probe_identity():
    from loguru import logger as _l
    for c in S._clients():
        row = {"title": c.title, "account": getattr(c, "account_name", None)}
        co = c.client_object
        for f in ("display_name", "object_name"):
            fn = getattr(co, f, None)
            if fn:
                row[f] = await safe(fn, None)
        try:
            tmpl = await co.object_template()
            row["template_display"] = await safe(tmpl.display_name, None) if tmpl else None
            row["template_name"] = await safe(tmpl.object_name, None) if tmpl else None
        except Exception as e:
            row["template_err"] = repr(e)
        try:
            st = c.stats
            for f in ("school", "primary_school", "primary_school_id", "school_id"):
                fn = getattr(st, f, None)
                if fn:
                    row[f] = await safe(fn, None)
        except Exception as e:
            row["stats_err"] = repr(e)
        _l.info(f"[identity] {row}")


if _os.environ.get("DEIMOS_MCP_IDENTITY", "0") == "1" and S._state.get("loop") is not None:
    import asyncio as _aio4
    _aio4.run_coroutine_threadsafe(_probe_identity(), S._state["loop"])


# ---------------------------------------------------------------- playstyles
def _playstyle_dir() -> str:
    return _os.path.join(_os.path.expanduser("~"), "Documents", "Deimos Playstyles")


def _read_playstyle_file(name: str) -> str:
    cands = [name]
    if not _os.path.isabs(name):
        cands = [_os.path.join(_playstyle_dir(), name), _os.path.join(_playstyle_dir(), name + ".txt")]
    for p in cands:
        if _os.path.isfile(p):
            with open(p, encoding="utf-8") as f:
                return f.read()
    raise FileNotFoundError(f"no playstyle file {name!r} (looked in {_playstyle_dir()})")


def _main():
    import sys
    return sys.modules["__main__"]


async def set_playstyle(text: str = "", file: str = "") -> list:
    from src.config_combat import StrCombatConfigProvider, resolve_client_combat_configs, default_config
    if file:
        text = _read_playstyle_file(file)
    if not text.strip():
        raise ValueError("give text or file")
    clients = S._clients()
    m = _main()
    for c in clients:
        if not getattr(c, "school_name", None) and hasattr(m, "_detect_school"):
            await m._detect_school(c)
    # validate every client's section before applying anything
    resolved = resolve_client_combat_configs(text, clients, default_config)
    for c, cfg in resolved:
        StrCombatConfigProvider(cfg)
    m._apply_playstyle_text(text, clients)
    m._save_last_playstyle(text)
    return await playstyles()


async def playstyles() -> list:
    out = []
    for c in S._clients():
        cfg = str(getattr(c, "combat_config", "") or "")
        out.append({
            "client": c.title,
            "account": getattr(c, "account_name", None),
            "school": getattr(c, "school_name", None),
            "playstyle": cfg.strip(),
        })
    return out


async def _cancel_combat_loops():
    """Cancel every async_combat task (orphans from a crashed gather included)."""
    import asyncio
    from loguru import logger as _l
    n = 0
    for t in asyncio.all_tasks():
        name = getattr(t.get_coro(), "__qualname__", "")
        if name.endswith("async_combat"):
            t.cancel(); n += 1
    for c in S._clients():
        try:
            mh = c.mouse_handler
            if getattr(mh, "_ref_count", 0) or 0:
                pass
        except Exception:
            pass
    _l.info(f"[mcp] cancelled {n} combat loop task(s)")


if _os.environ.get("DEIMOS_MCP_CANCEL_COMBAT", "0") == "1" or globals().get("_RUN_CANCEL_ONCE"):
    pass

# one-shot for this session (remove after use)
if S._state.get("loop") is not None and _os.path.exists(_os.path.join(_os.path.dirname(__file__), "..", ".cancel_combat_once")):
    _os.remove(_os.path.join(_os.path.dirname(__file__), "..", ".cancel_combat_once"))
    import asyncio as _aio5
    _aio5.run_coroutine_threadsafe(_cancel_combat_loops(), S._state["loop"])


async def _hand_probe():
    """Log, per client, which SpellCheckBox windows read visible and their ancestors' visibility."""
    from loguru import logger as _l
    from wizwalker.memory.memory_objects.enums import WindowFlags
    for c in S._clients():
        try:
            if not await c.in_battle():
                continue
            boxes = await c.root_window.get_windows_with_type("SpellCheckBox")
            rows = []
            for w in boxes:
                name = await w.name()
                vis = WindowFlags.visible in await w.flags()
                chain = []
                p = await w.parent()
                for _ in range(4):
                    if p is None:
                        break
                    chain.append(f"{await p.name()}:{'V' if WindowFlags.visible in await p.flags() else 'h'}")
                    p = await p.parent()
                rows.append(f"{name}:{'V' if vis else 'h'} <- {' <- '.join(chain)}")
            _l.info(f"[hand-probe] {c.title}: phase={await c.duel.duel_phase()} " + " | ".join(rows))
        except Exception as e:
            _l.info(f"[hand-probe] {c.title}: {e!r}")


if _os.environ.get("DEIMOS_MCP_HAND_PROBE", "0") == "1" and S._state.get("loop") is not None:
    import asyncio as _aio6
    _aio6.run_coroutine_threadsafe(_hand_probe(), S._state["loop"])
