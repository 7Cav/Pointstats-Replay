"""Map data shared by the tactical map and the replay pages.

For each map: the base image (the in-game version made from screenshots when
there is one, grid included; otherwise the plain top-down image), the world
area it covers (cm), and the Warfare sectors with their possible strongpoints.
"""

import base64
import json
from pathlib import Path

MAPS = Path(__file__).resolve().parents[2] / "maps"


def data_uri(path: Path) -> str:
    mime = "image/png" if path.suffix.lower() == ".png" else "image/jpeg"
    return f"data:{mime};base64," + base64.b64encode(path.read_bytes()).decode()


# each game has its own map list: Vietnam in maps/, Hell Let Loose (WW2) in maps/ww2/
GAME_DIRS = {"hllv": MAPS, "ww2": MAPS / "ww2"}


# CRCON / .env names of the games: GAME_<server>=hllv (Vietnam) or hll (WW2)
GAME_ALIASES = {"hll": "ww2", "hllww2": "ww2", "ww2": "ww2", "hllv": "hllv"}


def game_dir_key(game) -> str:
    return GAME_ALIASES.get(str(game or "hllv").lower(), "hllv")


# older WW2 layer names (e.g. "PHL_L_1944_Warfare") -> our map ids
WW2_MAP_ALIASES = {"phl": "purpleheartlane", "smdm": "stmariedumont", "sme": "stmereeglise", "hurtgen": "hurtgenforest",
                   "elsenborn": "elsenbornridge", "omaha": "omahabeach", "utah": "utahbeach", "juno": "junobeach",
                   "alamein": "elalamein", "hill": "hill400"}


def load_configs(game: str = "hllv"):
    d = GAME_DIRS[game_dir_key(game)]
    maps_cfg = json.loads((d / "maps.json").read_text(encoding="utf-8"))
    sp_file = d / "strongpoints.json"
    sp = json.loads(sp_file.read_text(encoding="utf-8")) if sp_file.exists() else {}
    return maps_cfg, sp


def map_payload(map_id: str, maps_cfg=None, sp=None) -> dict | None:
    """Everything a page needs to draw one map. map_id may carry a suffix
    (e.g. 'wdeve_warfare_day'); None if the map is unknown."""
    if maps_cfg is None:
        maps_cfg, sp = load_configs()
    base = map_id.split("_")[0].lower()
    if base not in maps_cfg:
        base = WW2_MAP_ALIASES.get(base, base)
    cfg = maps_cfg.get(base)
    if not isinstance(cfg, dict):
        return None
    info = (sp or {}).get(base, {})
    teams = cfg.get("teams") or ["US", "NVA"]
    ingame = cfg.get("ingame")
    if ingame and (MAPS / ingame["image"]).exists():
        image, world, baked, note = MAPS / ingame["image"], ingame["world"], True, ""
    elif not cfg.get("image") or not (MAPS / cfg["image"]).exists():
        # listed, but no in-game screenshot compiled yet
        return {"id": base, "name": info.get("name") or cfg.get("name") or base, "teams": teams, "unavailable": True,
                "us_side": "left to right", "image": None, "world": {"x0": -100000, "x1": 100000, "ytop": 60000, "ybot": -60000},
                "grid_baked": False, "note": "", "sectors": []}
    else:
        ext = cfg["extent"]
        image, world, baked = MAPS / cfg["image"], {"x0": -ext, "x1": ext, "ytop": ext, "ybot": -ext}, False
        note = "Map image from a third-party site; the in-game version will replace it once screenshots are compiled."
    status = info.get("names_status", "")
    if info and "verified" not in status and "confirmed" not in status:
        note = (note + " " if note else "") + "Strongpoint names not yet checked in game."
    if info and "measured" not in info.get("positions_status", ""):
        note = (note + " " if note else "") + "Strongpoint positions are approximate."
    return {
        "id": base,
        "name": info.get("name") or cfg.get("name") or base,
        "teams": teams,
        "us_side": info.get("us_side", "left to right"),
        "image": data_uri(image),
        "world": world,
        "grid_baked": baked,
        "note": note,
        "sectors": [{"area": s["area"],
                     "strongpoints": [{"name": p["name"], "x": p["x"], "y": p["y"], "r": p["r"], **({"zone": p["zone"]} if p.get("zone") else {})}
                                      for p in s["strongpoints"]]}
                    for s in info.get("warfare_sectors", [])],
    }
