#!/usr/bin/env python3
# Prototype external read-only Factorio memory reader for the test instance (port 34199).
# Reads /proc/<pid>/mem only; never writes to game memory and never calls game functions.
import os, re, struct, json, math, time, threading, sys
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse, parse_qs

BINARY_SUFFIX = '/bin/x64/factorio'
TEST_RCON_PORT = os.environ.get('FACTORIO_PORT', '34199')
FNM_PATH = os.environ.get('FNM_PATH', '/tmp/fnm.txt')
LISTEN = (os.environ.get('LISTEN_HOST', '127.0.0.1'), int(os.environ.get('LISTEN_PORT', '34300')))
FACTORIO_INSTANCE = os.environ.get('FACTORIO_INSTANCE', 'test')

RECIPE_LIST_OFF = 0x42b0950
ITEM_LIST_OFF = 0x42b0250
FLUID_LIST_OFF = 0x42b0a30
TECH_LIST_OFF = 0x42b0db0
TILE_LIST_OFF = 0x42b04f0
LUA_FORCE_VTOFF = 0x3ff62c8 + 16
LUA_PLAYER_VTOFF = 0x3ff78d0 + 16
INDEX_TTL = 30.0
GLOBAL_PTR_OFF = 0x42a76c0
SPEED_CONST_OFF = 0x1011958
STATUS_CLASSES = ('AssemblingMachine', 'Furnace', 'Lab', 'MiningDrill', 'ContainerEntity', 'StorageTank', 'TransportBelt', 'Inserter', 'Pipe', 'PipeToGround', 'Pump', 'OffshorePump', 'Boiler', 'Radar', 'SolarPanel', 'Generator', 'Turret', 'ElectricEnergyInterface', 'Splitter', 'Lamp', 'Loader', 'AmmoTurret', 'LogisticContainer', 'Roboport')
INVENTORY_CLASSES = ('AssemblingMachine', 'Furnace', 'Lab', 'MiningDrill', 'ContainerEntity', 'LogisticContainer')
FLUID_CLASSES = ('AssemblingMachine', 'StorageTank', 'Pipe')


def load_vtables():
    vt = {}
    pat = re.compile(r'^([0-9a-f]+) [dD] vtable for (.+)$')
    with open(FNM_PATH, 'r', encoding='utf-8', errors='replace') as f:
        for line in f:
            m = pat.match(line.strip())
            if m:
                vt.setdefault(int(m.group(1), 16), m.group(2))
    return vt


class Reader:
    def __init__(self):
        self.vt = load_vtables()
        self.vt_by_class = {}
        for _rel, _name in self.vt.items():
            self.vt_by_class.setdefault(_name, _rel)
        self.vt_classes = set()
        self.lock = threading.Lock()
        self._heavy_lock = threading.RLock()
        self.pid = None
        self.base = None
        self.fd = None
        self.recipe_arr = None
        self.item_arr = None
        self.tunings = None
        self.refresh()

    # ---------- process / memory ----------
    def find_pid(self):
        for name in os.listdir('/proc'):
            if not name.isdigit():
                continue
            try:
                raw = open(f'/proc/{name}/cmdline', 'rb').read().decode('utf-8', 'replace')
            except Exception:
                continue
            parts = [x for x in raw.split('\0') if x]
            if not parts:
                continue
            exe = parts[0]
            if not exe.endswith(BINARY_SUFFIX):
                continue
            if '--port' not in parts:
                continue
            try:
                idx = parts.index('--port')
                if idx + 1 < len(parts) and parts[idx + 1] == TEST_RCON_PORT:
                    return int(name)
            except Exception:
                pass
        raise RuntimeError('test factorio process not found')

    def refresh(self):
        with self.lock:
            if self.fd is not None:
                try:
                    os.close(self.fd)
                except Exception:
                    pass
            self.pid = self.find_pid()
            base = None
            with open(f'/proc/{self.pid}/maps', 'r') as f:
                for line in f:
                    parts = line.split()
                    if len(parts) >= 6 and parts[-1].endswith(BINARY_SUFFIX) and int(parts[2], 16) == 0:
                        base = int(parts[0].split('-')[0], 16)
                        break
            if base is None:
                raise RuntimeError('PIE base not found')
            self.base = base
            self.fd = os.open(f'/proc/{self.pid}/mem', os.O_RDONLY)
            self.recipe_arr = self.q(base + RECIPE_LIST_OFF)
            self.item_arr = self.q(base + ITEM_LIST_OFF)
            self.fluid_arr = self.q(base + FLUID_LIST_OFF)
            self.tech_arr = self.q(base + TECH_LIST_OFF)
            self._force_cache = None
            self._entity_cache = {}
            self._index = None
            self._index_time = 0.0
            self._index_count = 0
            self._index_map_count = 0
            self._index_classes = {}
            self._index_surface = {}
            self._surface_defs = []
            self._tile_names = {}
            self._tile_list = None
            self._resources = []
            self._row_ranges = []
            self._map_ptr = None
            self._player_cache = None
            gp = self.q(base + GLOBAL_PTR_OFF)
            gm = self.q(gp + 0xe8)
            self.tunings = (self.dbl(gm + 0x1ba0), self.i32(gm + 0x1ba8), self.i32(gm + 0x1bac))
            self.speed_const = self.dbl(base + SPEED_CONST_OFF)
            self.vt_classes = {v for v in self.vt.values()}

    def ensure(self):
        if self.pid is None or not os.path.exists(f'/proc/{self.pid}'):
            self.refresh()
            return
        try:
            self.rd(self.base, 1)
        except Exception:
            self.refresh()

    def rd(self, addr, n):
        return os.pread(self.fd, n, addr)

    def q(self, a):
        return struct.unpack('<Q', self.rd(a, 8))[0]

    def i32(self, a):
        return struct.unpack('<i', self.rd(a, 4))[0]

    def u32(self, a):
        return struct.unpack('<I', self.rd(a, 4))[0]

    def u16(self, a):
        return struct.unpack('<H', self.rd(a, 2))[0]

    def dbl(self, a):
        return struct.unpack('<d', self.rd(a, 8))[0]

    def f32(self, a):
        return struct.unpack('<f', self.rd(a, 4))[0]

    def i64(self, a):
        return struct.unpack('<q', self.rd(a, 8))[0]

    # ---------- registries / helpers ----------
    def item_name(self, i):
        p = self.q(self.item_arr + i * 8)
        np = self.q(p + 8)
        nl = self.q(p + 0x10)
        if nl <= 0 or nl > 128:
            raise ValueError('bad item name')
        return self.rd(np, nl).decode('utf-8', 'replace')

    def fluid_name(self, i):
        p = self.q(self.fluid_arr + i * 8)
        np = self.q(p + 8)
        nl = self.q(p + 0x10)
        if nl <= 0 or nl > 128:
            raise ValueError('bad fluid name')
        return self.rd(np, nl).decode('utf-8', 'replace')

    def tech_name(self, i):
        p = self.q(self.tech_arr + i * 8)
        np = self.q(p + 8)
        nl = self.q(p + 0x10)
        if nl <= 0 or nl > 128:
            raise ValueError('bad tech name')
        return self.rd(np, nl).decode('utf-8', 'replace')

    def recipe_name(self, rid):
        p = self.q(self.recipe_arr + rid * 8)
        np = self.q(p + 8)
        nl = self.q(p + 0x10)
        if nl <= 0 or nl > 128:
            raise ValueError('bad recipe name')
        return self.rd(np, nl).decode('utf-8', 'replace')

    def proto_name(self, proto):
        try:
            np = self.q(proto + 8)
            nl = self.q(proto + 0x10)
            if 0 < nl < 128:
                s = self.rd(np, nl).decode('utf-8', 'replace')
                if s and all(32 <= ord(c) < 127 for c in s):
                    return s
        except Exception:
            pass
        return None

    def class_of(self, addr):
        v = self.q(addr)
        rel = v - self.base
        return self.vt.get(rel) or self.vt.get(rel - 16)

    def inv_items(self, inv):
        size = self.u16(inv + 0x16)
        sp = self.q(inv + 0x8)
        if not sp or size > 4096:
            return {}
        d = self.rd(sp, 24 * size)
        out = {}
        for si in range(size):
            st = d[si * 24:(si + 1) * 24]
            cnt = struct.unpack('<I', st[0:4])[0]
            iid = struct.unpack('<H', st[4:6])[0]
            if cnt and iid:
                out[iid] = out.get(iid, 0) + cnt
        return out

    def inv_slots(self, inv):
        """Slot layout for the map: [total_slots, filled_slots, [[slot_no,name,count],...]]."""
        try:
            size = self.u16(inv + 0x16)
            sp = self.q(inv + 0x8)
            if not sp or size > 4096:
                return [0, 0, []]
            d = self.rd(sp, 24 * size)
            items = []
            filled = 0
            for i in range(size):
                st = d[i * 24:(i + 1) * 24]
                cnt = struct.unpack('<I', st[0:4])[0]
                iid = struct.unpack('<H', st[4:6])[0]
                if cnt and iid:
                    filled += 1
                    try:
                        nm = self.item_name(iid)
                    except Exception:
                        nm = '?'
                    items.append([i + 1, nm, cnt])
            return [size, filled, items]
        except Exception:
            return [0, 0, []]

    def energy_status(self, es):
        if not es:
            return 0, ('noes',)
        cls = self.class_of(es) or ''
        if 'ElectricEnergySource' in cls:
            f20 = self.dbl(es + 0x20)
            f28 = self.dbl(es + 0x28)
            st = 60 if f20 == 0 else 0
            low = f28 > f20 * 1.1
            if low and st < 15:
                st = 14
            return st, ['electric', f20, f28, cls, low]
        if cls == 'Burner':
            rem = self.dbl(es + 0x18)
            if rem == 0:
                return 59, ['burner', rem, cls]
            return 0, ['burner', rem, cls]
        return 0, [cls]

    def inv_free_for(self, inv, iid):
        """Free output capacity (in items) for item id in an inventory."""
        try:
            size = self.u16(inv + 0x16); sp = self.q(inv + 0x8)
            if size == 0:
                return 999999999
            if not sp or size > 4096:
                return 0
            proto = self.q(self.item_arr + iid * 8)
            stack = self.i32(proto + 0x404)
            if stack <= 0:
                stack = 1
            d = self.rd(sp, size * 24)
            free = 0
            for i in range(size):
                b = d[i*24:(i+1)*24]
                cnt = struct.unpack('<I', b[:4])[0]
                sid = struct.unpack('<H', b[4:6])[0]
                if cnt == 0:
                    free += stack
                elif sid == iid:
                    free += max(0, stack - cnt)
            return free
        except Exception:
            return 0

    def fluid_amounts(self, e):
        famts = {}
        mgr = self.q(e + 0x2f0)
        if not mgr:
            return famts
        beg = self.q(mgr)
        end = self.q(mgr + 8)
        if not (0 < end - beg < 0x4000):
            return famts
        for i in range((end - beg) // 0x108):
            fb = beg + i * 0x108
            buf = self.q(fb + 0xa8)
            if buf:
                v18 = self.q(buf + 0x18)
                fid = v18 & 0xffffffff
                fa = self.q(buf + 0x20) / 2 ** 24
            else:
                fid = self.u32(fb + 0x20)
                fa = self.u32(fb + 0x10) / 2 ** 24
            if fid and fa:
                famts[fid] = famts.get(fid, 0.0) + fa
        return famts

    def base_status(self, e, energy_off):
        flags = self.u16(e + 0x6e)
        st = 68 if (flags & 0x4000) else 0
        try:
            if self.rd(e + 0xd0, 1)[0] & 4 and st < 66:
                st = 66
        except Exception:
            pass
        es = self.q(e + energy_off)
        est, info = self.energy_status(es) if es else (0, ['noes'])
        if est > st:
            st = est
        return st, info

    # ---------- status calculators ----------
    def machine_status(self, e):
        base_st, einfo = self.base_status(e, 0x1f0)
        rid = self.u16(e + 0x28c)
        if rid == 0:
            return max(base_st, 19), {'no_recipe': True, 'base': base_st, 'energy': einfo}
        rp = self.q(self.recipe_arr + rid * 8)
        prog = self.dbl(e + 0x248)
        energy = self.dbl(rp + 0x278)
        prot = self.q(e + 0x48)
        qidx = self.rd(e + 0x91, 1)[0]
        base_speed = self.dbl(prot + 0x718)
        qptr = self.q(prot + 0x1410)
        qmult = self.dbl(qptr + qidx * 8) if qptr else 1.0
        b262 = self.i32(e + 0x21c)
        speed = (b262 / self.speed_const + 1.0) * base_speed * qmult
        A, B, C = self.tunings
        ecx = max(B, min(C, int(math.ceil(speed * A / energy)) + 1 if energy else 0))
        out = self.inv_items(e + 0x170)
        famts = self.fluid_amounts(e)
        item_prods = []
        fprods = []
        fover = False
        beg = self.q(rp + 0x218)
        end = self.q(rp + 0x220)
        if 0 < end - beg < 0x100:
            arr = self.rd(beg, end - beg)
            for i in range(0, len(arr), 8):
                pp = struct.unpack('<Q', arr[i:i + 8])[0]
                cls = self.class_of(pp) or ''
                if 'Fluid' in str(cls):
                    continue
                iid = self.u16(pp + 0x28)
                amin = self.u16(pp + 0x38); amax = self.u16(pp + 0x3a)
                amt = float(max(amin, amax)) if (amin or amax) else self.dbl(pp + 0x08)
                item_prods.append((iid, amt))
        fp0 = self.q(rp + 0x248)
        fp1 = self.q(rp + 0x250)
        if 0 < fp1 - fp0 < 0x2000:
            for i in range((fp1 - fp0) // 0x70):
                fp = fp0 + i * 0x70
                fid = self.u16(fp + 0x28)
                fa = self.u32(fp + 0x38) / 2 ** 24
                have = famts.get(fid, 0.0)
                fprods.append((fid, fa, have, ecx * fa))
                if fa and have >= ecx * fa:
                    fover = True
        overload = False
        for iid, amt in item_prods:
            if iid and amt > 0:
                free = self.inv_free_for(e + 0x170, iid)
                if free < amt:
                    overload = True
        if fover:
            cand = 32
        elif overload:
            cand = 32
        elif prog > 0:
            cand = 1
        else:
            inp = self.inv_items(e + 0x148)
            missing = False
            ing = []
            beg = self.q(rp + 0x1d0)
            end = self.q(rp + 0x1d8)
            if 0 < end - beg < 0x100:
                arr = self.rd(beg, end - beg)
                for i in range(0, len(arr), 8):
                    ip = struct.unpack('<Q', arr[i:i + 8])[0]
                    cls = self.class_of(ip) or ''
                    if 'Fluid' in str(cls):
                        continue
                    iid = self.u16(ip + 0x08)
                    amt = self.u32(ip + 0x18)
                    if iid:
                        have = inp.get(iid, 0)
                        ing.append((iid, amt, have))
                        if have < amt:
                            missing = True
            fmissing = False
            fing = []
            fcnt = self.u32(rp + 0x38c)
            if 0 < fcnt < 50:
                fb0 = self.q(rp + 0x200)
                for i in range(fcnt):
                    ip = fb0 + i * 0x40
                    fid = self.u16(ip + 0x08)
                    fa = self.u32(ip + 0x18) / 2 ** 24
                    have = famts.get(fid, 0.0)
                    fing.append((fid, fa, have))
                    if have + 1e-9 < fa:
                        fmissing = True
            cand = 1
            if missing:
                cand = 31
            if fmissing:
                cand = max(cand, 30)
            if missing and fmissing:
                cand = 31
            return max(base_st, cand), {
                'base': base_st, 'energy': einfo, 'recipe_id': rid, 'speed': round(speed, 4),
                'ecx': ecx, 'progress': prog, 'items_missing': missing, 'fluid_missing': fmissing,
                'item_ingredients': ing, 'fluid_ingredients': fing, 'out': out, 'famts': famts,
                'fprods': fprods, 'item_prods': item_prods}
        return max(base_st, cand), {
            'base': base_st, 'energy': einfo, 'recipe_id': rid, 'speed': round(speed, 4),
            'ecx': ecx, 'progress': prog, 'out': out, 'famts': famts, 'fprods': fprods,
            'item_prods': item_prods, 'fluid_products_overload': fover, 'item_overload': overload}

    def lab_status(self, e):
        base_st, einfo = self.base_status(e, 0x1a0)
        state = self.rd(e + 0x104, 1)[0]
        cand = {0: 1, 1: 60, 2: 20, 3: 35}.get(state, 0)
        return max(base_st, cand), {'base': base_st, 'energy': einfo, 'state': state}

    def drill_status(self, e):
        base_st, einfo = self.base_status(e, 0x2e0)
        d0 = self.rd(e + 0xd0, 1)[0]
        m270 = self.rd(e + 0x270, 1)[0] & 1
        if (d0 & 1) and m270:
            cand = 1
        elif not (d0 & 1) and m270 and self.q(e + 0x230) == self.q(e + 0x210) and self.q(e + 0x570) == self.q(e + 0x578):
            cand = 21
        else:
            cand = 38
        return max(base_st, cand), {'base': base_st, 'energy': einfo, 'd0': d0, 'm270': m270, 'candidate': cand}

    def lamp_status(self, e):
        flags = self.u16(e + 0x6e)
        base_st = 68 if (flags & 0x4000) else 0
        st = base_st
        try:
            mode = self.rd(e + 0xcc, 1)[0]
            if mode == 2:
                surf = self.q(e + 0x70)
                if surf:
                    li = self.q(surf + 0x898)
                    A = self.dbl(li + 0x00)
                    E = self.dbl(li + 0x08)
                    C = self.dbl(li + 0x10)
                    F = self.dbl(li + 0x18)
                    B = self.dbl(li + 0x28)
                    D = self.dbl(li + 0x38)
                    if A > B:
                        bright = 0.0
                    elif C > B:
                        bright = min(D, 1.0 - (C - B) / (C - A))
                    elif B <= E:
                        if B <= F:
                            bright = D
                        else:
                            bright = min(D, 1.0 - (B - F) / (E - F))
                    else:
                        bright = 0.0
                    proto = self.q(e + 0x48)
                    low = self.f32(proto + 0xea0)
                    high = self.f32(proto + 0xea4)
                    if bright >= low:
                        norm = 1.0
                    elif bright <= high:
                        norm = 0.0
                    else:
                        norm = (bright - high) / (low - high)
                    thr = self.f32(e + 0xc8)
                    cand = 11 if norm <= thr else 1
                    if cand > st:
                        st = cand
            elif mode == 1:
                if st < 1:
                    st = 1
        except Exception:
            pass
        return st, {'base': base_st, 'mode': self.rd(e + 0xcc, 1)[0]}

    def _burner_full(self, burner):
        try:
            cnt = self.u16(burner + 0x60)
            if cnt == 0:
                return True
            sp = self.q(burner + 0x58)
            if not sp:
                return False
            all_nonempty = True
            for i in range(cnt):
                b = self.rd(sp + i * 24, 24)
                iid = struct.unpack('<H', b[4:6])[0]
                if iid == 0:
                    all_nonempty = False
                    break
            # simplified: full if no free fuel slot; the partial/energy path is rare
            return all_nonempty
        except Exception:
            return False

    def _target_full(self, t):
        try:
            cls = self.class_of(t) or ''
            if cls == 'Boiler':
                b = self.q(t + 0x2e8)
                return self._burner_full(b) if b else False
            if cls == 'ContainerEntity':
                inv = self.q(t + 0xe8)
                if not inv:
                    return False
                return self.u16(inv + 0x14) >= self.u16(inv + 0x24)
            if cls == 'AssemblingMachine':
                f = self.rd(t + 0x28a, 1)[0]
                if not (f & 4):
                    return bool(f & 2)
                return False
            return False
        except Exception:
            return False

    def inserter_status(self, e):
        base_st, einfo = self.base_status(e, 0x1f0)
        st = max(base_st, 1)
        t = self.q(e + 0x1d0)
        s = self.q(e + 0x198)
        d0 = self.rd(e + 0xd0, 1)[0]
        try:
            if t and (self.rd(t + 0x6f, 1)[0] & 0x40):
                return 67, {'disabled': 'target', 'base': base_st}
            if s and (self.rd(s + 0x6f, 1)[0] & 0x40):
                scls = self.class_of(s) or ''
                if scls != 'ItemEntity':
                    return 67, {'disabled': 'source', 'base': base_st}
            held = self.u16(e + 0x154)
            flags = self.u32(e + 0x1c4)
            if d0 & 1:
                # active branch (arm moving / holding item)
                if held:
                    if t:
                        if not (self.rd(t + 0x14, 1)[0] & 0x80):
                            return st, {'base': base_st, 'active': True, 'held': held}
                        if flags & 8:
                            return st, {'base': base_st, 'active': True, 'held': held}
                    if (self.u32(e + 0x248) == self.u32(e + 0x2a8) and
                            self.dbl(e + 0x250) == self.dbl(e + 0x2a0)):
                        if st < 38:
                            st = 38
                    return st, {'base': base_st, 'active': True, 'held': held}
                else:
                    if t and self._target_full(t) and st < 38:
                        st = 38
                    if self.u32(e + 0x248) == self.u32(e + 0x2b8):
                        if abs(self.dbl(e + 0x2b0) - self.dbl(e + 0x250)) < 1e-6 and st < 36:
                            st = 36
                    return st, {'base': base_st, 'active': True, 'held': 0,
                                'target_full': bool(t and self._target_full(t))}
            # idle branch
            if not (d0 & 1) and held != 0:
                cand = 37 if (flags & 4) else 38
                if st < cand:
                    st = cand
            if t:
                if self._target_full(t) and st < 38:
                    st = 38
                if (self.class_of(t) == 'EntityGhost') and st < 55:
                    st = 55
            if t:
                if s or self.q(e + 0x170) == 0:
                    if st < 36:
                        st = 36
            else:
                if self.q(e + 0x1f8) != 0 and st < 56:
                    st = 56
        except Exception:
            pass
        return st, {'base': base_st, 'energy': einfo, 'target_full': bool(t and self._target_full(t))}

    def _pipe_like_status(self, e, off):
        flags = self.u16(e + 0x6e)
        st = 68 if (flags & 0x4000) else 0
        cand = 1
        try:
            ptr = self.q(e + off)
            if ptr:
                b = self.rd(ptr + 0x34, 1)[0]
                if (~b & 3) == 0:
                    cand = 71
        except Exception:
            pass
        return max(st, cand), {'base': st, 'candidate': cand, 'off': hex(off)}

    def pipe_status(self, e):
        return self._pipe_like_status(e, 0x168)

    def pipe_to_ground_status(self, e):
        return self._pipe_like_status(e, 0x160)

    def pump_status(self, e):
        flags = self.u16(e + 0x6e)
        st = 68 if (flags & 0x4000) else 0
        if st < 1:
            st = 1
        return st, {'base': st}

    def boiler_status(self, e):
        base_st, einfo = self.base_status(e, 0x2e8)
        st = base_st
        if st >= 59:
            return st, {'base': base_st, 'energy': einfo}
        ptr = self.q(e + 0x180)
        obj = (ptr + 0x18) if ptr else (e + 0xe0)
        try:
            fid = self.u16(obj)
            if fid == 0:
                cand = 29
            else:
                cand = 1
                proto = self.q(e + 0x48)
                temp = self.f32(obj + 4)
                cold = self.f32(proto + 0x35c4)
                hot = self.f32(proto + 0x35c8)
                if cold > -3.0e38 and temp + 1.0 < cold:
                    cand = 26
                if hot < 3.0e38 and temp + 0.5 > hot:
                    cand = 27
                if self.q(e + 0x1f0) >= self.q(e + 0x1f8):
                    if cand < 32:
                        cand = 32
            if cand > st:
                st = cand
        except Exception:
            pass
        return st, {'base': base_st, 'energy': einfo, 'fluid_id': fid if 'fid' in locals() else None,
                    'output_full': self.q(e + 0x1f0) >= self.q(e + 0x1f8)}

    def belt_status(self, e):
        flags = self.u16(e + 0x6e)
        st = 68 if (flags & 0x4000) else 0
        if st < 1:
            st = 1
        return st, {'base': st}

    def tank_status(self, e):
        flags = self.u16(e + 0x6e)
        st = 68 if (flags & 0x4000) else 0
        ptr = self.q(e + 0x160)
        cand = 1
        if ptr:
            try:
                b = self.rd(ptr + 0x34, 1)[0]
                if (~b & 3) == 0:
                    cand = 71
            except Exception:
                pass
        return max(st, cand), {'base': st, 'candidate': cand}

    def container_status(self, e):
        flags = self.u16(e + 0x6e)
        st = 68 if (flags & 0x4000) else 0
        proto = self.q(e + 0x48)
        try:
            over = self.rd(proto + 0x9f8, 1)[0]
            if over > st:
                st = over
        except Exception:
            pass
        return st, {'base': st, 'prototype': self.proto_name(proto)}

    def _iter_pattern(self, pat, ranges, chunk=64 * 1024 * 1024):
        """Generator over addresses matching pat, reading maps in bounded chunks."""
        for rr in ranges:
            if len(rr) == 3:
                _sz, a, b = rr
            else:
                a, b = rr
            pos = a
            while pos < b:
                n = min(chunk, b - pos)
                try:
                    data = self.rd(pos, min(n + len(pat) - 1, b - pos))
                except Exception:
                    pos += n
                    continue
                st = 0
                while True:
                    i = data.find(pat, st)
                    if i < 0 or i >= n:
                        break
                    yield pos + i
                    st = i + 1
                pos += n

    # ---------- full entity index via Surface chunks ----------
    def _maps_ranges(self):
        rs = []
        with open(f'/proc/{self.pid}/maps') as f:
            for line in f:
                parts = line.split()
                if len(parts) < 2:
                    continue
                a, b = parts[0].split('-')
                a = int(a, 16); b = int(b, 16)
                if 'r' in parts[1]:
                    rs.append((a, b))
        rs.sort()
        return rs

    def _range_of(self, ranges, addr):
        import bisect
        i = bisect.bisect_right(ranges, (addr, 1 << 62)) - 1
        if i >= 0 and ranges[i][0] <= addr < ranges[i][1]:
            return ranges[i]
        return None

    def _needs_index_refresh(self):
        if self._index is None or not self._map_ptr:
            return True
        try:
            if (__import__('time').time() - self._index_time) < 3.0:
                return False
            return self.i32(self._map_ptr + 0x8c) != self._index_map_count
        except Exception:
            return True

    def build_entity_index(self, force=False):
        with self._heavy_lock:
            return self._build_entity_index_locked(force=force)

    def _build_entity_index_locked(self, force=False):
        import time
        now = time.time()
        if (not force) and self._index is not None and not self._needs_index_refresh():
            return self._index
        self.ensure()
        ranges = self._maps_ranges()
        # anchor: a LuaSurface object's +0x18 is the Map pointer
        rel = None
        for r, nm in self.vt.items():
            if nm == 'LuaSurface':
                rel = r
                break
        if rel is None:
            raise RuntimeError('LuaSurface vtable not found')
        pat = struct.pack('<Q', self.base + rel + 16)
        map_ptr = None
        for h in self._iter_pattern(pat, ranges):
            try:
                m = self.q(h + 0x18)
                svec = self.q(m + 0x2a0)
                send = self.q(m + 0x2a8)
                if not (0 < send - svec <= 0x100):
                    continue
                sp = self.q(svec)
                if self.q(sp + 0xd0) != m:
                    continue
                rows = self.q(sp + 0x18)
                if not rows:
                    continue
                map_ptr = m
                break
            except Exception:
                pass
        if not map_ptr:
            raise RuntimeError('Map not found via LuaSurface')
        index = {}
        classes = {}
        svec = self.q(map_ptr + 0x2a0)
        send = self.q(map_ptr + 0x2a8)
        surfaces = []
        if 0 < send - svec <= 0x100:
            for si in range((send - svec) // 8):
                sp = self.q(svec + si * 8)
                if not sp:
                    continue
                try:
                    rows = self.q(sp + 0x18)
                    minx = self.i32(sp + 0x20)
                    maxx = self.i32(sp + 0x24)
                except Exception:
                    continue
                if rows and -4096 <= minx <= maxx <= 4096:
                    surfaces.append({'index': si, 'ptr': sp, 'rows': rows, 'minx': minx, 'maxx': maxx})
        self._surface_defs = surfaces
        chunks = []
        for sdef in surfaces:
            rows = sdef['rows']; minx = sdef['minx']; maxx = sdef['maxx']; si = sdef['index']
            for cx in range(minx, maxx + 1):
                try:
                    rec = self.rd(rows + (cx - minx) * 16, 16)
                    arr, miny, maxy = struct.unpack('<Qii', rec)
                except Exception:
                    continue
                if not arr or miny > maxy or (maxy - miny) > 4096:
                    continue
                for cy in range(miny, maxy + 1):
                    try:
                        chunk = self.q(arr + (cy - miny) * 8)
                    except Exception:
                        continue
                    if chunk:
                        chunks.append((chunk, si))
        self._index_surface = {}
        resources = []
        seen_res = set()
        # walk chunk entity linked lists
        for chunk, si in chunks:
            try:
                d = self.rd(chunk + 0xc20, 0x800)
            except Exception:
                continue
            for j in range(0, 0x800, 8):
                nd = struct.unpack('<Q', d[j:j + 8])[0]
                seen = set()
                while nd and nd not in seen:
                    seen.add(nd)
                    try:
                        nxt = self.q(nd + 8)
                        ent = self.q(nd + 0x20)
                    except Exception:
                        break
                    nd = nxt
                    if not ent:
                        continue
                    try:
                        cls = self.class_of(ent)
                        if not cls:
                            continue
                        nm = self.proto_name(self.q(ent + 0x48))
                        if not nm:
                            continue
                        if cls == 'ResourceEntity' and ent not in seen_res:
                            seen_res.add(ent)
                            try:
                                pos = struct.unpack('<ii', self.rd(ent + 0x50, 8))
                                amt = self.i32(ent + 0x80)
                                resources.append([round(pos[0] / 256.0, 1), round(pos[1] / 256.0, 1),
                                                  nm, amt, si])
                            except Exception:
                                pass
                        unit = self.q(ent + 0xa0)
                        if unit <= 0:
                            continue
                        if unit not in index:
                            index[unit] = (ent, cls, nm)
                            self._index_surface[unit] = si
                            classes[cls] = classes.get(cls, 0) + 1
                    except Exception:
                        pass
        self._index = index
        self._resources = resources
        self._map_ptr = map_ptr
        try:
            map_count = self.i32(map_ptr + 0x8c)
        except Exception:
            pass
        self._index_time = time.time()
        self._index_count = len(index)
        self._index_map_count = map_count
        self._index_classes = classes
        self._row_ranges = ranges
        return index

    # ---------- terrain tiles from Surface chunk tiles ----------
    def tile_proto_name(self, tid):
        if tid in self._tile_names:
            return self._tile_names[tid]
        if self._tile_list is None:
            self._tile_list = self.q(self.base + TILE_LIST_OFF)
        proto = self.q(self._tile_list + tid * 8)
        np = self.q(proto + 8); nl = self.q(proto + 0x10)
        if nl <= 0 or nl > 128:
            raise ValueError('bad tile name')
        name = self.rd(np, nl).decode('utf-8', 'replace')
        self._tile_names[tid] = name
        return name

    def power_info(self):
        self.build_entity_index()
        nets = set()
        poles = 0
        for unit, (e, cls, name) in self._index.items():
            if cls != 'ElectricPole':
                continue
            poles += 1
            try:
                sub = self.q(e + 0x130)
                if not sub:
                    continue
                parent = self.q(sub + 0x38)
                if parent:
                    nets.add(parent)
            except Exception:
                pass
        offs = {
            'accumulator_energy': 0x38, 'accumulator_capacity': 0x40,
            'primary_output': 0x48, 'secondary_output': 0x50, 'tertiary_output': 0x58,
            'solar_output': 0x60, 'primary_demand': 0x68, 'secondary_demand': 0x70,
            'tertiary_demand': 0x78, 'total_transfer': 0x80, 'maximum_production': 0x88,
            'production_satisfaction': 0x90, 'maximum_consumption': 0x98,
            'consumption_satisfaction': 0xa0,
        }
        sums = {k: 0.0 for k in offs}
        for p in nets:
            for k, off in offs.items():
                try:
                    sums[k] += self.dbl(p + off)
                except Exception:
                    pass
        transfer = max(0.0, sums['total_transfer'])
        # ElectricNetwork flow fields are energy per tick (Factorio internal);
        # convert to watts for the web UI (1 W = 1 J/s, 60 ticks/s).
        scale = 60.0
        return {'ok': True, 'networks': len(nets), 'poles': poles,
                'actual': {'produced': transfer * scale, 'consumed': transfer * scale},
                'demand': sums['secondary_demand'] * scale,
                'maximum_production': sums['maximum_production'] * scale,
                'maximum_consumption': sums['maximum_consumption'] * scale,
                'accumulator_energy': sums['accumulator_energy'],
                'accumulator_capacity': sums['accumulator_capacity'],
                'fields': sums}

    def ores_info(self, surface=0, totals=False):
        self.build_entity_index()
        arr = []
        agg = {}
        stats = {}
        oil = {'fields': 0, 'total': 0}
        for rec in self._resources:
            try:
                x, y, nm, amt, si = rec
            except Exception:
                continue
            if si != surface:
                continue
            arr.append([x, y, nm, amt])
            if nm:
                a = max(0, int(amt))
                agg[nm] = agg.get(nm, 0) + a
                if nm != 'crude-oil':
                    st = stats.setdefault(nm, {'tiles': 0, 'total': 0})
                    st['tiles'] += 1
                    st['total'] += a
                else:
                    oil['fields'] += 1
                    oil['total'] += a
        if totals:
            return {'ok': True, 'surface': surface, 'ores': agg, 'ore_stats': stats, 'oil': oil}
        return {'ok': True, 'surface': surface, 'count': len(arr), 'ores': arr}

    def tile_at(self, surface_index, x, y):
        self.build_entity_index()
        if surface_index < 0 or surface_index >= len(self._surface_defs):
            return None
        sdef = self._surface_defs[surface_index]
        cx = x >> 5; cy = y >> 5
        if cx < sdef['minx'] or cx > sdef['maxx']:
            return None
        rec = self.rd(sdef['rows'] + (cx - sdef['minx']) * 16, 16)
        arr, miny, maxy = struct.unpack('<Qii', rec)
        if not arr or cy < miny or cy > maxy:
            return None
        chunk = self.q(arr + (cy - miny) * 8)
        if not chunk:
            return None
        off = chunk + 0x20 + (x & 31) * 96 + (y & 31) * 3
        tid = self.u16(off)
        return tid, self.tile_proto_name(tid)

    def terrain_bits(self, surface_index=0, x1=-1240, y1=-832, x2=1380, y2=1042, step=2):
        import math, base64
        self.build_entity_index()
        if surface_index < 0 or surface_index >= len(self._surface_defs):
            raise ValueError('bad surface index')
        step = max(1, int(step))
        x1 = int(math.floor(x1 / step) * step); y1 = int(math.floor(y1 / step) * step)
        x2 = int(math.ceil(x2 / step) * step); y2 = int(math.ceil(y2 / step) * step)
        nx = max(1, (x2 - x1) // step + 1); ny = max(1, (y2 - y1) // step + 1)
        if nx * ny > 12000000:
            raise ValueError('terrain bbox too large')
        sdef = self._surface_defs[surface_index]
        rowsmap = {}
        cxs = range((x1 >> 5), (x2 >> 5) + 1)
        cys = range((y1 >> 5), (y2 >> 5) + 1)
        for cx in cxs:
            if cx < sdef['minx'] or cx > sdef['maxx']:
                continue
            try:
                rec = self.rd(sdef['rows'] + (cx - sdef['minx']) * 16, 16)
                arr, miny, maxy = struct.unpack('<Qii', rec)
            except Exception:
                continue
            if not arr or miny > maxy or (maxy - miny) > 4096:
                continue
            rowsmap[cx] = (arr, miny, maxy)
        chunks = {}
        for cx, (arr, miny, maxy) in rowsmap.items():
            lo = max(miny, y1 >> 5); hi = min(maxy, y2 >> 5)
            for cy in range(lo, hi + 1):
                try:
                    c = self.q(arr + (cy - miny) * 8)
                except Exception:
                    continue
                if c:
                    chunks[(cx, cy)] = c
        chunk_data = {}
        water_cache = {}
        bits = bytearray((nx * ny + 7) // 8)
        ti = 0
        for iy in range(ny):
            y = y1 + iy * step
            cy = y >> 5; yoff = y & 31
            for ix in range(nx):
                x = x1 + ix * step
                cx = x >> 5
                c = chunks.get((cx, cy))
                if c:
                    d = chunk_data.get(c)
                    if d is None:
                        try:
                            d = self.rd(c + 0x20, 0xc00)
                        except Exception:
                            d = b''
                        chunk_data[c] = d
                    off = (x & 31) * 96 + yoff * 3
                    if off + 2 <= len(d):
                        tid = d[off] | (d[off + 1] << 8)
                        w = water_cache.get(tid)
                        if w is None:
                            try:
                                nm = self.tile_proto_name(tid).lower()
                                w = ('water' in nm) and ('landfill' not in nm)
                            except Exception:
                                w = False
                            water_cache[tid] = w
                        if w:
                            bits[ti >> 3] |= (1 << (ti & 7))
                ti += 1
        return {'ok': True, 'surface': surface_index, 'x1': x1, 'y1': y1,
                'x2': x1 + (nx - 1) * step, 'y2': y1 + (ny - 1) * step,
                'step': step, 'nx': nx, 'ny': ny,
                'water_b64': base64.b64encode(bytes(bits)).decode('ascii')}

    def all_entities(self, surface=None):
        self.build_entity_index()
        arr = []
        for unit, (ent, cls, nm) in self._index.items():
            si = self._index_surface.get(unit)
            if surface is not None and si != surface:
                continue
            try:
                pos = struct.unpack('<ii', self.rd(ent + 0x50, 8))
            except Exception:
                continue
            dval = None
            try:
                dval = self.rd(ent + 0x128, 1)[0]
            except Exception:
                pass
            arr.append([unit, cls, nm, round(pos[0] / 256.0, 2), round(pos[1] / 256.0, 2), si, dval])
        arr.sort(key=lambda r: r[0])
        return {'ok': True, 'count': len(arr), 'entities': arr,
                'surfaces': [{'index': sd['index'], 'minx': sd['minx'], 'maxx': sd['maxx']} for sd in self._surface_defs]}

    def index_stat(self, force=False):
        self.build_entity_index(force=force)
        return {'ok': True, 'count': self._index_count, 'map_count': self._index_map_count,
                'classes': dict(sorted(self._index_classes.items())),
                'age': round(__import__('time').time() - self._index_time, 2),
                'ttl': INDEX_TTL}

    # ---------- entity location ----------
    def find_entity(self, unit):
        self.ensure()
        cached = self._entity_cache.get(unit)
        if cached:
            cand, cls = cached
            try:
                if self.q(cand + 0xa0) == unit and self.class_of(cand) == cls:
                    return cand, cls
            except Exception:
                pass
            self._entity_cache.pop(unit, None)
        # use the full entity index if it is reasonably fresh
        try:
            if self._index is None or self._needs_index_refresh():
                self.build_entity_index()
            rec = self._index.get(unit)
            if rec:
                self._entity_cache[unit] = (rec[0], rec[1])
                return rec[0], rec[1]
        except Exception:
            pass
        nd = struct.pack('<Q', unit)
        # scan all writable regions, largest first is fine
        maps = []
        with open(f'/proc/{self.pid}/maps') as f:
            for line in f:
                parts = line.split()
                if len(parts) < 2:
                    continue
                a, b = parts[0].split('-')
                a = int(a, 16)
                b = int(b, 16)
                if 'r' not in parts[1] or 'w' not in parts[1]:
                    continue
                maps.append((b - a, a, b))
        maps.sort(reverse=True)
        for h in self._iter_pattern(nd, [(a, b) for _sz, a, b in maps]):
            cand = h - 0xa0
            try:
                cls = self.class_of(cand)
                if cls:
                    proto = self.q(cand + 0x48)
                    if self.proto_name(proto) and self.q(cand + 0xa0) == unit:
                        self._entity_cache[unit] = (cand, cls)
                        return cand, cls
            except Exception:
                pass
        return None, None

    def find_player_force(self):
        if self._force_cache:
            return self._force_cache
        with self._heavy_lock:
            if self._force_cache:
                return self._force_cache
            needle = self.base + LUA_FORCE_VTOFF
            nd = struct.pack('<Q', needle)
            maps = []
            with open(f'/proc/{self.pid}/maps') as f:
                for line in f:
                    parts = line.split()
                    if len(parts) < 2:
                        continue
                    a, b = parts[0].split('-')
                    a = int(a, 16); b = int(b, 16)
                    if 'r' in parts[1] and 'w' in parts[1]:
                        maps.append((b - a, a, b))
            for h in self._iter_pattern(nd, maps):
                try:
                    fd = self.q(h + 0x28)
                    blob = self.rd(fd, 0x200)
                    if b'player\x00' in blob:
                        self._force_cache = (h, fd)
                        return self._force_cache
                except Exception:
                    pass
        return None, None

    def list_entities(self, class_name, prototype=None, limit=500):
        self.ensure()
        rel = self.vt_by_class.get(class_name)
        if rel is None:
            return {'ok': False, 'error': 'unknown class', 'class': class_name}
        # fast path through the entity index
        try:
            if self._index is None or self._needs_index_refresh():
                self.build_entity_index()
            arr = []
            for unit, (ent, cls, nm) in self._index.items():
                if cls != class_name:
                    continue
                if prototype and nm != prototype:
                    continue
                pos = struct.unpack('<ii', self.rd(ent + 0x50, 8))
                arr.append({'unit': unit, 'class': cls, 'prototype': nm,
                            'x': pos[0] / 256.0, 'y': pos[1] / 256.0})
            arr.sort(key=lambda d: d['unit'])
            lim = max(1, min(int(limit), 5000))
            return {'ok': True, 'class': class_name, 'count': len(arr), 'entities': arr[:lim]}
        except Exception:
            pass
        needles = [self.base + rel, self.base + rel + 16]
        pats = [struct.pack('<Q', n) for n in needles]
        found = {}
        with open(f'/proc/{self.pid}/maps') as f:
            maps = []
            for line in f:
                parts = line.split()
                if len(parts) < 2:
                    continue
                a, b = parts[0].split('-')
                a = int(a, 16); b = int(b, 16)
                if 'r' in parts[1] and 'w' in parts[1]:
                    maps.append((b - a, a, b))
        maps.sort(reverse=True)
        for size, a, b in maps:
            try:
                data = self.rd(a, b - a)
            except Exception:
                continue
            for pat in pats:
                st = 0
                while True:
                    i = data.find(pat, st)
                    if i < 0:
                        break
                    cand = a + i
                    st = i + 1
                    if cand in found:
                        continue
                    try:
                        unit = self.q(cand + 0xa0)
                        if unit <= 0:
                            continue
                        proto = self.q(cand + 0x48)
                        name = self.proto_name(proto)
                        if not name:
                            continue
                        if prototype and name != prototype:
                            continue
                        pos = struct.unpack('<ii', self.rd(cand + 0x50, 8))
                        found[cand] = {'unit': unit, 'class': class_name, 'prototype': name,
                                       'x': pos[0] / 256.0, 'y': pos[1] / 256.0}
                        if len(found) >= max(1, min(int(limit), 5000)):
                            break
                    except Exception:
                        pass
                if len(found) >= max(1, min(int(limit), 5000)):
                    break
            if len(found) >= max(1, min(int(limit), 5000)):
                break
        arr = sorted(found.values(), key=lambda d: d['unit'])
        return {'ok': True, 'class': class_name, 'count': len(arr), 'entities': arr}

    def _scan_players(self):
        needle = self.base + LUA_PLAYER_VTOFF
        nd = struct.pack('<Q', needle)
        found = {}
        maps = []
        with open(f'/proc/{self.pid}/maps') as f:
            for line in f:
                parts = line.split()
                if len(parts) < 2:
                    continue
                a, b = parts[0].split('-')
                a = int(a, 16); b = int(b, 16)
                if 'r' in parts[1] and 'w' in parts[1]:
                    maps.append((b - a, a, b))
        for h in self._iter_pattern(nd, maps):
            try:
                pl = self.q(h + 0x30)
                if pl and pl not in found:
                    np = self.q(pl + 0x7b8); nl = self.q(pl + 0x7c0)
                    name = None
                    if 0 < nl < 64:
                        name = self.rd(np, nl).decode('utf-8', 'replace')
                        if not name.isprintable():
                            name = None
                    if name:
                        found[pl] = name
            except Exception:
                pass
        return list(found.items())

    def players_info(self, force_scan=False):
        if force_scan or not self._player_cache:
            with self._heavy_lock:
                if force_scan or not self._player_cache:
                    self._player_cache = self._scan_players()
        out = []
        for pl, name in self._player_cache:
            try:
                ctrl = self.q(pl + 0xbd8)
                ccls = self.class_of(ctrl) if ctrl else None
                pos = None
                if ctrl:
                    pk = None
                    if ccls == 'CharacterController':
                        ch = self.q(ctrl + 0x170)
                        if ch:
                            pk = self.q(ch + 0x50)
                    elif ccls == 'RemoteController':
                        pk = self.q(ctrl + 0x3a8)
                    if pk:
                        xi = pk & 0xffffffff
                        yi = (pk >> 32) & 0xffffffff
                        if xi & 0x80000000: xi -= 0x100000000
                        if yi & 0x80000000: yi -= 0x100000000
                        pos = [xi / 256.0, yi / 256.0]
                online = bool(self.rd(pl + 0x750, 1)[0])
                out.append({'name': name, 'online': online, 'controller_class': ccls,
                            'position': pos})
            except Exception:
                pass
        if not out:
            # process may have changed / cache invalid; retry once
            self._player_cache = self._scan_players()
            if not self._player_cache:
                return {'ok': True, 'players': [], 'count': 0}
            return self.players_info(False)
        return {'ok': True, 'players': out, 'count': len(out)}

    def research_info(self):
        obj, fd = self.find_player_force()
        if not fd:
            return {'ok': False, 'error': 'player force not found'}
        ra = self.q(fd + 0x98)
        if not ra:
            return {'ok': False, 'error': 'research manager not found'}
        beg = self.q(ra + 0x20)
        end = self.q(ra + 0x40)
        ids = []
        if 0 < end - beg <= 0x200:
            for i in range((end - beg) // 2):
                ids.append(self.u16(beg + i * 2))
        queue = []
        for tid in ids:
            try:
                queue.append({'id': tid, 'name': self.tech_name(tid)})
            except Exception:
                queue.append({'id': tid, 'name': '?'})
        cur_w = self.q(ra + 0x90)
        cur_name = None
        if cur_w:
            try:
                cur_name = self.proto_name(self.q(cur_w))
            except Exception:
                cur_name = None
        raw = self.dbl(ra + 0x70)
        units = self.i64(ra + 0x98)
        progress = (raw / units) if units else 0.0
        # Researched technology list from ForceData+0x88 -> manager+0x8 state array.
        # Each 32-byte state entry starts with the Technology prototype pointer and
        # stores the current level at +0x1c. Entries are 1-based in this binary.
        researched = []
        total = 0
        try:
            mgr = self.q(fd + 0x88)
            st = self.q(mgr + 8)
            en = self.q(mgr + 0x10)
            count = min(8000, max(0, (en - st) // 32))
            for tid in range(1, count):
                try:
                    proto = self.q(st + tid * 32)
                    if not proto:
                        continue
                    total += 1
                    lvl = self.i32(st + tid * 32 + 0x1c)
                    if lvl > 0:
                        nm = self.proto_name(proto)
                        if nm:
                            researched.append(nm)
                except Exception:
                    pass
        except Exception:
            pass
        return {'ok': True, 'force': 'player', 'current_research': cur_name,
                'queue': queue, 'progress_raw': raw, 'research_units': units,
                'progress_fraction': progress,
                'researched': len(researched), 'total': total,
                'researched_names': researched}

    def belt_info(self, unit):
        e, cls = self.find_entity(unit)
        if not e:
            return {'ok': False, 'error': 'entity not found'}
        name = self.proto_name(self.q(e + 0x48))
        if cls != 'TransportBelt':
            return {'ok': True, 'unit': unit, 'class': cls, 'prototype': name,
                    'supported': False, 'note': 'no belt handler for this class yet'}
        lanes = []
        for lane in (1, 2):
            handle = e + 0xd8 + (lane - 1) * 0x28
            try:
                line = self.q(handle + 0x10)
                st = self.i32(handle + 0x18)
                en = self.i32(handle + 0x1c)
                pool = self.q(line + 0x50)
                cap = self.i32(line + 0x58)
                first = self.i32(line + 0x5c)
                cnt = self.i32(line + 0x60)
                items = []
                if 0 < cap <= 2000 and 0 <= first < cap and 0 <= cnt <= cap and pool:
                    pos = 0
                    for i in range(cnt):
                        idx = (first + i) % cap
                        ent = self.rd(pool + idx * 0x20, 0x20)
                        pos += self.u32(pool + idx * 0x20)
                        if st <= pos < en:
                            uid = struct.unpack('<I', ent[4:8])[0]
                            count = struct.unpack('<I', ent[8:12])[0]
                            iid = struct.unpack('<H', ent[12:14])[0]
                            qual = ent[14]
                            try:
                                nm = self.item_name(iid)
                            except Exception:
                                nm = '?'
                            items.append({'uid': uid, 'item_id': iid, 'name': nm, 'count': count,
                                          'quality': qual, 'position': (pos - st) / 256.0})
                lanes.append({'lane': lane, 'range': [st, en], 'items': items})
            except Exception as ex:
                lanes.append({'lane': lane, 'error': str(ex), 'items': []})
        return {'ok': True, 'unit': unit, 'class': cls, 'prototype': name, 'lanes': lanes}

    def inventory_summary(self, unit):
        e, cls = self.find_entity(unit)
        if not e:
            return {'ok': False, 'error': 'entity not found'}
        name = self.proto_name(self.q(e + 0x48))
        res = {'ok': True, 'unit': unit, 'class': cls, 'prototype': name,
               'inventories': {}, 'slots': {}}
        invs = {}
        if cls in ('AssemblingMachine', 'Furnace'):
            invs = {'input': e + 0x148, 'output': e + 0x170, 'modules': e + 0x198, 'trash': e + 0x1c8}
        elif cls == 'Lab':
            invs = {'input': e + 0x120, 'modules': e + 0x148, 'trash': e + 0x178}
        elif cls == 'MiningDrill':
            invs = {'modules': e + 0x278}
        elif cls in ('ContainerEntity', 'LogisticContainer'):
            ip = self.q(e + 0xe8)
            if ip:
                invs = {'inventory': ip}
        elif cls in ('AmmoTurret', 'Turret'):
            ip = self.q(e + 0x2a8)
            if ip:
                invs = {'inventory': ip}
        else:
            res['supported'] = False
            res['note'] = 'no inventory handler for this class yet'
            return res
        for k, addr in invs.items():
            try:
                items = self.inv_items(addr)
                arr = []
                for iid, cnt in sorted(items.items()):
                    try:
                        nm = self.item_name(iid)
                    except Exception:
                        nm = '?'
                    arr.append({'id': iid, 'name': nm, 'count': cnt})
                res['inventories'][k] = arr
                res['slots'][k] = self.inv_slots(addr)
            except Exception as ex:
                res['inventories'][k] = {'error': str(ex)}
        return res

    def fluid_summary(self, unit):
        e, cls = self.find_entity(unit)
        if not e:
            return {'ok': False, 'error': 'entity not found'}
        name = self.proto_name(self.q(e + 0x48))
        res = {'ok': True, 'unit': unit, 'class': cls, 'prototype': name, 'fluids': []}
        if cls == 'AssemblingMachine':
            famts = self.fluid_amounts(e)
        elif cls in ('StorageTank', 'Pipe'):
            fb = e + (0xb8 if cls == 'StorageTank' else 0xc0)
            buf = self.q(fb + 0xa8)
            if buf:
                v18 = self.q(buf + 0x18)
                fid = v18 & 0xffffffff
                fa = self.q(buf + 0x20) / 2 ** 24
            else:
                fid = self.u32(fb + 0x20)
                fa = self.u32(fb + 0x10) / 2 ** 24
            famts = {fid: fa} if fid and fa else {}
        else:
            res['supported'] = False
            res['note'] = 'no fluid handler for this class yet'
            return res
        for fid, amt in sorted(famts.items()):
            try:
                fname = self.fluid_name(fid)
            except Exception:
                fname = '?'
            res['fluids'].append({'id': fid, 'name': fname, 'amount': amt})
        return res

    def inventory_totals(self, limit=200):
        self.build_entity_index()
        totals = {}
        for unit, (e, cls, name) in self._index.items():
            invs = []
            try:
                if cls in ('AssemblingMachine', 'Furnace'):
                    invs = [e + 0x148, e + 0x170, e + 0x198, e + 0x1c8]
                elif cls == 'Lab':
                    invs = [e + 0x120, e + 0x148, e + 0x178]
                elif cls == 'MiningDrill':
                    invs = [e + 0x278]
                elif cls in ('ContainerEntity', 'LogisticContainer'):
                    ip = self.q(e + 0xe8)
                    if ip:
                        invs = [ip]
            except Exception:
                continue
            for inv in invs:
                try:
                    items = self.inv_items(inv)
                except Exception:
                    continue
                for iid, cnt in items.items():
                    try:
                        nm = self.item_name(iid)
                    except Exception:
                        nm = '?'
                    totals[nm] = totals.get(nm, 0) + cnt
        arr = sorted(totals.items(), key=lambda kv: -kv[1])
        return {'ok': True, 'count': len(arr),
                'inv_all': dict(arr[:max(1, int(limit))])}

    def tank_totals(self):
        self.build_entity_index()
        tanks = []
        stock = {}
        for unit, (e, cls, name) in self._index.items():
            if cls != 'StorageTank':
                continue
            try:
                fb = e + 0xb8
                buf = self.q(fb + 0xa8)
                if buf:
                    v18 = self.q(buf + 0x18); fid = v18 & 0xffffffff
                    fa = self.q(buf + 0x20) / 2 ** 24
                else:
                    fid = self.u32(fb + 0x20); fa = self.u32(fb + 0x10) / 2 ** 24
                if not fid or not fa:
                    continue
                fname = self.fluid_name(fid)
                pos = struct.unpack('<ii', self.rd(e + 0x50, 8))
                tanks.append({'unit': unit, 'name': name, 'x': pos[0] / 256.0,
                              'y': pos[1] / 256.0, 'fluid': fname, 'amount': fa})
                stock[fname] = stock.get(fname, 0.0) + fa
            except Exception:
                continue
        return {'ok': True, 'tanks': tanks, 'tank_stock': stock}

    def entity_info(self, unit):
        e, cls = self.find_entity(unit)
        if not e:
            return None
        proto = self.q(e + 0x48)
        np = self.q(proto + 8)
        nl = self.q(proto + 0x10)
        name = self.rd(np, nl).decode('utf-8', 'replace') if 0 < nl < 128 else None
        pos = self.rd(e + 0x50, 8)
        x256, y256 = struct.unpack('<ii', pos)
        out = {'unit': unit, 'class': cls, 'prototype': name, 'x': x256 / 256.0, 'y': y256 / 256.0}
        return out

    # ---------- API ----------
    def api_status(self, unit):
        e, cls = self.find_entity(unit)
        if not e:
            return {'ok': False, 'error': 'entity not found'}
        info = self.entity_info(unit)
        if cls in ('AssemblingMachine', 'Furnace'):
            st, det = self.machine_status(e)
        elif cls == 'Lab':
            st, det = self.lab_status(e)
        elif cls == 'MiningDrill':
            st, det = self.drill_status(e)
        elif cls == 'ContainerEntity':
            st, det = self.container_status(e)
        elif cls == 'StorageTank':
            st, det = self.tank_status(e)
        elif cls == 'TransportBelt':
            st, det = self.belt_status(e)
        elif cls == 'Inserter':
            st, det = self.inserter_status(e)
        elif cls == 'Pipe':
            st, det = self.pipe_status(e)
        elif cls == 'PipeToGround':
            st, det = self.pipe_to_ground_status(e)
        elif cls == 'LogisticContainer':
            st, det = self.container_status(e)
        elif cls in ('Pump', 'OffshorePump', 'Radar', 'SolarPanel', 'Generator', 'Turret', 'ElectricEnergyInterface', 'Splitter', 'Loader', 'AmmoTurret', 'Roboport'):
            st, det = self.pump_status(e)
        elif cls == 'Lamp':
            st, det = self.lamp_status(e)
        elif cls == 'Boiler':
            st, det = self.boiler_status(e)
        else:
            return {'ok': True, 'unit': unit, 'class': cls, 'prototype': info['prototype'],
                    'supported': False, 'status': None,
                    'note': 'no status handler for this class yet'}
        if isinstance(det, dict) and det.get('recipe_id'):
            try:
                det['recipe'] = self.recipe_name(det['recipe_id'])
            except Exception:
                pass
        out = {'ok': True, 'unit': unit, 'class': cls, 'prototype': info['prototype'], 'status': st, 'details': det}
        return out


class Handler(BaseHTTPRequestHandler):
    reader = None

    def log_message(self, fmt, *args):
        sys.stderr.write('%s - %s\n' % (self.address_string(), fmt % args))

    def do_GET(self):
        try:
            u = urlparse(self.path)
            qs = parse_qs(u.query)
            if u.path == '/health':
                r = self.reader
                data = {'ok': True, 'pid': r.pid, 'port': TEST_RCON_PORT,
                        'instance': FACTORIO_INSTANCE, 'mode': 'read-only'}
            elif u.path == '/entity':
                unit = int(qs.get('unit', ['0'])[0])
                data = self.reader.entity_info(unit) or {'ok': False, 'error': 'entity not found'}
            elif u.path == '/status':
                unit = int(qs.get('unit', ['0'])[0])
                data = self.reader.api_status(unit)
            elif u.path == '/inventory':
                unit = int(qs.get('unit', ['0'])[0])
                data = self.reader.inventory_summary(unit)
            elif u.path == '/fluid':
                unit = int(qs.get('unit', ['0'])[0])
                data = self.reader.fluid_summary(unit)
            elif u.path == '/research':
                data = self.reader.research_info()
            elif u.path == '/players':
                data = self.reader.players_info()
            elif u.path == '/entities':
                cls = qs.get('class', [''])[0]
                proto = qs.get('prototype', [None])[0]
                limit = int(qs.get('limit', ['500'])[0])
                data = self.reader.list_entities(cls, proto, limit)
            elif u.path == '/belt':
                unit = int(qs.get('unit', ['0'])[0])
                data = self.reader.belt_info(unit)
            elif u.path == '/index':
                force = qs.get('force', ['0'])[0] in ('1', 'true', 'yes')
                data = self.reader.index_stat(force=force)
            elif u.path == '/batch':
                what = qs.get('what', ['status'])[0]
                raw = qs.get('units', [''])[0]
                units = []
                for part in raw.replace(' ', ',').split(','):
                    if part.strip().isdigit():
                        units.append(int(part.strip()))
                self.reader.build_entity_index()
                res = []
                for unit in units:
                    try:
                        if what == 'entity':
                            v = self.reader.entity_info(unit) or {'ok': False, 'error': 'entity not found'}
                        elif what == 'status':
                            v = self.reader.api_status(unit)
                        elif what == 'inventory':
                            v = self.reader.inventory_summary(unit)
                        elif what == 'fluid':
                            v = self.reader.fluid_summary(unit)
                        elif what == 'belt':
                            v = self.reader.belt_info(unit)
                        else:
                            v = {'ok': False, 'error': 'unknown what'}
                        res.append(v)
                    except Exception as ex:
                        res.append({'ok': False, 'unit': unit, 'error': str(ex)})
                data = {'ok': True, 'what': what, 'count': len(res), 'results': res}
            elif u.path == '/totals':
                qs = parse_qs(urlparse(self.path).query)
                limit = int(qs.get('limit', ['200'])[0])
                it = self.reader.inventory_totals(limit=limit)
                tt = self.reader.tank_totals()
                data = {'ok': True, 'inv_all': it.get('inv_all', {}), 'inv_count': it.get('count', 0),
                        'tanks': tt.get('tanks', []), 'tank_stock': tt.get('tank_stock', {})}
            elif u.path == '/power':
                data = self.reader.power_info()
            elif u.path == '/ores':
                qs = parse_qs(urlparse(self.path).query)
                surf = int(qs.get('surface', ['0'])[0])
                totals = qs.get('totals', ['0'])[0] in ('1', 'true', 'yes')
                data = self.reader.ores_info(surf, totals=totals)
            elif u.path == '/terrain':
                qs = parse_qs(urlparse(self.path).query)
                surf = int(qs.get('surface', ['0'])[0])
                x1 = float(qs.get('x1', ['-1240'])[0]); y1 = float(qs.get('y1', ['-832'])[0])
                x2 = float(qs.get('x2', ['1380'])[0]); y2 = float(qs.get('y2', ['1042'])[0])
                step = int(qs.get('step', ['2'])[0])
                data = self.reader.terrain_bits(surf, x1, y1, x2, y2, step)
            elif u.path == '/tile':
                qs = parse_qs(urlparse(self.path).query)
                surf = int(qs.get('surface', ['0'])[0])
                tx = int(qs.get('x', ['0'])[0]); ty = int(qs.get('y', ['0'])[0])
                t = self.reader.tile_at(surf, tx, ty)
                data = {'ok': True, 'x': tx, 'y': ty, 'tile': None if t is None else {'id': t[0], 'name': t[1]}}
            elif u.path == '/all_entities':
                qs = parse_qs(urlparse(self.path).query)
                surf_s = qs.get('surface', [''])[0]
                surf = int(surf_s) if surf_s != '' else None
                data = self.reader.all_entities(surf)
            elif u.path == '/handlers':
                data = {'ok': True, 'entity': 'auto (any vtable + prototype)',
                        'status': list(STATUS_CLASSES), 'inventory': list(INVENTORY_CLASSES),
                        'fluid': list(FLUID_CLASSES), 'belt': ['TransportBelt'],
                        'research': ['player force (LuaForce/ForceData)'],
                        'players': ['LuaPlayer/Player controller'],
                        'entities': ['scan by class vtable (class=ContainerEntity|StorageTank|...)'],
                        'index': ['full entity index via Map/Surface chunk lists'],
                        'batch': ['/batch?what=status|entity|inventory|fluid|belt&units=1,2,3'],
                        'entities_all': ['/all_entities?surface=0'],
                        'totals': ['/totals?limit=200 (aggregated inventories + storage tank fluid)'],
                        'ores': ['/ores?surface=0&totals=1'],
                        'power': ['/power (electric networks from electric poles)'],
                        'terrain': ['/terrain?surface=0&x1=&y1=&x2=&y2=&step=2', '/tile?surface=0&x=&y='],
                        'note': 'add a handler function and register in the class lists to extend'}
            else:
                data = {'ok': False, 'error': 'not found', 'endpoints': ['/health', '/entity?unit=', '/status?unit=', '/inventory?unit=', '/fluid?unit=', '/belt?unit=', '/research', '/players', '/entities?class=', '/batch?what=&units=', '/index', '/handlers']}
            body = json.dumps(data, ensure_ascii=False, default=str).encode('utf-8')
            self.send_response(200)
            self.send_header('Content-Type', 'application/json; charset=utf-8')
            self.send_header('Content-Length', str(len(body)))
            self.end_headers()
            self.wfile.write(body)
        except Exception as ex:
            body = json.dumps({'ok': False, 'error': str(ex)}).encode('utf-8')
            self.send_response(500)
            self.send_header('Content-Type', 'application/json; charset=utf-8')
            self.send_header('Content-Length', str(len(body)))
            self.end_headers()
            self.wfile.write(body)


def main():
    reader = Reader()
    Handler.reader = reader
    srv = ThreadingHTTPServer(LISTEN, Handler)
    sys.stderr.write('reader listening on %s:%d pid=%d\n' % (LISTEN[0], LISTEN[1], reader.pid))
    srv.serve_forever()


if __name__ == '__main__':
    main()