#!/usr/bin/env python3
"""MOD-based viewer (8095): map + stats + research + auth + rules + notify.

Reads current_mod.json (written by factorio_collect_mod.py every 2 min).
"""
import json
import os
import secrets
import threading
import time
import urllib.request
import urllib.parse
import socket
import struct
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

PORT = int(os.environ.get("FACTORIO_VIEWER_PORT", "8095"))
ROOT = os.environ.get("FACTORIO_VIEWER_ROOT", os.path.join(os.path.dirname(os.path.abspath(__file__)), "data"))
TEMPLATES_DIR = os.environ.get("FACTORIO_TEMPLATES_DIR", os.path.join(os.path.dirname(os.path.abspath(__file__)), "templates"))
TEMPLATE = os.path.join(TEMPLATES_DIR, "map.html")
CURRENT = os.path.join(ROOT, "current.json")
PASSWORD_FILE = os.path.join(ROOT, "password.json")
DEFAULT_PASSWORD = os.environ.get("FACTORIO_VIEWER_PASSWORD", "")
SESSIONS = {}


READER_BASE = os.environ.get("FACTORIO_READER_BASE", "http://127.0.0.1:34310")
LIVE_TERRAIN_TTL = 10.0
_LIVE_SURFACE_CACHE = {}
_LIVE_TERRAIN_CACHE = {}
_SKIP_LIVE_CLASSES = {"Fish", "Tree", "ResourceEntity", "Cliff", "Character", "Corpse", "TileGhost", "Projectile"}
_FALLBACK_KIND = {
    "ContainerEntity": 1, "MiningDrill": 2, "AssemblingMachine": 3, "Furnace": 4,
    "TransportBelt": 5, "Splitter": 6, "UndergroundBelt": 7, "ElectricPole": 8,
    "Boiler": 9, "Generator": 10, "SolarPanel": 11, "Lab": 13, "StorageTank": 14,
    "Pump": 15, "Inserter": 16, "Roboport": 17, "Wall": 18, "Turret": 20,
    "AmmoTurret": 20, "Pipe": 21, "PipeToGround": 21, "Radar": 22, "Lamp": 23,
    "ElectricEnergyInterface": 26, "Rail": 27, "TrainStop": 28, "RailSignalBase": 29,
    "Locomotive": 31, "CargoWagon": 31, "Loader": 49, "LogisticContainer": 1,
    "Unit": 99, "SimpleEntity": 30, "EnemySpawner": 99,
}
PROTO_BBOX_FILE = os.path.join(ROOT, "prototype_bbox.json")
_NON_BUILDING_CLASSES = {
    "Unit", "SimpleEntity", "EnemySpawner", "Car", "Corpse", "ResourceEntity",
    "Fish", "Tree", "Cliff", "Character", "Projectile", "TileGhost", "Remains",
    "SpiderUnit", "SpiderLeg", "Sticker", "OptimizedDecorative", "FireFlame",
    "SmokeWithTrigger", "Particle", "Explosion", "ItemEntity",
}
_RCON_PORT = int(os.environ.get("FACTORIO_RCON_PORT", "34198"))
_RCON_PASS = os.environ.get("FACTORIO_RCON_PASSWORD", "")
_PROTO_BBOX_CACHE = None
_PROTO_BBOX_LOCK = threading.RLock()
_PROTO_BBOX_INIT = False
_PROTO_BBOX_ATTEMPT = {}


def _rcon_cmd(cmd, timeout=4.0):
    s = socket.create_connection(("127.0.0.1", _RCON_PORT), timeout=timeout)
    s.settimeout(timeout)
    rid = [0]

    def send(t, b):
        rid[0] += 1
        p = struct.pack("<ii", rid[0], t) + b.encode("utf-8") + b"\x00\x00"
        s.sendall(struct.pack("<i", len(p)) + p)

    def recv():
        h = s.recv(4)
        if len(h) < 4:
            return ""
        (ln,) = struct.unpack("<i", h)
        buf = b""
        while len(buf) < ln:
            c = s.recv(40 * 1024)
            if not c:
                break
            buf += c
        return buf[8:-2].decode("utf-8", "replace")

    try:
        send(3, _RCON_PASS); recv(); send(2, cmd)
        return recv()
    finally:
        s.close()


def _proto_bbox_init(static):
    global _PROTO_BBOX_CACHE, _PROTO_BBOX_INIT
    with _PROTO_BBOX_LOCK:
        if _PROTO_BBOX_INIT and _PROTO_BBOX_CACHE is not None:
            return _PROTO_BBOX_CACHE
        data = _read_json(PROTO_BBOX_FILE, {})
        if not isinstance(data, dict):
            data = {}
        cleaned = {}
        groups = {}
        for row in static.get("ents") or []:
            try:
                if len(row) <= 20:
                    continue
                nm = row[4]; cls = row[20]; bb = row[15]
                if not nm or cls in _NON_BUILDING_CLASSES:
                    continue
                if not (isinstance(bb, (list, tuple)) and len(bb) == 4):
                    continue
                key = (round(bb[0] - row[0], 6), round(bb[1] - row[1], 6),
                       round(bb[2] - row[0], 6), round(bb[3] - row[1], 6))
                groups.setdefault(nm, []).append(key)
            except Exception:
                pass
        for nm, vals in groups.items():
            cnt = {}
            for v in vals:
                cnt[v] = cnt.get(v, 0) + 1
            cleaned[nm] = list(max(cnt.items(), key=lambda kv: kv[1])[0])
        old_data = json.dumps(data, sort_keys=True)
        data.update(cleaned)
        if json.dumps(data, sort_keys=True) != old_data or not os.path.exists(PROTO_BBOX_FILE):
            try:
                _write_json(PROTO_BBOX_FILE, data)
            except Exception:
                pass
        _PROTO_BBOX_CACHE = data
        _PROTO_BBOX_INIT = True
        return data


def _query_missing_bbox(names):
    global _PROTO_BBOX_CACHE
    with _PROTO_BBOX_LOCK:
        cache = _PROTO_BBOX_CACHE or {}
        now = time.time()
        todo = []
        for nm in names or []:
            if not nm or nm in _NON_BUILDING_CLASSES or nm in cache:
                continue
            last = _PROTO_BBOX_ATTEMPT.get(nm, 0)
            if now - last < 3600:
                continue
            if not all(c.isalnum() or c in "_-" for c in nm):
                continue
            todo.append(nm)
        if not todo:
            return cache
        for nm in todo:
            _PROTO_BBOX_ATTEMPT[nm] = now
        arr = ",".join("'" + nm + "'" for nm in todo)
        cmd = ("/sc local names={" + arr + "} local o={} for _,n in ipairs(names) do "
               "local es=game.surfaces[1].find_entities_filtered{name=n,limit=1} "
               "if es and es[1] then local e=es[1] local b=e.bounding_box local p=e.position "
               "o[#o+1]=string.format('%s|%.6f|%.6f|%.6f|%.6f',n,"
               "b.left_top.x-p.x,b.left_top.y-p.y,b.right_bottom.x-p.x,b.right_bottom.y-p.y) end end "
               "rcon.print(table.concat(o,';'))")
        try:
            out = _rcon_cmd(cmd, timeout=4.0)
        except Exception:
            return cache
        for part in (out or "").strip().split(";"):
            try:
                nm, a, b, c, d = part.split("|")
                vals = [float(a), float(b), float(c), float(d)]
                if all(-20 <= v <= 20 for v in vals):
                    cache[nm] = vals
            except Exception:
                pass
        def _write_bbox():
            try:
                _write_json(PROTO_BBOX_FILE, cache)
            except Exception:
                pass
        _write_bbox()
        _PROTO_BBOX_CACHE = cache
        return cache



def _reader_get(path, timeout=20):
    try:
        with urllib.request.urlopen(READER_BASE + path, timeout=timeout) as r:
            return json.loads(r.read().decode("utf-8"))
    except Exception:
        return None


def _static_surface_cached(surface_i):
    # The old MOD payload is retained only for metadata / icons / static panels.
    # Its entities are replaced by the live reader rows.
    p = os.path.join(ROOT, "surfaces", "%d.json" % surface_i)
    try:
        st = os.stat(p)
        key = (st.st_mtime_ns, st.st_size)
    except Exception:
        key = None
    ent = _LIVE_SURFACE_CACHE.get(surface_i)
    if ent is not None and key is not None and ent[0] == key:
        return ent[1]
    d = load_surface(surface_i)
    if key is not None:
        _LIVE_SURFACE_CACHE[surface_i] = (key, d)
    return d


_STATUS_NUM = {
    1: 'working',
    2: 'normal',
    3: 'ghost',
    4: 'broken',
    5: 'not_plugged_in_electric_network',
    6: 'networks_connected',
    7: 'networks_disconnected',
    8: 'charging',
    9: 'discharging',
    10: 'fully_charged',
    11: 'turned_off_during_daytime',
    12: 'cant_divide_segments',
    13: 'not_connected_to_rail',
    14: 'low_power',
    15: 'out_of_logistic_network',
    16: 'waiting_for_plants_to_grow',
    17: 'no_spot_seedable_by_inputs',
    18: 'no_ingredients',
    19: 'no_recipe',
    20: 'no_research_in_progress',
    21: 'no_minable_resources',
    22: 'too_far_from_pad_to_unload',
    23: 'hatches_blocked_by_elevated_rail',
    24: 'not_connected_to_hub_or_pad',
    25: 'missing_required_fluid',
    26: 'input_fluid_too_cold',
    27: 'input_fluid_too_hot',
    28: 'low_input_fluid',
    29: 'no_input_fluid',
    30: 'fluid_ingredient_shortage',
    31: 'item_ingredient_shortage',
    32: 'full_output',
    33: 'not_enough_space_in_output',
    34: 'full_burnt_result_output',
    35: 'missing_science_packs',
    36: 'waiting_for_source_items',
    37: 'waiting_for_more_items',
    38: 'waiting_for_space_in_destination',
    39: 'preparing_rocket_for_launch',
    40: 'waiting_to_launch_rocket',
    41: 'waiting_for_space_in_platform_hub',
    42: 'launching_rocket',
    43: 'thrust_not_required',
    44: 'on_the_way',
    45: 'waiting_in_orbit',
    46: 'waiting_at_stop',
    47: 'waiting_for_rockets_to_arrive',
    48: 'waiting_to_clear_drop_slots',
    49: 'waiting_for_upgrade',
    50: 'not_enough_thrust',
    51: 'destination_stop_full',
    52: 'no_path',
    53: 'no_modules_to_transmit',
    54: 'recharging_after_power_outage',
    55: 'waiting_for_target_to_be_built',
    56: 'waiting_for_train',
    57: 'no_ammo',
    58: 'low_temperature',
    59: 'no_fuel',
    60: 'no_power',
    61: 'disabled_by_control_behavior',
    62: 'closed_by_circuit_network',
    63: 'opened_by_circuit_network',
    64: 'frozen',
    65: 'paused',
    66: 'disabled_by_script',
    67: 'disabled',
    68: 'marked_for_deconstruction',
    69: 'computing_navigation',
    70: 'no_filter',
    71: 'pipeline_overextended',
    72: 'recipe_not_researched',
    73: 'recipe_is_parameter',
    74: 'armed',
}
_LIVE_MACHINE_CACHE = {}


_LIVE_TOTALS_CACHE = {}


RCON_SNAP_FILE = os.path.join(ROOT, "rcon_rates_snapshot.json")
RCON_RATES_FILE = os.path.join(ROOT, "rcon_rates.json")


def _rcon_rates_sample():
    static = _static_surface_cached(1)
    flow = static.get("flow") or {}
    power = static.get("power") or {}
    items = sorted(set(list((flow.get("in") or {}).keys()) + list((flow.get("out") or {}).keys())))
    fluids = sorted(set(list((flow.get("fluid_in") or {}).keys()) + list((flow.get("fluid_out") or {}).keys())))
    pins = sorted((power.get("input") or {}).keys())
    pouts = sorted((power.get("output") or {}).keys())
    pold = ((static.get("stats") or {}).get("pollution") or {})
    pol_sources = sorted((pold.get("sources") or {}).keys())
    pol_sinks = sorted((pold.get("sinks") or {}).keys())
    if not (items or fluids or pins or pouts):
        return None

    def lua_list(xs):
        return "{" + ",".join(json.dumps(x) for x in xs) + "}"

    cmd = ("/sc local a=game.forces.player.get_item_production_statistics(game.surfaces[1]) "
           "local b=game.forces.player.get_fluid_production_statistics(game.surfaces[1]) local o={} "
           "for _,n in ipairs(" + lua_list(items) + ") do local ok1,v1=pcall(function() return a.get_input_count(n) end) local ok2,v2=pcall(function() return a.get_output_count(n) end) o[#o+1]='I|'..n..'|'..tostring(ok1 and v1 or 0)..'|'..tostring(ok2 and v2 or 0) end "
           "for _,n in ipairs(" + lua_list(fluids) + ") do local ok1,v1=pcall(function() return b.get_input_count(n) end) local ok2,v2=pcall(function() return b.get_output_count(n) end) o[#o+1]='F|'..n..'|'..tostring(ok1 and v1 or 0)..'|'..tostring(ok2 and v2 or 0) end "
           "local best=nil local bestv=-1 local seen={} "
           "for _,e in pairs(game.surfaces[1].find_entities_filtered{type='electric-pole'}) do local en=e.electric_network local pn=en and en.parent_network if pn then local ok,fl=pcall(function() return pn.flow_last_tick end) if ok and fl then local v=fl.maximum_production or 0 if v>bestv then bestv=v best=pn end end end end "
           "if best then local st=best.statistics "
           "for _,n in ipairs(" + lua_list(pins) + ") do local ok,v=pcall(function() return st.get_input_count(n) end) if ok and v and v~=0 then o[#o+1]='PI|'..n..'|'..tostring(v) end end "
           "for _,n in ipairs(" + lua_list(pouts) + ") do local ok,v=pcall(function() return st.get_output_count(n) end) if ok and v and v~=0 then o[#o+1]='PO|'..n..'|'..tostring(v) end end end "
           "rcon.print(table.concat(o,';'))")
    try:
        out = _rcon_cmd(cmd, timeout=4.0)
    except Exception:
        return None
    env_out = ""
    try:
        env_cmd = ("/sc local o={} local okE,ev=pcall(function() return game.forces.player.get_evolution_factor(game.surfaces[1]) end) "
                   "o[#o+1]='EVO|'..tostring(okE and ev or 0) local pst=game.surfaces[1].pollution_statistics "
                   "for _,n in ipairs(" + lua_list(pol_sources) + ") do local ok,v=pcall(function() return pst.get_input_count(n) end) if ok and v and v~=0 then o[#o+1]='PS|'..n..'|'..tostring(v) end end "
                   "for _,n in ipairs(" + lua_list(pol_sinks) + ") do local ok,v=pcall(function() return pst.get_output_count(n) end) if ok and v and v~=0 then o[#o+1]='PK|'..n..'|'..tostring(v) end end "
                   "rcon.print(table.concat(o,';'))")
        env_out = _rcon_cmd(env_cmd, timeout=4.0) or ""
    except Exception:
        env_out = ""
    snap = {"t": time.time(), "item": {}, "fluid": {}, "power_in": {}, "power_out": {}}
    evo = 0.0
    pol_src = {}; pol_sink = {}
    for part in ((out or "").strip() + ";" + (env_out or "").strip()).split(";"):
        try:
            f = part.split("|")
            if f[0] == "I" and len(f) >= 4:
                snap["item"][f[1]] = [float(f[2]), float(f[3])]
            elif f[0] == "F" and len(f) >= 4:
                snap["fluid"][f[1]] = [float(f[2]), float(f[3])]
            elif f[0] == "PI" and len(f) >= 3:
                v = float(f[2]); snap["power_in"][f[1]] = snap["power_in"].get(f[1], 0.0) + v
            elif f[0] == "PO" and len(f) >= 3:
                v = float(f[2]); snap["power_out"][f[1]] = snap["power_out"].get(f[1], 0.0) + v
            elif f[0] == "EVO" and len(f) >= 2:
                evo = float(f[1])
            elif f[0] == "PS" and len(f) >= 3:
                pol_src[f[1]] = float(f[2])
            elif f[0] == "PK" and len(f) >= 3:
                pol_sink[f[1]] = float(f[2])
        except Exception:
            pass
    prev = _read_json(RCON_SNAP_FILE, {})
    try:
        _write_json(RCON_SNAP_FILE, snap)
    except Exception:
        pass
    try:
        pt = float(prev.get("t") or 0); dt = snap["t"] - pt
    except Exception:
        dt = 0
    if pt and 30 <= dt <= 900:
        flow_in = {}; flow_out = {}; fin = {}; fout = {}; pin = {}; pout = {}
        for k, (a, b) in snap["item"].items():
            oa, ob = (prev.get("item") or {}).get(k, [a, b])
            flow_in[k] = max(0.0, (a - oa) * 60.0 / dt)
            flow_out[k] = max(0.0, (b - ob) * 60.0 / dt)
        for k, (a, b) in snap["fluid"].items():
            oa, ob = (prev.get("fluid") or {}).get(k, [a, b])
            fin[k] = max(0.0, (a - oa) * 60.0 / dt)
            fout[k] = max(0.0, (b - ob) * 60.0 / dt)
        for k, a in snap["power_in"].items():
            oa = (prev.get("power_in") or {}).get(k, a)
            pin[k] = max(0.0, (a - oa) / dt)
        for k, a in snap["power_out"].items():
            oa = (prev.get("power_out") or {}).get(k, a)
            pout[k] = max(0.0, (a - oa) / dt)
        flow_obj = {"in": flow_in, "out": flow_out,
                    "fluid_in": fin, "fluid_out": fout,
                    "in_counts": {k: v[0] for k, v in snap["item"].items()},
                    "out_counts": {k: v[1] for k, v in snap["item"].items()},
                    "fluid_in_counts": {k: v[0] for k, v in snap["fluid"].items()},
                    "fluid_out_counts": {k: v[1] for k, v in snap["fluid"].items()}}
        rates = {"t": snap["t"], "dt": dt,
                 "flow": flow_obj,
                 "power": {"input": pin, "output": pout},
                 "evo": evo, "pollution": {"sources": pol_src, "sinks": pol_sink}}
        try:
            _write_json(RCON_RATES_FILE, rates)
        except Exception:
            pass
        return rates
    rr = _read_json(RCON_RATES_FILE, {})
    if not isinstance(rr, dict):
        rr = {}
    rr["t"] = snap["t"]
    rr["evo"] = evo
    rr["pollution"] = {"sources": pol_src, "sinks": pol_sink}
    try:
        _write_json(RCON_RATES_FILE, rr)
    except Exception:
        pass
    return rr


def _load_rcon_rates():
    r = _read_json(RCON_RATES_FILE, {})
    try:
        if r and (time.time() - float(r.get("t") or 0)) <= 600:
            return r
    except Exception:
        pass
    return {}


LIVE_HISTORY = os.path.join(ROOT, "live_history.jsonl")
LIVE_HISTORY_CUTOVER = os.path.join(ROOT, "live_history_cutover.json")


def _history_cutover():
    d = _read_json(LIVE_HISTORY_CUTOVER, {})
    try:
        c = float(d.get("cutover"))
        if c > 0:
            return c
    except Exception:
        pass
    c = time.time()
    try:
        _write_json(LIVE_HISTORY_CUTOVER, {"cutover": c})
    except Exception:
        pass
    return c


def _sample_live_history():
    tot = _live_totals()
    if not tot or not tot.get("ok") or not isinstance(tot.get("inv_all"), dict):
        return False
    inv_all = tot.get("inv_all") or {}
    odata = _live_ores_totals() or {}
    ores = odata.get("ores") or {}
    pwnow = _live_power() or {}
    actual = pwnow.get("actual") if isinstance(pwnow.get("actual"), dict) else {}
    capnow = _live_capacity(_static_surface_cached(1))
    rr = _load_rcon_rates() or {}
    rflow = rr.get("flow") or {}
    entry = {"t": int(time.time()), "inv": dict(list(inv_all.items())[:16]),
             "inv_all": inv_all, "tank_stock": tot.get("tank_stock") or {},
             "ores": ores,
             "pw": actual.get("consumed", 0), "cap": capnow.get("total", 0),
             "flow_in": rflow.get("in") or {}, "flow_out": rflow.get("out") or {},
             "fluid_in": rflow.get("fluid_in") or {}, "fluid_out": rflow.get("fluid_out") or {},
             "source": "reader"}
    try:
        with open(LIVE_HISTORY, "a", encoding="utf-8") as f:
            f.write(json.dumps(entry, ensure_ascii=False) + "\n")
        return True
    except Exception:
        return False


def _history_sampler():
    while True:
        try:
            _rcon_rates_sample()
        except Exception:
            pass
        try:
            _sample_live_history()
        except Exception:
            pass
        time.sleep(120)


_LIVE_ORES_CACHE = {}


_LIVE_ORES_FULL_CACHE = {}


_LIVE_CLIFFS_CACHE = {}


def _dynamic_terrain_bbox(static, rows, players):
    meta = ((static.get("terrain") or {}).get("meta") or {})
    x1 = float(meta.get("bx1", -1240)); y1 = float(meta.get("by1", -832))
    x2 = float(meta.get("bx2", 1380)); y2 = float(meta.get("by2", 1042))
    xs = [x1, x2]; ys = [y1, y2]
    try:
        for row in rows:
            xs.append(float(row[0])); ys.append(float(row[1]))
        for pl in players:
            xs.append(float(pl.get("x") or 0)); ys.append(float(pl.get("y") or 0))
    except Exception:
        pass
    if not xs:
        return x1, y1, x2, y2
    pad = 48.0
    nx1 = max(x1 - 512.0, min(x1, min(xs) - pad))
    ny1 = max(y1 - 512.0, min(y1, min(ys) - pad))
    nx2 = min(x2 + 512.0, max(x2, max(xs) + pad))
    ny2 = min(y2 + 512.0, max(y2, max(ys) + pad))
    # Reader step=1 bitmap must stay bounded in memory / payload size.
    if (nx2 - nx1) * (ny2 - ny1) > 9_000_000:
        return x1, y1, x2, y2
    return nx1, ny1, nx2, ny2


_LIVE_GHOSTS_CACHE = {}


_LIVE_AMMO_CACHE = {}
_LIVE_BUILDS_CACHE = {}


def _live_ammo_and_builds():
    now = time.time()
    c = _LIVE_AMMO_CACHE.get("v")
    if c is not None and (now - c[0]) < 5.0:
        return c[1], c[2]
    d = _reader_get("/all_entities?surface=0", timeout=30)
    if not d or not d.get("ok"):
        return [], {}
    turrets = []; counts = {}
    for rec in d.get("entities") or []:
        try:
            cls = rec[1]; nm = rec[2]
            if cls not in _NON_BUILDING_CLASSES:
                counts[nm] = counts.get(nm, 0) + 1
            if cls in ("AmmoTurret", "Turret"):
                turrets.append((rec[0], nm, rec[3], rec[4]))
        except Exception:
            pass
    ammo = []
    for i in range(0, len(turrets), 200):
        chunk = turrets[i:i + 200]
        inv = _reader_get("/batch?what=inventory&units=" + ",".join(str(t[0]) for t in chunk), timeout=30)
        if not inv or not inv.get("ok"):
            continue
        by_u = {t[0]: t for t in chunk}
        for res in inv.get("results") or []:
            if not res or not res.get("ok"):
                continue
            t = by_u.get(res.get("unit"))
            if not t:
                continue
            sl = (res.get("slots") or {}).get("inventory") or []
            items = []
            for it in sl[2] if isinstance(sl, list) and len(sl) > 2 else []:
                try:
                    items.append([it[1], it[2]])
                except Exception:
                    pass
            if items:
                ammo.append([t[1], t[2], t[3], items])
    builds = {"built": counts, "mined": {}}
    _LIVE_AMMO_CACHE["v"] = (now, ammo, builds)
    return ammo, builds


def _live_ghosts():
    now = time.time()
    c = _LIVE_GHOSTS_CACHE.get("v")
    if c is not None and (now - c[0]) < 5.0:
        return c[1]
    out = []
    try:
        for cls in ("Ghost", "EntityGhost"):
            d = _reader_get("/entities?class=%s&limit=5000" % cls, timeout=20)
            if d and d.get("ok"):
                for e in d.get("entities") or []:
                    try:
                        out.append([e.get("prototype"), e.get("x"), e.get("y")])
                    except Exception:
                        pass
    except Exception:
        pass
    _LIVE_GHOSTS_CACHE["v"] = (now, out)
    return out


DIR_CACHE_FILE = os.path.join(ROOT, "entity_direction_cache.json")
_DIRECTION_CACHE = {}
_DIRECTION_LOADED = False
_DIRECTION_ATTEMPT = {}
_MEM_DIR_CLASSES = {
    "TransportBelt", "UndergroundBelt", "Splitter", "Loader",
}
_DIRECTION_CLASSES = {
    "TransportBelt", "UndergroundBelt", "Splitter", "Loader",
    "Rail", "RailSignalBase", "RailSignal", "RailChainSignal", "TrainStop",
    "Pipe", "PipeToGround", "Pump",
    "Locomotive", "CargoWagon", "FluidWagon", "ArtilleryWagon",
}
_DIRECTION_PROPAGATE_CLASSES = _DIRECTION_CLASSES - _MEM_DIR_CLASSES
_DIR_PREV_UNITS = None
_DIR_PROP_LOCK = threading.RLock()


def _direction_cache_init():
    global _DIRECTION_CACHE, _DIRECTION_LOADED
    if not _DIRECTION_LOADED:
        d = _read_json(DIR_CACHE_FILE, {})
        _DIRECTION_CACHE = d if isinstance(d, dict) else {}
        _DIRECTION_LOADED = True
    return _DIRECTION_CACHE


def _query_directions(entries):
    """One-time targeted RCON lookup for direction-sensitive entities only."""
    cache = _direction_cache_init()
    now = time.time()
    todo = []
    for u, nm, x, y in entries:
        if u in cache:
            continue
        if now - _DIRECTION_ATTEMPT.get(u, 0) < 300:
            continue
        if not nm or not all(c.isalnum() or c in "_-" for c in nm):
            continue
        _DIRECTION_ATTEMPT[u] = now
        todo.append((u, nm, x, y))
    if not todo:
        return cache
    for i in range(0, len(todo), 25):
        chunk = todo[i:i + 25]
        items = ",".join("{%d,%s,%s,%s}" % (int(u), json.dumps(nm), float(x), float(y)) for u, nm, x, y in chunk)
        cmd = ("/sc local a={" + items + "} local o={} for _,t in ipairs(a) do "
               "local es=game.surfaces[1].find_entities_filtered{name=t[2],position={x=t[3],y=t[4]},radius=1.2} "
               "for _,e in ipairs(es or {}) do if e.unit_number==t[1] then o[#o+1]=tostring(t[1])..'|'..tostring(e.direction) break end end end "
               "rcon.print(table.concat(o,';'))")
        try:
            out = _rcon_cmd(cmd, timeout=4.0)
        except Exception:
            continue
        for part in (out or "").strip().split(";"):
            try:
                u, d = part.split("|")
                cache[str(int(u))] = int(float(d))
            except Exception:
                pass
    try:
        _write_json(DIR_CACHE_FILE, cache)
    except Exception:
        pass
    return cache


def _rcon_directions(entries):
    """Query directions for a small explicit set of entities; returns {unit: direction}."""
    out = {}
    for i in range(0, len(entries), 25):
        chunk = entries[i:i + 25]
        items = ",".join("{%d,%s,%s,%s}" % (int(u), json.dumps(nm), float(x), float(y)) for u, nm, x, y in chunk)
        cmd = ("/sc local a={" + items + "} local o={} for _,t in ipairs(a) do "
               "local es=game.surfaces[1].find_entities_filtered{name=t[2],position={x=t[3],y=t[4]},radius=1.2} "
               "for _,e in ipairs(es or {}) do if e.unit_number==t[1] then o[#o+1]=tostring(t[1])..'|'..tostring(e.direction) break end end end "
               "rcon.print(table.concat(o,';'))")
        try:
            raw = _rcon_cmd(cmd, timeout=4.0)
        except Exception:
            continue
        for part in (raw or "").strip().split(";"):
            try:
                u, d = part.split("|")
                out[int(float(u))] = int(float(d))
            except Exception:
                pass
    return out


def _direction_propagate(rows, unit_meta):
    """Detect added/removed entities, probe nearby legacy directions, and ripple only on changes."""
    global _DIR_PREV_UNITS
    try:
        cur = {}
        for u, (cls, nm, x, y) in unit_meta.items():
            if cls in _NON_BUILDING_CLASSES:
                continue
            cur[u] = (cls, nm, float(x), float(y))
        with _DIR_PROP_LOCK:
            prev = _DIR_PREV_UNITS
            _DIR_PREV_UNITS = cur
            if prev is None:
                return
            added = set(cur) - set(prev)
            removed = set(prev) - set(cur)
            changes = []
            for u in added:
                c = cur[u]
                if c[0] not in _NON_BUILDING_CLASSES:
                    changes.append((c[2], c[3]))
            for u in removed:
                c = prev[u]
                if c[0] not in _NON_BUILDING_CLASSES:
                    changes.append((c[2], c[3]))
            if not changes:
                return
            dir_rows = {}
            for row in rows:
                try:
                    u = row[3]
                    meta = unit_meta.get(u)
                    if meta and meta[0] in _DIRECTION_PROPAGATE_CLASSES:
                        dir_rows[u] = row
                except Exception:
                    pass
            if not dir_rows:
                return
            seeds = []
            for u, row in dir_rows.items():
                x, y = float(row[0]), float(row[1])
                for cx, cy in changes:
                    if (x - cx) * (x - cx) + (y - cy) * (y - cy) <= 64.0:
                        seeds.append(u); break
            if not seeds:
                return
            cache = _direction_cache_init()
            visited = set()
            frontier = set(seeds)
            changed_any = False
            for wave in range(4):
                batch = [u for u in frontier if u not in visited and u in dir_rows]
                if not batch:
                    break
                visited.update(batch)
                entries = [(u, dir_rows[u][4], dir_rows[u][0], dir_rows[u][1]) for u in batch]
                got = _rcon_directions(entries)
                changed = []
                for u, d in got.items():
                    row = dir_rows.get(u)
                    if not row:
                        continue
                    try:
                        old = int(row[6] or 0)
                    except Exception:
                        old = 0
                    cache[str(u)] = d
                    if old != d:
                        row[6] = d
                        changed.append(u)
                        changed_any = True
                if not changed:
                    break
                nxt = set()
                for u in changed:
                    row = dir_rows[u]
                    x, y = float(row[0]), float(row[1])
                    for u2, r2 in dir_rows.items():
                        if u2 in visited:
                            continue
                        if abs(float(r2[0]) - x) <= 4.0 and abs(float(r2[1]) - y) <= 4.0:
                            nxt.add(u2)
                frontier = nxt
            if changed_any:
                try:
                    _write_json(DIR_CACHE_FILE, cache)
                except Exception:
                    pass
    except Exception:
        pass


def _live_cliffs(static):
    now = time.time()
    c = _LIVE_CLIFFS_CACHE.get("v")
    if c is not None and (now - c[0]) < 5.0:
        return c[1]
    old_cliffs = ((static.get("terrain") or {}).get("cliffs") or [])
    d = _reader_get("/entities?class=Cliff&limit=5000", timeout=30)
    if not d or not d.get("ok") or d.get("entities") is None:
        return old_cliffs
    live_pts = []
    for e in d.get("entities") or []:
        try:
            live_pts.append((float(e.get("x") or 0), float(e.get("y") or 0)))
        except Exception:
            pass
    if not live_pts:
        res = []
    else:
        def near(px, py, pts, limit):
            lim2 = limit * limit
            for qx, qy in pts:
                dx = px - qx; dy = py - qy
                if dx * dx + dy * dy <= lim2:
                    return True
            return False
        kept = []
        for cl in old_cliffs:
            try:
                if near(float(cl[0]), float(cl[1]), live_pts, 2.5):
                    kept.append(cl)
            except Exception:
                pass
        # Kept old cells are still near live cliffs; add live cliffs not covered by kept cells.
        kept_pts = [(float(cl[0]), float(cl[1])) for cl in kept]
        res = kept
        for x, y in live_pts:
            if not near(x, y, kept_pts, 2.5):
                res.append([x, y, ""])
    _LIVE_CLIFFS_CACHE["v"] = (now, res)
    return res


def _live_ores_full():
    now = time.time()
    c = _LIVE_ORES_FULL_CACHE.get("v")
    if c is not None and (now - c[0]) < 5.0:
        return c[1]
    d = _reader_get("/ores?surface=0", timeout=40)
    arr = (d.get("ores") if d and d.get("ok") else []) or []
    _LIVE_ORES_FULL_CACHE["v"] = (now, arr)
    return arr


def _live_ores_totals():
    now = time.time()
    c = _LIVE_ORES_CACHE.get("v")
    if c is not None and (now - c[0]) < 5.0:
        return c[1]
    d = _reader_get("/ores?surface=0&totals=1", timeout=40)
    ores = {}
    ore_stats = {}
    oil = {}
    if d and d.get("ok") and isinstance(d.get("ores"), dict):
        for k, v in d.get("ores").items():
            if k != "crude-oil":
                ores[k] = v
        if isinstance(d.get("ore_stats"), dict):
            ore_stats = d.get("ore_stats")
        if isinstance(d.get("oil"), dict):
            oil = d.get("oil")
        for k, v in ores.items():
            if k not in ore_stats:
                ore_stats[k] = {'tiles': 0, 'total': v}
    _LIVE_ORES_CACHE["v"] = (now, {"ores": ores, "ore_stats": ore_stats, "oil": oil})
    return _LIVE_ORES_CACHE["v"][1]


def _live_totals():
    now = time.time()
    c = _LIVE_TOTALS_CACHE.get("v")
    if c is not None and (now - c[0]) < 5.0:
        return c[1]
    t = _reader_get("/totals?limit=2000", timeout=30)
    _LIVE_TOTALS_CACHE["v"] = (now, t)
    return t


_LIVE_CAP_CACHE = {}


_LIVE_POWER_CACHE = {}


_THEORY_CACHE = {}
_RECIPE_META = {"mtime": -1, "data": {}}


def _recipe_meta():
    path = os.environ.get("FACTORIO_RECIPES_FILE", os.path.join(ROOT, "recipes.json"))
    try:
        mt = os.path.getmtime(path)
    except Exception:
        return {}
    if _RECIPE_META.get("mtime") != mt:
        d = _read_json(path, {})
        if not isinstance(d, dict):
            d = {}
        _RECIPE_META["mtime"] = mt
        _RECIPE_META["data"] = d
    return _RECIPE_META["data"]


def _live_theory():
    now = time.time()
    c = _THEORY_CACHE.get("v")
    if c is not None and (now - c[0]) < 10.0:
        return c[1]
    recipes = _recipe_meta()
    ents = _reader_get("/all_entities?surface=0", timeout=30)
    if not recipes or not ents or not ents.get("ok"):
        return {}
    units = []
    for rec in ents.get("entities") or []:
        try:
            if rec[1] in ("AssemblingMachine", "Furnace"):
                units.append(rec[0])
        except Exception:
            pass
    out = {}; inn = {}
    for i in range(0, len(units), 220):
        st = _reader_get("/batch?what=status&units=" + ",".join(str(u) for u in units[i:i + 220]), timeout=30)
        if not st or not st.get("ok"):
            continue
        for r in st.get("results") or []:
            if not r or not r.get("ok"):
                continue
            det = r.get("details")
            if not isinstance(det, dict):
                continue
            rname = det.get("recipe")
            try:
                spd = float(det.get("speed") or 0.0)
            except Exception:
                spd = 0.0
            if not rname or spd <= 0:
                continue
            meta = recipes.get(rname)
            if not isinstance(meta, dict):
                continue
            try:
                energy = float(meta.get("e") or 0)
            except Exception:
                energy = 0
            if energy <= 0:
                continue
            per_min = (60.0 / energy) * spd
            for key, target in (("p", out), ("i", inn)):
                items = meta.get(key)
                if isinstance(items, dict):
                    seq = items.items()
                elif isinstance(items, list):
                    seq = items
                else:
                    continue
                for it in seq:
                    try:
                        nm, amount = it[0], float(it[1])
                    except Exception:
                        try:
                            nm, amount = it, 0.0
                        except Exception:
                            continue
                    if nm and amount:
                        target[nm] = target.get(nm, 0.0) + amount * per_min
    res = {"out": {k: round(v, 2) for k, v in sorted(out.items(), key=lambda kv: -kv[1])[:60]},
           "in": {k: round(v, 2) for k, v in sorted(inn.items(), key=lambda kv: -kv[1])[:60]}}
    _THEORY_CACHE["v"] = (now, res)
    return res


def _live_power():
    now = time.time()
    c = _LIVE_POWER_CACHE.get("v")
    if c is not None and (now - c[0]) < 5.0:
        return c[1]
    d = _reader_get("/power", timeout=30)
    res = d if isinstance(d, dict) else {}
    _LIVE_POWER_CACHE["v"] = (now, res)
    return res


def _live_capacity(static, rows=None):
    now = time.time()
    c = _LIVE_CAP_CACHE.get("v")
    if c is not None and (now - c[0]) < 5.0 and rows is None:
        return c[1]
    old_rows = static.get("ents") or []
    old_count = {}
    for r in old_rows:
        try:
            if len(r) > 4 and r[4]:
                old_count[r[4]] = old_count.get(r[4], 0) + 1
        except Exception:
            pass
    cap_by_old = (static.get("cap") or {}).get("by") or {}
    per_unit = {}
    for nm, w in cap_by_old.items():
        cnt = old_count.get(nm, 0)
        if cnt > 0:
            per_unit[nm] = float(w) / cnt
    live_count = {}
    if rows is not None:
        for row in rows:
            try:
                if len(row) > 4 and row[4]:
                    live_count[row[4]] = live_count.get(row[4], 0) + 1
            except Exception:
                pass
    else:
        d = _reader_get("/all_entities?surface=0", timeout=30)
        if d and d.get("ok"):
            for rec in d.get("entities") or []:
                try:
                    nm = rec[2]
                    live_count[nm] = live_count.get(nm, 0) + 1
                except Exception:
                    pass
    cap_by = {}
    for nm, pu in per_unit.items():
        n = live_count.get(nm, 0)
        if n:
            cap_by[nm] = pu * n
    res = {"total": max(1.0, sum(cap_by.values())), "by": cap_by}
    if rows is None:
        _LIVE_CAP_CACHE["v"] = (now, res)
    return res


def _live_machine_stats(static):
    now = time.time()
    cached = _LIVE_MACHINE_CACHE.get("v")
    if cached is not None and (now - cached[0]) < 5.0:
        return cached[1], cached[2]
    ents = _reader_get("/all_entities?surface=0")
    if not ents or not ents.get("ok"):
        return {}, {}
    proto_kind = {}
    for row in (static.get("ents") or []):
        try:
            if len(row) > 4 and row[4] and row[2] is not None:
                proto_kind.setdefault(row[4], row[2])
        except Exception:
            pass
    target_kinds = {2, 3, 4, 9, 10, 11, 12, 13}
    targets = []
    for rec in ents.get("entities") or []:
        try:
            unit, cls, name = rec[0], rec[1], rec[2]
        except Exception:
            continue
        k = proto_kind.get(name, _FALLBACK_KIND.get(cls, 30))
        if k not in target_kinds:
            continue
        if cls not in ("MiningDrill", "AssemblingMachine", "Furnace", "Boiler", "Generator", "SolarPanel", "Lab"):
            continue
        targets.append((unit, name, k))
    machines = {}
    stops = {}
    for i in range(0, len(targets), 350):
        chunk = targets[i:i + 350]
        batch = _reader_get("/batch?what=status&units=" + ",".join(str(x[0]) for x in chunk), timeout=30)
        if not batch or not batch.get("ok"):
            continue
        by_unit = {r.get("unit"): r for r in batch.get("results") or [] if r.get("ok")}
        for unit, name, k in chunk:
            r = by_unit.get(unit)
            if not r or r.get("status") is None:
                continue
            st = _STATUS_NUM.get(int(r.get("status")), str(r.get("status")))
            if k in (2, 3, 4, 10, 11, 12, 13):
                m = machines.setdefault(name, {"n": 0, "run": 0, "stop": 0})
                m["n"] += 1
                if st == "working":
                    m["run"] += 1
                else:
                    m["stop"] += 1
            if st not in ("working", "normal"):
                stops[st] = stops.get(st, 0) + 1
    _LIVE_MACHINE_CACHE["v"] = (now, machines, stops)
    return machines, stops


def _live_research_overlay(old_research):
    r = dict(old_research or {})
    live = _reader_get("/research", timeout=20)
    if live and live.get("ok"):
        r["current"] = live.get("current_research")
        r["progress"] = round(float(live.get("progress_fraction") or 0.0), 6)
        names = [q.get("name") for q in (live.get("queue") or []) if q.get("name")]
        r["queue"] = names
        r["queue_len"] = len(names)
        units = live.get("research_units") or 0
        raw = live.get("progress_raw") or 0
        if units:
            r["count"] = max(0, int(round(units - raw)))
        r["research_units"] = units
        r["progress_raw"] = raw
        if live.get("researched") is not None:
            r["researched"] = live.get("researched")
        if live.get("total") is not None:
            r["total"] = live.get("total")
        if isinstance(live.get("researched_names"), list):
            r["names"] = live.get("researched_names")
        r["source"] = "reader"
    try:
        labs = _reader_get("/entities?class=Lab&limit=5000")
        if labs and labs.get("ok"):
            r["labs"] = labs.get("count", r.get("labs", 0))
    except Exception:
        pass
    return r


def _live_players_overlay(old_players):
    live = _reader_get("/players", timeout=20)
    if not (live and live.get("ok")):
        return old_players or []
    out = []
    for p in live.get("players") or []:
        pos = p.get("position") or [0, 0]
        out.append({"name": p.get("name"), "x": pos[0], "y": pos[1],
                    "online": bool(p.get("online")), "admin": False})
    return out

def build_live_payload(surface_i):
    static = _static_surface_cached(surface_i)
    ents = _reader_get("/all_entities?surface=%d" % max(0, surface_i - 1))
    if not ents or not ents.get("ok"):
        return {"ok": False, "error": "reader unavailable", "ents": [], "players": [],
                "terrain": {}, "meta": {"source": "reader", "generated": time.time()}}
    old_rows = static.get("ents") or []
    proto_kind = {}
    proto_tmpl = {}
    old_by_unit = {}
    proto_inv_cap = {}
    kind_dims = {}
    for row in old_rows:
        try:
            if len(row) > 4:
                if row[4] and row[2] is not None:
                    proto_kind.setdefault(row[4], row[2])
                    if row[4] not in proto_tmpl:
                        proto_tmpl[row[4]] = row
                if row[3]:
                    old_by_unit[row[3]] = row
                if len(row) > 7 and isinstance(row[7], (list, tuple)) and len(row[7]) >= 2:
                    try:
                        proto_inv_cap.setdefault(row[4], int(row[7][0]))
                    except Exception:
                        pass
                bb = row[15] if len(row) > 15 else None
                if row[2] is not None and isinstance(bb, (list, tuple)) and len(bb) == 4:
                    w = abs(bb[2] - bb[0]); h = abs(bb[3] - bb[1])
                    if 0 < w <= 20 and 0 < h <= 20:
                        kind_dims.setdefault(row[2], []).append((w, h))
        except Exception:
            pass
    kind_median = {}
    for k, vals in kind_dims.items():
        ws = sorted(v[0] for v in vals); hs = sorted(v[1] for v in vals)
        kind_median[k] = (ws[len(ws)//2], hs[len(hs)//2])
    bbox_cache = _proto_bbox_init(static)
    rows = []
    new_rows = []
    missing_bbox = set()
    unit_meta = {}
    for rec in ents.get("entities") or []:
        try:
            unit, cls, name, x, y, si = rec[0], rec[1], rec[2], rec[3], rec[4], rec[5]
            dir_mem = rec[6] if len(rec) > 6 else None
        except Exception:
            continue
        unit_meta[unit] = (cls, name, float(x), float(y))
        if cls in _SKIP_LIVE_CLASSES:
            continue
        old = old_by_unit.get(unit)
        if old is not None and len(old) > 4 and old[4] == name:
            row = list(old)
            row[0] = x; row[1] = y
            if cls in _MEM_DIR_CLASSES and dir_mem is not None:
                row[6] = int(dir_mem)
            rows.append(row)
        else:
            tmpl = proto_tmpl.get(name)
            k = proto_kind.get(name)
            if k is None:
                k = _FALLBACK_KIND.get(cls, 30)
            bb = None
            ty = cls
            dflt = 0
            rel = bbox_cache.get(name)
            if isinstance(rel, (list, tuple)) and len(rel) == 4:
                bb = [x + rel[0], y + rel[1], x + rel[2], y + rel[3]]
            if tmpl is not None and len(tmpl) > 20:
                ty = tmpl[20] or cls
                dflt = 0
                tbb = tmpl[15]
                if bb is None and isinstance(tbb, (list, tuple)) and len(tbb) == 4:
                    bb = [x + (tbb[0] - tmpl[0]), y + (tbb[1] - tmpl[1]),
                          x + (tbb[2] - tmpl[0]), y + (tbb[3] - tmpl[1])]
            if cls in _MEM_DIR_CLASSES and dir_mem is not None:
                dflt = int(dir_mem)
            if bb is None and k in kind_median:
                w, h = kind_median[k]
                bb = [x - w / 2.0, y - h / 2.0, x + w / 2.0, y + h / 2.0]
            if cls not in _NON_BUILDING_CLASSES and name not in bbox_cache:
                missing_bbox.add(name)
            row = [x, y, k, unit, name, "", dflt, None, None, None, None, None,
                   None, None, None, bb, None, None, None, "player", ty, None]
            rows.append(row)
            new_rows.append((row, name, cls))
    if missing_bbox:
        bbox_cache = _query_missing_bbox(missing_bbox)
        for row, nm, cls in new_rows:
            rel = bbox_cache.get(nm)
            if isinstance(rel, (list, tuple)) and len(rel) == 4:
                row[15] = [row[0] + rel[0], row[1] + rel[1], row[0] + rel[2], row[1] + rel[3]]
    dir_cache = _direction_cache_init()
    dir_entries = []
    for row, nm, cls in new_rows:
        if cls in _DIRECTION_CLASSES and cls not in _MEM_DIR_CLASSES:
            u = row[3]
            if str(u) in dir_cache:
                try:
                    row[6] = int(dir_cache[str(u)])
                except Exception:
                    pass
            else:
                dir_entries.append((u, nm, row[0], row[1]))
    if dir_entries:
        dir_cache = _query_directions(dir_entries)
        for row, nm, cls in new_rows:
            if cls in _DIRECTION_CLASSES and cls not in _MEM_DIR_CLASSES and str(row[3]) in dir_cache:
                try:
                    row[6] = int(dir_cache[str(row[3])])
                except Exception:
                    pass
    # Refresh live container inventories and new machine inventories.
    row_by_unit = {}
    inv_units = []
    new_unit_set = set()
    for row, nm, cls in new_rows:
        try:
            new_unit_set.add(row[3])
        except Exception:
            pass
    for row in rows:
        try:
            u = row[3]; k = row[2]
            row_by_unit[u] = row
            if k == 1 or k in (3, 4) or (u in new_unit_set and k in (2, 13)):
                inv_units.append(u)
        except Exception:
            pass
    inv_units = sorted(set(inv_units))
    for i in range(0, len(inv_units), 250):
        chunk = inv_units[i:i + 250]
        inv = _reader_get("/batch?what=inventory&units=" + ",".join(str(u) for u in chunk), timeout=30)
        if not inv or not inv.get("ok"):
            continue
        for res in inv.get("results") or []:
            if not res or not res.get("ok"):
                continue
            u = res.get("unit"); row = row_by_unit.get(u)
            if not row:
                continue
            cls = res.get("class"); slots = res.get("slots") or {}
            try:
                if cls in ("ContainerEntity", "LogisticContainer"):
                    if "inventory" in slots:
                        sl = slots.get("inventory")
                        cap = proto_inv_cap.get(row[4])
                        oldcap = None
                        try:
                            if isinstance(row[7], (list, tuple)) and row[7]:
                                oldcap = int(row[7][0])
                        except Exception:
                            pass
                        if cap is not None or oldcap is not None:
                            use_cap = max([v for v in (cap, oldcap, sl[0] if sl else 0) if v is not None] or [0])
                            if use_cap and (sl is None or sl[0] < use_cap):
                                sl = [use_cap, sl[1] if sl else 0, sl[2] if sl else []]
                        row[7] = sl
                elif cls in ("AssemblingMachine", "Furnace"):
                    if "input" in slots:
                        row[8] = slots.get("input")
                    if "output" in slots:
                        row[9] = slots.get("output")
                elif cls == "MiningDrill":
                    if "modules" in slots and row[7] is None:
                        row[7] = slots.get("modules")
            except Exception:
                pass
    # Refresh live machine status/recipe on map rows.
    st_rows = []
    for row in rows:
        try:
            k = row[2]
            if k in (1, 2, 3, 4, 9, 10, 11, 13):
                st_rows.append((row[3], row))
        except Exception:
            pass
    for i in range(0, len(st_rows), 350):
        chunk = st_rows[i:i + 350]
        st = _reader_get("/batch?what=status&units=" + ",".join(str(x[0]) for x in chunk), timeout=30)
        if not st or not st.get("ok"):
            continue
        for res in st.get("results") or []:
            if not res or not res.get("ok"):
                continue
            u = res.get("unit"); row = row_by_unit.get(u)
            if not row:
                continue
            try:
                sval = res.get("status")
                if sval is not None:
                    row[5] = _STATUS_NUM.get(int(sval), str(sval))
                det = res.get("details")
                if isinstance(det, dict) and det.get("recipe"):
                    row[11] = det.get("recipe")
            except Exception:
                pass
    # Refresh storage tank fluids on map rows.
    tank_rows = [row for row in rows if row[2] == 14]
    tank_units = [row[3] for row in tank_rows]
    for i in range(0, len(tank_units), 100):
        chunk = tank_units[i:i + 100]
        fl = _reader_get("/batch?what=fluid&units=" + ",".join(str(u) for u in chunk), timeout=30)
        if not fl or not fl.get("ok"):
            continue
        for res in fl.get("results") or []:
            if not res or not res.get("ok"):
                continue
            row = row_by_unit.get(res.get("unit"))
            if not row:
                continue
            try:
                row[14] = [[f.get("name"), f.get("amount")] for f in (res.get("fluids") or [])]
            except Exception:
                pass
    _direction_propagate(rows, unit_meta)
    pdata = _reader_get("/players") or {}
    players = []
    for pl in pdata.get("players") or []:
        pos = pl.get("position") or [0, 0]
        players.append({"name": pl.get("name"), "x": pos[0], "y": pos[1],
                        "online": bool(pl.get("online")), "admin": False})
    # terrain: keep the old coastline/cliffs data, replace water grid with live tile bits
    x1, y1, x2, y2 = _dynamic_terrain_bbox(static, rows, players)
    tkey = (surface_i, round(x1, 2), round(y1, 2), round(x2, 2), round(y2, 2))
    now = time.time()
    tc = _LIVE_TERRAIN_CACHE.get(tkey)
    if tc is None or (now - tc[0]) > LIVE_TERRAIN_TTL:
        q = ("/terrain?surface=%d&x1=%.3f&y1=%.3f&x2=%.3f&y2=%.3f&step=1" %
             (max(0, surface_i - 1), x1, y1, x2, y2))
        live_t = _reader_get(q, timeout=40)
        tc = (now, live_t)
        _LIVE_TERRAIN_CACHE[tkey] = tc
    live_t = tc[1] or {}
    terrain = dict(live_t)
    try:
        terrain["cliffs"] = _live_cliffs(static)
    except Exception:
        terrain["cliffs"] = (static.get("terrain") or {}).get("cliffs") or []
    terrain["meta"] = {"step": live_t.get("step", 1), "bx1": live_t.get("x1", x1),
                       "by1": live_t.get("y1", y1), "bx2": live_t.get("x2", x2),
                       "by2": live_t.get("y2", y2)}
    pw = _live_power() or {}
    ret = {"ok": True, "ents": rows, "players": players, "terrain": terrain,
           "ores": _live_ores_full(), "cap": _live_capacity(static, rows),
           "meta": {"source": "reader", "generated": now, "surface": static.get("meta", {}).get("surface")}}
    if pw.get("ok") and isinstance(pw.get("actual"), dict):
        ret["actual"] = pw.get("actual")
    return ret


def load_current():
    try:
        with open(CURRENT, encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return {}


def load_manifest():
    d = _read_json(os.path.join(ROOT, "surfaces.json"), {})
    lst = d.get("surfaces") if isinstance(d, dict) else None
    if isinstance(lst, list) and lst:
        return lst
    return [{"i": 1, "n": "nauvis", "planet": "nauvis", "platform": False}]


def load_surface(i):
    p = os.path.join(ROOT, "surfaces", "%d.json" % i)
    try:
        with open(p, encoding="utf-8") as f:
            d = json.load(f)
    except Exception:
        d = load_current()
    try:
        lst = load_manifest()
        d["surface_list"] = [{"i": x.get("i"), "n": x.get("n"),
                              "planet": x.get("planet"), "platform": x.get("platform")} for x in lst]
        d["surface_current"] = i
    except Exception:
        pass
    return d


def _read_json(path, default=None):
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return default if default is not None else {}


def _write_json(path, data):
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False)
    os.replace(tmp, path)


def get_password():
    d = _read_json(PASSWORD_FILE, {})
    return d.get("password") or DEFAULT_PASSWORD


def set_password(pw):
    _write_json(PASSWORD_FILE, {"password": pw, "updated": int(time.time())})


class Handler(BaseHTTPRequestHandler):
    server_version = "FactorioModViewer/2.0"

    def log_message(self, fmt, *args):
        pass

    # ---------- helpers ----------
    def _send(self, code, body, ctype="application/json; charset=utf-8"):
        if isinstance(body, str):
            body = body.encode("utf-8")
        gz = ("gzip" in (self.headers.get("Accept-Encoding") or "").lower()) and len(body) > 1024
        if gz:
            import gzip as _gz
            body = _gz.compress(body, 5)
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        if gz:
            self.send_header("Content-Encoding", "gzip")
            self.send_header("Vary", "Accept-Encoding")
        self.end_headers()
        self.wfile.write(body)

    def _cookie(self, name):
        raw = self.headers.get("Cookie") or ""
        for part in raw.split(";"):
            k, _, v = part.strip().partition("=")
            if k == name:
                return v
        return ""

    def authed(self):
        tok = self._cookie("ftok")
        exp = SESSIONS.get(tok)
        if not exp:
            return False
        if exp < time.time():
            SESSIONS.pop(tok, None)
            return False
        return True

    def surface_arg(self):
        q = parse_qs(urlparse(self.path).query)
        try:
            return int(q.get("surface", ["1"])[0])
        except Exception:
            return 1

    def _body(self):
        try:
            n = int(self.headers.get("Content-Length") or 0)
            if n <= 0:
                return {}
            return json.loads(self.rfile.read(n).decode("utf-8"))
        except Exception:
            return {}

    # ---------- GET ----------
    def do_GET(self):
        p = urlparse(self.path).path

        if p.startswith("/icon/"):
            parts = p[len("/icon/"):].split("/")
            if len(parts) == 2 and parts[0] in ("item", "fluid", "technology", "entity"):
                fn = parts[1]
                if fn.endswith(".png") and fn[:-4] and all(c.isalnum() or c in "_-." for c in fn[:-4]):
                    fp = os.path.join(ROOT, "icons", parts[0], fn)
                    if os.path.exists(fp):
                        try:
                            with open(fp, "rb") as fh:
                                data = fh.read()
                            self.send_response(200)
                            self.send_header("Content-Type", "image/png")
                            self.send_header("Content-Length", str(len(data)))
                            self.send_header("Cache-Control", "public, max-age=86400")
                            self.end_headers()
                            self.wfile.write(data)
                            return
                        except Exception:
                            pass
            return self._send(404, '{"error":"icon not found"}')

        if p == "/":
            try:
                tpl = open(TEMPLATE, encoding="utf-8").read()
            except Exception as e:
                return self._send(500, "template missing: %s" % e, "text/plain")
            data = load_surface(self.surface_arg())
            if not data:
                return self._send(503, "no data yet", "text/plain")
            html = tpl.replace("__DATA__", json.dumps(data, ensure_ascii=False))
            return self._send(200, html, "text/html; charset=utf-8")

        if p in ("/stats", "/research"):
            fn = os.path.join(TEMPLATES_DIR, "stats.html") if p == "/stats" else os.path.join(TEMPLATES_DIR, "research.html")
            try:
                with open(fn, encoding="utf-8") as f:
                    return self._send(200, f.read(), "text/html; charset=utf-8")
            except Exception as e:
                return self._send(404, "page missing: %s" % e, "text/plain")

        if p == "/api/state":
            return self._send(200, json.dumps(load_surface(self.surface_arg()), ensure_ascii=False))

        if p == "/api/live":
            try:
                payload = build_live_payload(self.surface_arg())
            except Exception as e:
                payload = {"ok": False, "error": str(e), "ents": [], "players": [],
                           "terrain": {}, "meta": {"source": "reader", "generated": time.time()}}
            return self._send(200, json.dumps(payload, ensure_ascii=False))

        if p == "/api/belts":
            qs = parse_qs(urlparse(self.path).query)
            raw = qs.get("units", [""])[0]
            units = []
            for part in raw.replace(" ", ",").split(","):
                if part.strip().isdigit():
                    units.append(int(part.strip()))
            units = units[:1200]
            out = {}
            for i in range(0, len(units), 150):
                chunk = units[i:i + 150]
                d = _reader_get("/batch?what=belt&units=" + ",".join(str(u) for u in chunk), timeout=20)
                if not d or not d.get("ok"):
                    continue
                for r in d.get("results") or []:
                    if not r or not r.get("ok"):
                        continue
                    agg = {}
                    for lane in r.get("lanes") or []:
                        ln = int(lane.get("lane") or 1)
                        for it in lane.get("items") or []:
                            nm = it.get("name")
                            if not nm:
                                continue
                            try:
                                cnt = int(round(float(it.get("count") or 1)))
                            except Exception:
                                cnt = 1
                            agg[(ln, nm)] = agg.get((ln, nm), 0) + cnt
                    out[str(r.get("unit"))] = [[ln, nm, cnt] for (ln, nm), cnt in agg.items()]
            return self._send(200, json.dumps({"ok": True, "belts": out}, ensure_ascii=False))

        if p == "/api/detail":
            d = load_surface(self.surface_arg())
            slim = {
                "stats": d.get("stats") or {},
                "research": d.get("research") or {},
                "actual": d.get("actual") or {},
                "cap": d.get("cap") or {},
                "flow": d.get("flow") or {},
                "zh": d.get("zh") or {},
                "machines": d.get("machines") or {},
                "stop_reasons": d.get("stop_reasons") or {},
                "theory": d.get("theory") or {},
                "events": d.get("events") or [],
                "meta": d.get("meta") or {},
                "players": d.get("players") or [],
                "generated": (d.get("meta") or {}).get("generated"),
            }
            try:
                slim["research"] = _live_research_overlay(slim.get("research"))
                slim["players"] = _live_players_overlay(slim.get("players"))
                lmach, lstops = _live_machine_stats(d)
                if lmach:
                    slim["machines"] = lmach
                if lstops:
                    slim["stop_reasons"] = lstops
                tot = _live_totals()
                if tot and tot.get("ok") and isinstance(tot.get("inv_all"), dict):
                    st = dict(slim.get("stats") or {})
                    inv_all = tot.get("inv_all") or {}
                    st["inv_all"] = inv_all
                    st["inv"] = dict(list(inv_all.items())[:16])
                    st["tanks"] = tot.get("tanks") or []
                    st["tank_stock"] = tot.get("tank_stock") or {}
                    st["inventory_source"] = "reader"
                    slim["stats"] = st
                lores = _live_ores_totals()
                if lores and lores.get("ores"):
                    st = dict(slim.get("stats") or {})
                    st["ores"] = lores.get("ore_stats") or {}
                    st["oil"] = lores.get("oil") or st.get("oil")
                    st["ghosts"] = _live_ghosts()
                    try:
                        amm, builds = _live_ammo_and_builds()
                        st["ammo"] = amm
                        oldb = st.get("builds") or {}
                        allowed = set((oldb.get("built") or {}).keys()) | set((oldb.get("mined") or {}).keys())
                        if allowed:
                            builds["built"] = {k: v for k, v in (builds.get("built") or {}).items() if k in allowed}
                        builds["mined"] = oldb.get("mined") or {}
                        st["builds"] = builds
                    except Exception:
                        pass
                    st["ores_source"] = "reader"
                    slim["stats"] = st
                try:
                    slim["cap"] = _live_capacity(d)
                except Exception:
                    pass
                try:
                    pw = _live_power()
                    if pw and pw.get("ok") and isinstance(pw.get("actual"), dict):
                        slim["actual"] = pw.get("actual")
                        slim["power_live"] = {k: pw.get(k) for k in ("networks", "poles", "demand", "maximum_production", "maximum_consumption")}
                except Exception:
                    pass
                try:
                    th = _live_theory()
                    if th and (th.get("out") or th.get("in")):
                        slim["theory"] = th
                except Exception:
                    pass
                try:
                    rr = _load_rcon_rates()
                    if rr:
                        if rr.get("flow"):
                            fl = dict(slim.get("flow") or {})
                            fl.update(rr["flow"])
                            slim["flow"] = fl
                        if rr.get("power"):
                            pw = dict(slim.get("power") or {})
                            pw.update(rr["power"])
                            slim["power"] = pw
                        st2 = dict(slim.get("stats") or {})
                        if rr.get("evo") is not None:
                            st2["evo"] = rr.get("evo")
                        if rr.get("pollution"):
                            st2["pollution"] = rr.get("pollution")
                        slim["stats"] = st2
                except Exception:
                    pass
                slim["generated"] = time.time()
                slim["meta"] = dict(slim.get("meta") or {}, source="reader")
            except Exception:
                pass
            return self._send(200, json.dumps(slim, ensure_ascii=False))

        if p == "/api/techs":
            try:
                with open(os.environ.get("FACTORIO_TECHS_FILE", os.path.join(ROOT, "techs.json")), encoding="utf-8") as f:
                    techs = json.load(f)
            except Exception:
                return self._send(200, "{}")
            try:
                names = None
                live_r = _reader_get("/research", timeout=20)
                if live_r and live_r.get("ok") and isinstance(live_r.get("researched_names"), list):
                    names = live_r.get("researched_names")
                if names is None:
                    names = _read_json(os.path.join(ROOT, "researched.json"), [])
                if isinstance(names, list):
                    rset = set(names)
                    for _k, _t in (techs or {}).items():
                        if isinstance(_t, dict):
                            _t["r"] = 1 if _k in rset else 0
            except Exception:
                pass
            return self._send(200, json.dumps(techs, ensure_ascii=False))

        if p == "/api/research_state":
            d = load_surface(self.surface_arg())
            names = _read_json(os.path.join(ROOT, "researched.json"), [])
            if not isinstance(names, list):
                names = []
            research = _live_research_overlay(d.get("research") or {})
            if isinstance(research.get("names"), list):
                names = research.get("names") or []
            elif not names and isinstance(research.get("names"), list):
                names = research.get("names") or []
            out = {
                "generated": time.time(),
                "research": research,
                "names": names,
            }
            return self._send(200, json.dumps(out, ensure_ascii=False))

        if p == "/api/research":
            _wq = _read_json(os.path.join(ROOT, "research_queue.json"), [])
            if not isinstance(_wq, list):
                _wq = []
            return self._send(200, json.dumps({"queue": _wq}, ensure_ascii=False))

        if p == "/api/history":
            q = parse_qs(urlparse(self.path).query)
            try:
                limit = max(10, min(20000, int(q.get("limit", ["2000"])[0])))
            except Exception:
                limit = 2000
            f = os.path.join(ROOT, "history.jsonl")
            cutoff = _history_cutover()
            rows = []
            for path in (f, LIVE_HISTORY):
                if not os.path.exists(path):
                    continue
                with open(path, encoding="utf-8") as fh:
                    for line in fh:
                        line = line.strip()
                        if not line:
                            continue
                        try:
                            obj = json.loads(line)
                        except Exception:
                            continue
                        if path == f:
                            try:
                                if float(obj.get("t") or 0) > cutoff:
                                    continue
                            except Exception:
                                continue
                        rows.append(obj)
            rows.sort(key=lambda o: float(o.get("t") or 0))
            rows = rows[-limit:]
            return self._send(200, json.dumps(rows, ensure_ascii=False))

        if p == "/api/session":
            return self._send(200, json.dumps({"authed": self.authed()}))

        if p == "/api/rules":
            _rl = _read_json(os.path.join(ROOT, "rules.json"), [])
            if isinstance(_rl, dict):
                _rl = _rl.get("rules") or []
            if not isinstance(_rl, list):
                _rl = []
            return self._send(200, json.dumps(_rl, ensure_ascii=False))

        if p == "/api/notify":
            base = {"research_done": True, "research_stall": True, "alerts": True, "game_print": True}
            base.update(_read_json(os.path.join(ROOT, "notify_config.json"), {}))
            return self._send(200, json.dumps(base, ensure_ascii=False))

        if p == "/api/research_config":
            out = {}
            for k in ("auto_next", "stall_config"):
                out[k] = _read_json(os.path.join(ROOT, k + ".json"), {})
            return self._send(200, json.dumps(out, ensure_ascii=False))

        return self._send(404, '{"error":"not found"}')

    # ---------- POST ----------
    def do_POST(self):
        p = urlparse(self.path).path
        body = self._body()

        if p == "/login":
            pw = body.get("pwd")
            if pw is None:
                pw = body.get("password")
            pw = str(pw or "")
            if pw != get_password():
                time.sleep(0.4)
                return self._send(403, json.dumps({"ok": False, "error": "密码错误"}, ensure_ascii=False))
            tok = secrets.token_hex(16)
            SESSIONS[tok] = time.time() + 86400 * 7
            resp = json.dumps({"ok": True, "token": tok})
            self.send_response(200)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Set-Cookie", "ftok=%s; Path=/; Max-Age=%d; SameSite=Lax" % (tok, 86400 * 7))
            self.send_header("Content-Length", str(len(resp.encode())))
            self.end_headers()
            self.wfile.write(resp.encode())
            return

        if p == "/api/password":
            if not self.authed():
                return self._send(401, json.dumps({"ok": False, "error": "需要登录"}))
            new = str(body.get("pwd") or body.get("new_password") or body.get("password") or "").strip()
            if len(new) < 6:
                return self._send(400, json.dumps({"ok": False, "error": "密码至少 6 位"}))
            set_password(new)
            return self._send(200, json.dumps({"ok": True}))

        if p == "/api/logout":
            tok = self._cookie("ftok")
            SESSIONS.pop(tok, None)
            return self._send(200, json.dumps({"ok": True}))

        if p == "/api/password/change":
            if not self.authed():
                return self._send(401, json.dumps({"ok": False, "error": "需要登录"}))
            new = str(body.get("new_password") or "").strip()
            if len(new) < 4:
                return self._send(200, json.dumps({"ok": False, "error": "密码太短"}))
            set_password(new)
            return self._send(200, json.dumps({"ok": True}))

        if p == "/api/rules":
            if not self.authed():
                return self._send(401, json.dumps({"ok": False, "error": "需要登录"}))
            _rl = body.get("rules") if isinstance(body, dict) and "rules" in body else body
            _write_json(os.path.join(ROOT, "rules.json"), _rl)
            return self._send(200, json.dumps({"ok": True}))

        if p == "/api/notify":
            if not self.authed():
                return self._send(401, json.dumps({"ok": False, "error": "需要登录"}))
            cfg = {}
            for k in ("research_done", "research_stall", "alerts", "game_print"):
                if k in body:
                    cfg[k] = bool(body[k])
            _write_json(os.path.join(ROOT, "notify_config.json"), cfg)
            return self._send(200, json.dumps({"ok": True, "config": cfg}))

        if p == "/api/research_config":
            if not self.authed():
                return self._send(401, json.dumps({"ok": False, "error": "需要登录"}))
            for k in ("auto_next", "stall_config"):
                if k in body and isinstance(body[k], dict):
                    _write_json(os.path.join(ROOT, k + ".json"), body[k])
            return self._send(200, json.dumps({"ok": True}))

        if p == "/api/research":
            if not self.authed():
                return self._send(401, json.dumps({"ok": False, "error": "需要登录"}))
            action = str(body.get("action") or "")
            qf = os.path.join(ROOT, "research_queue.json")
            wq = _read_json(qf, [])
            if not isinstance(wq, list):
                wq = []
            cf = os.path.join(ROOT, "research_cmds.json")
            cmds = _read_json(cf, [])
            if isinstance(cmds, dict):
                cmds = cmds.get("cmds") or []
            if not isinstance(cmds, list):
                cmds = []
            if action == "add":
                t = str(body.get("tech") or "").strip()[:80]
                if not t:
                    return self._send(400, json.dumps({"ok": False, "error": "tech required"}))
                if t not in wq:
                    wq.append(t)
                _write_json(qf, wq)
                return self._send(200, json.dumps({"ok": True, "queue": wq}))
            if action == "remove":
                t = str(body.get("tech") or "")
                wq = [x for x in wq if x != t]
                _write_json(qf, wq)
                return self._send(200, json.dumps({"ok": True, "queue": wq}))
            if action == "game_remove":
                try:
                    idx = int(body.get("index") or 0)
                except Exception:
                    idx = 0
                if idx >= 1:
                    cmds.append({"op": "remove", "index": idx, "at": int(time.time())})
            elif action == "game_move":
                try:
                    a = int(body.get("from") or 0)
                    b = int(body.get("to") or 0)
                except Exception:
                    a = b = 0
                if a >= 1 and b >= 1 and a != b:
                    cmds.append({"op": "move", "from": a, "to": b, "at": int(time.time())})
            elif action == "clear":
                cmds.append({"op": "clear", "at": int(time.time())})
                wq = []
                _write_json(qf, wq)
            else:
                return self._send(200, json.dumps({"ok": False, "error": "未知操作"}))
            _write_json(cf, cmds)
            return self._send(200, json.dumps({"ok": True, "queue": wq}))

        return self._send(404, '{"error":"not found"}')


def _apply_research_cmds():
    path = os.path.join(ROOT, "research_cmds.json")
    data = _read_json(path, [])
    if isinstance(data, dict):
        cmds = data.get("cmds") or []
    elif isinstance(data, list):
        cmds = data
    else:
        cmds = []
    if not cmds:
        return 0
    applied = 0
    for c in cmds:
        if not isinstance(c, dict):
            continue
        try:
            op = c.get("op")
            if op == "remove":
                i = int(c.get("index") or 0)
                if i >= 1:
                    _rcon_cmd("/sc local f=game.forces[1] local q=f.research_queue local n={} for k,x in ipairs(q) do if k~=%d then n[#n+1]=x.name end end f.research_queue=n rcon.print('ok')" % i)
                    applied += 1
            elif op == "move":
                a = int(c.get("from") or 0); b = int(c.get("to") or 0)
                if a >= 1 and b >= 1 and a != b:
                    _rcon_cmd("/sc local f=game.forces[1] local q=f.research_queue local n={} for k,x in ipairs(q) do n[k]=x.name end if n[%d] and n[%d] then n[%d],n[%d]=n[%d],n[%d] end f.research_queue=n rcon.print('ok')" % (a, b, a, b, b, a))
                    applied += 1
            elif op == "clear":
                _rcon_cmd("/sc game.forces[1].research_queue={} rcon.print('ok')")
                applied += 1
            else:
                action = c.get("action"); tech = c.get("tech")
                if action == "add" and tech:
                    _rcon_cmd("/sc rcon.print(tostring(game.forces[1].add_research('%s')))" % str(tech).replace("'", ""))
                    applied += 1
                elif action == "remove" and tech:
                    _rcon_cmd("/sc local f=game.forces[1] local q=f.research_queue local n={} for k,x in ipairs(q) do if x.name~='%s' then n[#n+1]=x.name end end f.research_queue=n rcon.print('ok')" % str(tech).replace("'", ""))
                    applied += 1
                elif action == "clear":
                    _rcon_cmd("/sc game.forces[1].research_queue={} rcon.print('ok')")
                    applied += 1
        except Exception:
            pass
    if applied:
        try:
            _write_json(path, [])
        except Exception:
            pass
    return applied


def _refill_research_live():
    qf = os.path.join(ROOT, "research_queue.json")
    web = _read_json(qf, [])
    if not isinstance(web, list) or not web:
        return 0
    r = _reader_get("/research", timeout=20)
    if not r or not r.get("ok"):
        return 0
    game_queue = r.get("queue") or []
    slots = max(0, 6 - len(game_queue))
    if slots <= 0:
        return 0
    added = 0
    changed = False
    for tech in list(web[:slots]):
        try:
            out = _rcon_cmd("/sc rcon.print(tostring(game.forces[1].add_research('%s')))" % str(tech).replace("'", ""))
            if "true" in (out or "").lower():
                added += 1
        except Exception:
            break
        try:
            web.remove(tech)
            changed = True
        except Exception:
            pass
    if changed:
        try:
            _write_json(qf, web)
        except Exception:
            pass
    return added


def _research_cmds_thread():
    while True:
        try:
            _apply_research_cmds()
        except Exception:
            pass
        try:
            _refill_research_live()
        except Exception:
            pass
        time.sleep(15)


def _build_watch_payload():
    static = _static_surface_cached(1)
    live = build_live_payload(1)
    payload = dict(static)
    if isinstance(live, dict):
        for k in ("ents", "players", "actual", "cap"):
            if live.get(k) is not None:
                payload[k] = live.get(k)
    payload["research"] = _live_research_overlay(static.get("research"))
    st = dict(static.get("stats") or {})
    tot = _live_totals()
    if tot and tot.get("ok") and isinstance(tot.get("inv_all"), dict):
        inv = tot.get("inv_all") or {}
        st["inv_all"] = inv
        st["inv"] = dict(list(inv.items())[:16])
        st["tanks"] = tot.get("tanks") or []
        st["tank_stock"] = tot.get("tank_stock") or {}
    od = _live_ores_totals() or {}
    if od.get("ore_stats"):
        st["ores"] = od.get("ore_stats")
    if od.get("oil"):
        st["oil"] = od.get("oil")
    rr = _load_rcon_rates() or {}
    if rr.get("flow"):
        fl = dict(static.get("flow") or {})
        fl.update(rr.get("flow") or {})
        payload["flow"] = fl
    else:
        payload["flow"] = static.get("flow") or {}
    if rr.get("power"):
        pw = dict(static.get("power") or {})
        pw.update(rr.get("power") or {})
        payload["power"] = pw
    else:
        payload["power"] = static.get("power") or {}
    if rr.get("evo") is not None:
        st["evo"] = rr.get("evo")
    if rr.get("pollution"):
        st["pollution"] = rr.get("pollution")
    payload["stats"] = st
    try:
        lmach, lstops = _live_machine_stats(static)
        if lmach:
            payload["machines"] = lmach
        if lstops:
            payload["stop_reasons"] = lstops
    except Exception:
        pass
    payload["generated"] = time.time()
    return payload, static.get("zh") or {}


def _watch_thread():
    while True:
        try:
            import factorio_watch
            payload, zh = _build_watch_payload()
            factorio_watch.run_watch(payload, zh)
        except Exception as ex:
            print("[live-watch] failed:", str(ex)[:200], flush=True)
        time.sleep(120)


def main():
    _history_cutover()
    threading.Thread(target=_history_sampler, daemon=True).start()
    threading.Thread(target=_research_cmds_thread, daemon=True).start()
    threading.Thread(target=_watch_thread, daemon=True).start()
    srv = ThreadingHTTPServer(("0.0.0.0", PORT), Handler)
    print("[mod-viewer] listening on %d" % PORT, flush=True)
    srv.serve_forever()


if __name__ == "__main__":
    main()
