"""
CRCON probe (read-only)
=======================
Reads player positions and game logs from CRCON's API for a few minutes,
saves the raw data, and prints a summary. It never connects to the game
server's RCON itself and only calls "view" endpoints:

  - get_team_view    (player positions; CRCON caches it for 2 s)
  - get_gamestate    (map, score, time left; CRCON caches it for 2 s)
  - get_recent_logs  (kills, connects...; read from CRCON's own database)

Safety: if CRCON answers slowly, the probe slows down (2 s -> 5 s -> 10 s).
After 3 errors in a row it stops by itself. Ctrl+C stops it anytime.

Settings come from the .env file at the root of the project:
  CRCON_URL_VN1=https://your-crcon-address
  CRCON_API_KEY_VN1=your-api-key
  POLL_SECONDS=2

Usage, from the project folder:
  py recorder/crcon_probe.py            (Windows)
  python3 recorder/crcon_probe.py       (Linux)
Optional: add a number of seconds to record, e.g.  py recorder/crcon_probe.py 300
"""

import gzip
import json
import math
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from collections import defaultdict
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SLOW_SECONDS = 1.5          # a response slower than this counts as "slow"
BACKOFF_STEPS = [2, 5, 10]  # polling intervals used when CRCON gets slow
MAX_ERRORS_IN_A_ROW = 3


def load_env() -> dict:
    env_file = ROOT / ".env"
    if not env_file.exists():
        sys.exit(f"Missing {env_file}. Copy .env.example to .env and fill it in.")
    env = {}
    for line in env_file.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if line and not line.startswith("#") and "=" in line:
            key, value = line.split("=", 1)
            env[key.strip()] = value.strip().strip('"').strip("'")
    return env


class Crcon:
    def __init__(self, url: str, api_key: str):
        if not url.startswith(("http://", "https://")):
            url = "https://" + url
        self.base = url.rstrip("/") + "/api/"
        self.headers = {
            "Authorization": f"Bearer {api_key}",
            "Accept": "application/json",
            "User-Agent": "hll-match-recorder-probe/1.0",
        }

    def get(self, endpoint: str, **params):
        query = ("?" + urllib.parse.urlencode(params)) if params else ""
        req = urllib.request.Request(self.base + endpoint + query, headers=self.headers)
        started = time.perf_counter()
        with urllib.request.urlopen(req, timeout=15) as resp:
            body = resp.read()
        elapsed = time.perf_counter() - started
        data = json.loads(body)
        if data.get("failed"):
            raise RuntimeError(f"{endpoint}: {data.get('error')}")
        return data.get("result"), elapsed, len(body)


def find_players(obj):
    """Yield every dict that looks like a player (has world_position), anywhere in the team view."""
    if isinstance(obj, dict):
        if "world_position" in obj and ("player_id" in obj or "name" in obj):
            yield obj
        for value in obj.values():
            yield from find_players(value)
    elif isinstance(obj, list):
        for value in obj:
            yield from find_players(value)


def xyz(player):
    wp = player.get("world_position") or {}
    return float(wp.get("x", 0)), float(wp.get("y", 0)), float(wp.get("z", 0))


def main():
    duration = int(sys.argv[1]) if len(sys.argv) > 1 else 180
    env = load_env()
    url = env.get("CRCON_URL_VN1")
    key = env.get("CRCON_API_KEY_VN1")
    if not url or not key or "your-" in url or "put-the" in key:
        sys.exit("Fill in CRCON_URL_VN1 and CRCON_API_KEY_VN1 in .env first.")
    poll = float(env.get("POLL_SECONDS", 2))

    crcon = Crcon(url, key)
    out = ROOT / "data" / f"probe_{datetime.now():%Y%m%d_%H%M%S}"
    out.mkdir(parents=True)
    print(f"Probe started: {duration} s, every {poll:g} s. Saving to {out}")

    # 1. Game state once at the start (checks the key works)
    try:
        state, t, _ = crcon.get("get_gamestate")
    except urllib.error.HTTPError as e:
        body = e.read().decode("utf-8", "replace")[:600]
        print(f"CRCON refused the request (HTTP {e.code}) at {crcon.base}get_gamestate")
        print("Server answer (first 600 characters):")
        print(body or "(empty)")
        if "cloudflare" in body.lower() or "error code: 10" in body.lower():
            print("\n-> This looks like Cloudflare blocking the script, not CRCON.")
        elif "permission" in body.lower() or '"failed"' in body:
            print("\n-> CRCON answered: the key works but is missing a permission (likely 'can view gamestate').")
        sys.exit(1)
    (out / "gamestate_start.json").write_text(json.dumps(state, indent=2), encoding="utf-8")
    print(f"Connected. Game state answered in {t:.2f} s.")

    start = time.time()
    frames = []
    times = []
    sizes = []
    errors_in_a_row = 0
    step = 0
    last_pos = {}
    max_speed = defaultdict(float)
    spawns = []
    xs, ys, zs = [], [], []
    roles = set()

    try:
        while time.time() - start < duration:
            t0 = time.time()
            try:
                view, elapsed, size = crcon.get("get_team_view")
                errors_in_a_row = 0
            except Exception as e:  # noqa: BLE001
                errors_in_a_row += 1
                print(f"\n  error ({errors_in_a_row}/{MAX_ERRORS_IN_A_ROW}): {e}")
                if errors_in_a_row >= MAX_ERRORS_IN_A_ROW:
                    print("Too many errors in a row: stopping to protect CRCON.")
                    break
                time.sleep(BACKOFF_STEPS[-1])
                continue

            times.append(elapsed)
            sizes.append(size)
            frames.append({"t": round(t0 - start, 2), "view": view})

            alive = 0
            players = list(find_players(view))
            for p in players:
                pid = p.get("player_id") or p.get("name")
                pos = xyz(p)
                roles.add(str(p.get("role")))
                prev = last_pos.get(pid)
                if pos != (0.0, 0.0, 0.0):
                    alive += 1
                    xs.append(pos[0]); ys.append(pos[1]); zs.append(pos[2])
                    if prev and prev[1] != (0.0, 0.0, 0.0):
                        dt = t0 - prev[0]
                        speed = math.dist(pos[:2], prev[1][:2]) / 100 / dt if dt > 0 else 0
                        if speed < 150:  # ignore teleports (respawns)
                            max_speed[p.get("name")] = max(max_speed[p.get("name")], speed)
                    if prev is None or prev[1] == (0.0, 0.0, 0.0):
                        spawns.append((round(t0 - start), p.get("name"), p.get("team"),
                                       p.get("role"), p.get("unit_name"), tuple(round(c) for c in pos)))
                last_pos[pid] = (t0, pos)

            # Slow down if CRCON is slow, speed back up when it recovers
            if elapsed > SLOW_SECONDS and step < len(BACKOFF_STEPS) - 1:
                step += 1
                print(f"\n  CRCON slow ({elapsed:.2f} s): slowing to every {BACKOFF_STEPS[step]} s")
            elif elapsed < SLOW_SECONDS / 2 and step > 0:
                step -= 1
            interval = max(poll, BACKOFF_STEPS[step])

            print(f"\r  t={int(t0 - start):>4}s  players={len(players):>3}  alive={alive:>3}  "
                  f"response={elapsed:.2f}s  ", end="")
            time.sleep(max(0.0, interval - (time.time() - t0)))
    except KeyboardInterrupt:
        print("\nStopped by you.")
    print()

    # 2. Logs for the probe period, read from CRCON's own database
    try:
        logs, _, _ = crcon.get("get_recent_logs", end=10000)
        (out / "logs.json").write_text(json.dumps(logs, indent=1), encoding="utf-8")
        n_logs = len(logs.get("logs", [])) if isinstance(logs, dict) else len(logs or [])
    except Exception as e:  # noqa: BLE001
        n_logs = f"not available ({e})"

    # 3. Save positions compressed, to measure real storage size
    raw = json.dumps(frames).encode()
    (out / "positions.json.gz").write_bytes(gzip.compress(raw, 9))
    gz_size = (out / "positions.json.gz").stat().st_size
    elapsed_total = max(1, time.time() - start)
    per_90min = gz_size / elapsed_total * 5400

    lines = [
        f"Frames recorded: {len(frames)} over {elapsed_total:.0f} s",
        f"CRCON response time: avg {sum(times)/max(1,len(times)):.2f} s, max {max(times, default=0):.2f} s",
        f"Roles seen: {sorted(roles)}",
        f"Log lines available: {n_logs}",
        f"Compressed positions: {gz_size/1024:.0f} KB -> about {per_90min/1e6:.1f} MB per 1h30 match (raw JSON, not yet optimised)",
    ]
    if xs:
        lines += [
            f"X range (cm): {min(xs):.0f} .. {max(xs):.0f}",
            f"Y range (cm): {min(ys):.0f} .. {max(ys):.0f}",
            f"Z range (cm): {min(zs):.0f} .. {max(zs):.0f}",
        ]
    else:
        lines.append("NO positions seen: no live players, or the team view has no world_position.")
    lines.append("Fastest players (m/s; ~5 = running, 10+ = vehicle):")
    lines += [f"  {name}: {v:.1f}" for name, v in sorted(max_speed.items(), key=lambda kv: -kv[1])[:10]]
    lines.append(f"Spawn events seen: {len(spawns)}")
    lines += [f"  t={s[0]}s {s[1]} team={s[2]} role={s[3]} squad={s[4]} at {s[5]}" for s in spawns[:40]]

    summary = "\n".join(lines)
    (out / "summary.txt").write_text(summary, encoding="utf-8")
    print(summary)
    print(f"\nDone. Results are in: {out}")


if __name__ == "__main__":
    main()
