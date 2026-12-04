"""Build a stand-alone replay page (one .html file) for a recorded match.

Usage, from the project folder:
  python recorder/tools/build_replay.py                  (latest match)
  python recorder/tools/build_replay.py <match folder>

The page is written to data/replays/<match>.html. Open it in any browser.
It contains the map image and the match data; no server needed.
Player IDs are left out: only names and clan tags are included.
"""

import base64
import hashlib
import json
import lzma
import math
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from mapdata import game_dir_key, load_configs, map_payload  # noqa: E402

ROOT = Path(__file__).resolve().parents[2]
MATCHES = ROOT / "data" / "matches"
MAPS = ROOT / "maps"
TEMPLATE = ROOT / "web" / "viewer.html"
OUT = ROOT / "data" / "replays"


def read_lines(folder: Path, name: str) -> list:
    """Read a .jsonl (or .jsonl.xz) file. A match still being recorded can end with
    a half-written line: such lines are skipped."""
    for path, opener in ((folder / (name + ".xz"), lzma.open), (folder / name, open)):
        if path.exists():
            out = []
            with opener(path, "rt", encoding="utf-8") as f:
                for line in f:
                    if line.strip():
                        try:
                            out.append(json.loads(line))
                        except ValueError:
                            pass
            return out
    return []


def detect_active(sectors: list, frames: list, measured: bool, ysign: int = 1,
                  events: list | None = None, index: dict | None = None, us_side: str = "left to right",
                  warfare: bool = True) -> list:
    """Guess the active strongpoint of each sector. Returns, per sector,
    {"i": index or None, "conf": 0..1, "why": "..."}.

    Warfare with a score history: a sector is only looked at while it could be captured
    (the next sector of either team, from the score). In those moments it counts
      - the kills, by where the victim was (closer to a point = more weight), and
      - the capturing team's players inside each circle in the 2 minutes before a capture.
    A sector nobody could capture during the match, or with too little fighting, stays
    unknown ("?" with every possible point) rather than showing a wrong guess.
    Otherwise (Offensive, Skirmish, old recordings): where players spent time."""
    scores = [e for e in (events or []) if e.get("a") == "SCORE" and e.get("us") is not None]
    scores.sort(key=lambda e: e["t"])
    if not (warfare and scores and sectors):
        return _detect_by_presence(sectors, frames, measured, ysign)
    n = len(sectors)
    centre = [((s["area"][0][0] + s["area"][1][0]) / 2, (s["area"][0][1] + s["area"][1][1]) / 2) for s in sectors]
    key = {"left to right": lambda c: c[0], "right to left": lambda c: -c[0],
           "bottom to top": lambda c: c[1], "top to bottom": lambda c: -c[1]}.get(us_side, lambda c: c[0])
    order = sorted(range(n), key=lambda i: key(centre[i]))      # from the US/Allied side to the other side

    def owners(e):
        us = min(n, int(e["us"])); ax = min(n - us, int(e["nva"]))
        own = ["N"] * n
        for k, si in enumerate(order):
            own[si] = "U" if k < us else ("A" if k >= n - ax else "N")
        return own

    def capturable(e):
        us = min(n, int(e["us"])); ax = min(n - us, int(e["nva"]))
        out = set()
        if us < n:
            out.add(order[us])
        if ax < n:
            out.add(order[n - 1 - ax])
        return out

    end = max([f["t"] for f in frames[-1:]] + [scores[-1]["t"]])
    windows = [[] for _ in range(n)]
    for k, e in enumerate(scores):
        t1 = scores[k + 1]["t"] if k + 1 < len(scores) else end
        for si in capturable(e):
            windows[si].append((e["t"], t1))
    captures = []                                   # (sector, time, team that took it)
    for a, b in zip(scores, scores[1:]):
        oa, ob = owners(a), owners(b)
        for si in range(n):
            if oa[si] != ob[si]:
                captures.append((si, b["t"], ob[si] if ob[si] != "N" else ("A" if oa[si] == "U" else "U")))

    pts = [(si, j, p["x"], p["y"], p["r"], max(6000.0, 2.0 * p["r"]))
           for si, s in enumerate(sectors) for j, p in enumerate(s["strongpoints"])]
    kill_w = {(si, j): 0.0 for si, j, *_ in pts}
    cap_w = {(si, j): 0.0 for si, j, *_ in pts}
    in_window = lambda si, t: any(a <= t <= b for a, b in windows[si])

    kills = []
    for e in events or []:
        if e.get("a") in ("KILL", "TEAM KILL") and (index or {}).get(e.get("p2")) is not None:
            kills.append((e["t"], index[e["p2"]]))
    kills.sort()
    pos, last, team = {}, {}, {}                     # current position, last known (t, x, y), team
    ki, prev_t = 0, None
    for f in frames:
        t = f["t"]
        while ki < len(kills) and kills[ki][0] <= t:
            kt, v = kills[ki]
            ki += 1
            lp = last.get(v)
            if not lp or kt - lp[0] > 15:
                continue
            x, y = lp[1], lp[2]
            for si, j, px, py, r, sg in pts:
                if in_window(si, kt):
                    d2 = (x - px) ** 2 + (y - py) ** 2
                    if d2 < 9 * sg * sg:
                        kill_w[(si, j)] += math.exp(-d2 / (2 * sg * sg))
        if prev_t is not None and pos:
            dt = min(t - prev_t, 10.0)
            for si, ct, tm in captures:
                if ct - 120 <= t <= ct:
                    for i, (x, y) in pos.items():
                        if team.get(i) != tm:
                            continue
                        for psi, j, px, py, r, sg in pts:
                            if psi == si and (x - px) ** 2 + (y - py) ** 2 <= (1.3 * r) ** 2:
                                cap_w[(si, j)] += dt * 0.25
        for u in f.get("u", []):
            team[u[0]] = {"allies": "U", "axis": "A"}.get(u[1])
        for p in f["p"]:
            if len(p) == 4:
                pos[p[0]] = (p[1] * 10, p[2] * 10 * ysign)
                last[p[0]] = (t, *pos[p[0]])
            else:
                pos.pop(p[0], None)
        prev_t = t

    out = []
    for si, s in enumerate(sectors):
        if not windows[si]:
            out.append({"i": None, "conf": 0, "why": "not contested"})
            continue
        w = [kill_w[(si, j)] + cap_w[(si, j)] for j in range(len(s["strongpoints"]))]
        ranked = sorted(range(len(w)), key=w.__getitem__, reverse=True)
        best, second = w[ranked[0]], (w[ranked[1]] if len(w) > 1 else 0.0)
        if best < 50 or best < 2 * second:          # too little fighting, or no clear winner
            out.append({"i": None, "conf": 0, "why": "too little fighting"})
        else:
            out.append({"i": ranked[0], "conf": round(best / (sum(w) or 1), 2), "why": "fights"})
    return out


def _detect_by_presence(sectors: list, frames: list, measured: bool, ysign: int = 1) -> list:
    """Guess the active strongpoint of each sector from where players spent time.
    The active point gathers both teams for long periods; the others are mostly empty.
    Returns, per sector, {"i": index or None, "conf": 0..1}."""
    pts = [(si, j, p["x"], p["y"], (p["r"] if measured else p["r"] * 1.3) ** 2)
           for si, s in enumerate(sectors) for j, p in enumerate(s["strongpoints"])]
    score = {(si, j): 0.0 for si, j, *_ in pts}
    pos, prev_t = {}, None
    for f in frames:
        t = f["t"]
        if prev_t is not None and pos:
            dt = min(t - prev_t, 10.0)
            for x, y in pos.values():
                for si, j, px, py, r2 in pts:
                    if (x - px) ** 2 + (y - py) ** 2 <= r2:
                        score[(si, j)] += dt
        for p in f["p"]:
            if len(p) == 4:
                pos[p[0]] = (p[1] * 10, p[2] * 10 * ysign)
            else:
                pos.pop(p[0], None)
        prev_t = t
    out = []
    for si, s in enumerate(sectors):
        # density: player-seconds per square metre, so big circles are not favoured
        dens = [score[(si, j)] / (math.pi * (p["r"] / 100) ** 2) for j, p in enumerate(s["strongpoints"])]
        total = sum(dens)
        best = max(range(len(dens)), key=dens.__getitem__) if dens else None
        if best is None or score[(si, best)] < 120:      # under 2 player-minutes: no idea
            out.append({"i": None, "conf": 0})
        else:
            out.append({"i": best, "conf": round(dens[best] / total, 2)})
    return out


def water_mask(map_id: str, cfg: dict) -> dict | None:
    """Small black/white image of the water (maps/water/<map>.png), used to tell
    boats from trucks. Made once from the top-down image, where water is blue."""
    path = MAPS / "water" / f"{map_id}.png"
    if not path.exists():
        return None
    return {"image": "data:image/png;base64," + base64.b64encode(path.read_bytes()).decode(),
            "world": cfg.get("water_world") or {"x0": -cfg["extent"], "x1": cfg["extent"],
                                                "ytop": cfg["extent"], "ybot": -cfg["extent"]}}


def render(folder: Path) -> str:
    """The replay page of one match, as HTML text."""
    meta = json.loads((folder / "meta.json").read_text(encoding="utf-8"))
    pfile = folder / "players.json"
    players = json.loads(pfile.read_text(encoding="utf-8")) if pfile.exists() else []
    frames = read_lines(folder, "frames.jsonl")
    events = read_lines(folder, "events.jsonl")
    stats = read_lines(folder, "stats.jsonl")   # in-game scoreboard (recordings from 2026-10-15 on)
    teams = read_lines(folder, "teams.jsonl")   # commanders, squads, server queue (from 2026-10-19 on)
    # While recording, players.json is saved every 30 s: frames may name newer players
    top = max((p[0] for f in frames for p in f["p"]), default=-1)
    top = max([top] + [u[0] for f in frames for u in f.get("u", [])])
    while len(players) <= top:
        players.append({"id": f"?{len(players)}", "name": f"(player {len(players)})", "clan": ""})

    # Replace player IDs in events by player indexes (IDs never leave the server)
    index = {p["id"]: i for i, p in enumerate(players)}
    slim_events = []
    for e in events:
        se = {"t": e["t"], "a": e["a"]}
        for k_id, k_name, k_out in (("p1", "n1", "k"), ("p2", "n2", "v")):
            if e.get(k_id) in index:
                se[k_out] = index[e[k_id]]
            elif e.get(k_name):
                se[k_out + "n"] = e[k_name]
        if e.get("w"):
            se["w"] = e["w"]
        if e.get("m"):
            se["m"] = e["m"]
        if e.get("ch"):
            se["ch"] = e["ch"]
        if e["a"] == "SCORE":
            se["us"], se["nva"] = e.get("us"), e.get("nva")
        slim_events.append(se)

    game = meta.get("game") or "hllv"
    ww2 = game_dir_key(game) == "ww2"
    maps_cfg, sp = load_configs(game)
    tac = map_payload(meta["map_id"], maps_cfg, sp)
    if not tac or tac.get("unavailable"):
        sys.exit(f"No map image for '{meta['map_id']}' yet ({'maps/ww2' if ww2 else 'maps'}/maps.json)")
    base_cfg = maps_cfg[tac["id"]]
    measured = "measured" in sp.get(tac["id"], {}).get("positions_status", "")
    # The game's Y axis may be drawn inverted (north-south): see player_y_sign in maps.json.
    # Both readings are kept so the replay can switch between them.
    ysign = int(base_cfg.get("player_y_sign", maps_cfg.get("player_y_sign", 1)))
    tac["ysign"] = ysign
    warfare = (meta.get("game_mode") or "warfare") == "warfare"
    tac["active"] = detect_active(tac["sectors"], frames, measured, ysign, events, index, tac.get("us_side"), warfare)
    tac["active_alt"] = detect_active(tac["sectors"], frames, measured, -ysign, events, index, tac.get("us_side"), warfare)
    tac["water"] = water_mask(tac["id"], base_cfg)
    # small markers for the player view (kill, death, team kill)
    from mapdata import data_uri
    ev_dir = MAPS / "icons" / "events"
    tac["marks"] = {f.stem: data_uri(f) for f in sorted(ev_dir.glob("*.png"))} if ev_dir.exists() else {}
    # game icons for spawn points, vehicles and supplies (recoloured to the team colours in the page)
    tac["assets"] = {n: data_uri(MAPS / "icons" / f"{n}.png") for n in (
        "us-garrison", "nva-garrison", "us-outpost", "nva-outpost", "tunnel", "supplies",
        "us-tank", "nva-tank", "us-boat", "nva-boat", "transport-helicopter",
        "us-transport-truck", "nva-transport-truck") if (MAPS / "icons" / f"{n}.png").exists()
        and not (ww2 and n in ("tunnel", "us-boat", "nva-boat", "transport-helicopter"))}
    role_dir = MAPS / "icons" / "roles"
    # roles.json: game role -> icon file (the files keep the names they were given)
    role_map = json.loads((role_dir / "roles.json").read_text(encoding="utf-8"))["roles"] if (role_dir / "roles.json").exists() else {}
    tac["roles"] = {r: data_uri(role_dir / f) for r, f in role_map.items() if (role_dir / f).exists()}

    replay = {
        "meta": {k: meta.get(k) for k in ("server", "game", "map_id", "map_name", "game_mode",
                                           "start_utc", "end_utc", "duration_s", "score", "status")},
        "map": tac,
        "players": [{"name": p["name"], "clan": p.get("clan", ""), "hk": hashlib.sha1(p["id"].encode()).hexdigest()[:10],
                     **{k: p[k] for k in ("plat", "hours", "sessions", "level") if p.get(k) is not None}}
                    for p in players],
        "frames": frames,
        "events": slim_events,
        "stats": stats,
        "teams": teams,
    }
    html = TEMPLATE.read_text(encoding="utf-8")
    # "</" inside the data (a player name, say) must not close the <script> tag
    data = json.dumps(replay, separators=(",", ":"), ensure_ascii=False).replace("</", "<\\/")
    return html.replace("/*__REPLAY__*/null", data)


def build(folder: Path) -> Path:
    html = render(folder)
    OUT.mkdir(parents=True, exist_ok=True)
    out = OUT / f"{folder.parent.name}_{folder.name}.html"
    out.write_text(html, encoding="utf-8")
    return out


if __name__ == "__main__":
    if len(sys.argv) > 1:
        folder = Path(sys.argv[1])
        folder = folder if folder.is_absolute() else ROOT / folder
    else:
        metas = sorted(MATCHES.glob("*/*/meta.json"), key=lambda p: p.parent.name)
        if not metas:
            sys.exit("No recorded match found.")
        folder = metas[-1].parent
    out = build(folder)
    print(f"Replay page written: {out}  ({out.stat().st_size / 1e6:.1f} MB)")
