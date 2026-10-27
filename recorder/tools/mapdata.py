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


def load_configs():
    maps_cfg = json.loads((MAPS / "maps.json").read_text(encoding="utf-8"))
    sp = json.loads((MAPS / "strongpoints.json").read_text(encoding="utf-8"))
    return maps_cfg, sp


def map_payload(map_id: str, maps_cfg=None, sp=None) -> dict | None:
    """Everything a page needs to draw one map. map_id may carry a suffix
    (e.g. 'wdeve_warfare_day'); None if the map is unknown."""
    if maps_cfg is None:
        maps_cfg, sp = load_configs()
    base = map_id.split("_")[0]
    cfg = maps_cfg.get(base)
    if not cfg:
        return None
    info = (sp or {}).get(base, {})
    ingame = cfg.get("ingame")
    if ingame and (MAPS / ingame["image"]).exists():
        image, world, baked, note = MAPS / ingame["image"], ingame["world"], True, ""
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
