#!/usr/bin/env python3
# Live checks for the main-instance reader through the read-only proxy.
import json, socket, struct, sys, urllib.request, urllib.error

import os
BASE = os.environ.get('FACTORIO_READER_BASE', 'http://127.0.0.1:34311')
RCON_PORT = int(os.environ.get('FACTORIO_RCON_PORT', '34198'))
RCON_PASS = os.environ.get('FACTORIO_RCON_PASSWORD', '')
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
    s.settimeout(30); rid = [0]
    def send(t, b):
        rid[0] += 1
        p = struct.pack('<ii', rid[0], t) + b.encode('utf-8') + b'\x00\x00'
        s.sendall(struct.pack('<i', len(p)) + p)
    def recv():
        h = s.recv(4)
        if len(h) < 4: return ''
        (ln,) = struct.unpack('<i', h); buf = b''
        while len(buf) < ln:
            c = s.recv(40 * 1024)
            if not c: break
            buf += c
        return buf[8:-2].decode('utf-8', 'replace')
    try:
        send(3, RCON_PASS); recv(); send(2, cmd); return recv()
    finally:
        s.close()

def lua_once(body):
    return rcon('/sc ' + body + '\n').strip()

def walk_keys(obj, keys):
    if isinstance(obj, dict):
        for k, v in obj.items():
            keys.add(str(k).lower()); walk_keys(v, keys)
    elif isinstance(obj, list):
        for v in obj:
            walk_keys(v, keys)

SUPPORTED = ['AssemblingMachine', 'Furnace', 'Lab', 'MiningDrill', 'ContainerEntity',
             'StorageTank', 'TransportBelt', 'Inserter', 'Pipe', 'PipeToGround', 'Pump',
             'OffshorePump', 'Boiler', 'Radar', 'SolarPanel', 'Generator', 'Turret',
             'ElectricEnergyInterface', 'Splitter', 'Lamp', 'Loader',
             'AmmoTurret', 'LogisticContainer', 'Roboport']

def main():
    h = http('/health')
    check('health', h.get('ok') is True and str(h.get('port')) == '34197' and h.get('instance') == 'main' and h.get('mode') == 'read-only', str(h))
    check('health-no-base', 'base' not in h, str(h))

    idx = http('/index')
    classes = idx.get('classes', {})
    check('index', idx.get('ok') is True and idx.get('count', 0) > 1000, 'count=%s map=%s' % (idx.get('count'), idx.get('map_count')))
    for cls in ('AssemblingMachine', 'ContainerEntity', 'Inserter', 'TransportBelt', 'Loader'):
        check('index-class-' + cls, cls in classes, str(classes.get(cls)))

    # pick one entity per supported class from the index
    samples = []
    for cls in SUPPORTED:
        j = http('/entities?class=%s&limit=1' % cls)
        if j.get('entities'):
            x = j['entities'][0]
            samples.append((x['unit'], cls, x.get('prototype')))
    print('SAMPLES', samples)
    units = [u for u, c, p in samples]
    b = http('/batch?what=status&units=' + ','.join(str(u) for u in units))
    bmap = {r.get('unit'): r for r in b.get('results', []) if r.get('ok')}
    want = '{' + ','.join('[%d]=1' % u for u in units) + '}'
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
    for u, cls, proto in samples:
        r = bmap.get(u)
        if not r:
            check('batch-has-' + str(u), False, 'missing')
            continue
        if r.get('status') is None:
            check('status-' + str(u), False, 'unsupported status for ' + str(cls))
            continue
        if u not in lua_map:
            continue
        compared += 1
        check('status-%s-%d' % (cls, u), r.get('status') == lua_map[u],
              'api=%s lua=%s proto=%s' % (r.get('status'), lua_map[u], proto))
    check('status-compared-count', compared >= 15, 'compared=%d' % compared)

    # No pointer-like keys anywhere in public outputs
    for path in ('/health', '/players', '/status?unit=%d' % (samples[0][0] if samples else 0),
                 '/inventory?unit=%d' % (samples[0][0] if samples else 0)):
        try:
            j = http(path)
            ks = set(); walk_keys(j, ks)
            bad = [k for k in ks if 'ptr' in k or k == 'base' and isinstance(j.get(k), str)]
            check('no-pointer-' + path.split('?')[0].replace('/', '_'), not bad, str(bad))
        except Exception as ex:
            print('skip pointer check', path, ex)

    # players
    ps = http('/players')
    api_p = {p['name']: p for p in ps.get('players', [])}
    pl = lua_once(
        'local o={} for _,p in pairs(game.players) do local pos="?" if p.position then pos=tostring(p.position.x)..","..tostring(p.position.y) end '
        'o[#o+1]=p.name.."|"..tostring(p.connected).."|"..pos end rcon.print(table.concat(o,";"))')
    lua_p = {}
    for tok in pl.split(';'):
        if not tok: continue
        name, conn, pos = tok.split('|')
        xy = None
        if pos != '?':
            a, c = pos.split(','); xy = [float(a), float(c)]
        lua_p[name] = (conn == 'true', xy)
    okp = set(api_p) == set(lua_p)
    for name, (conn, xy) in lua_p.items():
        ap = api_p.get(name)
        if not ap or bool(ap.get('online')) != conn:
            okp = False; continue
        if xy and ap.get('position'):
            if abs(ap['position'][0] - xy[0]) > 1e-5 or abs(ap['position'][1] - xy[1]) > 1e-5:
                okp = False
    check('players', okp, 'api=%s lua=%s' % ([(n, (v.get('online'), v.get('position'))) for n, v in api_p.items()], lua_p))
    check('players-no-pointer', all('ptr' not in k.lower() for p in ps.get('players', []) for k in p), str(ps)[:200])

    # research
    res = http('/research')
    rl = lua_once(
        'local f=game.forces.player local q=f.research_queue local o={} '
        'o[#o+1]="cur="..tostring(f.current_research and f.current_research.name) '
        'o[#o+1]="prog="..tostring(f.research_progress) '
        'for i=1,#q do o[#o+1]="q"..i.."="..q[i].name end rcon.print(table.concat(o,"|"))')
    lcur = lprog = None; lq = []
    for p in rl.split('|'):
        if p.startswith('cur='): lcur = p[4:]
        elif p.startswith('prog='): lprog = float(p[5:])
        elif p.startswith('q') and '=' in p: lq.append(p.split('=', 1)[1])
    check('research-queue', [x['name'] for x in res.get('queue', [])] == lq, str(res.get('queue')) + ' vs ' + str(lq))
    if lcur == 'nil':
        lcur = None
    check('research-current', res.get('current_research') == lcur, '%s vs %s' % (res.get('current_research'), lcur))
    check('research-progress', abs(res.get('progress_fraction', -1) - (lprog or 0)) < 1e-6,
          '%s vs %s' % (res.get('progress_fraction'), lprog))

    # proxy read-only
    try:
        req = urllib.request.Request(BASE + '/health', method='POST')
        urllib.request.urlopen(req, timeout=10)
        post_ok = False
    except urllib.error.HTTPError as he:
        post_ok = (he.code == 405)
    except Exception:
        post_ok = False
    check('proxy-readonly', post_ok, 'POST /health should return 405')

    # list classes in index that have no status handler yet
    hh = http('/handlers')
    handled = set(hh.get('status', []))
    missing = sorted(c for c in classes if c not in handled)
    print('UNSUPPORTED_CLASSES', missing)
    for cls in missing[:12]:
        j = http('/entities?class=%s&limit=1' % cls)
        if not j.get('entities'):
            continue
        u = j['entities'][0]['unit']
        s = lua_once('local e=nil for _,x in pairs(game.surfaces[1].find_entities_filtered{}) do if x.unit_number==%d then e=x; break end end rcon.print(tostring(e and e.status))' % u)
        print('MISSING_SAMPLE', cls, j['entities'][0].get('prototype'), 'Lua status', s)

    print('\nSUMMARY passes=%d fails=%d' % (passes, len(fails)))
    if fails:
        for n, d in fails: print('  FAILED:', n, d)
        sys.exit(1)

if __name__ == '__main__':
    main()