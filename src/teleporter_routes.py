"""Learned teleporter routing.

Some places can't be reached by a plain teleport: a dungeon hub whose halls hang off
"To Hall of ..." teleporter pads (Krokotopia's Tomb of the Forgotten), or an interior
whose door isn't in poi.dat. When a teleport is refused, ride the zone's teleporter
pads, remember where each one goes, and keep the one that gets us to the target.

What's learned is kept in %APPDATA%/Deimos/teleporter_routes.json:
    {zone: {pad_key: {"name", "label", "pos": [x,y,z], "dest_zone", "dest": [x,y,z]}}}
"""
import asyncio
import contextvars
import json
import math
import os
import time
from pathlib import Path

from loguru import logger
from wizwalker import XYZ, Keycode

# set while routing so collision_tp calls made from here don't route again
ROUTING = contextvars.ContextVar("teleporter_routing", default=False)

_STORE = Path(os.environ.get("APPDATA", str(Path.home()))) / "Deimos" / "teleporter_routes.json"
_DATA: dict = {}
_LOADED = False
_LOCKS: dict = {}  # client title -> lock, one route at a time per client

JUMP = 600.0  # moving this far at once counts as a teleport
REACHED = 800.0  # this close to the target counts as there
MAX_RIDES = 8
NEAR_PAD = 3500.0  # pads within this are likely in the same room as us


def _load() -> dict:
    global _LOADED, _DATA
    if not _LOADED:
        _LOADED = True
        try:
            _DATA = json.loads(_STORE.read_text(encoding="utf-8"))
        except Exception:
            _DATA = {}
    return _DATA


def _save():
    try:
        _STORE.parent.mkdir(parents=True, exist_ok=True)
        tmp = _STORE.with_suffix(".tmp")
        tmp.write_text(json.dumps(_DATA, indent=1), encoding="utf-8")
        tmp.replace(_STORE)
    except Exception as e:
        logger.debug(f"[routes] couldn't save {_STORE}: {e}")


def _xyz(v) -> XYZ:
    return XYZ(float(v[0]), float(v[1]), float(v[2]))


def _dist(a: XYZ, b: XYZ) -> float:
    return math.hypot(a.x - b.x, a.y - b.y)


def _key(name: str, pos: XYZ) -> str:
    return f"{name}@{round(pos.x)},{round(pos.y)}"


def known_pads(zone: str) -> dict:
    return _load().get(zone, {})


def _record(zone: str, key: str, name: str, label: str, pos: XYZ, dest_zone: str, dest: XYZ):
    pads = _load().setdefault(zone, {})
    pads[key] = {
        "name": name, "label": label, "pos": [pos.x, pos.y, pos.z],
        "dest_zone": dest_zone, "dest": [dest.x, dest.y, dest.z], "seen": int(time.time()),
    }
    _save()


def merge_into(db) -> int:
    """Add learned pads that change zones to the poi door graph, so zone_route can use them."""
    added = 0
    for zone, pads in _load().items():
        doors = db.doors.setdefault(zone, [])
        have = {(n, round(p.x), round(p.y)) for n, p in doors}
        for pad in pads.values():
            dz = pad.get("dest_zone")
            if not dz or dz == zone:
                continue
            p = _xyz(pad["pos"])
            if (dz, round(p.x), round(p.y)) not in have:
                doors.append((dz, p))
                added += 1
    return added


async def live_pads(client) -> list:
    """(name, label, position) of the teleporter-like objects loaded in this zone."""
    from src.sprinty_client import SprintyClient

    pads = []
    try:
        ents = await SprintyClient(client).get_base_entity_list()
    except Exception:
        return pads
    for e in ents:
        try:
            name = await e.object_name() or ""
        except Exception:
            continue
        if name == "Player Object":
            continue
        try:
            label = await e.display_name() or ""
        except Exception:
            label = ""
        lname = name.lower()
        if "teleporter" not in lname and not (label.startswith("To ") and len(label) > 3):
            continue
        try:
            pos = await e.location()
        except Exception:
            continue
        pads.append((name, label, pos))
    return pads


async def _jumped(client, zone: str, start: XYZ, seconds: float) -> bool:
    for _ in range(int(seconds / 0.1)):
        try:
            if await client.is_loading() or await client.zone_name() != zone:
                return True
            if _dist(await client.body.position(), start) > JUMP:
                return True
        except Exception:
            pass
        await asyncio.sleep(0.1)
    return False


async def ride(client, name: str, label: str, pos: XYZ) -> bool:
    """Use one pad and record where it goes. True if it moved us."""
    from src.quest_targets import _prompt_text, _through_loading, approach

    zone = await client.zone_name()
    start = await client.body.position()
    logger.info(f"[routes] {client.title}: trying {label or name} in {zone}")
    moved = False
    try:
        await client.teleport(pos)  # most pads take us as we land on them
        moved = await _jumped(client, zone, pos, 2.0)
        if not moved and await _prompt_text(client):
            await client.send_key(Keycode.X, 0.1)
            moved = await _jumped(client, zone, pos, 6.0)
        if not moved:
            here = await client.body.position()
            if _dist(here, start) <= JUMP and _dist(here, pos) > 200:
                # the teleport onto it was refused (another room); nothing to learn
                logger.debug(f"[routes] {client.title}: couldn't get onto {label or name}")
                return False
            if await approach(client, pos, max_seconds=3.0):
                await client.send_key(Keycode.X, 0.1)
            moved = await _jumped(client, zone, pos, 4.0)
    except Exception as e:
        logger.debug(f"[routes] {client.title}: riding {name} failed ({e!r})")
        return False
    if not moved:
        logger.debug(f"[routes] {client.title}: {label or name} didn't move us")
        return False
    await _through_loading(client, 1.0)
    dest_zone = await client.zone_name()
    dest = await client.body.position()
    _record(zone, _key(name, pos), name, label, pos, dest_zone, dest)
    logger.info(f"[routes] {client.title}: {label or name} -> "
                f"{dest_zone if dest_zone != zone else 'same zone'} at ({dest.x:.0f}, {dest.y:.0f})")
    return True


async def _try_direct(client, target: XYZ) -> bool:
    from src.teleport_math import collision_tp

    await collision_tp(client, target)
    try:
        return _dist(await client.body.position(), target) <= REACHED
    except Exception:
        return False


async def route_to(client, target: XYZ) -> bool:
    """Reach a target in this zone through its teleporter pads. True once we're there."""
    if ROUTING.get():
        return False
    lock = _LOCKS.setdefault(client.title, asyncio.Lock())
    if lock.locked():
        return False
    async with lock:
        token = ROUTING.set(True)
        try:
            return await _route(client, target)
        finally:
            ROUTING.reset(token)


async def _route(client, target: XYZ) -> bool:
    zone = await client.zone_name()
    ridden: set = set()
    for _ in range(MAX_RIDES):
        if await client.zone_name() != zone:
            logger.info(f"[routes] {client.title}: left {zone} while routing; stopping")
            return False
        here = await client.body.position()
        if _dist(here, target) <= REACHED:
            return True
        pads = await live_pads(client)
        if not pads:
            logger.debug(f"[routes] {client.title}: no teleporters in {zone}")
            return False
        known = known_pads(zone)
        options = []
        for name, label, pos in pads:
            k = _key(name, pos)
            if (k, round(here.x / 1000), round(here.y / 1000)) in ridden:
                continue
            info = known.get(k)
            near = _dist(here, pos)
            if info:
                if info.get("dest_zone") != zone:
                    continue  # leaves the zone, not what we want here
                gain = _dist(here, target) - _dist(_xyz(info["dest"]), target)
                if gain <= 0:
                    continue
                # known and helpful: best first, nearby ones (same room) before far ones
                options.append((0 if near <= NEAR_PAD else 2, -gain, k, name, label, pos))
            else:
                hub = "hub" in name.lower()  # usually back to the world's hub, try last
                options.append((1 if near <= NEAR_PAD and not hub else 3 if not hub else 4,
                                near, k, name, label, pos))
        if not options:
            logger.info(f"[routes] {client.title}: no teleporter in {zone} gets closer to the target")
            return False
        options.sort(key=lambda o: (o[0], o[1]))
        for _, _, k, name, label, pos in options:
            ridden.add((k, round(here.x / 1000), round(here.y / 1000)))
            if await ride(client, name, label, pos):
                break
        else:
            return False
        if await client.zone_name() != zone:
            continue  # the loop start reports and stops
        if await _try_direct(client, target):
            logger.info(f"[routes] {client.title}: reached the target through the teleporters")
            return True
    return False


async def explore_for_zone(client, goal_zone: str, max_rides: int = 4) -> bool:
    """No known door to goal_zone: try this zone's unexplored pads/doors, coming back
    after each wrong one. Everything ridden is remembered for next time."""
    from src.quest_targets import travel_toward

    if ROUTING.get():
        return False
    token = ROUTING.set(True)
    try:
        home = await client.zone_name()
        tried = 0
        for name, label, pos in await live_pads(client):
            if tried >= max_rides:
                break
            if _key(name, pos) in known_pads(home) or "hub" in name.lower():
                continue
            tried += 1
            if not await ride(client, name, label, pos):
                continue
            now = await client.zone_name()
            if now == goal_zone:
                return True
            if now != home:
                logger.info(f"[routes] {client.title}: {label or name} goes to {now}; heading back")
                if not await travel_toward(client, home, hops=2):
                    return False
        return False
    finally:
        ROUTING.reset(token)
