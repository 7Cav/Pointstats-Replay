"""Print a summary of recorded matches, to check that recording works.

Usage, from the project folder:
  python recorder/tools/inspect_match.py                 (lists all recorded matches)
  python recorder/tools/inspect_match.py <match folder>  (details for one match)
"""

import json
import lzma
import sys
from collections import Counter
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
MATCHES = ROOT / "data" / "matches"


def open_lines(folder: Path, name: str):
    xz, plain = folder / (name + ".xz"), folder / name
    if xz.exists():
        with lzma.open(xz, "rt", encoding="utf-8") as f:
            yield from (json.loads(line) for line in f if line.strip())
    elif plain.exists():
        with plain.open(encoding="utf-8") as f:
            yield from (json.loads(line) for line in f if line.strip())


def list_matches() -> None:
    metas = sorted(MATCHES.glob("*/*/meta.json"))
    if not metas:
        print(f"No matches yet in {MATCHES}")
        return
    print(f"{'Server':<6} {'Match folder':<40} {'Status':<12} {'Min':>4} {'Players':>7} {'KB':>6}  Score")
    for m in metas:
        meta = json.loads(m.read_text(encoding="utf-8"))
        kb = (meta.get("bytes_frames", 0) + meta.get("bytes_events", 0)) / 1024
        score = meta.get("score") or {}
        print(f"{meta['server']:<6} {m.parent.name:<40} {meta['status']:<12} {meta['duration_s'] // 60:>4} "
              f"{meta['players']:>7} {kb:>6.0f}  {score.get('allies', '?')}-{score.get('axis', '?')}")


def details(folder: Path) -> None:
    meta = json.loads((folder / "meta.json").read_text(encoding="utf-8"))
    print(json.dumps(meta, indent=1, ensure_ascii=False))
    frames = list(open_lines(folder, "frames.jsonl"))
    events = list(open_lines(folder, "events.jsonl"))
    updates = sum(len(f["p"]) for f in frames)
    roles = Counter(u[3] for f in frames for u in f.get("u", []))
    print(f"\nFrames: {len(frames)}, position updates: {updates}")
    if frames:
        print(f"Time covered: {frames[0]['t']:.0f} s -> {frames[-1]['t']:.0f} s")
    print("Roles seen:", dict(roles.most_common()))
    print("Events:", dict(Counter(e["a"] for e in events).most_common()))
    kills = Counter(e.get("w") for e in events if e["a"] == "KILL")
    print("Top weapons:", kills.most_common(8))


if __name__ == "__main__":
    if len(sys.argv) > 1:
        p = Path(sys.argv[1])
        details(p if p.is_absolute() else ROOT / p)
    else:
        list_matches()
