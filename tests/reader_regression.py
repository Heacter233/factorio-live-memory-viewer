#!/usr/bin/env python3
# Live regression checks for the test-instance Factorio memory reader HTTP API.
# Compares reader predictions against Lua (RCON). Run on the test server:
#   python3 /tmp/factorio_reader_regression.py
import json, socket, struct, sys, urllib.request

import os
BASE = os.environ.get('FACTORIO_READER_BASE', 'http://127.0.0.1:34300')
RCON_PORT = int(os.environ.get('FACTORIO_RCON_PORT', '34200'))
RCON_PASS = os.environ.get('FACTORIO_RCON_PASSWORD', '')

UNITS = [9589, 7891, 7792, 1521, 8899, 9768, 9770, 9773, 9774, 9775, 9776,
         9777, 9778, 9779, 9785, 9787, 4605, 8815, 6522, 1997, 7893, 9780,
         9782, 1869, 1322, 2001, 8972, 8863, 1713, 480, 6521, 2055, 733,
         1050, 38, 1946, 2225]

fails = []
passes = 0

def check(name, cond, detail=''):
    global passes
    if cond:
        passes += 1
        print('PASS', name)
    else:
        fails.append((name, detail))
        print('FAIL', name, detail)

def http(path):
    with urllib.request.urlopen(BASE + path, timeout=120) as r:
        return json.loads(r.read().decode('utf-8'))

def rcon(cmd):
    s = socket.create_connection(('127.0.0.1', RCON_PORT), timeout=10)
    s.settimeout(30)
    rid = [0]
    def send(t, b):
        rid[0] += 1
        p = struct.pack('<ii', rid[0], t) + b.encode('utf-8') + b'\x00\x00'
        s.sendall(struct.pack('<i', len(p)) + p)
    def recv():
        h = s.recv(4)
        if len(h) < 4:
            return ''
        (ln,) = struct.unpack('<i', h)
        buf = b''
        while len(buf) < ln:
            c = s.recv(40 * 1024)
            if not c:
                break
            buf += c
        return buf[8:-2].decode('utf-8', 'replace')
    try:
        send(3, RCON_PASS)
        recv()
        send(2, cmd)
        return recv()
    finally:
        s.close()

def lua_once(body):
    return rcon('/sc ' + body + '\n').strip()

def main():
    h = http('/health')
    check('health', h.get('ok') is True and h.get('pid'), str(h))
    check('health-no-base', 'base' not in h and 'pid' in h, str(h))

    idx = http('/index')
    check('index-build', idx.get('ok') is True and idx.get('count', 0) > 1000,
          'count=%s map=%s' % (idx.get('count'), idx.get('map_count')))
    classes = idx.get('classes', {})
    for cls in ('AssemblingMachine', 'ContainerEntity', 'Furnace', 'Inserter',
                'Lab', 'MiningDrill', 'StorageTank', 'TransportBelt'):
        check('index-class-' + cls, cls in classes, str(classes.get(cls)))

    # Batch status vs Lua
    units_csv = ','.join(str(u) for u in UNITS)
    b = http('/batch?what=status&units=' + units_csv)
    batch_map = {r.get('unit'): r for r in b.get('results', []) if r.get('ok')}
    want = '{' + ','.join('[%d]=1' % u for u in UNITS) + '}'
    lua = lua_once(
        'local want=%s local o={} for _,e in pairs(game.surfaces[1].find_entities_filtered{}) do '
        'local u=e.unit_number if u and want[u] then o[#o+1]=u..":"..tostring(e.status) end end '
        'rcon.print(table.concat(o," "))' % want)
    lua_map = {}
    for tok in lua.split():
        if ':' in tok:
            u, s = tok.split(':', 1)
            lua_map[int(u)] = int(s)
    compared = 0
    for u in UNITS:
        if u not in lua_map:
            continue
        r = batch_map.get(u)
        if not r:
            check('batch-has-' + str(u), False, 'missing from batch')
            continue
        if r.get('status') is None:
            continue
        compared += 1
        check('status-' + str(u), r.get('status') == lua_map[u],
              'api=%s lua=%s' % (r.get('status'), lua_map[u]))
    check('batch-compared-count', compared >= 15, 'compared=%d' % compared)

    # batch vs single consistency
    for u in [9589, 9774, 7792]:
        one = http('/status?unit=%d' % u)
        if u in batch_map:
            check('batch-single-' + str(u), one.get('status') == batch_map[u].get('status'),
                  '%s vs %s' % (one.get('status'), batch_map[u].get('status')))

    # Inventory: kr-warehouse (ContainerEntity), kr-crusher (Furnace), wooden chest with mod item
    inv = http('/inventory?unit=4605')
    api_inv = {}
    if inv.get('ok'):
        for x in inv.get('inventories', {}).get('inventory', []):
            api_inv[x['name']] = x['count']
    lua_inv = {}
    base_lua = 'local e=nil for _,x in pairs(game.surfaces[1].find_entities_filtered{}) do if x.unit_number==4605 then e=x; break end end '
    for nm in api_inv:
        r = lua_once(base_lua + ('if not e then rcon.print("missing") else rcon.print(e.get_inventory(1).get_item_count("%s")) end' % nm))
        if r != 'missing':
            lua_inv[nm] = int(float(r))
    check('warehouse-inventory', api_inv == lua_inv, 'api=%s lua=%s' % (api_inv, lua_inv))

    inv2 = http('/inventory?unit=6522')
    ok = inv2.get('ok') and inv2.get('class') == 'Furnace'
    if ok:
        def items(invkey):
            d = {}
            for x in inv2.get('inventories', {}).get(invkey, []):
                d[x['name']] = x['count']
            return d
        rapi = {'input': items('input'), 'output': items('output')}
        base_lua2 = 'local e=nil for _,x in pairs(game.surfaces[1].find_entities_filtered{}) do if x.unit_number==6522 then e=x; break end end '
        lua2d = {'input': {}, 'output': {}}
        for key, idx in (('input', 2), ('output', 3)):
            for nm in rapi[key]:
                r = lua_once(base_lua2 + ('if not e then rcon.print("missing") else rcon.print(e.get_inventory(%d).get_item_count("%s")) end' % (idx, nm)))
                if r != 'missing':
                    lua2d[key][nm] = int(float(r))
        check('crusher-inventory', ok and rapi == lua2d, 'api=%s lua=%s' % (rapi, lua2d))
    else:
        check('crusher-class', False, str(inv2)[:200])

    inv3 = http('/inventory?unit=9780')
    names = []
    if inv3.get('ok'):
        for x in inv3.get('inventories', {}).get('inventory', []):
            names.append((x.get('name'), x.get('count')))
    check('mod-item-name', ('aai-kr-advanced-loader', 3) in names, str(names))

    # Fluid: kr-huge-storage-tank
    fl = http('/fluid?unit=8815')
    api_fl = {x['name']: x['amount'] for x in fl.get('fluids', [])}
    lua_fl_s = lua_once(
        'local e=nil for _,x in pairs(game.surfaces[1].find_entities_filtered{}) do if x.unit_number==8815 then e=x; break end end '
        'if not e then rcon.print("missing") else local o={} for k,v in pairs(e.get_fluid_contents()) do o[#o+1]=tostring(k).."="..tostring(v) end rcon.print(table.concat(o,",")) end')
    lua_fl = {}
    for tok in lua_fl_s.split(','):
        if '=' in tok:
            k, v = tok.split('=', 1)
            lua_fl[k] = float(v)
    ok = set(api_fl) == set(lua_fl) and all(abs(api_fl[k] - lua_fl[k]) <= max(100.0, abs(lua_fl[k]) * 0.05) for k in lua_fl)
    check('tank-fluid', ok, 'api=%s lua=%s' % (api_fl, lua_fl))

    # Research
    res = http('/research')
    rl = lua_once(
        'local f=game.forces.player local q=f.research_queue local o={} '
        'o[#o+1]="cur="..tostring(f.current_research and f.current_research.name) '
        'o[#o+1]="prog="..tostring(f.research_progress) '
        'for i=1,#q do o[#o+1]="q"..i.."="..q[i].name end rcon.print(table.concat(o,"|"))')
    parts = rl.split('|')
    lcur = lprog = None
    lq = []
    for p in parts:
        if p.startswith('cur='):
            lcur = p[4:]
        elif p.startswith('prog='):
            lprog = float(p[5:])
        elif p.startswith('q') and '=' in p:
            lq.append(p.split('=', 1)[1])
    api_q = [x['name'] for x in res.get('queue', [])]
    check('research-queue', api_q == lq, 'api=%s lua=%s' % (api_q, lq))
    check('research-current', res.get('current_research') == lcur, 'api=%s lua=%s' % (res.get('current_research'), lcur))
    check('research-progress', abs(res.get('progress_fraction', -1) - (lprog or 0)) < 1e-6,
          'api=%s lua=%s' % (res.get('progress_fraction'), lprog))

    # Players
    ps = http('/players')
    api_p = {p['name']: p for p in ps.get('players', [])}
    pl = lua_once(
        'local o={} for _,p in pairs(game.players) do local pos="?" if p.connected or p.position then pos=tostring(p.position.x)..","..tostring(p.position.y) end '
        'o[#o+1]=p.name.."|"..tostring(p.connected).."|"..pos end rcon.print(table.concat(o,";"))')
    lua_p = {}
    for tok in pl.split(';'):
        if not tok:
            continue
        name, conn, pos = tok.split('|')
        xy = None
        if pos != '?':
            a, b2 = pos.split(',')
            xy = [float(a), float(b2)]
        lua_p[name] = (conn == 'true', xy)
    okp = set(api_p) == set(lua_p)
    for name, (conn, xy) in lua_p.items():
        ap = api_p.get(name)
        if not ap:
            okp = False
            continue
        if bool(ap.get('online')) != conn:
            okp = False
        if xy and ap.get('position'):
            if abs(ap['position'][0] - xy[0]) > 1e-5 or abs(ap['position'][1] - xy[1]) > 1e-5:
                okp = False
    check('players', okp, 'api=%s lua=%s' % ([(n, (v.get('online'), v.get('position'))) for n, v in api_p.items()], lua_p))
    check('players-no-pointer', all('ptr' not in k.lower() for p in ps.get('players', []) for k in p),
          str(ps)[:200])

    # Entities fast list: mod buildings present
    le = http('/entities?class=ContainerEntity&limit=2000')
    units = [x['unit'] for x in le.get('entities', [])]
    check('entities-container', le.get('ok') and 4605 in units, 'count=%s' % le.get('count'))
    lf = http('/entities?class=Furnace&limit=200')
    funits = [(x['unit'], x['prototype']) for x in lf.get('entities', [])]
    check('entities-furnace', lf.get('ok') and any(u == 6522 and p == 'kr-crusher' for u, p in funits), str(funits))

    # Pointer leakage and read-only proxy checks
    st8815 = http('/status?unit=8815')
    check('tank-no-pointer', 'ptr160' not in st8815.get('details', {}), str(st8815)[:200])
    try:
        import urllib.error
        with urllib.request.urlopen('http://127.0.0.1:34301/health', timeout=30) as r:
            ph = json.loads(r.read().decode('utf-8'))
        check('proxy-health', ph.get('ok') is True and 'base' not in ph, str(ph))
        post_ok = False
        try:
            req = urllib.request.Request('http://127.0.0.1:34301/health', method='POST')
            urllib.request.urlopen(req, timeout=10)
        except urllib.error.HTTPError as he:
            post_ok = (he.code == 405)
        except Exception:
            post_ok = False
        check('proxy-readonly', post_ok, 'POST should return 405')
    except Exception as ex:
        check('proxy-health', False, str(ex))
        check('proxy-readonly', False, 'proxy unreachable')

    # Belt: aggregate contents by name, tolerance due to motion
    belt = http('/belt?unit=1869')
    api_lanes = {}
    for lane in belt.get('lanes', []):
        d = {}
        for it in lane.get('items', []):
            d[it['name']] = d.get(it['name'], 0) + it.get('count', 0)
        api_lanes[lane['lane']] = d
    bl = lua_once(
        'local e=nil for _,x in pairs(game.surfaces[1].find_entities_filtered{}) do if x.unit_number==1869 then e=x; break end end '
        'if not e then rcon.print("missing") else local o={} for lane=1,2 do local l=e.get_transport_line(lane); local c=l and l.get_contents() or {} '
        'local s={} for k,v in pairs(c) do local nm,ct; if type(v)=="table" then nm=v.name; ct=v.count else nm=tostring(k); ct=v end s[#s+1]=tostring(nm)..":"..tostring(ct) end o[#o+1]=lane.."|"..table.concat(s,",") end rcon.print(table.concat(o,";")) end')
    okb = True
    if bl == 'missing':
        check('belt-unit', False, 'missing')
    else:
        for part in bl.split(';'):
            lane_s, rest = part.split('|', 1)
            lane = int(lane_s)
            lua_d = {}
            if rest:
                for tok in rest.split(','):
                    k, v = tok.split(':')
                    lua_d[k] = lua_d.get(k, 0) + int(float(v))
            ap = api_lanes.get(lane, {})
            if set(ap) != set(lua_d):
                okb = False
            for k, v in lua_d.items():
                if abs(ap.get(k, 0) - v) > 2:
                    okb = False
        check('belt-contents', okb, 'api=%s lua=%s' % (api_lanes, bl))

    print('\\nSUMMARY passes=%d fails=%d' % (passes, len(fails)))
    if fails:
        for n, d in fails:
            print('  FAILED:', n, d)
        sys.exit(1)

if __name__ == '__main__':
    main()