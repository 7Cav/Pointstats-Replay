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

