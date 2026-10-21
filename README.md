# HLL Match Recorder

Records Hell Let Loose (Vietnam and WWII) matches from CRCON and replays them on a 2D map, to review positioning after EXFOR, SP, operations and FTX.

**Status:** proof of concept. The recorder, the replay viewer and a local replay website work. Accounts/login come next.

## How it works
- Reads player positions (every 2 s) and game logs from **CRCON**, using a read-only account. It never opens its own RCON connection to the game servers.
- Saves each match as a small compressed file (about 0.5–2 MB per 1h30 match).
- Replays matches on a 2D map with a timeline. Garrisons, outposts and vehicles are estimated from player movement and shown as estimates.
- Private, invite-only access. Optional admin-only live map.

## Project layout
| Folder | What goes there |
| --- | --- |
| `recorder/` | Python service that reads from CRCON and saves matches |
| `web/` | Web API and the 2D map viewer |
| `maps/` | Map images and their calibration |
| `docs/` | Technical plan and notes |

## Configuration
Copy `.env.example` to `.env` and fill it in. **`.env` holds secrets and is never committed.**

## Running the recorder

On Windows (for testing), from the project folder:
```
python recorder/record.py
```
Ctrl+C stops it; the current match is kept.

On the Linux VM (24/7), from the project folder:
```
sudo docker compose up -d --build
sudo docker compose logs -f recorder
```
This also starts the website on port 8080 of the VM (home network only until the login exists).

## Watching the replays

Start the website (in a second terminal, the recorder keeps running in the first):
```
python recorder/serve.py
```
Then open http://localhost:8080 : pick a server, then a match. Each replay can also be downloaded as one .html file.

### Accounts
Every page needs a login. Create the first admin once, in a terminal (the password is typed, never shown):
```
python recorder/manage_users.py create-admin <login>
```
Then log in and use **Admin panel** (top right) to create the other accounts (role *member* or *admin*),
reset a password, disable or delete an account. Everyone can change their own password in **My account**.
Accounts are kept in `data/users.json` (passwords hashed with PBKDF2-SHA256, never in clear) and are never committed.
Forgotten admin password: `python recorder/manage_users.py reset-password <login>`.
By default the website only answers the computer it runs on. Before opening it to the internet (Cloudflare Tunnel),
set `WEB_SECURE_COOKIES=1` and `WEB_TRUST_PROXY=1` in `.env`.

Check what was recorded:
```
python recorder/tools/inspect_match.py
```

Each match is saved in `data/matches/<server>/<date>_<map>/`:
- `meta.json` (map, mode, times, score)
- `players.json` (name, clan, level, platform, time played on the server)
- `frames.jsonl.xz` (positions)
- `events.jsonl.xz` (kills, connects, team switches, votes, admin notices; chat is counted, its text is never saved)
- `stats.jsonl.xz` (the game's scoreboard every 15 s)
- `teams.jsonl.xz` (commanders, each squad's type, leader and scores, the server queue, every 15 s)

The website has three tabs: **7Cav Match Replays**, **Servers Hall of fame** (stats over every recorded match,
built from `data/summaries/`, which is made automatically) and **Maps**. **Maps** first asks for the game: Hell Let Loose: Vietnam (`/maps/hllv`) or WWII (`/maps/ww2`, coming soon).
In **Maps**, each logged-in user can save a map (strongpoints, sector owners, assets, drawings) under a name
and open it again later. Saved maps are kept per user in `data/usermaps/<login>.json` (not a cache: back it up).

### Public maps page (optional)
With `PUBLIC_MAPS_PORT=8081` in `.env`, the website also answers on that port with the maps page alone,
for everyone: no login, no saving, no link to the private pages, PNG export and shareable links only.
Point a public hostname (e.g. `maps.pointstats.com`) to `http://localhost:8081` in the Cloudflare Tunnel.
