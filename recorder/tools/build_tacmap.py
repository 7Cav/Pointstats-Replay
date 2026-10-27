"""Build the stand-alone interactive tactical map (one .html file).

Usage, from the project folder:
  python recorder/tools/build_tacmap.py

Reads maps/maps.json, maps/strongpoints.json and the map images, writes
data/tacmap.html. Open it in any browser; no server needed.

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
OUT = ROOT / "data" / "tacmap.html"


def main() -> None:
    maps_cfg, sp = load_configs()
    out_maps = [m for m in (map_payload(mid, maps_cfg, sp) for mid in sp) if m]
    icons = []
    manifest = MAPS / "icons" / "icons.json"
    if manifest.exists():
        for ic in json.loads(manifest.read_text(encoding="utf-8"))["icons"]:
            f = MAPS / "icons" / ic["file"]
            if f.exists():
                icons.append({"id": ic["id"], "label": ic["label"], "group": ic["group"], "src": data_uri(f)})
    # role icons (white on transparent, the same files as the replays): placed in blue or red in the page
    roles = []
    role_dir = MAPS / "icons" / "roles"
    if (role_dir / "roles.json").exists():
        for role, f in json.loads((role_dir / "roles.json").read_text(encoding="utf-8"))["roles"].items():
            if (role_dir / f).exists():
                roles.append({"id": role, "src": data_uri(role_dir / f)})
    data = {"default": "wdeve", "maps": out_maps, "icons": icons, "roles": roles}
    html = TEMPLATE.read_text(encoding="utf-8").replace(
        "/*__TACMAP__*/null", json.dumps(data, ensure_ascii=False, separators=(",", ":")))
    OUT.parent.mkdir(parents=True, exist_ok=True)
    OUT.write_text(html, encoding="utf-8")
    print(f"Tactical map written: {OUT}  ({OUT.stat().st_size / 1e6:.1f} MB, {len(out_maps)} maps)")


if __name__ == "__main__":
    main()
