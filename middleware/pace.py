"""Pacing, so one account (or a home media server importing a whole library) can never jam IPTV Boss.

Nobody is refused: a request over the limit waits its turn, then goes ahead as normal.

* Whole lists (every channel, movie or show): each account gets LIST_BURST right away, then one every
  MW_LIST_PACE_SECONDS. A player opening normally never notices.
* Movie and show details: each costs IPTV Boss seconds of work, so each account asks one at a time
  and no more than MW_DETAIL_AT_ONCE run at once across the server.
* Media-server importers (Emby, Jellyfin, Plex tools and similar, known by their User-Agent) share one
  slow lane across all customers for lists and details: one every MW_IMPORTER_PACE_SECONDS, so several
  importing at the same moment still cannot jam IPTV Boss. Player apps never enter this lane.
"""
import asyncio
import re
import time
from contextlib import asynccontextmanager

LIST_ACTIONS = ("get_live_streams", "get_vod_streams", "get_series")
DETAIL_ACTIONS = ("get_vod_info", "get_series_info")
LIST_BURST = 6
IMPORTERS = re.compile(r"emby|jellyfin|plex|xteve|threadfin|dispatcharr|channels|m3u4u|tvheadend", re.I)
_FORGET_AFTER = 10000           # accounts remembered before the idle ones are dropped


class _Lane:
    """One request every `every` seconds after the first `burst` (the same rule as nginx's limit_req)."""

    def __init__(self, every, burst):
        self.every = every
        self.burst = burst
        self.due = {}

    def wait_for(self, key):
        now = time.monotonic()
        if len(self.due) > _FORGET_AFTER:
            self.due = {k: t for k, t in self.due.items() if t > now}
        t = max(self.due.get(key, now), now)
        self.due[key] = t + self.every
        return max(0.0, t - self.burst * self.every - now)


class Pacer:
    def __init__(self, config):
        self.lists = _Lane(config.list_pace_seconds, LIST_BURST) if config.list_pace_seconds > 0 else None
        self.importers = _Lane(config.importer_pace_seconds, 0) if config.importer_pace_seconds > 0 else None
        self.detail_at_once = config.detail_at_once
        self._details = asyncio.Semaphore(config.detail_at_once) if config.detail_at_once > 0 else None
        self._accounts = {}     # username -> [lock, holders and waiters]
        self.waits = 0          # requests that had to wait, for the health answer

    async def turn(self, request, username, action):
        """Wait until this list or detail request may go ahead."""
        wait = 0.0
        if self.importers is not None and (action in LIST_ACTIONS or action in DETAIL_ACTIONS) \
                and IMPORTERS.search(request.headers.get("User-Agent", "")):
            wait = self.importers.wait_for("importers")
        elif self.lists is not None and action in LIST_ACTIONS and username:
            wait = self.lists.wait_for(username)
        if wait > 0:
            self.waits += 1
            await asyncio.sleep(wait)

    @asynccontextmanager
    async def detail(self, username):
        """Hold a detail lookup's turn: one per account, MW_DETAIL_AT_ONCE across the server."""
        if self._details is None:
            yield
            return
        entry = self._accounts.setdefault(username, [asyncio.Lock(), 0])
        entry[1] += 1
        try:
            if entry[0].locked() or self._details.locked():
                self.waits += 1
            async with entry[0]:
                async with self._details:
                    yield
        finally:
            entry[1] -= 1
            if entry[1] == 0 and self._accounts.get(username) is entry:
                del self._accounts[username]
