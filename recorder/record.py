"""Start the HLL match recorder.

Usage, from the project folder:
  python recorder/record.py          (Ctrl+C to stop; the current match is kept)

Settings are in .env (see .env.example).
"""

import logging
import signal
import sys
import threading
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from hllrec.config import load_config  # noqa: E402
from hllrec.server_recorder import ServerRecorder  # noqa: E402


def main() -> None:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)-7s [%(name)s] %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
    )
    cfg = load_config()
    stop = threading.Event()
    signal.signal(signal.SIGINT, lambda *_: stop.set())
    if hasattr(signal, "SIGTERM"):
        signal.signal(signal.SIGTERM, lambda *_: stop.set())

    logging.info("Recorder starting: %d server(s), saving to %s", len(cfg.servers), cfg.data_dir)
    threads = [ServerRecorder(s, cfg.data_dir, cfg.poll_seconds, cfg.log_poll_seconds,
                              cfg.keep_matches, stop) for s in cfg.servers]
    for t in threads:
        t.start()
    try:
        while any(t.is_alive() for t in threads):
            stop.wait(1)
    except KeyboardInterrupt:
        stop.set()
    for t in threads:
        t.join(timeout=30)
    logging.info("Recorder stopped")


if __name__ == "__main__":
    main()
