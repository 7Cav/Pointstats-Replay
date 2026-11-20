"""HLL Hall of fame: statistics over every recorded match.

Each finished match is summed up once in data/summaries/<server>__<match>.json
(rebuilt when the match files change). The Hall of fame adds those summaries up.
Player IDs stay on the server: the page only gets names and a short key.

Usage from the website (serve.py): hall_of_fame() -> dict for /api/hof
By hand:  python recorder/tools/hof.py   (prints a short summary)
"""

import hashlib
import json
import math
import re
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from build_replay import read_lines  # noqa: E402
from mapdata import MAPS, game_dir_key, load_configs, map_payload  # noqa: E402
import sites  # noqa: E402

ROOT = Path(__file__).resolve().parents[2]
SUMMARIES = ROOT / "data" / "summaries"
SUMMARY_VERSION = 5
ABILITY = re.compile(r"STRIKE|NAPALM|BOMBING RUN|STRAFING|PRECISION|SUPPLY DROP", re.I)
# weapon -> category (first match wins), Vietnam and WW2 names
WCAT = [
    ("ability", re.compile(r"STRIKE|NAPALM|BOMBING RUN|STRAFING|PRECISION|SUPPLY DROP", re.I)),
    ("tank", re.compile(r"\[(M48|T54|PT|M41|M551|Patton|Sheridan|M113)|CANNON|^T54$|^M48Patton$|KWK|\bQF\b|ZIS-5|76MM|75MM|88MM|50MM|37MM|20MM", re.I)),
    ("heli", re.compile(r"HELICOPTER|M60D|\[US Transport|\[UH|HUEY", re.I)),
    ("vmg", re.compile(r"\[|DSHK|DHSK|M2 BROWNING|M2A1|GAZ|M35|ZPU|ANTI-AIRCRAFT|COAXIAL|HULL", re.I)),
    ("mortar", re.compile(r"MORTAR|ARTILLERY|HOWITZER|M101|D-?30|POUNDER|150MM|122MM|155MM|105MM", re.I)),
    ("grenade", re.compile(r"^M61$|GRENADE|STIELHANDGRANATE|MILLS|RG-42|M67|TYPE 67|\bF1\b|MOLOTOV|M26", re.I)),
    ("mine", re.compile(r"MINE|CLAYMORE|TELLER|SATCHEL|DEMOLITION|CHARGE", re.I)),
    ("at", re.compile(r"RPG|M72|B40|BAZOOKA|PANZERSCHRECK|PANZERFAUST|PIAT|PTRS|BOYS|LAUNCHER|M79|M203|RECOILLESS|FIRESPOT|FLAME|LPO-50", re.I)),
    ("melee", re.compile(r"KNIFE|MACHETE|SHOVEL|PUNCH|SPATEN|SPADE|FAIRBAIRN|BAYONET CHARGE", re.I)),
]


def wcat(w: str) -> str:
    for c, rx in WCAT:
        if rx.search(w or ""):
            return c
    return "small"


STAT_COLS = ("kills", "deaths", "tks", "vkills", "vdestroyed", "combat", "offense", "defense", "support")


def points_destroyed(stats: list) -> dict:
    """Spawn points destroyed, read from the combat score (the same rule as the replay page):
    +50 an outpost, +150 a garrison or tunnel by hand, +100 from a distance. A jump bigger than
    the player's kills in the same 15 s can explain is cut into those amounts; a jump in a window
    where his "vehicles destroyed" count went up is left out (vehicles give similar points).
    Returns {player index: {"out": n, "gar": n}} (gar = garrisons and tunnels)."""
    out, last = {}, {}
    for line in stats:
        for r in line["s"]:
            p = last.get(r[0])
            last[r[0]] = r
            if not p:
                continue
            dk, dc = max(0, r[1] - p[1]), r[6] - p[6]
            if r[5] != p[5] or dc <= 0:
                continue
            kill_pts, left = 3 + 15 * dk, dc
            while left > kill_pts:
                b = next((v for v in (150, 100, 50) if v <= left), None)
                if not b:
                    break
                d = out.setdefault(r[0], {"out": 0, "gar": 0})
                d["out" if b == 50 else "gar"] += 1
                left -= b
    return out


def revives(frames: list, events: list, index: dict) -> tuple:
    """Revives (est., the same rule as the replay page): a player killed who comes back where he
    fell (within 15 m, 8 to 150 s later); given to the nearest medic of his team within 8 m of
    him in the 30 s before. Returns ({index: times revived}, {index: revives given})."""
    deaths = {}
    for e in events:
        if e.get("a") in ("KILL", "TEAM KILL") and index.get(e.get("p2")) is not None:
            deaths.setdefault(index[e["p2"]], []).append(e["t"])
    cands, pos, last, unit = [], {}, {}, {}
    for f in frames:
        t = f["t"]
        for u in f.get("u", []):
            unit[u[0]] = (u[1], u[2], u[3])
        for q in f["p"]:
            i = q[0]
            if len(q) == 4:
                xy = (q[1] * 10, q[2] * 10)
                if i not in pos and i in last:
                    gt, gx, gy = last[i]
                    gap = t - gt
                    if 8 <= gap < 150 and math.dist(xy, (gx, gy)) < 1500 \
                            and any(gt - 8 <= d <= t for d in deaths.get(i, [])):
                        cands.append({"i": i, "t": t, "xy": xy, "from": max(gt, t - 30), "team": (unit.get(i) or (None,))[0], "best": None})
                pos[i] = xy
                last[i] = (t, *xy)
            else:
                pos.pop(i, None)
    revived, given = {}, {}
    for c in cands:
        revived[c["i"]] = revived.get(c["i"], 0) + 1
    if cands:
        pos, unit, k = {}, {}, 0
        cands.sort(key=lambda c: c["from"])
        for f in frames:
            t = f["t"]
            for u in f.get("u", []):
                unit[u[0]] = (u[1], u[2], u[3])
            for q in f["p"]:
                if len(q) == 4:
                    pos[q[0]] = (q[1] * 10, q[2] * 10)
                else:
                    pos.pop(q[0], None)
            for c in cands:
                if c["from"] > t:
                    break
                if t > c["t"] + 2:
                    continue
                for i, xy in pos.items():
                    u = unit.get(i)
                    if i == c["i"] or not u or u[0] != c["team"] or u[2] != "medic":
                        continue
                    d = math.dist(xy, c["xy"])
                    if d <= 800 and (c["best"] is None or d < c["best"][1]):
                        c["best"] = (i, d)
        for c in cands:
            if c["best"]:
                given[c["best"][0]] = given.get(c["best"][0], 0) + 1
    return revived, given


def _sources(folder: Path) -> list:
    return [p for p in folder.iterdir() if p.is_file()]


def summarize(folder: Path, maps_cfg: dict | None = None) -> dict:
    """Everything the Hall of fame needs from one match."""
    meta = json.loads((folder / "meta.json").read_text(encoding="utf-8"))
    pfile = folder / "players.json"
    players = json.loads(pfile.read_text(encoding="utf-8")) if pfile.exists() else []
    frames = read_lines(folder, "frames.jsonl")
    events = read_lines(folder, "events.jsonl")
    stats = read_lines(folder, "stats.jsonl")
    teams = read_lines(folder, "teams.jsonl")
    index = {p["id"]: i for i, p in enumerate(players)}
    ysign = -1  # see maps.json player_y_sign; only distances are used here, so the sign does not matter

    P = {}
    def pl(i):
        if i not in P:
            p = players[i] if i < len(players) else {"id": f"?{i}", "name": f"(player {i})"}
            P[i] = {"id": p["id"], "name": p.get("name", ""), "clan": p.get("clan", ""), "team": {}, "roles": {},
                    "kills": 0, "deaths": 0, "tks": 0, "weapons": {}, "longest": 0, "cmd": 0, "alive": 0,
                    "lives": 0, "streak": 0, "level": p.get("level"), "plat": p.get("plat"), "hours": p.get("hours"),
                    "cat": {}, "far": 0, "close": 0, "life": 0, "dist": 0, "rival": 0, "victims": {}, "dbytk": 0, "destroyed": {}, "revives": 0, "revived": 0}
        return P[i]

    # positions and roles over time: time alive per role and team
    pos, unit, last_t, cur_streak, born, seen = {}, {}, None, {}, {}, {}
    kills = sorted((e for e in events if e.get("a") in ("KILL", "TEAM KILL")), key=lambda e: e["t"])
    ki = 0

    def do_kills(upto):
        nonlocal ki
        while ki < len(kills) and kills[ki]["t"] <= upto:
            e = kills[ki]; ki += 1
            k, v = index.get(e.get("p1")), index.get(e.get("p2"))
            if k is None or v is None:
                continue
            pv = pl(v); pv["deaths"] += 1
            cur_streak[v] = 0
            if k == v:
                continue
            pk = pl(k)
            if e["a"] == "TEAM KILL":
                pk["tks"] += 1; pv["dbytk"] += 1
                continue
            pk["kills"] += 1
            w = e.get("w") or "?"
            pk["weapons"][w] = pk["weapons"].get(w, 0) + 1
            c = wcat(w); pk["cat"][c] = pk["cat"].get(c, 0) + 1
            pk["victims"][v] = pk["victims"].get(v, 0) + 1
            if not ABILITY.search(w) and k in pos and v in pos:
                d0 = math.dist(pos[k], pos[v]) / 100
                if c == "small" and d0 >= 200 and d0 < 1500: pk["far"] += 1
                if c in ("small", "melee") and d0 < 10: pk["close"] += 1
            cur_streak[k] = cur_streak.get(k, 0) + 1
            pk["streak"] = max(pk["streak"], cur_streak[k])
            if not ABILITY.search(w) and k in pos and v in pos:
                d = math.dist(pos[k], pos[v]) / 100
                if d < 1500 and d > pk["longest"]:
                    pk["longest"] = round(d)

    for f in frames:
        t = f["t"]
        do_kills(t)
        if last_t is not None:
            dt = min(t - last_t, 15)
            for i in pos:
                u = unit.get(i)
                if not u:
                    continue
                p = pl(i)
                p["alive"] += dt
                p["roles"][u[2] or "?"] = p["roles"].get(u[2] or "?", 0) + dt
                p["team"][u[0]] = p["team"].get(u[0], 0) + dt
                if u[2] == "armycommander":
                    p["cmd"] += dt
        for u in f.get("u", []):
            unit[u[0]] = (u[1], u[2], u[3])
        for q in f["p"]:
            if len(q) == 4:
                np_ = (q[1] * 10, q[2] * 10 * ysign)
                if q[0] not in pos:
                    pl(q[0])["lives"] += 1; born[q[0]] = t
                elif t - seen.get(q[0], t) <= 15:
                    d = math.dist(pos[q[0]], np_) / 100   # metres moved (vehicles included), jumps ignored
                    if d / max(1, t - seen[q[0]]) < 90: pl(q[0])["dist"] += d
                pos[q[0]] = np_; seen[q[0]] = t
            else:
                if q[0] in pos and q[0] in born:
                    pl(q[0])["life"] = max(P[q[0]]["life"], t - born[q[0]])
                pos.pop(q[0], None)
        last_t = t
    do_kills(float("inf"))
    for i in pos:
        if i in born: pl(i)["life"] = max(P[i]["life"], (last_t or 0) - born[i])
    # spawn points destroyed: from the combat score when the match has a scoreboard,
    # otherwise estimated from where players spawned (the same rules as the replay page)
    game = meta.get("game") or "hllv"
    ww2 = game_dir_key(game) == "ww2"
    est, tunnels = [], {}
    try:
        cfg, sp = load_configs(game)
        tac = map_payload(meta.get("map_id") or "", cfg, sp)
        if tac and not tac.get("unavailable"):
            ys = int(cfg[tac["id"]].get("player_y_sign", cfg.get("player_y_sign", 1)))
            water = sites.load_water(tac["id"], cfg[tac["id"]], MAPS) if not ww2 else None
            est = list(sites.destroyed_sites(frames, events, stats, len(players), index, meta, tac, ys, water, ww2))
    except Exception as e:  # noqa: BLE001 - the rest of the summary still counts
        print(f"Hall of fame: no spawn points for {folder.name}: {e}", file=sys.stderr)
    by_points = points_destroyed(stats) if any(r[6] for line in stats for r in line["s"]) else None
    for di, kind, confirmed in est:
        if by_points is not None:
            if kind == "tunnel":
                tunnels[di] = tunnels.get(di, 0) + 1   # the score cannot tell a tunnel from a garrison: the map can
            if kind != "other" or not confirmed:
                continue
        d = pl(di)["destroyed"]; d[kind] = d.get(kind, 0) + 1
    for di, n in (by_points or {}).items():
        d = pl(di)["destroyed"]
        tun = 0 if ww2 else min(tunnels.get(di, 0), n["gar"])
        for kind, v in (("outpost", n["out"]), ("garrison", n["gar"] - tun), ("tunnel", tun)):
            if v:
                d[kind] = d.get(kind, 0) + v
    # revives (estimated)
    revived, given = revives(frames, events, index)
    for i, n in revived.items():
        pl(i)["revived"] = n
    for i, n in given.items():
        pl(i)["revives"] = n

    # the game's own scoreboard: last row of each player
    sb = {}
    for line in stats:
        for r in line["s"]:
            sb[r[0]] = r
    for i, r in sb.items():
        p = pl(i)
        p["sb"] = dict(zip(STAT_COLS, r[1:10]))
        if r[10]:
            p["level"] = r[10]
    for p in P.values():
        p["team"] = max(p["team"], key=p["team"].get) if p["team"] else None
        p["alive"] = round(p["alive"])
        p["roles"] = {k: round(v) for k, v in p["roles"].items() if v >= 30}
        p["cmd"] = round(p["cmd"])
        p["life"] = round(p["life"]); p["dist"] = round(p["dist"])
        p["rival"] = max(p.pop("victims").values(), default=0)
    score = meta.get("score") or {}
    winner = None
    if score and score.get("allies") is not None and meta.get("status") == "complete":
        a, b = score.get("allies", 0), score.get("axis", 0)
        winner = "allies" if a > b else "axis" if b > a else None
    return {
        "version": SUMMARY_VERSION,
        "server": meta.get("server"), "match": folder.name, "map_id": (meta.get("map_id") or "").split("_")[0],
        "map_name": meta.get("map_name"), "mode": meta.get("game_mode"), "start": meta.get("start_utc"),
        "duration": meta.get("duration_s") or 0, "status": meta.get("status"), "score": score, "winner": winner,
        "has_sb": bool(stats), "players": [p for p in P.values() if p["alive"] > 0 or p["kills"] or p["deaths"]],
    }


def summary_for(folder: Path) -> dict | None:
    """Cached summary of one match (rebuilt when the match changes)."""
    meta = json.loads((folder / "meta.json").read_text(encoding="utf-8"))
    if meta.get("status") == "recording":
        return None
    SUMMARIES.mkdir(parents=True, exist_ok=True)
    out = SUMMARIES / f"{folder.parent.name}__{folder.name}.json"
    newest = max(p.stat().st_mtime for p in _sources(folder))
    newest = max(newest, Path(__file__).stat().st_mtime)
    if out.exists() and out.stat().st_mtime >= newest:
        try:
            s = json.loads(out.read_text(encoding="utf-8"))
            if s.get("version") == SUMMARY_VERSION:
                return s
        except ValueError:
            pass
    s = summarize(folder)
    out.write_text(json.dumps(s, ensure_ascii=False), encoding="utf-8")
    return s


def hall_of_fame(data_dir: Path, server_names: dict | None = None, server: str | None = None, only: list | None = None) -> dict:
    """Add up every finished match (of one server, or of the servers in `only`, e.g. all the servers of one game).
    Returns what the Hall of fame page shows."""
    summaries = []
    for meta_path in sorted(data_dir.glob(f"{server or '*'}/*/meta.json")):
        if only is not None and meta_path.parent.parent.name not in only:
            continue
        try:
            s = summary_for(meta_path.parent)
        except Exception as e:  # noqa: BLE001 - one broken match must not hide the others
            print(f"Hall of fame: skipped {meta_path.parent}: {e}", file=sys.stderr)
            continue
        if s and s["players"]:
            summaries.append(s)
    key = lambda pid: hashlib.sha1(pid.encode()).hexdigest()[:10]   # short key, not the game ID
    players, records, maps = {}, [], {}
    for s in summaries:
        mref = {"server": s["server"], "match": s["match"], "map": s["map_name"], "start": s["start"], "mode": s["mode"]}
        mp = maps.setdefault(s["map_id"], {"map": s["map_name"], "matches": 0, "allies": 0, "axis": 0, "draw": 0, "duration": 0, "kills": 0})
        mp["matches"] += 1
        mp[s["winner"] or "draw"] += 1
        mp["duration"] += s["duration"]
        for p in s["players"]:
            mp["kills"] += p["kills"]
            k = key(p["id"])
            a = players.setdefault(k, {"key": k, "name": p["name"], "clan": p["clan"], "matches": 0, "wins": 0, "losses": 0,
                                       "kills": 0, "deaths": 0, "tks": 0, "alive": 0, "cmd": 0, "lives": 0, "weapons": {}, "roles": {},
                                       "sb": {c: 0 for c in STAT_COLS}, "sb_matches": 0, "longest": 0, "streak": 0, "best": 0,
                                       "level": None, "plat": None, "hours": None, "last": None, "history": [],
                                       "cat": {}, "far": 0, "close": 0, "life": 0, "dist": 0, "rival": 0, "dbytk": 0, "destroyed": {}, "max": {},
                                       "revives": 0, "revived": 0})
            a["name"], a["clan"] = p["name"], p["clan"] or a["clan"]   # latest name
            a["matches"] += 1
            if s["winner"] and p["team"]:
                a["wins" if p["team"] == s["winner"] else "losses"] += 1
            for f in ("kills", "deaths", "tks", "alive", "cmd", "lives"):
                a[f] += p[f]
            for w, n in p["weapons"].items():
                a["weapons"][w] = a["weapons"].get(w, 0) + n
            for r, sec in p["roles"].items():
                a["roles"][r] = a["roles"].get(r, 0) + sec
            if p.get("sb"):
                a["sb_matches"] += 1
                for c in STAT_COLS:
                    a["sb"][c] += p["sb"].get(c, 0)
            for f in ("far", "close", "dist", "dbytk", "revives", "revived"):
                a[f] += p.get(f, 0)
            for f in ("cat", "destroyed"):
                for kk, n in (p.get(f) or {}).items():
                    a[f][kk] = a[f].get(kk, 0) + n
            # best single match of each count ("Most ... in one match")
            one = {"deaths": p["deaths"], "tks": p["tks"], "far": p.get("far", 0), "close": p.get("close", 0), "dist": p.get("dist", 0),
                   "dbytk": p.get("dbytk", 0), "lives": p.get("lives", 0), "spawns": sum((p.get("destroyed") or {}).values()),
                   "revives": p.get("revives", 0), "revived": p.get("revived", 0),
                   **{"c_" + kk: n for kk, n in (p.get("cat") or {}).items()}, **{"d_" + kk: n for kk, n in (p.get("destroyed") or {}).items()},
                   **{"sb_" + kk: n for kk, n in (p.get("sb") or {}).items()}}
            for kk, n in one.items():
                if n and n > a["max"].get(kk, 0):
                    a["max"][kk] = n
            a["life"] = max(a["life"], p.get("life", 0))
            a["rival"] = max(a["rival"], p.get("rival", 0))
            a["longest"] = max(a["longest"], p["longest"])
            a["streak"] = max(a["streak"], p["streak"])
            a["best"] = max(a["best"], p["kills"])
            for f in ("level", "plat", "hours"):
                if p.get(f) is not None:
                    a[f] = p[f]
            a["last"] = max(a["last"] or "", s["start"] or "")
            a["history"].append({**mref, "team": p["team"], "won": (p["team"] == s["winner"]) if s["winner"] else None,
                                 "kills": p["kills"], "deaths": p["deaths"], "alive": p["alive"],
                                 "combat": (p.get("sb") or {}).get("combat"), "support": (p.get("sb") or {}).get("support")})
            # single-match records
            base = {"key": k, "name": p["name"], "team": p["team"], **mref}
            records.append({**base, "what": "kills", "v": p["kills"]})
            if p["longest"]:
                records.append({**base, "what": "longest", "v": p["longest"]})
            records.append({**base, "what": "streak", "v": p["streak"]})
            records.append({**base, "what": "deaths", "v": p["deaths"]})
            records.append({**base, "what": "tks", "v": p["tks"]})
            records.append({**base, "what": "life", "v": p.get("life", 0)})
            records.append({**base, "what": "melee", "v": (p.get("cat") or {}).get("melee", 0)})
            records.append({**base, "what": "spawns", "v": sum((p.get("destroyed") or {}).values())})
            records.append({**base, "what": "dist", "v": p.get("dist", 0)})
            if p["deaths"] and p["kills"] >= 10:
                records.append({**base, "what": "kd", "v": round(p["kills"] / p["deaths"], 2)})
            if p.get("sb"):
                for c in ("combat", "offense", "defense", "support"):
                    records.append({**base, "what": c, "v": p["sb"][c]})
    top = {}
    for what in ("kills", "longest", "streak", "kd", "combat", "offense", "defense", "support", "deaths", "tks", "life", "melee", "spawns", "dist"):
        top[what] = sorted((r for r in records if r["what"] == what and r["v"]), key=lambda r: -r["v"])[:1000]
    for a in players.values():
        a["history"].sort(key=lambda h: h["start"] or "", reverse=True)
        a["weapons"] = dict(sorted(a["weapons"].items(), key=lambda kv: -kv[1])[:12])
    return {
        "matches": len(summaries),
        "server": server,
        "servers": sorted(d.name for d in data_dir.iterdir() if d.is_dir()) if data_dir.exists() else [],
        "first": min((s["start"] for s in summaries if s["start"]), default=None),
        "last": max((s["start"] for s in summaries if s["start"]), default=None),
        "players": sorted(players.values(), key=lambda a: -a["kills"]),
        "records": top,
        "maps": sorted(maps.values(), key=lambda m: -m["matches"]),
        "server_names": server_names or {},
    }


if __name__ == "__main__":
    data = Path(sys.argv[1]) if len(sys.argv) > 1 else ROOT / "data" / "matches"
    h = hall_of_fame(data)
    print(f"{h['matches']} matches, {len(h['players'])} players")
    for a in h["players"][:10]:
        print(f"  {a['name']:24} {a['matches']:3} matches  {a['kills']:5} kills  {a['deaths']:5} deaths")
