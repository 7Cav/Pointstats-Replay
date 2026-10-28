"""Build the stand-alone interactive tactical map (one .html file).

Usage, from the project folder:
  python recorder/tools/build_tacmap.py

Reads maps/maps.json, maps/strongpoints.json and the map images, writes
data/tacmap.html (Vietnam); the same from maps/ww2/ for data/tacmap_ww2.html
(Hell Let Loose WW2, maps without screenshots listed as unavailable). Open it in any browser; no server needed.

For each map, a base made from in-game screenshots (the "ingame" entry in
maps.json, grid included) is used when it exists. Otherwise the plain top-down
image is used and the grid is drawn on top.
"""

import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from mapdata import MAPS, data_uri, load_configs, map_payload  # noqa: E402

ROOT = Path(__file__).resolve().parents[2]
TEMPLATE = ROOT / "web" / "tacmap.html"
OUTS = {"hllv": ROOT / "data" / "tacmap.html", "ww2": ROOT / "data" / "tacmap_ww2.html"}
OUT = OUTS["hllv"]
GAMES = {"hllv": {"id": "hllv", "title": "Hell Let Loose: Vietnam", "short": "Vietnam", "default": "wdeve"},
         "ww2": {"id": "ww2", "title": "Hell Let Loose (WW2)", "short": "WW2", "default": "stmereeglise"}}
# assets and roles that only exist in Vietnam
VIETNAM_ONLY = {"tunnel", "us-boat", "nva-boat", "transport-helicopter", "supply-helicopter",
                "us-ammo-depot", "nva-ammo-depot", "us-mortar", "nva-mortar", "aa-gun"}
VIETNAM_ROLES = {"helicopterpilot", "helicopterlogisticsofficer", "mortarobserver", "mortarsupport", "mortargunner",
                 "grenadier", "specialist"}
WW2_ROLES = {"assault", "automaticrifleman", "support", "antitank"}   # not in Vietnam
REPLAY_ONLY_ROLES = {"officer"}   # WW2 name of the squad leader: same icon, listed once


def main(game: str = "hllv") -> None:
    maps_cfg, sp = load_configs(game)
    order = maps_cfg.get("_order") or list(sp)
    out_maps = [m for m in (map_payload(mid, maps_cfg, sp) for mid in order) if m]
    icons = []
    manifest = MAPS / "icons" / "icons.json"
    if manifest.exists():
        for ic in json.loads(manifest.read_text(encoding="utf-8"))["icons"]:
            f = MAPS / "icons" / ic["file"]
            if ic.get("game") and ic["game"] != game:
                continue
            label = ic["label"]
            if game == "ww2" and ic["id"] in ("us-tank", "nva-tank"):
                label = label.replace("Tank", "Medium tank")   # WW2 has light, medium and heavy tanks
            if f.exists() and not (game != "hllv" and ic["id"] in VIETNAM_ONLY):
                icons.append({"id": ic["id"], "label": label, "group": ic["group"], "src": data_uri(f)})
    # role icons (white on transparent, the same files as the replays): placed in blue or red in the page
    roles = []
    role_dir = MAPS / "icons" / "roles"
    if (role_dir / "roles.json").exists():
        for role, f in json.loads((role_dir / "roles.json").read_text(encoding="utf-8"))["roles"].items():
            if role not in REPLAY_ONLY_ROLES and (role_dir / f).exists() and not (game != "hllv" and role in VIETNAM_ROLES) and not (game == "hllv" and role in WW2_ROLES):
                roles.append({"id": role, "src": data_uri(role_dir / f)})
    data = {"default": GAMES[game]["default"], "game": GAMES[game], "maps": out_maps, "icons": icons, "roles": roles}
    out = OUTS[game]
    html = TEMPLATE.read_text(encoding="utf-8").replace(
        "/*__TACMAP__*/null", json.dumps(data, ensure_ascii=False, separators=(",", ":")))
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(html, encoding="utf-8")
    print(f"Tactical map written: {out}  ({out.stat().st_size / 1e6:.1f} MB, {len(out_maps)} maps)")


if __name__ == "__main__":
    for g in (sys.argv[1:] or GAMES):
        main(g)
