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

ROOT = Path(__file__).resolve().parents[2]
SUMMARIES = ROOT / "data" / "summaries"
SUMMARY_VERSION = 3
ABILITY = re.compile(r"STRIKE|NAPALM|BOMBING RUN|STRAFING|PRECISION|SUPPLY DROP", re.I)
STAT_COLS = ("kills", "deaths", "tks", "vkills", "vdestroyed", "combat", "offense", "defense", "support")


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
                    "lives": 0, "streak": 0, "level": p.get("level"), "plat": p.get("plat"), "hours": p.get("hours")}
        return P[i]

    # positions and roles over time: time alive per role and team
    pos, unit, last_t, cur_streak = {}, {}, None, {}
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
                pk["tks"] += 1
                continue
            pk["kills"] += 1
            w = e.get("w") or "?"
            pk["weapons"][w] = pk["weapons"].get(w, 0) + 1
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
                if q[0] not in pos:
                    pl(q[0])["lives"] += 1
                pos[q[0]] = (q[1] * 10, q[2] * 10 * ysign)
            else:
                pos.pop(q[0], None)
        last_t = t
    do_kills(float("inf"))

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
                                       "level": None, "plat": None, "hours": None, "last": None, "history": []})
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
            if p["deaths"] and p["kills"] >= 10:
                records.append({**base, "what": "kd", "v": round(p["kills"] / p["deaths"], 2)})
            if p.get("sb"):
                for c in ("combat", "offense", "defense", "support"):
                    records.append({**base, "what": c, "v": p["sb"][c]})
    top = {}
    for what in ("kills", "longest", "streak", "kd", "combat", "offense", "defense", "support"):
        top[what] = sorted((r for r in records if r["what"] == what and r["v"]), key=lambda r: -r["v"])[:10]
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
