"""Small website to browse and watch the recorded matches.

Usage, from the project folder:
  python recorder/serve.py            then open http://localhost:8080

Pages:
  /                         home: the servers, then each server's matches
  /replay/<server>/<match>  the replay (add ?download=1 to save it as one .html file)
  /maps                     HLL Maps: the interactive tactical map (with drawing tools)
  /hof                      HLL Hall of fame: stats over every recorded match

It only reads the files in data/; it never talks to CRCON or the game servers.
There are no accounts yet: by default it only answers this computer (127.0.0.1).
Do not open it to the internet before the login is added.

Settings (.env, all optional):
  WEB_HOST=127.0.0.1   WEB_PORT=8080
  SERVER_NAME_VN1=7Cav Vietnam #1     (display name of each server)
"""

import json
import logging
import sys
import threading
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, quote, unquote, urlparse

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(HERE / "tools"))

from hllrec.config import _read_env_file  # noqa: E402
import build_replay  # noqa: E402
import build_tacmap  # noqa: E402
import hof  # noqa: E402

log = logging.getLogger("web")
ENV = _read_env_file()
DATA = Path(ENV.get("DATA_DIR", str(ROOT / "data" / "matches")))
DATA = DATA if DATA.is_absolute() else ROOT / DATA
CACHE = ROOT / "data" / "replays"
INDEX = ROOT / "web" / "index.html"
HOF_PAGE = ROOT / "web" / "hof.html"
_lock = threading.Lock()
FAVICON = b'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 16 16"><circle cx="8" cy="8" r="6" fill="#d9b44a"/></svg>'


def server_list() -> list:
    """Servers named in .env (SERVERS=...) plus any folder already in data/matches."""
    keys = [k.strip() for k in ENV.get("SERVERS", "").split(",") if k.strip()]
    if DATA.exists():
        keys += sorted(d.name for d in DATA.iterdir() if d.is_dir() and d.name not in keys)
    out = []
    for key in keys:
        matches = list_matches(key)
        out.append({
            "key": key,
            "name": ENV.get(f"SERVER_NAME_{key}", key),
            "game": ENV.get(f"GAME_{key}", "hllv"),
            "matches": len(matches),
            "recording": next((m for m in matches if m["status"] == "recording"), None),
            "last": matches[0] if matches else None,
        })
    return out


def match_dir(server: str, match: str) -> Path | None:
    """The folder of one match, only if it really is one inside data/matches."""
    d = (DATA / server / match).resolve()
    if d.parent.parent != DATA.resolve() or not (d / "meta.json").exists():
        return None
    return d


def list_matches(server: str) -> list:
    base = DATA / server
    if not base.is_dir() or base.resolve().parent != DATA.resolve():
        return []
    out = []
    for meta_path in base.glob("*/meta.json"):
        try:
            m = json.loads(meta_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        out.append({
            "id": meta_path.parent.name,
            "map_id": m.get("map_id"),
            "map_name": m.get("map_name"),
            "game_mode": m.get("game_mode"),
            "start_utc": m.get("start_utc"),
            "end_utc": m.get("end_utc"),
            "duration_s": m.get("duration_s") or 0,
            "score": m.get("score"),
            "status": m.get("status"),
            "players": m.get("players") or 0,
            "size": (m.get("bytes_frames") or 0) + (m.get("bytes_events") or 0),
        })
    out.sort(key=lambda m: m["id"], reverse=True)
    return out


def replay_html(folder: Path) -> bytes:
    """Built once per match and kept in data/replays; a match still being
    recorded is rebuilt every time so it shows the latest positions."""
    meta = json.loads((folder / "meta.json").read_text(encoding="utf-8"))
    cached = CACHE / f"{folder.parent.name}_{folder.name}.html"
    # rebuild when the match, the page, the builder code or the map files changed
    tools = ROOT / "recorder" / "tools"
    deps = [build_replay.TEMPLATE, tools / "build_replay.py", tools / "mapdata.py"]
    deps += [p for p in (ROOT / "maps").rglob("*") if p.is_file() and "screens" not in p.parts]
    newest = max([p.stat().st_mtime for p in folder.iterdir()] + [p.stat().st_mtime for p in deps if p.exists()])
    if meta.get("status") != "recording" and cached.exists() and cached.stat().st_mtime >= newest:
        return cached.read_bytes()
    with _lock:
        reload_builders()
        html = build_replay.render(folder).encode("utf-8")
        if meta.get("status") != "recording":
            CACHE.mkdir(parents=True, exist_ok=True)
            cached.write_bytes(html)
    return html


_loaded = {}


def reload_builders() -> None:
    """Pick up changes to the builder code without restarting the website."""
    global build_replay, build_tacmap, hof
    import importlib
    import mapdata
    for mod in (mapdata, build_replay, build_tacmap, hof):
        f = Path(mod.__file__)
        if _loaded.get(f.name, f.stat().st_mtime) != f.stat().st_mtime:
            importlib.reload(mapdata)
            build_replay = importlib.reload(build_replay)
            build_tacmap = importlib.reload(build_tacmap)
            hof = importlib.reload(hof)
            break
    for mod in (mapdata, build_replay, build_tacmap, hof):
        f = Path(mod.__file__)
        _loaded[f.name] = f.stat().st_mtime


def tacmap_html() -> bytes:
    """The maps page, rebuilt when the page template or the map data changed."""
    out = build_tacmap.OUT
    sources = [build_tacmap.TEMPLATE, ROOT / "maps" / "maps.json", ROOT / "maps" / "strongpoints.json"]
    sources += list((ROOT / "maps" / "ingame").glob("*")) + list((ROOT / "maps" / "icons").glob("*"))
    newest = max(p.stat().st_mtime for p in sources if p.exists())
    sources += [ROOT / "recorder" / "tools" / "build_tacmap.py", ROOT / "recorder" / "tools" / "mapdata.py"]
    newest = max(p.stat().st_mtime for p in sources if p.exists())
    if not out.exists() or out.stat().st_mtime < newest:
        with _lock:
            reload_builders()
            build_tacmap.main()
    return out.read_bytes()


class Handler(BaseHTTPRequestHandler):
    server_version = "hll-match-recorder"

    def log_message(self, fmt, *args):
        log.info("%s %s", self.address_string(), fmt % args)

    def send(self, code: int, body: bytes, ctype: str, extra: dict | None = None):
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        for k, v in (extra or {}).items():
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(body)

    def json(self, data, code=200):
        self.send(code, json.dumps(data, ensure_ascii=False).encode("utf-8"), "application/json; charset=utf-8")

    def not_found(self):
        self.send(404, b"Not found", "text/plain; charset=utf-8")

    def do_GET(self):
        url = urlparse(self.path)
        parts = [unquote(p) for p in url.path.strip("/").split("/") if p]
        try:
            if not parts:
                return self.send(200, INDEX.read_bytes(), "text/html; charset=utf-8")
            if parts == ["favicon.ico"]:
                return self.send(200, FAVICON, "image/svg+xml")
            if parts == ["api", "servers"]:
                return self.json(server_list())
            if len(parts) == 3 and parts[:2] == ["api", "matches"]:
                return self.json(list_matches(parts[2]))
            if len(parts) == 3 and parts[0] == "replay":
                folder = match_dir(parts[1], parts[2])
                if not folder:
                    return self.not_found()
                extra = {}
                if "download" in parse_qs(url.query):
                    name = f"{parts[1]}_{parts[2]}.html"
                    extra["Content-Disposition"] = f"attachment; filename=\"{name}\"; filename*=UTF-8''{quote(name)}"
                return self.send(200, replay_html(folder), "text/html; charset=utf-8", extra)
            if parts == ["hof"]:
                return self.send(200, HOF_PAGE.read_bytes(), "text/html; charset=utf-8")
            if parts == ["api", "hof"]:
                srv = (parse_qs(url.query).get("server") or [None])[0]
                if srv and srv not in [d.name for d in DATA.iterdir() if d.is_dir()]:
                    return self.not_found()
                names = {k[len("SERVER_NAME_"):]: v for k, v in ENV.items() if k.startswith("SERVER_NAME_")}
                with _lock:
                    reload_builders()
                    data = hof.hall_of_fame(DATA, names, srv)
                return self.json(data)
            if parts == ["tacmap"]:
                return self.send(301, b"", "text/plain", {"Location": "/maps"})
            if parts == ["maps"]:
                return self.send(200, tacmap_html(), "text/html; charset=utf-8")
            return self.not_found()
        except (BrokenPipeError, ConnectionResetError):
            pass
        except Exception:  # keep serving; show the error in the terminal
            log.exception("Error on %s", self.path)
            self.send(500, b"Server error, see the terminal", "text/plain; charset=utf-8")


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)-7s [%(name)s] %(message)s",
                        datefmt="%Y-%m-%d %H:%M:%S")
    host, port = ENV.get("WEB_HOST", "127.0.0.1"), int(ENV.get("WEB_PORT", 8080))
    httpd = ThreadingHTTPServer((host, port), Handler)
    shown = "localhost" if host in ("127.0.0.1", "0.0.0.0") else host
    log.info("Replay website on http://%s:%d  (Ctrl+C to stop)  matches from %s", shown, port, DATA)
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        pass
    log.info("Stopped at %s", datetime.now(timezone.utc).isoformat(timespec="seconds"))


if __name__ == "__main__":
    main()
