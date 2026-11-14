"""Writes one match to disk in a compact, append-only format.

While a match is being recorded, its folder contains:
  meta.json       match info (map, mode, start/end, score...), rewritten now and then
  players.json    index -> player id, name, clan tag
  frames.jsonl    one line per position update (only players whose position changed)
  events.jsonl    one line per game event (kills, connects, team switches...)
  stats.jsonl     in-game scoreboard snapshots: {"t": .., "s": [[idx, kills, deaths, tks, vehicle kills,
                  vehicles destroyed, combat, offense, defense, support, level, "loadout"], ...]}
                  (only players whose numbers changed since the last snapshot)
  teams.jsonl     every 15 s, only what changed: {"t": .., "c": {"allies": idx|null, "axis": idx|null},
                  "sq": {"allies": {squad: [type, has_leader, members, combat, offense, defense, support,
                  kills, deaths]}, "axis": {...}}, "g": [queue, vip queue, allied players, axis players]}

When the match ends, frames.jsonl and events.jsonl are compressed (.xz)
and meta.json gets status "complete" (or "interrupted" after a crash).

Frame line format:
  {"t": 12.3, "p": [[idx, x, y, z], [idx], ...], "u": [[idx, team, squad, role], ...]}
  - t: seconds since match start
  - p: positions in decimetres; [idx] alone = no position (dead, deploying)
  - u: only when a player's team, squad or role changed
"""

import json
import lzma
import shutil
from datetime import datetime, timezone
from pathlib import Path


def _write_json(path: Path, data) -> None:
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=1), encoding="utf-8")
    tmp.replace(path)


def _compress(path: Path) -> int:
    """Compress path into path.xz, delete the original, return the new size."""
    if not path.exists():
        return 0
    target = path.with_name(path.name + ".xz")
    with path.open("rb") as src, lzma.open(target, "wb", preset=6) as dst:
        shutil.copyfileobj(src, dst)
    path.unlink()
    return target.stat().st_size


class MatchWriter:
    def __init__(self, server_dir: Path, server_key: str, game: str, map_info: dict, start_ts: float):
        self.start_ts = start_ts
        stamp = datetime.fromtimestamp(start_ts, timezone.utc).strftime("%Y%m%d_%H%M%S")
        self.map_id = map_info.get("id") or "unknown"
        # After a restart in the middle of a match, the same match gets a new folder
        # (name_2, name_3...) instead of overwriting the part already saved
        base = f"{stamp}_{self.map_id}"
        self.dir, n = server_dir / base, 1
        while self.dir.exists():
            n += 1
            self.dir = server_dir / f"{base}_{n}"
        self.dir.mkdir(parents=True)

        self.meta = {
            "format": 1,
            "server": server_key,
            "game": game,
            "map_id": self.map_id,
            "map_name": (map_info.get("map") or {}).get("pretty_name") or self.map_id,
            "game_mode": map_info.get("game_mode"),
            "start_utc": datetime.fromtimestamp(start_ts, timezone.utc).isoformat(),
            "end_utc": None,
            "duration_s": 0,
            "status": "recording",
            "score": None,
            "frames": 0,
            "events": 0,
            "players": 0,
        }
        self.players = []            # index -> {"id", "name", "clan"}
        self.index = {}              # player id -> index
        self.last_pos = {}           # index -> (x, y, z) or None
        self.last_unit = {}          # index -> (team, squad, role)
        self.frames_f = (self.dir / "frames.jsonl").open("a", encoding="utf-8")
        self.events_f = (self.dir / "events.jsonl").open("a", encoding="utf-8")
        self.stats_f = (self.dir / "stats.jsonl").open("a", encoding="utf-8")
        self.last_stats = {}         # index -> last scoreboard row written
        self.teams_f = (self.dir / "teams.jsonl").open("a", encoding="utf-8")
        self.last_teams = {"c": None, "sq": {"allies": {}, "axis": {}}, "g": None}
        self._players_dirty = False
        self._last_meta_write = 0.0
        self.save_meta()

    # ---- players -------------------------------------------------------
    def _idx(self, pid: str, name: str, clan: str) -> int:
        i = self.index.get(pid)
        if i is None:
            i = len(self.players)
            self.index[pid] = i
            self.players.append({"id": pid, "name": name, "clan": clan or ""})
            self._players_dirty = True
        elif self.players[i]["name"] != name:
            self.players[i]["name"] = name
            self._players_dirty = True
        return i

    def note_profile(self, i: int, p: dict) -> None:
        """Platform, level and time played on the server, kept once per player
        (the level is updated when it changes)."""
        pl = self.players[i]
        for k in ("plat", "hours", "sessions", "level"):
            v = p.get(k)
            if v in (None, "", 0):
                continue
            if k not in pl or (k == "level" and pl[k] != v):
                pl[k] = v
                self._players_dirty = True

    # ---- writing -------------------------------------------------------
    def add_frame(self, now: float, players: list) -> bool:
        """players: list of dicts with id, name, clan, team, squad, role, pos (x, y, z in cm).
        Writes only what changed. Returns True if a line was written."""
        t = round(now - self.start_ts, 1)
        pos_changes, unit_changes = [], []
        present = set()
        for p in players:
            i = self._idx(p["id"], p["name"], p.get("clan", ""))
            self.note_profile(i, p)
            present.add(i)
            x, y, z = p["pos"]
            pos = None if (x, y, z) == (0, 0, 0) else (round(x / 10), round(y / 10), round(z / 10))
            if self.last_pos.get(i, "never") != pos:
                self.last_pos[i] = pos
                pos_changes.append([i, *pos] if pos else [i])
            unit = (p.get("team"), p.get("squad"), p.get("role"))
            if self.last_unit.get(i) != unit:
                self.last_unit[i] = unit
                unit_changes.append([i, *unit])
        # Players who left the server: mark them as having no position
        for i, pos in list(self.last_pos.items()):
            if pos is not None and i not in present:
                self.last_pos[i] = None
                pos_changes.append([i])
        if not pos_changes and not unit_changes:
            return False
        line = {"t": t, "p": pos_changes}
        if unit_changes:
            line["u"] = unit_changes
        self.frames_f.write(json.dumps(line, separators=(",", ":"), ensure_ascii=False) + "\n")
        self.meta["frames"] += 1
        self.meta["duration_s"] = max(self.meta["duration_s"], int(t))
        self._maybe_flush(now)
        return True

    def add_stats(self, now: float, players: list) -> None:
        rows = []
        for p in players:
            if "stats" not in p:
                continue
            i = self._idx(p["id"], p["name"], p.get("clan", ""))
            row = [i, *p["stats"], p.get("level", 0), p.get("loadout", "")]
            if self.last_stats.get(i) != row:
                self.last_stats[i] = row
                rows.append(row)
        if rows:
            line = {"t": round(now - self.start_ts, 1), "s": rows}
            self.stats_f.write(json.dumps(line, separators=(",", ":"), ensure_ascii=False) + "\n")

    def add_teams(self, now: float, teams: dict, server_state) -> None:
        """Commander (player index), squads (type, leader, scores) and the server queue; only changes."""
        line = {}
        cmd = {tm: self.index.get(teams[tm]["cmd"]) for tm in teams}
        if cmd != self.last_teams["c"]:
            line["c"] = cmd
            self.last_teams["c"] = cmd
        sq = {}
        for tm, info in teams.items():
            last = self.last_teams["sq"].setdefault(tm, {})
            changed = {name: row for name, row in info["sq"].items() if last.get(name) != row}
            gone = [name for name in last if name not in info["sq"]]
            for name in gone:
                changed[name] = None   # squad disbanded
                del last[name]
            last.update({k: v for k, v in changed.items() if v is not None})
            if changed:
                sq[tm] = changed
        if sq:
            line["sq"] = sq
        if server_state and server_state != self.last_teams["g"]:
            line["g"] = server_state
            self.last_teams["g"] = server_state
        if line:
            line = {"t": round(now - self.start_ts, 1), **line}
            self.teams_f.write(json.dumps(line, separators=(",", ":"), ensure_ascii=False) + "\n")

    def add_event(self, ev: dict) -> None:
        ev = dict(ev)
        ev["t"] = round(ev.pop("ts") - self.start_ts, 1)
        self.events_f.write(json.dumps(ev, separators=(",", ":"), ensure_ascii=False) + "\n")
        self.meta["events"] += 1

    def set_score(self, allied: int, axis: int, now: float = None) -> None:
        """Keeps the latest score; each change is also logged as a SCORE event,
        so the replay can colour the sectors as they are captured."""
        score = {"allies": allied, "axis": axis}
        if score != self.meta["score"]:
            self.add_event({"ts": now or datetime.now(timezone.utc).timestamp(),
                            "a": "SCORE", "us": allied, "nva": axis})
        self.meta["score"] = score

    def _maybe_flush(self, now: float) -> None:
        if now - self._last_meta_write > 30:
            self.flush()
            self._last_meta_write = now

    def flush(self) -> None:
        self.frames_f.flush()
        self.events_f.flush()
        self.stats_f.flush()
        self.teams_f.flush()
        if self._players_dirty:
            _write_json(self.dir / "players.json", self.players)
            self._players_dirty = False
        self.meta["players"] = len(self.players)
        self.save_meta()

    def save_meta(self) -> None:
        _write_json(self.dir / "meta.json", self.meta)

    def close(self, status: str = "complete") -> dict:
        self.flush()
        self.frames_f.close()
        self.events_f.close()
        self.stats_f.close()
        self.teams_f.close()
        if self.meta["frames"] == 0:
            # Nobody on the map (empty server, or stopped right away): nothing to replay
            shutil.rmtree(self.dir, ignore_errors=True)
            self.meta["status"] = "empty"
            return self.meta
        self.meta["end_utc"] = datetime.now(timezone.utc).isoformat()
        self.meta["status"] = status
        self.meta["bytes_frames"] = _compress(self.dir / "frames.jsonl")
        self.meta["bytes_events"] = _compress(self.dir / "events.jsonl")
        self.meta["bytes_stats"] = _compress(self.dir / "stats.jsonl")
        self.meta["bytes_teams"] = _compress(self.dir / "teams.jsonl")
        self.save_meta()
        return self.meta


def finalize_interrupted(server_dir: Path) -> list:
    """After a crash or restart: compress any match left in "recording" state."""
    fixed = []
    for meta_path in server_dir.glob("*/meta.json"):
        try:
            meta = json.loads(meta_path.read_text(encoding="utf-8"))
        except ValueError:
            continue
        if meta.get("status") == "recording":
            d = meta_path.parent
            frames = d / "frames.jsonl"
            if not frames.exists() or frames.stat().st_size == 0:
                shutil.rmtree(d, ignore_errors=True)   # nothing was recorded in it
                continue
            meta["status"] = "interrupted"
            meta["end_utc"] = meta.get("end_utc") or datetime.fromtimestamp(
                meta_path.stat().st_mtime, timezone.utc).isoformat()
            meta["bytes_frames"] = _compress(d / "frames.jsonl")
            meta["bytes_events"] = _compress(d / "events.jsonl")
            meta["bytes_stats"] = _compress(d / "stats.jsonl")
            meta["bytes_teams"] = _compress(d / "teams.jsonl")
            _write_json(meta_path, meta)
            fixed.append(d.name)
    return fixed


def apply_retention(server_dir: Path, keep: int) -> list:
    """Delete the oldest finished matches beyond `keep`. Returns deleted folder names."""
    done = []
    for d in sorted(p for p in server_dir.iterdir() if p.is_dir()):
        try:
            status = json.loads((d / "meta.json").read_text(encoding="utf-8")).get("status")
        except (OSError, ValueError):
            continue
        if status != "recording":
            done.append(d)
    deleted = []
    for d in done[:-keep] if keep > 0 else []:
        shutil.rmtree(d, ignore_errors=True)
        deleted.append(d.name)
    return deleted


# ---- joining the parts of one match ------------------------------------------
# When the recorder restarts in the middle of a match (update, reboot), the part before the
# restart is saved as "interrupted" and the rest goes to a new folder. merge_parts() joins
# those parts back into the first folder, as one match, and deletes the other folders.

PART_WINDOW = 180   # parts of the same match start within this many seconds of each other


def _iso_ts(iso) -> float:
    try:
        return datetime.fromisoformat(iso).timestamp()
    except (TypeError, ValueError):
        return 0.0


def _read_lines(d: Path, name: str) -> list:
    f = d / f"{name}.jsonl.xz"
    if not f.exists():
        return []
    out = []
    with lzma.open(f, "rt", encoding="utf-8") as src:
        for line in src:
            line = line.strip()
            if line:
                try:
                    out.append(json.loads(line))
                except ValueError:
                    pass
    return out


def _write_lines(d: Path, name: str, lines: list) -> int:
    target = d / f"{name}.jsonl.xz"
    tmp = d / f"{name}.jsonl.xz.tmp"
    with lzma.open(tmp, "wt", encoding="utf-8", preset=6) as dst:
        for line in lines:
            dst.write(json.dumps(line, separators=(",", ":"), ensure_ascii=False) + "\n")
    tmp.replace(target)
    return target.stat().st_size


def _find_part_groups(server_dir: Path) -> list:
    """Groups of finished folders that are parts of one match: same map, started within
    PART_WINDOW seconds, every part but the last one interrupted."""
    metas = []
    for meta_path in server_dir.glob("*/meta.json"):
        try:
            m = json.loads(meta_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if m.get("status") in ("complete", "interrupted") and m.get("start_utc"):
            metas.append((meta_path.parent, m))
    metas.sort(key=lambda x: (_iso_ts(x[1]["start_utc"]), x[0].name))
    groups, cur = [], []
    for d, m in metas:
        if cur and m.get("map_id") == cur[0][1].get("map_id") \
                and _iso_ts(m["start_utc"]) - _iso_ts(cur[0][1]["start_utc"]) <= PART_WINDOW:
            cur.append((d, m))
            continue
        if len(cur) > 1:
            groups.append(cur)
        cur = [(d, m)]
    if len(cur) > 1:
        groups.append(cur)
    out = []
    for g in groups:
        g.sort(key=lambda x: (_iso_ts(x[1].get("end_utc")), x[0].name))   # in the order they were recorded
        if all(m.get("status") == "interrupted" for _, m in g[:-1]):
            out.append(g)
    return out


def _merge_group(group: list) -> str:
    base_dir, base = min(group, key=lambda x: (_iso_ts(x[1]["start_utc"]), x[0].name))
    t0 = _iso_ts(base["start_utc"])
    players, index = [], {}
    frames, stats, teams, events, gaps = [], [], [], [], []
    seen_events = set()
    last_t = {"frames": -1.0, "stats": -1.0, "teams": -1.0}
    last_pos = {}                 # merged index -> has a position
    for d, m in group:
        shift = _iso_ts(m["start_utc"]) - t0
        try:
            plist = json.loads((d / "players.json").read_text(encoding="utf-8"))
        except (OSError, ValueError):
            plist = []
        remap = {}
        for i, p in enumerate(plist):
            j = index.get(p.get("id"))
            if j is None:
                j = index[p.get("id")] = len(players)
                players.append(dict(p))
            else:
                players[j].update({k: v for k, v in p.items() if v not in (None, "", 0)})
            remap[i] = j
        rm = lambda i: remap.get(i, i) if isinstance(i, int) else i

        part_frames = _read_lines(d, "frames")
        first = True
        for line in part_frames:
            t = round(line["t"] + shift, 1)
            if t <= last_t["frames"]:
                continue
            p = [[rm(row[0]), *row[1:]] for row in line.get("p", [])]
            if first and frames:
                # players seen before the restart but not after it have left: no position
                gaps.append([frames[-1]["t"], t])
                now_seen = {row[0] for row in p}
                gone = [[i] for i, has in last_pos.items() if has and i not in now_seen]
                if gone:
                    frames.append({"t": t, "p": gone})
                    for (i,) in gone:
                        last_pos[i] = False
            first = False
            new = {"t": t, "p": p}
            if "u" in line:
                new["u"] = [[rm(row[0]), *row[1:]] for row in line["u"]]
            for row in p:
                last_pos[row[0]] = len(row) > 1
            frames.append(new)
            last_t["frames"] = t

        for line in _read_lines(d, "stats"):
            t = round(line["t"] + shift, 1)
            if t <= last_t["stats"]:
                continue
            stats.append({"t": t, "s": [[rm(r[0]), *r[1:]] for r in line.get("s", [])]})
            last_t["stats"] = t

        for line in _read_lines(d, "teams"):
            t = round(line["t"] + shift, 1)
            if t <= last_t["teams"]:
                continue
            line = dict(line, t=t)
            if isinstance(line.get("c"), dict):
                line["c"] = {k: rm(v) for k, v in line["c"].items()}
            teams.append(line)
            last_t["teams"] = t

        for ev in _read_lines(d, "events"):
            t = round(ev.get("t", 0) + shift, 1)
            rest = {k: v for k, v in ev.items() if k != "t"}
            # the same log line is read again after a restart: keep it once
            key = (round(t), json.dumps(rest, sort_keys=True, ensure_ascii=False))
            if key in seen_events:
                continue
            seen_events.add(key)
            events.append({"t": t, **rest})
    events.sort(key=lambda e: e["t"])

    last_dir, last = group[-1]
    meta = dict(base)
    meta.update({
        "end_utc": last.get("end_utc"),
        "status": last.get("status"),
        "score": last.get("score") or base.get("score"),
        "duration_s": max([int(frames[-1]["t"]) if frames else 0] + [m.get("duration_s") or 0 for _, m in group]),
        "frames": len(frames), "events": len(events), "players": len(players),
        "parts": sum(m.get("parts", 1) for _, m in group),
        "gaps": base.get("gaps", []) + gaps,
        "merged_from": base.get("merged_from", []) + [d.name for d, _ in group if d != base_dir]
                       + [n for d, m in group if d != base_dir for n in m.get("merged_from", [])],
    })
    meta["bytes_frames"] = _write_lines(base_dir, "frames", frames)
    meta["bytes_events"] = _write_lines(base_dir, "events", events)
    meta["bytes_stats"] = _write_lines(base_dir, "stats", stats)
    meta["bytes_teams"] = _write_lines(base_dir, "teams", teams)
    _write_json(base_dir / "players.json", players)
    _write_json(base_dir / "meta.json", meta)
    for d, _ in group:
        if d != base_dir:
            shutil.rmtree(d, ignore_errors=True)
    return base_dir.name


def merge_parts(server_dir: Path) -> list:
    """Join the parts of matches split by a recorder restart. Returns [(kept folder, parts joined)]."""
    done = []
    if not server_dir.is_dir():
        return done
    for group in _find_part_groups(server_dir):
        done.append((_merge_group(group), len(group)))
    return done
