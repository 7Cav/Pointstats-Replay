"""Read-only client for CRCON's HTTP API. Only "view" endpoints are ever called."""

import json
import time
import urllib.error
import urllib.parse
import urllib.request

USER_AGENT = "hll-match-recorder/0.1"


class CrconError(Exception):
    pass


class Crcon:
    def __init__(self, url: str, api_key: str, timeout: float = 15):
        self.base = url.rstrip("/") + "/api/"
        self.timeout = timeout
        self.headers = {
            "Authorization": f"Bearer {api_key}",
            "Accept": "application/json",
            "User-Agent": USER_AGENT,
        }

    def get(self, endpoint: str, **params):
        """Return (result, seconds_taken). Raises CrconError on any failure."""
        query = ("?" + urllib.parse.urlencode(params)) if params else ""
        req = urllib.request.Request(self.base + endpoint + query, headers=self.headers)
        started = time.perf_counter()
        try:
            with urllib.request.urlopen(req, timeout=self.timeout) as resp:
                body = resp.read()
        except urllib.error.HTTPError as e:
            text = e.read().decode("utf-8", "replace")[:300]
            raise CrconError(f"{endpoint}: HTTP {e.code} {text}") from None
        except (urllib.error.URLError, TimeoutError, OSError) as e:
            raise CrconError(f"{endpoint}: {e}") from None
        elapsed = time.perf_counter() - started
        try:
            data = json.loads(body)
        except ValueError:
            raise CrconError(f"{endpoint}: answer is not JSON") from None
        if data.get("failed"):
            raise CrconError(f"{endpoint}: {data.get('error')}")
        return data.get("result"), elapsed

    # The three read-only endpoints the recorder uses
    def gamestate(self):
        return self.get("get_gamestate")

    def team_view(self):
        return self.get("get_team_view")

    def recent_logs(self, count: int = 300):
        # Newest first. Read from CRCON's own database: no RCON request.
        return self.get("get_recent_logs", start=0, end=count)
