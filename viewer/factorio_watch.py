#!/usr/bin/env python3
# -*- coding: utf-8 -*-
# Optional local watcher: research done/stall + alerts + auto-next.
# Uses viewer-shaped payload; push endpoint and group are configured via environment variables.
import json, os, socket, struct, time, sys

OUT_DIR = os.environ.get("FACTORIO_VIEWER_ROOT", "/var/lib/factorio-viewer")
MSTATE = os.path.join(OUT_DIR, "machines.json")
AUTO_NEXT_DEFAULT = {"enabled": False, "prefer_cheap": True}
STALL_DEFAULT = {"minutes": 20}

def rcon(cmd, timeout=30):
    s = socket.create_connection(("127.0.0.1", int(os.environ.get("FACTORIO_RCON_PORT", "34198"))), timeout)
    s.settimeout(timeout)
    rid = [0]
    def send(t, b):
        rid[0] += 1
        p = struct.pack("<ii", rid[0], t) + b.encode() + b"\x00\x00"
        s.sendall(struct.pack("<i", len(p)) + p)
    def recv():
        h = s.recv(4)
        if len(h) < 4:
            return ""
        (ln,) = struct.unpack("<i", h)
        buf = b""
        while len(buf) < ln:
            c = s.recv(ln - len(buf))
            if not c:
                break
            buf += c
        return buf[8:-2].decode("utf-8", "replace")
    try:
        send(3, os.environ.get("FACTORIO_RCON_PASSWORD", "")); recv()
        send(2, cmd)
        return recv()
    finally:
        s.close()


DEFAULT_RULES = [
    {"id": "power-load", "type": "power", "load_pct": 95, "max": 2, "interval": 1800,
     "enabled": True, "desc": "电力负载超过 95%"},
    {"id": "ore-iron", "type": "ore", "name": "iron-ore", "pct": 20, "max": 3, "interval": 3600,
     "enabled": True, "desc": "铁矿剩余低于基线 20%"},
    {"id": "ore-copper", "type": "ore", "name": "copper-ore", "pct": 20, "max": 3, "interval": 3600,
     "enabled": True, "desc": "铜矿剩余低于基线 20%"},
    {"id": "ore-coal", "type": "ore", "name": "coal", "pct": 15, "max": 3, "interval": 3600,
     "enabled": True, "desc": "煤矿剩余低于基线 15%"},
    {"id": "box-iron", "type": "container", "unit": 4605, "item": "iron-plate",
     "pct": 20, "max": 3, "interval": 1800, "enabled": False,
     "desc": "仓库铁板低于容量 20%"},
    {"id": "stop-assembler", "type": "machine_stopped", "types": ["assembling-machine"],
     "minutes": 10, "max": 3, "interval": 1800, "enabled": False,
     "desc": "组装机连续停机超过 10 分钟"},
]



def _load(path, default):
    try:
        with open(path, "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return default



def _save(path, obj):
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(obj, f, ensure_ascii=False, indent=1)
    os.replace(tmp, path)



def _push(text):
    import urllib.request
    body = json.dumps({"group": os.environ.get("FACTORIO_NOTIFY_GROUP", ""), "text": text}, ensure_ascii=False).encode()
    req = urllib.request.Request(os.environ.get("FACTORIO_NOTIFY_PUSH_URL", "http://127.0.0.1:8092/push"), data=body,
                                 headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=20) as r:
            return json.load(r)
    except Exception as e:
        print("[alert] push failed:", str(e)[:160], flush=True)
        return {"ok": False, "error": str(e)}



def _llm_alert(facts):
    import urllib.request
    sys_p = ("你是游戏服务器的管家，性格活泼但说话简洁。根据告警数据写一条 QQ 群播报："
             "开头一句话说清发生了什么，中间给关键数字，最后一句给出可执行建议。"
             "最多 120 字，不要用 markdown 标题，不要编造数据。")
    body = json.dumps({"messages": [
        {"role": "system", "content": sys_p},
        {"role": "user", "content": json.dumps(facts, ensure_ascii=False)}],
        "tier": "query", "max_tokens": 300}, ensure_ascii=False).encode()
    req = urllib.request.Request(os.environ.get("FACTORIO_LLM_URL", "http://127.0.0.1:8091/llm"), data=body,
                                 headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=40) as r:
            d = json.load(r)
        return (d.get("content") or "").strip()
    except Exception as e:
        print("[alert] llm failed:", str(e)[:120], flush=True)
        return ""



def _update_machines(payload):
    """记录当前处于停机状态的机器及其起始时间"""
    prev = _load(MSTATE, {})
    now = time.time()
    cur = {}
    for e in payload["ents"]:
        if e[2] not in (2, 3, 4):
            continue
        st = e[5] or ""
        if st in ("working", "normal"):
            continue
        u = str(e[3])
        cur[u] = {"since": prev.get(u, {}).get("since", now),
                  "n": e[4], "s": st, "x": e[0], "y": e[1]}
    _save(MSTATE, cur)
    return cur



def _eval_container(rule, payload):
    want_id = rule.get("id_num") or rule.get("unit") or rule.get("container")
    item = rule.get("item")
    pct_lim = rule.get("pct", 20)
    for e in payload["ents"]:
        if e[2] != 1:
            continue
        if want_id is not None and str(e[3]) != str(want_id):
            continue
        inv = e[7]
        if not inv:
            continue
        total_slots, used, lst = inv[0], inv[1], (inv[2] or [])
        amt = 0
        for slot, name, cnt in lst:
            if item and name == item:
                amt += cnt
        if item:
            stack = (payload.get("items") or {}).get(item) or 50
            cap = total_slots * stack
            pct = amt / cap * 100 if cap else 0
            if pct <= pct_lim:
                return {"kind": "container", "unit": e[3], "name": e[4],
                        "item": item, "amount": amt, "capacity": cap,
                        "pct": round(pct, 1), "used_slots": used, "slots": total_slots}
        else:
            pct = used / total_slots * 100 if total_slots else 0
            if pct >= pct_lim:
                return {"kind": "container_full", "unit": e[3], "name": e[4],
                        "used_slots": used, "slots": total_slots, "pct": round(pct, 1)}
    return None



def _eval_machines(rule, mstate):
    mins_lim = rule.get("minutes", 10)
    types = rule.get("types") or []
    now = time.time()
    hits = []
    for u, info in mstate.items():
        if types and not any(t in info["n"] for t in types):
            continue
        mins = (now - info["since"]) / 60.0
        if mins >= mins_lim:
            hits.append({"unit": int(u), "name": info["n"], "status": info["s"],
                         "stopped_min": round(mins, 1), "x": info.get("x"), "y": info.get("y")})
    if not hits:
        return None
    hits.sort(key=lambda h: -h["stopped_min"])
    return {"kind": "machine_stopped", "count": len(hits),
            "minutes": mins_lim, "worst": hits[:5]}



def _stall_report(tech, tech_zh, stall_min, research, payload, zh):
    """收集卡住现场信息并让模型诊断"""
    items = payload.get("items") or {}
    inv = (payload.get("stats") or {}).get("inv") or {}
    flow_out = (payload.get("flow") or {}).get("out") or {}
    # science packs for this tech
    packs = []
    t = (payload.get("techs") or {}).get(tech) or {}
    for pair in (t.get("ing") or []):
        try:
            nm, amt = pair[0], pair[1]
        except Exception:
            continue
        packs.append({"pack": (zh.get("item-name") or {}).get(nm, nm),
                      "per_unit": amt,
                      "stock": int(inv.get(nm, 0)),
                      "rate_per_min": round(float(flow_out.get(nm, 0)), 2)})
    labs = research.get("labs")
    facts = {
        "kind": "research_stalled",
        "tech": tech_zh,
        "tech_id": tech,
        "stalled_minutes": round(stall_min, 1),
        "progress_pct": round((research.get("progress") or 0) * 100, 2),
        "remaining_packs": research.get("count"),
        "labs": labs,
        "lab_speed": research.get("lab_researching_speed"),
        "lab_bonus": research.get("lab_speed"),
        "science_packs": packs,
        "research_queue": research.get("queue"),
    }
    sys_p = ("你是异星工厂服务器的运维助手。研究卡住了，请根据数据判断最可能的原因并给出建议。"
             "常见原因：缺某种科研瓶（stock 为 0 且 rate 为 0）、实验室没通电/没在研究、"
             "物流堵塞、科研瓶生产链断裂。用简洁中文，先说结论再说建议，不超过 150 字。")
    import urllib.request
    body = json.dumps({"messages": [
        {"role": "system", "content": sys_p},
        {"role": "user", "content": json.dumps(facts, ensure_ascii=False)}],
        "tier": "query", "max_tokens": 320}, ensure_ascii=False).encode()
    req = urllib.request.Request(os.environ.get("FACTORIO_LLM_URL", "http://127.0.0.1:8091/llm"), data=body,
                                 headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=40) as r:
            d = json.load(r)
        return (d.get("content") or "").strip()
    except Exception as e:
        print("[research] stall llm failed:", str(e)[:120], flush=True)
        return ""



def check_research_stall(research, payload, zh):
    """研究进度长时间不动 -> 汇报一次"""
    if not notify_enabled("research_stall"):
        return 0
    sf = os.path.join(OUT_DIR, "research_stall.json")
    cfg = _load(os.path.join(OUT_DIR, "stall_config.json"), {})
    if not cfg:
        _save(os.path.join(OUT_DIR, "stall_config.json"), STALL_DEFAULT)
        cfg = STALL_DEFAULT
    limit = float(cfg.get("minutes", 20))
    st = _load(sf, {})
    cur = research.get("current")
    prog = float(research.get("progress") or 0)
    now = time.time()
    if not cur:
        _save(sf, {})
        return 0
    if st.get("tech") != cur:
        _save(sf, {"tech": cur, "prog": prog, "since": now, "last_change": now, "reported": False})
        return 0
    if abs(prog - float(st.get("prog") or 0)) > 0.0005:
        st["last_change"] = now
        st["prog"] = prog
        st["reported"] = False
        _save(sf, st)
        return 0
    stalled_min = (now - float(st.get("last_change") or now)) / 60.0
    if stalled_min < limit or st.get("reported"):
        _save(sf, st)
        return 0
    tech_zh = (zh.get("technology-name") or {}).get(cur, cur)
    text = _stall_report(cur, tech_zh, stalled_min, research, payload, zh)
    if not text:
        text = "研究【%s】已 %d 分钟没进展（进度 %.1f%%），建议检查科研瓶供应和实验室状态。" % (
            tech_zh, int(stalled_min), prog * 100)
    _push("**研究卡住了**\n" + text)
    if notify_enabled('game_print') and players_online() > 0:
        game_print("研究卡住：" + tech_zh + " 已 %d 分钟无进展" % int(stalled_min), "yellow")
    st["reported"] = True
    _save(sf, st)
    print("[research] stalled %s (%.1f min) -> push" % (cur, stalled_min), flush=True)
    return 1



def _research_available_packs(payload):
    st = payload.get("stats") or {}
    inv = st.get("inv_all") or st.get("inv") or {}
    flow = payload.get("flow") or {}
    out = flow.get("out") or {}
    cum = flow.get("out_counts") or {}
    avail = set()
    for k in set(inv) | set(out) | set(cum):
        if (inv.get(k) or 0) > 0 or (out.get(k) or 0) > 0 or (cum.get(k) or 0) > 0:
            avail.add(k)
    return avail


def auto_next_research(research, techs, payload=None):
    """Queue one research when idle: only techs whose research packs are
    available (stock/production) and allowed by the config; optional infinite."""
    cf = os.path.join(OUT_DIR, "auto_next.json")
    cfg = _load(cf, {})
    if not cfg:
        _save(cf, AUTO_NEXT_DEFAULT)
        cfg = AUTO_NEXT_DEFAULT
    if not cfg.get("enabled"):
        return 0
    if research.get("current"):
        return 0
    q = research.get("queue") or []
    if q:
        return 0
    # web queue pending? don't compete with it
    try:
        wq = _load(os.path.join(OUT_DIR, "research_queue.json"), [])
        if isinstance(wq, list) and wq:
            return 0
    except Exception:
        pass
    payload = payload or {}
    avail = _research_available_packs(payload)
    all_ing = set()
    for t in techs.values():
        if not isinstance(t, dict):
            continue
        for ing in (t.get("ing") or []):
            try:
                all_ing.add(ing[0])
            except Exception:
                pass
    sel = cfg.get("packs")
    if isinstance(sel, list):
        allowed = set(sel) & avail
    else:
        allowed = all_ing & avail
    names = research.get("names")
    if isinstance(names, list) and names:
        researched = set(names)
    else:
        researched = set(k for k, v in techs.items() if isinstance(v, dict) and v.get("r"))
    infinite = set(research.get("infinite") or [])
    allow_inf = bool(cfg.get("allow_infinite"))
    cands = []
    for name, t in techs.items():
        if not isinstance(t, dict):
            continue
        if t.get("tr"):
            continue
        if name in researched:
            continue
        if not t.get("e"):
            continue
        if (name in infinite) and not allow_inf:
            continue
        ps = t.get("p") or []
        if not all(p in researched for p in ps):
            continue
        ings = set()
        for ing in (t.get("ing") or []):
            try:
                ings.add(ing[0])
            except Exception:
                pass
        if not ings or not ings.issubset(allowed):
            continue
        cands.append((t.get("n") or 9999, name))
    if not cands:
        return 0
    cands.sort()
    pick = cands[0][1]
    try:
        out = rcon("/sc rcon.print(tostring(game.forces[1].add_research('%s')))" % pick.replace("'", ""))
        if "true" in (out or "").lower():
            print("[research] auto-next: %s" % pick, flush=True)
            return 1
        print("[research] auto-next rejected: %s (%s)" % (pick, (out or "")[:60]), flush=True)
    except Exception as e:
        print("[research] auto-next failed:", str(e)[:120], flush=True)
    return 0


def check_research_done(research, zh):
    """检测研究完成（上一次有当前研究，这次为 nil 或被替换），推送通知"""
    if not notify_enabled("research_done"):
        return 0
    sf = os.path.join(OUT_DIR, "research_state.json")
    st = _load(sf, {})
    last = st.get("current")
    cur = research.get("current")
    st["current"] = cur
    _save(sf, st)
    if not last or last == cur:
        return 0
    # completed: last is no longer the current research
    tech_zh = (zh.get("technology-name") or {}).get(last, last)
    desc = (zh.get("technology-description") or {}).get(last, "")
    facts = {
        "kind": "research_done",
        "tech": tech_zh,
        "tech_id": last,
        "description": desc[:120],
        "researched": research.get("researched"),
        "total": research.get("total"),
        "labs": research.get("labs"),
        "next": (cur and (zh.get("technology-name") or {}).get(cur, cur)) or "无（队列空闲）",
    }
    text = _llm_alert(facts)
    if not text:
        text = "研究完成：【%s】。当前进度 %s/%s，下一个：%s。" % (
            tech_zh, research.get("researched"), research.get("total"), facts["next"])
    _push("**研究完成**\n" + text)
    if notify_enabled('game_print') and players_online() > 0:
        game_print("研究完成：" + tech_zh, "green")
    print("[research] done: %s -> push" % last, flush=True)
    return 1



def check_alerts(payload):
    if not notify_enabled("alerts"):
        return 0
    rules_path = os.path.join(OUT_DIR, "rules.json")
    rules = _load(rules_path, None)
    if isinstance(rules, dict):
        rules = rules.get("rules")
    if rules is None:
        _save(rules_path, DEFAULT_RULES)
        rules = DEFAULT_RULES
    alerts = _load(os.path.join(OUT_DIR, "alerts.json"), {})
    baseline = _load(os.path.join(OUT_DIR, "baseline.json"), {})
    now = time.time()
    ores = payload["stats"]["ores"] or {}
    for k, v in ores.items():
        baseline.setdefault(k, v["total"])
    _save(os.path.join(OUT_DIR, "baseline.json"), baseline)

    mstate = _update_machines(payload)
    fired = []
    for r in rules:
        if not r.get("enabled", True):
            continue
        rid = r.get("id") or r.get("type")
        st = alerts.get(rid, {"count": 0, "last": 0})
        if st.get("count", 0) >= r.get("max", 3):
            continue
        if now - st.get("last", 0) < r.get("interval", 1800):
            continue
        t = r.get("type")
        fact = None
        if t == "power":
            act = payload["actual"]["consumed"]
            cap = max(1, payload["cap"]["total"])
            pct = act / cap * 100
            if pct >= r.get("load_pct", 95):
                fact = {"kind": "power", "load_pct": round(pct, 1),
                        "actual_mw": round(act / 1e6, 2), "capacity_mw": round(cap / 1e6, 2)}
        elif t == "ore":
            name = r.get("name")
            cur = (ores.get(name) or {}).get("total")
            b0 = baseline.get(name)
            if cur is not None and b0:
                pct = cur / b0 * 100
                if pct <= r.get("pct", 20):
                    fact = {"kind": "ore", "ore": name, "remain_pct": round(pct, 1),
                            "remain": cur, "baseline": b0,
                            "tiles": (ores.get(name) or {}).get("tiles")}
        elif t == "container":
            fact = _eval_container(r, payload)
        elif t == "machine_stopped":
            fact = _eval_machines(r, mstate)
        if fact:
            fired.append([r, fact, st])

    if not fired:
        return 0

    # one message for all fired rules
    facts = {"alerts": [f[1] for f in fired],
             "power_now_mw": round(payload["actual"]["consumed"] / 1e6, 2),
             "capacity_mw": round(payload["cap"]["total"] / 1e6, 2),
             "inv_top": dict(list((payload["stats"]["inv"] or {}).items())[:5])}
    text = _llm_alert(facts)
    if not text:
        parts = []
        for r, f, _ in fired:
            if f["kind"] == "power":
                parts.append("电力负载 %.1f%%（%.2f/%.2f MW）" % (f["load_pct"], f["actual_mw"], f["capacity_mw"]))
            else:
                parts.append("%s 只剩 %.1f%%（%d 格 / %.0f）" % (f["ore"], f["remain_pct"], f["tiles"] or 0, f["remain"]))
        text = "【告警】" + "；".join(parts) + "。建议尽快处理。"
    msg = "**基地告警**\n" + text
    res = _push(msg)
    print("[alert] fired=%d push=%s" % (len(fired), res.get("ok")), flush=True)
    for r, f, st in fired:
        st["count"] = st.get("count", 0) + 1
        st["last"] = now
        alerts[r.get("id") or r.get("type")] = st
    _save(os.path.join(OUT_DIR, "alerts.json"), alerts)
    return len(fired)



def game_print(text, color="aqua"):
    """把消息发到游戏内聊天（仅当有玩家在线时由调用方决定）"""
    try:
        safe = str(text).replace("'", " ").replace("[", "(").replace("]", ")").replace("\n", " ")
        rcon('/sc game.print("[color=%s][AI] %s[/color]")' % (color, safe[:200]))
        return True
    except Exception as e:
        print("[game_print] failed:", str(e)[:120], flush=True)
        return False



def players_online():
    try:
        out = rcon('/sc rcon.print(#game.connected_players)')
        return int((out or "0").strip().split()[0])
    except Exception:
        return 0



def notify_cfg():
    return _load(os.path.join(OUT_DIR, "notify_config.json"), {})



def notify_enabled(kind):
    cfg = notify_cfg()
    return bool(cfg.get(kind, True))


def run_watch(payload, zh):
    r = payload.get("research") or {}
    techs = {}
    try:
        techs = _load(os.environ.get("FACTORIO_TECHS_FILE", os.path.join(OUT_DIR, "techs.json")), {})
        if not isinstance(techs, dict):
            techs = {}
    except Exception:
        techs = {}
    payload.setdefault("techs", techs)
    for label, fn in (("done", lambda: check_research_done(r, zh)),
                      ("stall", lambda: check_research_stall(r, payload, zh)),
                      ("next", lambda: auto_next_research(r, techs, payload)),
                      ("alerts", lambda: check_alerts(payload))):
        try:
            fn()
        except Exception as e:
            print("[watch] %s err: %s" % (label, str(e)[:160]), flush=True)
