"""Spawn points (garrisons, outposts, tunnels...) of one match, and who destroyed them.

A Python copy of the replay page's estimate (web/viewer.html, getSites), used by the
Hall of fame to count destroyed garrisons, outposts and tunnels per player. Same rules:
players reappearing at the same spot = a spawn point; garrison / outpost / HQ from who
used it; game rules (200 m spacing, caps, one OP per squad, only in held sectors); a
point never used again and reached by an enemy is "destroyed" by that enemy, confirmed
when his offense or combat score jumped on the scoreboard right then.

Standard library only.
"""

import json
import math
import struct
import zlib
from bisect import bisect_right
from pathlib import Path

NAN = float("nan")
E = 100000                      # half the playable map (cm)
VEH = {"helicopterpilot", "helicopterlogisticsofficer", "tankcommander", "crewman"}
LEAD = {"squadleader", "tankcommander", "spotter"}
SPACING, UNUSED = 20000, 300


def _png_gray(path: Path):
    """(width, height, rows) of an 8-bit grayscale PNG (the water masks)."""
    data = path.read_bytes()
    pos, idat, w, h = 8, b"", 0, 0
    while pos < len(data):
        n, kind = struct.unpack(">I4s", data[pos:pos + 8])
        chunk = data[pos + 8:pos + 8 + n]
        if kind == b"IHDR":
            w, h, depth, ctype = struct.unpack(">IIBB", chunk[:10])
            if depth != 8 or ctype != 0:
                return None
        elif kind == b"IDAT":
            idat += chunk
        pos += 12 + n
    raw, rows, prev = zlib.decompress(idat), [], bytearray(w)
    for y in range(h):
        f, line = raw[y * (w + 1)], bytearray(raw[y * (w + 1) + 1:(y + 1) * (w + 1)])
        for x in range(w):
            a = line[x - 1] if x else 0
            b, c = prev[x], prev[x - 1] if x else 0
            if f == 1: line[x] = (line[x] + a) & 255
            elif f == 2: line[x] = (line[x] + b) & 255
            elif f == 3: line[x] = (line[x] + (a + b) // 2) & 255
            elif f == 4:
                p = a + b - c; pa, pb, pc = abs(p - a), abs(p - b), abs(p - c)
                line[x] = (line[x] + (a if pa <= pb and pa <= pc else b if pb <= pc else c)) & 255
        rows.append(line); prev = line
    return w, h, rows


def _bisect_t(arr, t):
    """Index of the last item with item[0] <= t, or -1."""
    lo, hi, k = 0, len(arr) - 1, -1
    while lo <= hi:
        m = (lo + hi) >> 1
        if arr[m][0] <= t: k, lo = m, m + 1
        else: hi = m - 1
    return k


def destroyed_sites(frames: list, events: list, stats: list, n_players: int, index: dict, meta: dict, tac: dict,
                    ysign: int, water: dict | None, ww2: bool) -> list:
    """[(destroyer index, kind, confirmed)] for every spawn point estimated destroyed in the match.
    kind: garrison, outpost, tunnel or other."""
    if not frames:
        return []
    us_side = tac.get("us_side") or "left to right"
    sectors = tac.get("sectors") or []
    N = n_players
    tracks = [[] for _ in range(N)]
    units = [[] for _ in range(N)]
    for f in frames:
        for p in f["p"]:
            if p[0] >= N: continue
            tracks[p[0]].append([f["t"], p[1] * 10, p[2] * 10 * ysign] if len(p) == 4 else [f["t"], NAN, NAN])
        for u in f.get("u", []):
            if u[0] < N:
                units[u[0]].append([f["t"], u[1], u[2], "squadleader" if u[3] == "officer" else u[3]])
    for e in events:
        if e.get("a") == "DISCONNECTED" and e.get("p1") in index:
            tracks[index[e["p1"]]].append([e["t"], NAN, NAN])
    for i in range(N):
        tracks[i].sort(key=lambda q: q[0])
        us = units[i]
        units[i] = [u for k, u in enumerate(us) if not (u[2] == "unassigned" and k + 1 < len(us) and us[k + 1][0] - u[0] < 20 and us[k + 1][1] == u[1])]
        prev = None
        for u in units[i]:
            if u[1] and prev and u[1] != prev: tracks[i].append([u[0] - 0.01, NAN, NAN])
            if u[1]: prev = u[1]
    side_us = -1 if ("left to right" in us_side or "bottom to top" in us_side) else 1
    side_sign = lambda team: side_us if team == "allies" else -side_us
    first_t, along_y = frames[0]["t"], ("top" in us_side or "bottom" in us_side)
    valid = lambda q: not math.isnan(q[1])
    for i in range(N):
        tr = sorted(tracks[i], key=lambda q: q[0]); out = []
        for q in tr:
            a = out[-1] if out else None
            if q[0] <= first_t + 1 and valid(q):
                u = units[i][0] if units[i] else None; v = q[2] if along_y else q[1]
                if u and abs(v) > 0.85 * E and math.copysign(1, v) != math.copysign(1, side_sign(u[1])): q = [q[0], NAN, NAN]
            if a and valid(a) and valid(q):
                d, dt = math.hypot(q[1] - a[1], q[2] - a[2]) / 100, q[0] - a[0]
                if dt > 20 and d > 200: out.append([a[0] + 3, NAN, NAN])
                elif d / max(0.5, min(dt, 7)) > 90: out.append([q[0] - 0.01, NAN, NAN])
            out.append(q)
        tracks[i] = out
    T0 = frames[0]["t"]; T1 = max(frames[-1]["t"], T0 + 1)

    def unit_at(i, t):
        u = units[i]; k = _bisect_t(u, t)
        return (u[0] if u else None) if k < 0 else u[k]

    # spawns
    spawns = []
    for i, tr in enumerate(tracks):
        last_ok = None
        for k, q in enumerate(tr):
            if not valid(q): continue
            prev_dead = k > 0 and not valid(tr[k - 1]); first_late = k == 0 and q[0] > T0 + 10
            if prev_dead or first_late:
                u = unit_at(i, q[0])
                d = math.hypot(q[1] - last_ok[1], q[2] - last_ok[2]) if last_ok else math.inf
                gap = q[0] - last_ok[0] if last_ok else math.inf
                rev = prev_dead and d < 1500 and gap < 150
                if u and not (rev and gap < 8):
                    spawns.append({"t": q[0], "i": i, "team": u[1], "squad": u[2], "role": u[3], "x": q[1], "y": q[2], "rev": rev})
            last_ok = q
    spawns.sort(key=lambda s: s["t"])
    mst = next((e["t"] for e in events if e.get("a") == "MATCH START"), None)

    # scoreboard: offense + combat, vehicles destroyed, per player over time
    sbt = [[] for _ in range(N)]
    for line in stats:
        for r in line["s"]:
            if r[0] < N: sbt[r[0]].append([line["t"], (r[6] or 0) + (r[7] or 0), r[5] or 0])

    def score_jump(i, ta, tb):
        l = sbt[i]
        if not l: return 0
        ka, kb = _bisect_t(l, ta), _bisect_t(l, tb + 15)
        return max(0, l[kb][1] - l[ka][1]) if ka >= 0 and kb >= 0 else 0

    # sector owners from the score (Warfare)
    scores = sorted((e for e in events if e.get("a") == "SCORE" and e.get("us") is not None), key=lambda e: e["t"]) \
        if (meta.get("game_mode") or "warfare") == "warfare" else []
    keyf = {"left to right": lambda c: c[1], "right to left": lambda c: -c[1], "bottom to top": lambda c: c[2], "top to bottom": lambda c: -c[2]}.get(us_side, lambda c: c[1])
    order = [c[0] for c in sorted(((si, (s["area"][0][0] + s["area"][1][0]) / 2, (s["area"][0][1] + s["area"][1][1]) / 2) for si, s in enumerate(sectors)), key=keyf)]

    def owners_at(t):
        if not scores: return None
        sc = scores[0]
        for e in scores:
            if e["t"] > t: break
            sc = e
        n = len(sectors); us = min(n, sc["us"] or 0); nva = min(n - us, sc.get("nva") or 0); own = ["N"] * n
        for k, si in enumerate(order): own[si] = "U" if k < us else ("A" if k >= n - nva else "N")
        return own

    def is_water(x, y):
        if not water: return False
        w = water["world"]; ix = int((x - w["x0"]) / (w["x1"] - w["x0"]) * water["w"]); iy = int((w["ytop"] - y) / (w["ytop"] - w["ybot"]) * water["h"])
        return 0 <= ix < water["w"] and 0 <= iy < water["h"] and water["rows"][iy][ix] > 127

    is_sq = lambda sq: bool(sq) and sq not in ("command", "unassigned")
    edge = lambda x, y: (abs(y) if "top" in us_side else abs(x)) > 0.88 * E
    sites = []

    def nearest(sp):
        c, bd = None, 3000
        for s2 in sites:
            if s2["team"] == sp["team"]:
                d = math.hypot(s2["x"] - sp["x"], s2["y"] - sp["y"])
                if d < bd: bd, c = d, s2
        return c
    for pass_ in (0, 1):
        for sp in spawns:
            if sp["rev"] or not sp["team"] or (sp["role"] in VEH) != (pass_ == 1): continue
            c = nearest(sp)
            if not c:
                if pass_ == 1: continue
                c = {"team": sp["team"], "sx": 0, "sy": 0, "sp": []}; sites.append(c)
            c["sp"].append(sp); c["sx"] += sp["x"]; c["sy"] += sp["y"]; c["x"] = c["sx"] / len(c["sp"]); c["y"] = c["sy"] / len(c["sp"])

    def near(i, x, y, ta, tb, dmax):
        tr = tracks[i]; k = max(0, _bisect_t(tr, ta))
        while k < len(tr) and tr[k][0] <= tb:
            q = tr[k]
            if valid(q) and math.hypot(q[1] - x, q[2] - y) <= dmax: return q[0]
            k += 1
        return None
    cap = {"allies": 99, "axis": 99} if ww2 else {"allies": 8, "axis": 17}
    # NVA: a tunnel; WW2: an airhead; US in Vietnam: no truck spawns, so a garrison (at the sector line)
    other_kind = lambda team: "tunnel" if team == "axis" and not ww2 else "other" if ww2 else "garrison"

    # 1. what each point is
    cs = []
    for c in sites:
        c["sp"].sort(key=lambda s: s["t"]); c["n"] = len(c["sp"]); c["t0"] = c["sp"][0]["t"]; c["t1"] = c["sp"][-1]["t"]
        c["squads"] = {s["squad"] for s in c["sp"] if is_sq(s["squad"])}
        per = {}
        for s in c["sp"]:
            k = s["squad"] if is_sq(s["squad"]) and s["role"] != "armycommander" else "*"
            per[k] = per.get(k, 0) + 1
        sq = sorted(((k, v) for k, v in per.items() if k != "*"), key=lambda kv: -kv[1])
        top = sq[0] if sq else None
        c["owner"] = top[0] if top else None
        others = c["n"] - (top[1] if top else 0)
        early = mst is not None and c["t0"] < mst + 90
        # more than 6 different players: a garrison (NVA: garrison / tunnel); only one squad's members: its outpost
        c["players"] = len({s["i"] for s in c["sp"]}); c["big"] = c["players"] > 6
        c["kind"] = "HQ" if edge(c["x"], c["y"]) or early else "boat" if is_water(c["x"], c["y"]) \
            else "garrison" if c["big"] else "outpost" if len(c["squads"]) <= 1 \
            else "garrison" if (others >= 2 and others / c["n"] >= 0.15) or len(c["squads"]) >= 3 else "outpost"
        if c["n"] < 2 and c["kind"] != "HQ": continue
        if c["kind"] == "garrison" and sectors and (not c["big"] or ww2):
            si = next((k for k, s in enumerate(sectors) if min(s["area"][0][0], s["area"][1][0]) <= c["x"] <= max(s["area"][0][0], s["area"][1][0])
                       and min(s["area"][0][1], s["area"][1][1]) <= c["y"] <= max(s["area"][0][1], s["area"][1][1])), -1)
            mine = "U" if c["team"] == "allies" else "A"
            held = [o for o in (owners_at(c["t0"] - d) for d in (180, 120, 60, 5)) if o]
            if si >= 0 and held and not any(o[si] == mine for o in held):
                topv = max([v for k, v in per.items() if k != "*"], default=0)
                c["kind"] = "outpost" if topv / c["n"] >= 0.6 else other_kind(c["team"])
        c["endCap"] = T1
        cs.append(c)
    # 2. one HQ = spots close together
    a = 0
    while a < len(cs):
        b = len(cs) - 1
        while b > a:
            A, B = cs[a], cs[b]
            if A["kind"] == "HQ" and B["kind"] == "HQ" and A["team"] == B["team"] and math.hypot(A["x"] - B["x"], A["y"] - B["y"]) <= 15000:
                A["sp"] = sorted(A["sp"] + B["sp"], key=lambda s: s["t"]); A["n"] = len(A["sp"]); A["t0"] = A["sp"][0]["t"]; A["t1"] = A["sp"][-1]["t"]
                A["x"] = sum(s["x"] for s in A["sp"]) / A["n"]; A["y"] = sum(s["y"] for s in A["sp"]) / A["n"]; cs.pop(b)
            b -= 1
        a += 1
    # 3. garrisons 200 m apart
    conc = lambda a, c: sum(1 for s2 in c["sp"] if any(abs(s3["t"] - s2["t"]) < 120 for s3 in a["sp"]))
    kept = []
    for c in sorted((c for c in cs if c["kind"] == "garrison"), key=lambda c: -c["n"]):
        to = None
        for a in kept:
            if a["team"] != c["team"] or math.hypot(a["x"] - c["x"], a["y"] - c["y"]) >= SPACING: continue
            if conc(a, c) >= 3 or (c["t0"] < a["t1"] and a["t0"] < c["t1"]): to = a; break
            if a["t1"] <= c["t0"]: a["endCap"] = min(a["endCap"], c["t0"])
            else: c["endCap"] = min(c["endCap"], a["t0"])
        if not to: kept.append(c); continue
        if c["big"] and not (conc(to, c) >= 3 and (math.hypot(to["x"] - c["x"], to["y"] - c["y"]) < 6000 or (c["team"] == "allies" and not ww2))):
            kept.append(c); continue   # more than a squad: never an outpost
        if (math.hypot(to["x"] - c["x"], to["y"] - c["y"]) < 6000 or (c["team"] == "allies" and not ww2)) and conc(to, c) >= 3:
            to["sp"] = sorted(to["sp"] + c["sp"], key=lambda s: s["t"]); to["n"] = len(to["sp"]); to["t0"] = to["sp"][0]["t"]; to["t1"] = to["sp"][-1]["t"]
            to["squads"] |= c["squads"]; c["kind"] = "merged"
        else:
            c["kind"] = other_kind(c["team"]) if conc(to, c) >= 3 else "outpost"
    cs = [c for c in cs if c["kind"] != "merged"]
    # 4. one outpost per squad
    by_owner = {}
    for c in cs:
        if c["kind"] == "outpost" and c["owner"]: by_owner.setdefault(c["team"] + "|" + c["owner"], []).append(c)
    for l in by_owner.values():
        l.sort(key=lambda c: c["t0"])
        for k in range(1, len(l)):
            if l[k - 1]["t1"] <= l[k]["t0"]: l[k - 1]["endCap"] = min(l[k - 1]["endCap"], l[k]["t0"])
    # 5. destroyed: never used again, an enemy came within 15 m (stronger with a score jump)
    for c in cs:
        c["destroyed"] = None
        if c["kind"] not in ("HQ", "boat") and c["t1"] < min(T1 - 120, c["endCap"]):
            who = None
            for i in range(N):
                u = unit_at(i, c["t1"] + 5)
                if not u or not u[1] or u[1] == c["team"]: continue
                when = near(i, c["x"], c["y"], c["t1"], min(c["t1"] + 600, c["endCap"]), 1500)
                if when is None: continue
                gain = score_jump(i, when - 5, when + 25)
                if not who or (gain > 0) > (who[2] > 0) or ((gain > 0) == (who[2] > 0) and when < who[1]): who = (i, when, gain)
            c["destroyed"] = who
        c["end"] = T1 if c["kind"] == "HQ" else c["destroyed"][1] if c["destroyed"] else c["t1"] + 60 if c["kind"] == "boat" \
            else min(T1, c["t1"] + UNUSED, c["endCap"]) if c["kind"] == "outpost" else min(T1, c["t1"] + UNUSED, max(c["t1"], c["endCap"]))
    # 6. never more garrisons at once than the game allows
    for c in sorted((c for c in cs if c["kind"] == "garrison"), key=lambda c: c["t0"]):
        live = [a for a in cs if a is not c and a["kind"] == "garrison" and a["team"] == c["team"] and a["t0"] <= c["t0"] and a["end"] > c["t0"]]
        last_use = lambda a: [s["t"] for s in a["sp"] if s["t"] <= c["t0"]][-1]
        live.sort(key=last_use)
        k = 0
        while k <= len(live) - cap[c["team"]] and k < len(live):
            if live[k]["t1"] <= c["t0"]: live[k]["end"] = c["t0"]; live[k]["destroyed"] = None
            k += 1
    return [(c["destroyed"][0], c["kind"], c["destroyed"][2] > 0) for c in cs if c.get("destroyed")]


def load_water(map_id: str, cfg: dict, maps_dir: Path) -> dict | None:
    path = maps_dir / "water" / f"{map_id}.png"
    if not path.exists():
        return None
    img = _png_gray(path)
    if not img:
        return None
    w, h, rows = img
    world = cfg.get("water_world") or {"x0": -cfg["extent"], "x1": cfg["extent"], "ytop": cfg["extent"], "ybot": -cfg["extent"]}
    return {"w": w, "h": h, "rows": rows, "world": world}
