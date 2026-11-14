"""Follows one game server through CRCON and records every match.

Every POLL_SECONDS (2 s at least, CRCON's own refresh rate): read the team view
                      (positions), only while a match is being recorded.
Every 15 seconds:     read the game state (map, score, time left, players).
Match start and end come from CRCON's "MATCH START" / "MATCH ENDED" log lines.
Every LOG_POLL_SECONDS: read the newest log lines (kills, connects...).

Empty server: when the game state shows nobody on the server (and nobody in the
queue), only the game state is read, every 15 s. Positions and logs resume as soon
as someone joins (at most 15 s later; the logs read then cover that gap).

If CRCON gets slow, polling slows down (2 s -> 5 s -> 10 s). After errors it
waits and tries again; it never hammers CRCON.
"""

import logging
import threading
import time
from collections import deque
from pathlib import Path

from .config import ServerConfig
from .crcon import Crcon, CrconError
from .match_writer import MatchWriter, apply_retention, finalize_interrupted, merge_parts

GAMESTATE_EVERY = 15        # seconds
SLOW_SECONDS = 2.0          # response slower than this = CRCON under load
BACKOFF_STEPS = [2, 3, 5, 10]  # seconds between position reads (2 s normally: CRCON refreshes positions every 2 s)
MIN_POLL = 2.0              # never read positions faster than CRCON refreshes them
ERROR_PAUSE = 30            # seconds to wait after 3 errors in a row
IDLE_CLOSE = 30 * 60        # close a match after 30 min without any position change

# Log actions we keep. Chat is counted (who, which channel) but its text is never stored.
KEEP_ACTIONS = {"KILL", "TEAM KILL", "CONNECTED", "DISCONNECTED", "TEAMSWITCH",
                "MATCH START", "MATCH ENDED"}
KEEP_PREFIXES = ("CHAT", "VOTE", "ADMIN", "TK AUTO", "MESSAGE")


def kept(action: str) -> bool:
    return action in KEEP_ACTIONS or action.startswith(KEEP_PREFIXES)

PLATFORMS = {"steam": "pc", "egs": "pc", "epic": "pc", "xbox": "xbox", "ps5": "ps", "ps4": "ps", "playstation": "ps"}


def platform_of(p: dict) -> str:
    raw = (p.get("platform") or "").split("::")[-1].lower()
    return next((v for k, v in PLATFORMS.items() if k in raw), raw or "")


# Scoreboard fields kept from CRCON's team view, in this order (see match_writer.add_stats)
STAT_KEYS = ("kills", "deaths", "team_kills", "vehicle_kills", "vehicles_destroyed",
             "combat", "offense", "defense", "support")
STATS_EVERY = 15            # seconds between scoreboard snapshots (only changes are written)


def extract_players(view: dict) -> list:
    """Flatten CRCON's team view into a list of players with positions."""
    out, seen = [], set()
    for team in ("allies", "axis"):
        side = (view or {}).get(team) or {}
        groups = [(name, sq.get("players") or []) for name, sq in (side.get("squads") or {}).items()]
        if side.get("commander"):
            groups.append(("command", [side["commander"]]))
        for squad, members in groups:
            for p in members:
                pid = p.get("player_id")
                wp = p.get("world_position") or {}
                if not pid or pid in seen:
                    continue
                seen.add(pid)
                out.append({
                    "id": pid,
                    "name": p.get("name", ""),
                    "clan": p.get("clan_tag", ""),
                    "team": team,
                    "squad": p.get("unit_name") or squad,
                    "role": p.get("role"),
                    "pos": (float(wp.get("x", 0)), float(wp.get("y", 0)), float(wp.get("z", 0))),
                    # in-game scoreboard (the same numbers players see in game)
                    "stats": tuple(int(p.get(k) or 0) for k in STAT_KEYS),
                    "loadout": p.get("loadout") or "",
                    "level": int(p.get("level") or 0),
                    # who the player is (saved once per match in players.json)
                    "plat": platform_of(p),
                    "hours": round(((p.get("profile") or {}).get("total_playtime_seconds") or 0) / 3600, 1),
                    "sessions": int((p.get("profile") or {}).get("sessions_count") or 0),
                })
    return out


SQUAD_KEYS = ("combat", "offense", "defense", "support", "kills", "deaths")


def extract_teams(view: dict) -> dict:
    """Per team: is there a commander, and each squad's type, leader and scores."""
    out = {}
    for team in ("allies", "axis"):
        side = (view or {}).get(team) or {}
        squads = {}
        for name, sq in (side.get("squads") or {}).items():
            squads[name] = [sq.get("type") or "", 1 if sq.get("has_leader") else 0,
                            len(sq.get("players") or []), *(int(sq.get(k) or 0) for k in SQUAD_KEYS)]
        cmd = side.get("commander") or {}
        out[team] = {"cmd": cmd.get("player_id") or None, "n": int(side.get("count") or 0), "sq": squads}
    return out


class ServerRecorder(threading.Thread):
    def __init__(self, server: ServerConfig, data_dir: Path, poll_seconds: float,
                 log_poll_seconds: float, keep_matches: int, stop_event: threading.Event):
        super().__init__(name=f"rec-{server.key}", daemon=True)
        self.server = server
        self.crcon = Crcon(server.url, server.api_key)
        self.dir = data_dir / server.key
        self.dir.mkdir(parents=True, exist_ok=True)
        self.poll = poll_seconds
        self.log_poll = log_poll_seconds
        self.keep = keep_matches
        self.stop_event = stop_event
        self.log = logging.getLogger(server.key)

        self.match = None
        self.last_view_sig = None
        self.last_change = time.time()
        self.seen_logs = deque(maxlen=5000)
        self.seen_set = set()
        self.backoff = 0
        self.errors = 0
        self.pending_start = None   # timestamp of a MATCH START not yet opened
        self.pending_events = []    # events received before the match is opened
        self.ended_map = None       # map that just ended: don't reopen it
        self.next_state = 0.0
        self.block_first_map = False  # started between matches: wait for MATCH START
        self.last_stats = 0.0
        self.server_state = None    # [queue, vip queue, allies, axis] from the last game state
        self.empty = False          # nobody on the server (from the game state): only the game state is read

    # ---- helpers ---------------------------------------------------------
    def _sleep(self, seconds: float) -> bool:
        """Sleep, but wake up immediately on stop. Returns False if stopping."""
        return not self.stop_event.wait(max(0.0, seconds))

    def _note_response(self, elapsed: float) -> None:
        self.errors = 0
        if elapsed > SLOW_SECONDS and self.backoff < len(BACKOFF_STEPS) - 1:
            self.backoff += 1
            self.log.warning("CRCON slow (%.2f s): reading every %d s", elapsed, BACKOFF_STEPS[self.backoff])
        elif elapsed < SLOW_SECONDS / 2 and self.backoff > 0:
            self.backoff -= 1

    def _close_match(self, status: str = "complete") -> None:
        if not self.match:
            return
        meta = self.match.close(status)
        if meta["status"] == "empty":
            self.log.info("Match not kept: nobody was on the map while recording (%s)", self.match.dir.name)
        else:
            self.log.info("Match saved: %s (%s, %d min, %d players, %.0f KB)",
                          self.match.dir.name, status, meta["duration_s"] // 60, meta["players"],
                          (meta.get("bytes_frames", 0) + meta.get("bytes_events", 0)) / 1024)
        self.match = None
        self._merge_parts()
        for name in apply_retention(self.dir, self.keep):
            self.log.info("Old match deleted (keeping %d): %s", self.keep, name)

    def _merge_parts(self) -> None:
        """A match split by a restart of the recorder becomes one match again."""
        try:
            for name, n in merge_parts(self.dir):
                self.log.info("Joined %d parts of one match (restart during the match): %s", n, name)
        except Exception:  # noqa: BLE001 - never stop recording because of this
            self.log.exception("Could not join the parts of a match")

    # ---- match boundaries ----------------------------------------------------
    # Authoritative signals are CRCON's "MATCH START" / "MATCH ENDED" log lines.
    # The game state is only used to (a) start recording when the recorder is
    # launched in the middle of a match and (b) notice a map change if a log
    # line was missed.

    def _open_match(self, map_info: dict, start_ts: float, why: str) -> None:
        self.match = MatchWriter(self.dir, self.server.key, self.server.game, map_info, start_ts)
        self.last_view_sig = None
        self.last_change = time.time()
        self.log.info("Recording new match: %s (%s), started %.0f s ago [%s]",
                      self.match.meta["map_name"], self.match.meta["game_mode"],
                      time.time() - start_ts, why)
        for ev in self.pending_events:
            if ev["ts"] >= start_ts - 5:
                self.match.add_event(ev)
        self.pending_events = []

    def check_gamestate(self) -> None:
        state, elapsed = self.crcon.gamestate()
        self._note_response(elapsed)
        cur = state.get("current_map") or {}
        map_id = cur.get("id")
        match_time = float(state.get("match_time") or 0)
        remaining = float(state.get("time_remaining") or 0)
        played = max(0.0, match_time - remaining)
        now = time.time()

        if self.match and map_id and map_id != self.match.map_id:
            self.log.info("Map changed without a MATCH ENDED line: closing the match")
            self._close_match()
        if self.block_first_map:
            self.ended_map, self.block_first_map = map_id, False
        if self.ended_map and map_id != self.ended_map:
            self.ended_map = None

        if not self.match and map_id and map_id != self.ended_map:
            # Accept the MATCH START time if the game state agrees with it
            # (avoids opening the new match on the old map's end screen)
            # Offensive/skirmish clocks do not count time played like Warfare: trust MATCH START there
            warfare = (cur.get("game_mode") or "warfare") == "warfare"
            if self.pending_start and (not warfare or played < 600 or abs(now - self.pending_start - played) < 900):
                self._open_match(cur, self.pending_start, "MATCH START")
                self.pending_start = None
            elif 30 < remaining < match_time - 30:
                # The clock is running, so a match is in progress. If the MATCH START line
                # disagrees with the clock (seen on some servers), trust the clock.
                if self.pending_start:
                    self.log.warning("MATCH START was %.0f s ago but the game clock says %.0f s played: "
                                     "using the clock", now - self.pending_start, played)
                    self.pending_start = None
                self._open_match(cur, now - played, "joined mid-match")
        self.server_state = [int(state.get("queue_count") or 0), int(state.get("vip_queue_count") or 0),
                             int(state.get("num_allied_players") or 0), int(state.get("num_axis_players") or 0)]
        was_empty, self.empty = self.empty, sum(self.server_state) == 0
        if self.empty != was_empty:
            if self.empty:
                self.log.info("Server empty: only the game state is read, every %d s", GAMESTATE_EVERY)
            else:
                self.log.info("Players on the server: positions and logs resume")
        if self.match:
            self.match.set_score(int(state.get("allied_score") or 0), int(state.get("axis_score") or 0), now)

    # ---- positions -------------------------------------------------------------
    def read_positions(self) -> None:
        view, elapsed = self.crcon.team_view()
        self._note_response(elapsed)
        players = extract_players(view)
        sig = tuple(sorted((p["id"], p["pos"]) for p in players))
        if sig == self.last_view_sig:
            return  # same answer as last time (CRCON cache): nothing new
        self.last_view_sig = sig
        if self.match and players:
            now = time.time()
            if self.match.add_frame(now, players):
                self.last_change = now
            if now - self.last_stats >= STATS_EVERY:
                self.match.add_stats(now, players)
                self.match.add_teams(now, extract_teams(view), self.server_state)
                self.last_stats = now

    # ---- logs ------------------------------------------------------------------
    def _new_log_lines(self) -> list:
        result, elapsed = self.crcon.recent_logs(300)
        self._note_response(elapsed)
        lines = (result or {}).get("logs", []) if isinstance(result, dict) else (result or [])
        new = []
        for line in lines:
            key = (line.get("timestamp_ms"), line.get("raw") or line.get("line_without_time"))
            if key in self.seen_set:
                continue
            self.seen_set.add(key)
            self.seen_logs.append(key)
            if len(self.seen_set) > self.seen_logs.maxlen:
                self.seen_set = set(self.seen_logs)
            new.append(line)
        new.reverse()  # oldest first
        return new

    @staticmethod
    def _to_event(line: dict) -> dict:
        action = line.get("action") or ""
        ev = {"ts": (line.get("timestamp_ms") or 0) / 1000, "a": action}
        for src, dst in (("player_id_1", "p1"), ("player_name_1", "n1"),
                         ("player_id_2", "p2"), ("player_name_2", "n2"), ("weapon", "w")):
            if line.get(src):
                ev[dst] = line[src]
        if action.startswith("MATCH"):
            ev["m"] = line.get("message")
        elif action.startswith("CHAT"):
            # only who spoke and on which channel: the text is never kept
            ev["a"] = "CHAT"
            ev["ch"] = "team" if "[Team]" in action else "unit" if "[Unit]" in action else "all"
            ev.pop("p2", None); ev.pop("n2", None)
        elif action.startswith(("VOTE", "ADMIN", "TK AUTO", "MESSAGE")):
            # server and admin notices (votes, kicks, automatic warnings)
            ev["m"] = (line.get("message") or line.get("line_without_time") or "")[:240]
        return ev

    def prime_logs(self) -> None:
        """At startup: read recent history once to know where we are in the match."""
        lines = self._new_log_lines()
        last_start = last_end = None
        for line in lines:
            if line.get("action") == "MATCH START":
                last_start = (line.get("timestamp_ms") or 0) / 1000
            elif line.get("action") == "MATCH ENDED":
                last_end = (line.get("timestamp_ms") or 0) / 1000
        if last_start and (not last_end or last_start > last_end):
            self.pending_start = last_start
            self.pending_events = [self._to_event(l) for l in lines
                                   if (kept(l.get("action") or "")
                                       and (l.get("timestamp_ms") or 0) / 1000 >= last_start - 5)]
            self.log.info("Current match started %.0f s ago (from logs)", time.time() - last_start)
        elif last_end:
            self.block_first_map = True
            self.log.info("Between matches (last MATCH ENDED %.0f s ago)", time.time() - last_end)

    def read_logs(self) -> None:
        for line in self._new_log_lines():
            action = line.get("action") or ""
            if not kept(action):
                continue
            ev = self._to_event(line)
            if action == "MATCH START":
                if self.match:
                    self._close_match()
                self.pending_start = ev["ts"]
                self.pending_events = [ev]
                self.ended_map = None
                self.next_state = 0  # check the game state right away
                continue
            if self.match:
                if ev["ts"] >= self.match.start_ts - 5:
                    self.match.add_event(ev)
                if action == "MATCH ENDED":
                    self.ended_map = self.match.map_id
                    self._close_match()
            else:
                self.pending_events.append(ev)
                del self.pending_events[:-1000]

    # ---- main loop ---------------------------------------------------------
    def run(self) -> None:
        for name in finalize_interrupted(self.dir):
            self.log.info("Recovered an interrupted match: %s", name)
        self._merge_parts()
        self.log.info("Following %s", self.server.url)
        next_logs = 0.0
        while not self.stop_event.is_set():
            try:
                self.prime_logs()
                break
            except CrconError as e:
                self.log.warning("Cannot read logs yet: %s", e)
                if not self._sleep(ERROR_PAUSE):
                    return

        while not self.stop_event.is_set():
            started = time.time()
            try:
                if started >= self.next_state:
                    was_empty = self.empty
                    self.check_gamestate()
                    self.next_state = started + GAMESTATE_EVERY
                    if was_empty and not self.empty:
                        next_logs = 0   # someone joined: catch up on the logs right away
                if self.empty:
                    # nobody on the server: no positions, no logs, just the next game state check
                    if self.match and started - self.last_change > IDLE_CLOSE:
                        self.log.info("No activity for 30 min: closing the match")
                        self._close_match()
                    if not self._sleep(self.next_state - time.time()):
                        break
                    continue
                if started >= next_logs:
                    self.read_logs()
                    next_logs = started + self.log_poll
                if self.match:          # positions are only kept during a match
                    self.read_positions()
                if self.match and started - self.last_change > IDLE_CLOSE:
                    self.log.info("No activity for 30 min: closing the match")
                    self._close_match()
            except CrconError as e:
                self.errors += 1
                self.log.warning("CRCON error %d: %s", self.errors, e)
                if self.errors >= 3:
                    self.log.warning("3 errors in a row: pausing %d s", ERROR_PAUSE)
                    if not self._sleep(ERROR_PAUSE):
                        break
                    self.errors = 0
                    continue
            except Exception:  # noqa: BLE001 - keep the service alive, log the bug
                self.log.exception("Unexpected error")
            interval = max(self.poll, MIN_POLL, BACKOFF_STEPS[self.backoff])
            if not self._sleep(interval - (time.time() - started)):
                break

        # Stopping: keep what we have, mark it as interrupted
        if self.match:
            self._close_match("interrupted")
        self.log.info("Stopped")
