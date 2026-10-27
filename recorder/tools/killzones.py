"""Frequent kill zones around each strongpoint, from every recorded match.

For each match, the active strongpoint of each sector is guessed like in the replays
(where players spent their time). Every kill whose victim died within 300 m of an
active strongpoint is counted in a 20 m square, per team of the victim.
Commander abilities (strikes, napalm...) are left out.

Used by the website (Maps page, private site only): /api/killzones?map=<map id>
The result is cached in data/killzones/<map>.json and rebuilt when matches change.
"""

import json
import re
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from mapdata import WW2_MAP_ALIASES, game_dir_key, load_configs, map_payload  # noqa: E402
from build_replay import detect_active, read_lines  # noqa: E402

ROOT = Path(__file__).resolve().parents[2]
CACHE = ROOT / "data" / "killzones"
CELL = 2000        # 20 m
RADIUS = 30000     # 300 m around the strongpoint
ABILITY = re.compile(r"STRIKE|NAPALM|BOMBING RUN|STRAFING|SUPPLY DROP", re.I)


def match_folders(data_dir: Path, map_id: str) -> list:
    out = []
    for meta in data_dir.glob("*/*/meta.json"):
        try:
            m = json.loads(meta.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        base = (m.get("map_id") or "").split("_")[0].lower()
        if WW2_MAP_ALIASES.get(base, base) == map_id and m.get("status") != "recording" \
                and (m.get("game_mode") or "warfare") == "warfare":
            out.append(meta.parent)
    return sorted(out)


def one_match(folder: Path, tac: dict, measured: bool, ysign: int) -> tuple:
    """(active strongpoint names, [(x, y, victim team), ...]) for one match."""
    players = json.loads((folder / "players.json").read_text(encoding="utf-8")) if (folder / "players.json").exists() else []
    index = {p["id"]: i for i, p in enumerate(players)}
    frames = read_lines(folder, "frames.jsonl")
    events = read_lines(folder, "events.jsonl")
    act = detect_active(tac["sectors"], frames, measured, ysign)
    active = [tac["sectors"][si]["strongpoints"][a["i"]] for si, a in enumerate(act) if a.get("i") is not None]
    kills = sorted((e["t"], index[e["p2"]]) for e in events
                   if e.get("a") == "KILL" and e.get("p2") in index and not ABILITY.search(e.get("w") or ""))
    out, pos, team, k = [], {}, {}, 0
    for f in frames + [{"t": float("inf"), "p": []}]:
        # kills before this frame: the victim is where he was last seen
        while k < len(kills) and kills[k][0] < f["t"]:
            t, v = kills[k]
            if v in pos and t - pos[v][2] <= 10 and team.get(v) in ("allies", "axis"):
                out.append((pos[v][0], pos[v][1], team[v]))
            k += 1
        for u in f.get("u", []):
            team[u[0]] = u[1]
        for p in f["p"]:
            if len(p) == 4:
                pos[p[0]] = (p[1] * 10, p[2] * 10 * ysign, f["t"])
    return active, out


def kill_zones(data_dir: Path, map_id: str, game: str = "hllv") -> dict:
    maps_cfg, sp = load_configs(game)
    tac = map_payload(map_id, maps_cfg, sp)
    if not tac:
        return {"matches": 0, "points": {}}
    folders = match_folders(data_dir, tac["id"])
    sig = [f"{f.parent.name}/{f.name}:{int((f / 'meta.json').stat().st_mtime)}" for f in folders]
    spf = ROOT / "maps" / ("ww2/strongpoints.json" if game_dir_key(game) == "ww2" else "strongpoints.json")
    sig.append("sp:" + str(int(spf.stat().st_mtime)))
    cache = CACHE / (f"ww2_{tac['id']}.json" if game_dir_key(game) == "ww2" else f"{tac['id']}.json")
    if cache.exists():
        try:
            c = json.loads(cache.read_text(encoding="utf-8"))
            if c.get("sig") == sig:
                return c["data"]
        except (OSError, ValueError):
            pass
    measured = "measured" in sp.get(tac["id"], {}).get("positions_status", "")
    ysign = int(maps_cfg[tac["id"]].get("player_y_sign", maps_cfg.get("player_y_sign", 1)))
    points = {}
    for folder in folders:
        try:
            active, deaths = one_match(folder, tac, measured, ysign)
        except Exception:   # a damaged recording must not break the page
            continue
        for p in active:
            P = points.setdefault(p["name"], {"matches": 0, "cells": {}})
            P["matches"] += 1
            for x, y, tm in deaths:
                if (x - p["x"]) ** 2 + (y - p["y"]) ** 2 > RADIUS ** 2:
                    continue
                key = (int(x // CELL), int(y // CELL))
                c = P["cells"].setdefault(key, [0, 0])
                c[0 if tm == "allies" else 1] += 1
    data = {"matches": len(folders), "cell": CELL, "points": {
        name: {"matches": P["matches"], "cells": [[kx * CELL + CELL // 2, ky * CELL + CELL // 2, us, nva]
                                                   for (kx, ky), (us, nva) in P["cells"].items()]}
        for name, P in points.items()}}
    CACHE.mkdir(parents=True, exist_ok=True)
    cache.write_text(json.dumps({"sig": sig, "data": data}, ensure_ascii=False, separators=(",", ":")), encoding="utf-8")
    return data


if __name__ == "__main__":
    d = kill_zones(ROOT / "data" / "matches", sys.argv[1] if len(sys.argv) > 1 else "wdeve")
    print(d["matches"], "matches;", {k: (v["matches"], sum(c[2] + c[3] for c in v["cells"])) for k, v in d["points"].items()})
