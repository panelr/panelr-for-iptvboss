"""The web app: proxies IPTV Boss, filters for customers with picks, and serves the panel API.

Customers without picks get IPTV Boss's answers untouched (apart from ids
kept inside 32 bits, see idmap.py). When filtering fails for any reason the
unfiltered answer is sent, so the middleware can show a customer too much
but never breaks their player.
"""
import asyncio
import base64
import gzip
import hmac
import json
import logging
import os
import re
import time
import zlib
from collections import OrderedDict
from urllib.parse import parse_qs, parse_qsl, urlencode

from yarl import URL

from aiohttp import ClientConnectorError, ClientSession, ClientTimeout, TCPConnector, web

from . import __version__, idmap, playlist
from .renumber import Renumber
from .filters import empty_epg, filter_categories, filter_m3u, filter_panel_api, filter_rows
from .guide import GuideStore, file_version, gzip_stream
from .store import TYPES, Store
from .streams import StreamIndex, layout_of
from . import queued, tidy
from .pace import DETAIL_ACTIONS, Pacer
from .queued import QueuedLogins

log = logging.getLogger("middleware")

HOP_BY_HOP = {"connection", "keep-alive", "proxy-authenticate", "proxy-authorization", "te", "trailer",
              "trailers", "transfer-encoding", "upgrade"}
CATEGORY_ACTIONS = {"get_live_categories": "live", "get_vod_categories": "vod", "get_series_categories": "series"}
LIST_ACTIONS = {"get_live_streams": "live", "get_vod_streams": "vod", "get_series": "series"}
# Answers that carry stream or series ids: they are kept inside 32 bits for players (idmap.py).
ID_ACTIONS = set(LIST_ACTIONS) | {"get_vod_info", "get_series_info", "get_short_epg", "get_simple_data_table"}

ID_PARAMS = ("stream_id", "series_id", "vod_id")
EPG_ACTIONS = ("get_short_epg", "get_simple_data_table")
SHORT_EPG_DEFAULT = 4           # listings get_short_epg sends when the player gives no limit, as IPTV Boss does
REFRESH_RETRY_SECONDS = 30      # after a sync IPTV Boss is busy installing it; a refresh keeps asking this often
REFRESH_RETRY_LIMIT = 20        # ... for at most this many tries (10 minutes)
STREAM_PATHS = {"live": "live", "movie": "vod", "series": "series"}
MAP_MAX_AGE = 300
# Requests from players. These may wait while IPTV Boss is busy; a panel's API calls never do.
PLAYER_PATHS = ("/player_api.php", "/get.php", "/xmltv.php", "/panel_api.php",
                "/live/", "/movie/", "/series/", "/timeshift/")
BUSY_STATUSES = {503}           # what IPTV Boss answers while it installs a revision (about 80 s per desktop close)
GOOD_SAVE_SECONDS = 30            # how often the index of last good lists is written to disk
SLOW_ANSWER_SECONDS = 6           # a player with a remembered answer waits no longer than this
BUSY_BACKOFF = (0.5, 1.0, 2.0)  # seconds between tries, the last one repeated
GOOD_KEYS_MAX = 50000           # list requests whose last good answer is remembered
LIST_CACHE_MIN = 256 * 1024     # smaller lists are prepared per request; caching them buys nothing


def json_response(data, status=200):
    return web.json_response(data, status=status, dumps=lambda d: json.dumps(d, separators=(",", ":")))


def raw_response(status, headers, body):
    resp = web.Response(status=status, body=body)
    if headers.get("Content-Type"):
        resp.headers["Content-Type"] = headers["Content-Type"]
    return resp


def passthrough_response(status, headers, body):
    """A whole answer sent on with its headers, so a redirect keeps its Location."""
    resp = web.Response(status=status, body=body)
    for k, v in headers.items():
        if k.lower() not in HOP_BY_HOP and k.lower() not in ("content-length", "content-encoding"):
            resp.headers.add(k, v)
    return resp


class Middleware:
    def __init__(self, config):
        self.config = config
        os.makedirs(config.data_dir, exist_ok=True)
        self.store = Store(os.path.join(config.data_dir, "middleware.db"), config.new_categories,
                           config.category_grace_days)
        self.streams = StreamIndex()
        self.renumber = Renumber(os.path.join(config.data_dir, "middleware.db"))
        self.guides = GuideStore(config.data_dir)
        self.queued = QueuedLogins(config.data_dir)  # logins IPTV Boss accepted during a sync but has not made yet
        self.pace = Pacer(config)                 # list and detail pacing per account (see pace.py)
        self.session = None
        self._guide_locks = {}
        self._guide_refresh = {}                  # layout -> background task bringing its guide up to date
        self._guide_logins = {}                   # layout -> a login that can download its guide (for refreshes)
        self._map_locks = {}
        self._recorded = set()                    # (type, layout, size, crc32) already written to the store
        self._observed = set()                    # (type, size, crc32) of lists renumber.py has learned from
        self._learning = {}                       # (type, size) -> learning running in the background
        self._lists = OrderedDict()               # (size, crc32) -> (compacted, gzipped): full lists, no picks
        self._lists_bytes = 0
        self._list_locks = {}
        self._redirects = OrderedDict()           # (kind, username, password, tail) -> Location, served while IPTV Boss is busy
        self._good = OrderedDict()                # player's list/category request -> (size, crc32) of its last good answer
        self._good_bodies = OrderedDict()         # (size, crc32) -> (content type, gzipped answer), served while IPTV Boss is busy
        self._good_bytes = 0
        self._good_pending = set()                # answers being compressed right now
        self._stale_served = 0.0                  # when a busy spell was last answered from memory (for the log)
        self._good_dir = os.path.join(config.data_dir, "last-good")  # the same lists on disk, so a restart keeps them
        self._good_dirty = False
        self._good_saver = None
        self._good_refreshing = set()             # list requests IPTV Boss is still answering after a slow spell
        self._slow_logged = 0.0

    # ---- lifecycle ------------------------------------------------------

    async def start(self, app):
        timeout = ClientTimeout(total=None, sock_connect=10, sock_read=self.config.request_timeout)
        # Sent on every call to IPTV Boss unless the player's proxy already sent its own.
        headers = {"X-Forwarded-Proto": self.config.forwarded_proto} if self.config.forwarded_proto else None
        self.session = ClientSession(timeout=timeout, auto_decompress=False, connector=TCPConnector(limit=200),
                                     headers=headers)
        if self.config.last_good_mb > 0:
            try:
                loaded = await asyncio.get_running_loop().run_in_executor(None, self._load_good)
                if loaded:
                    log.info("%d last good lists loaded from disk", loaded)
            except Exception:
                log.exception("could not load the last good lists from disk; starting without them")
            self._good_saver = asyncio.create_task(self._save_good_loop())

    async def stop(self, app):
        if self._good_saver:
            self._good_saver.cancel()
            if self._good_dirty:
                try:
                    self._save_good_index()
                except Exception:
                    log.exception("could not save the last good lists")
        if self.session:
            await self.session.close()
        self.store.close()
        self.renumber.close()

    # ---- helpers --------------------------------------------------------

    @staticmethod
    def player_request(request):
        return request.rel_url.path.startswith(PLAYER_PATHS)

    async def open_upstream(self, method, url, wait, on_busy=None, **kw):
        """Start a request to IPTV Boss, waiting through a busy spell when `wait` is set.

        IPTV Boss refuses every request with 503 for about 80 seconds each time a revision is
        installed (the desktop closing, a restore). A player that gets the 503 shows an error, so a
        player's request is retried until IPTV Boss answers or MW_BUSY_WAIT_SECONDS runs out, in
        which case the last answer is passed on unchanged. `on_busy`, if given, is called once on
        the first refusal and may return a web.Response to send instead of waiting.
        Returns a ClientResponse the caller must release, or the web.Response from `on_busy`.
        """
        limit = self.config.busy_wait_seconds if wait else 0
        sw = queued.swap.get()
        if sw is not None:
            # A login IPTV Boss has queued: asked under its stand-in (see queued.py)
            url = queued.to_standin(url, sw)
            if "data" in kw:
                kw["data"] = queued.form_to_standin(kw["data"], sw)
        started = time.monotonic()
        attempt = 0
        while True:
            try:
                up = await self.session.request(method, url, **kw)
            except ClientConnectorError:
                if time.monotonic() - started >= limit:
                    raise
                up = None
            if up is not None and up.status not in BUSY_STATUSES:
                if attempt:
                    log.info("IPTV Boss was busy for %.0f s; %s answered after %d tries", time.monotonic() - started,
                             url.split("?")[0], attempt + 1)
                return up
            if attempt == 0 and on_busy is not None:
                alt = on_busy()
                if alt is not None:
                    if up is not None:
                        up.release()
                    return alt
            if time.monotonic() - started >= limit:
                if attempt:
                    log.warning("IPTV Boss still busy after %.0f s; passing its answer on for %s",
                                time.monotonic() - started, url.split("?")[0])
                if up is None:
                    raise OSError("IPTV Boss is not accepting connections")
                return up
            if up is not None:
                up.release()
            await asyncio.sleep(min(BUSY_BACKOFF[min(attempt, len(BUSY_BACKOFF) - 1)],
                                    max(0.0, limit - (time.monotonic() - started))))
            attempt += 1

    def alias(self):
        return self.renumber.alias or None

    def needs_observing(self, body):
        """Whether a list must be read for renumber.py: it carries oversized ids, or renumbered ones may be in it."""
        return self.renumber.active or idmap.has_big_ids(body)

    def _rows_sync(self, ctype, body, want_rows):
        """Read a list for renumber.py (see rows_of / learn). Runs in a worker thread for big lists."""
        seen = (ctype, len(body), zlib.crc32(body))
        known = seen in self._observed
        if known and not want_rows:
            return None                               # learned from this exact answer already: nothing to read
        if not known and not self.needs_observing(body):
            return json.loads(body) if want_rows else None
        rows = json.loads(body)
        if not isinstance(rows, list):
            return rows
        if known:
            self.renumber.translate(ctype, rows)
        else:
            self.renumber.observe(ctype, rows)
            if len(self._observed) > 256:
                self._observed.clear()
            self._observed.add(seen)
        return rows

    async def rows_of(self, ctype, body):
        """A list's rows with the ids players know (renumber.py), read off the event loop when it is big."""
        if len(body) >= LIST_CACHE_MIN:
            return await asyncio.get_running_loop().run_in_executor(None, self._rows_sync, ctype, body, True)
        return self._rows_sync(ctype, body, True)

    async def learn(self, ctype, body):
        """Let renumber.py see a list that is passed on as it is (customers without picks).

        A list that still carries oversized ids comes from an IPTV Boss that has not renumbered: learning
        from it cannot change the answer, so it happens after the answer has gone out, once per list.
        """
        if len(body) < LIST_CACHE_MIN:
            self._rows_sync(ctype, body, False)
            return
        loop = asyncio.get_running_loop()
        if self.learn_later(body):
            key = (ctype, len(body))
            if key not in self._learning:
                task = loop.run_in_executor(None, self._rows_sync, ctype, body, False)
                self._learning[key] = task
                task.add_done_callback(lambda _t, k=key: self._learning.pop(k, None))
            return
        await loop.run_in_executor(None, self._rows_sync, ctype, body, False)

    def learn_later(self, body):
        """Whether learning from this list can wait until its answer is out (it cannot change the answer)."""
        return not self.renumber.alias and idmap.has_big_ids(body)

    @staticmethod
    def path_qs(request):
        """What to ask IPTV Boss for: the player's own path, or one with its compacted ids expanded."""
        return request.get("mw_path_qs") or request.rel_url.path_qs

    def upstream(self, request):
        return self.config.boss_url + self.path_qs(request)

    @staticmethod
    def forward_headers(request, drop_encoding=False):
        headers = {k: v for k, v in request.headers.items() if k.lower() not in HOP_BY_HOP}
        headers.pop("Content-Length", None)
        # No Accept-Encoding from the client: ask for identity, else aiohttp adds gzip and we stream it back undecoded.
        if drop_encoding or "Accept-Encoding" not in headers:
            headers.pop("Accept-Encoding", None)
            headers["Accept-Encoding"] = "identity"
        if request.remote and "X-Forwarded-For" not in headers:
            headers["X-Forwarded-For"] = request.remote
        return headers

    def allows_fn(self, username):
        picks = self.store.picks(username)
        rule = self.store.new_categories_rule()
        layout = self.streams.layout_for_user(username)
        current = {t: self.store.current_ids(t, layout) for t in TYPES}
        return lambda ctype, cid: picks[ctype].allows(cid, rule, current.get(ctype))

    def filters(self, username, ctype=None):
        if not username:
            return False
        picks = self.store.picks(username)
        return picks[ctype].filters if ctype else any(p.filters for p in picks.values())

    @staticmethod
    async def params(request):
        """Query parameters merged with a form body. The raw body is kept for forwarding."""
        merged = dict(request.query)
        if "mw_body" in request or (request.method == "POST" and request.can_read_body):
            body = request["mw_body"] if "mw_body" in request else await request.read()
            request["mw_body"] = body
            if "form" in request.headers.get("Content-Type", ""):
                for key, values in parse_qs(body.decode("utf-8", "replace")).items():
                    merged.setdefault(key, values[0])
        return merged

    @staticmethod
    def expand_ids(request, params):
        """Turn compacted ids a player sends back into IPTV Boss's real ids, in the query and the form body."""
        expanded = idmap.expand_params(params, ID_PARAMS)
        if expanded is None:
            return params
        raw_query = request.rel_url.raw_query_string
        if raw_query:
            new_query = re.sub(r"((?:^|&)(?:stream_id|series_id|vod_id)=)(\d+)",
                               lambda m: m.group(1) + str(idmap.expand(m.group(2))), raw_query)
            if new_query != raw_query:
                request["mw_path_qs"] = request.rel_url.raw_path + "?" + new_query
        body = request.get("mw_body")
        if body and "form" in request.headers.get("Content-Type", ""):
            form = [(k, idmap.expand(v) if k in ID_PARAMS else v)
                    for k, v in parse_qsl(body.decode("utf-8", "replace"), keep_blank_values=True)]
            request["mw_body"] = urlencode(form).encode("utf-8")
        return expanded

    async def proxy(self, request, forbidden=None, on_busy=None, seen=None, on_slow=None):
        """Pass a request to IPTV Boss and stream the answer back unchanged.

        `forbidden` is an optional coroutine called instead when IPTV Boss refuses the request,
        which is how it answers for a customer whose playlist file has not been written yet.
        `on_busy` may supply an answer while IPTV Boss is busy (see open_upstream); `seen` is
        told the status and headers of every answer that arrives from IPTV Boss.
        """
        if "mw_body" in request:
            data = request["mw_body"]
        else:
            data = request.content if request.can_read_body else None
        headers = self.forward_headers(request)
        if "mw_body" not in request and request.content_length is not None:
            headers["Content-Length"] = str(request.content_length)  # keep the size; IPTVBoss rejects uploads without it
        try:
            opening = self.open_upstream(request.method, self.upstream(request), self.player_request(request),
                                         on_busy=on_busy, data=data, headers=headers, allow_redirects=False)
            alt = on_slow() if on_slow is not None else None
            if alt is not None:
                # A remembered answer exists: IPTV Boss gets SLOW_ANSWER_SECONDS, then the player gets that.
                try:
                    up = await asyncio.wait_for(opening, SLOW_ANSWER_SECONDS)
                except asyncio.TimeoutError:
                    log.info("IPTV Boss slow (over %d s); %s served from memory", SLOW_ANSWER_SECONDS,
                             request.rel_url.path.split("/")[1])
                    return alt
            else:
                up = await opening
            if isinstance(up, web.Response):
                return up
            try:
                if seen is not None:
                    seen(up.status, up.headers)
                if up.status == 403 and forbidden is not None:
                    built = await forbidden()
                    if built is not None:
                        return built
                sw = queued.swap.get()
                if sw is not None and _textual(up.headers):
                    # A queued login's answer carries the stand-in's login: read it whole and put it back
                    body = await up.read()
                    if up.headers.get("Content-Encoding", "").lower() == "gzip":
                        body = zlib.decompress(body, wbits=31)
                    out = web.Response(status=up.status, body=queued.from_standin(body, sw))
                    for k, v in up.headers.items():
                        if k.lower() not in HOP_BY_HOP and k.lower() not in ("content-length", "content-encoding"):
                            out.headers.add(k, v)
                    return out
                resp = web.StreamResponse(status=up.status, reason=up.reason)
                for k, v in up.headers.items():
                    if k.lower() not in HOP_BY_HOP:
                        if sw is not None and k.lower() == "location":
                            v = queued.from_standin(v.encode("utf-8"), sw).decode("utf-8")
                        resp.headers.add(k, v)
                await resp.prepare(request)
                async for chunk in up.content.iter_chunked(1 << 16):
                    await resp.write(chunk)
                await resp.write_eof()
                return resp
            finally:
                up.release()
        except (asyncio.TimeoutError, OSError) as e:
            log.warning("IPTV Boss did not answer %s: %s", request.rel_url.path, e)
            return web.Response(status=502, text="Upstream unavailable")

    async def proxy_ids(self, request):
        """Like proxy(), but the whole answer is read so oversized ids can be compacted.

        Anything that is not a JSON 200 (IPTV Boss answers info lookups with a redirect to the
        provider) is sent on with all of its headers, so the redirect still works.
        """
        try:
            status, headers, body = await self.fetch_like(request)
        except (asyncio.TimeoutError, OSError) as e:
            log.warning("IPTV Boss did not answer %s: %s", request.rel_url.path, e)
            return web.Response(status=502, text="Upstream unavailable")
        if status == 200 and "json" in headers.get("Content-Type", "").lower():
            return raw_response(status, headers, idmap.compact_json(body, self.alias()))
        return passthrough_response(status, headers, body)

    async def fetch(self, method, path_qs, headers=None, data=None, wait=False, on_busy=None):
        """Fetch from IPTV Boss uncompressed. Returns (status, headers, body bytes).

        With `wait`, a busy IPTV Boss is waited for (open_upstream); calls made on the
        middleware's own behalf leave it off and fail open as before. `on_busy` may hand back a
        remembered answer instead (a _Remembered), which is returned as it is.
        """
        headers = dict(headers or {})
        headers.pop("Accept-Encoding", None)
        headers["Accept-Encoding"] = "identity"
        up = await self.open_upstream(method, self.config.boss_url + path_qs, wait, on_busy=on_busy, headers=headers,
                                      data=data, allow_redirects=False)
        if isinstance(up, _Remembered):
            return up
        try:
            body = await up.read()
            if up.headers.get("Content-Encoding", "").lower() == "gzip":
                body = zlib.decompress(body, wbits=31)
            sw = queued.swap.get()
            if sw is not None:
                body = queued.from_standin(body, sw)
            return up.status, up.headers, body
        finally:
            up.release()

    async def fetch_like(self, request, remember=False):
        """Repeat the player's own request against IPTV Boss, uncompressed.

        With `remember` (channel, movie and series lists and their categories), the last good
        answer to this exact request is kept, and while IPTV Boss is busy (it refuses everything
        for half a minute or more after each sync and each desktop close) the player gets that
        answer at once instead of waiting. A request never answered before still waits.
        """
        wait = self.player_request(request)
        key = None
        if remember and wait and self.config.last_good_mb > 0:
            key = (request.method, self.path_qs(request), request.get("mw_body") or b"")
        call = self.fetch(request.method, self.path_qs(request), self.forward_headers(request, True),
                          request.get("mw_body"), wait=wait,
                          on_busy=(lambda: self._remembered(key)) if key else None)
        saved = self._remembered(key) if key else None
        if saved is not None and key in self._good_refreshing:
            # Already being asked for this list and slow about it: the saved answer now.
            call.close()
            res = saved
        elif saved is not None:
            # IPTV Boss can also be slow rather than busy (its database jammed during a sync).
            # A player that already has a good answer gets it after SLOW_ANSWER_SECONDS; IPTV
            # Boss's own answer is still read and becomes the saved one for next time.
            task = asyncio.ensure_future(call)
            try:
                res = await asyncio.wait_for(asyncio.shield(task), SLOW_ANSWER_SECONDS)
            except asyncio.TimeoutError:
                now = time.monotonic()
                if now - self._slow_logged > 60:
                    log.info("IPTV Boss slow (over %d s); players get their last good list meanwhile", SLOW_ANSWER_SECONDS)
                self._slow_logged = now
                self._good_refreshing.add(key)
                task.add_done_callback(lambda t: self._late_answer(key, t))
                res = saved
        else:
            res = await call
        if isinstance(res, _Remembered):
            now = time.monotonic()
            if now - self._stale_served > 60:
                log.info("IPTV Boss is busy; players are getting their last list until it answers again")
            self._stale_served = now
            loop = asyncio.get_running_loop()
            body = await loop.run_in_executor(None, gzip.decompress, res.zipped)
            return 200, {"Content-Type": res.content_type}, body
        status, headers, body = res
        if key and status == 200 and body:
            asyncio.create_task(self._remember(key, headers.get("Content-Type", "application/json"), body))
        return status, headers, body

    def _late_answer(self, key, task):
        """IPTV Boss answered a list after the player was already served the saved one: keep it for next time."""
        self._good_refreshing.discard(key)
        if task.cancelled() or task.exception() is not None:
            return
        res = task.result()
        if isinstance(res, _Remembered):
            return
        status, headers, body = res
        if status == 200 and body:
            asyncio.create_task(self._remember(key, headers.get("Content-Type", "application/json"), body))

    def _remembered(self, key):
        """The last good answer to this request, or None (called by open_upstream when IPTV Boss is busy)."""
        found = self._good.get(key)
        entry = self._good_bodies.get(found) if found else None
        if entry is None:
            return None
        self._good.move_to_end(key)
        self._good_bodies.move_to_end(found)
        return _Remembered(entry[0], entry[1])

    async def _remember(self, key, content_type, body):
        """Keep an answer for busy spells: once per distinct answer, compressed, within MW_LAST_GOOD_MB."""
        try:
            loop = asyncio.get_running_loop()
            found = (len(body), await loop.run_in_executor(None, zlib.crc32, body))
            if self._good.get(key) != found:
                self._good_dirty = True
            self._good[key] = found
            self._good.move_to_end(key)
            while len(self._good) > GOOD_KEYS_MAX:
                self._good.popitem(last=False)
                self._good_dirty = True
            if found in self._good_bodies:
                self._good_bodies.move_to_end(found)
                return
            if found in self._good_pending:
                return
            self._good_pending.add(found)
            try:
                zipped = await loop.run_in_executor(None, _gzip_fast, body)
            finally:
                self._good_pending.discard(found)
            self._good_bodies[found] = (content_type, zipped)
            self._good_bytes += len(zipped)
            await loop.run_in_executor(None, self._write_good_body, found, content_type, zipped)
            budget = self.config.last_good_mb * 1024 * 1024
            while self._good_bytes > budget and len(self._good_bodies) > 1:
                gone, (_, old) = self._good_bodies.popitem(last=False)
                self._good_bytes -= len(old)
                self._drop_good_body(gone)
        except Exception:
            log.exception("could not keep a list for busy spells")

    # The last good lists are also kept on disk (one file per distinct answer, plus an index of which
    # request had which answer), so a restart or a swap to a new version starts with them.

    def _good_path(self, found):
        return os.path.join(self._good_dir, "%d-%d.gz" % found)

    def _write_good_body(self, found, content_type, zipped):
        try:
            os.makedirs(self._good_dir, mode=0o700, exist_ok=True)
            path = self._good_path(found)
            tmp = path + ".tmp"
            with open(os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), "wb") as f:
                f.write(content_type.encode("utf-8") + b"\n" + zipped)
            os.replace(tmp, path)
        except OSError:
            log.exception("could not save a last good list to disk")

    def _drop_good_body(self, found):
        try:
            os.remove(self._good_path(found))
        except OSError:
            pass

    def _save_good_index(self):
        rows = [[k[0], k[1], base64.b64encode(k[2] or b"").decode("ascii"), f[0], f[1]]
                for k, f in self._good.items() if f in self._good_bodies]
        os.makedirs(self._good_dir, mode=0o700, exist_ok=True)
        path = os.path.join(self._good_dir, "index.json")
        tmp = path + ".tmp"
        with open(os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), "w") as f:
            json.dump(rows, f)
        os.replace(tmp, path)
        self._good_dirty = False

    async def _save_good_loop(self):
        loop = asyncio.get_running_loop()
        while True:
            await asyncio.sleep(GOOD_SAVE_SECONDS)
            if self._good_dirty:
                try:
                    await loop.run_in_executor(None, self._save_good_index)
                except Exception:
                    log.exception("could not save the last good lists")

    def _load_good(self):
        """Read the lists kept on disk (newest last) within MW_LAST_GOOD_MB. Returns how many requests have one."""
        try:
            with open(os.path.join(self._good_dir, "index.json")) as f:
                rows = json.load(f)
        except (OSError, ValueError):
            return 0
        budget = self.config.last_good_mb * 1024 * 1024
        wanted = []
        for row in rows:
            try:
                key = (row[0], row[1], base64.b64decode(row[2]) or b"")
                found = (int(row[3]), int(row[4]))
            except (IndexError, TypeError, ValueError):
                continue
            wanted.append((key, found))
        # Newest answers first, so the budget keeps the most recent ones.
        for key, found in reversed(wanted):
            if found not in self._good_bodies:
                try:
                    with open(self._good_path(found), "rb") as f:
                        content_type, _, zipped = f.read().partition(b"\n")
                except OSError:
                    continue
                if self._good_bytes + len(zipped) > budget:
                    continue
                self._good_bodies[found] = (content_type.decode("utf-8", "replace"), zipped)
                self._good_bodies.move_to_end(found, last=False)
                self._good_bytes += len(zipped)
            self._good[key] = found
            self._good.move_to_end(key, last=False)
            if len(self._good) >= GOOD_KEYS_MAX:
                break
        # Files no longer referenced are removed.
        keep = {os.path.basename(self._good_path(f)) for f in self._good_bodies}
        try:
            for name in os.listdir(self._good_dir):
                if name.endswith(".gz") and name not in keep:
                    os.remove(os.path.join(self._good_dir, name))
        except OSError:
            pass
        return len(self._good)

    async def ensure_map(self, ctype, username, password, layout=None):
        """Make sure the stream map for a customer's layout is loaded and recent. Returns the layout."""
        if layout is None:
            layout = self.streams.layout_for_user(username)
        if layout is not None and self.streams.is_fresh(ctype, layout, MAP_MAX_AGE):
            return layout
        lock = self._map_locks.setdefault((ctype, layout if layout is not None else username), asyncio.Lock())
        async with lock:
            if layout is None:
                layout = self.streams.layout_for_user(username)
            if layout is not None and self.streams.is_fresh(ctype, layout, MAP_MAX_AGE):
                return layout
            action = {"live": "get_live_streams", "vod": "get_vod_streams", "series": "get_series"}[ctype]
            qs = "/player_api.php?" + urlencode({"username": username, "password": password, "action": action})
            status, _, body = await self.fetch("GET", qs)
            if status != 200:
                return layout
            found = self.streams.update(ctype, await self.rows_of(ctype, body), username, layout)
            if found is not None:   # layout 0 is a real layout
                self.store.record_layout_categories(ctype, found, self.streams.layout_categories(ctype, found))
            return found if found is not None else layout

    def record_categories(self, ctype, layout, body, rows):
        """Write a category list to the catalogue once per distinct answer."""
        seen = (ctype, layout, len(body), zlib.crc32(body))
        if seen in self._recorded:
            return
        self.store.record_categories(ctype, rows, layout)
        if layout is not None:
            self.store.record_layout_categories(
                ctype, layout, [r.get("category_id") for r in rows if isinstance(r, dict)], mark_removed=True)
        if len(self._recorded) > 512:
            self._recorded.clear()
        self._recorded.add(seen)

    # ---- full lists for customers without picks ---------------------------

    async def full_list(self, request, headers, body, ctype):
        """A full list for a customer without picks: ids compacted, prepared once per distinct answer.

        The list is only read when renumber.py needs to see it (oversized or renumbered ids)."""
        wants_gzip = "gzip" in request.headers.get("Accept-Encoding", "").lower()
        loop = asyncio.get_running_loop()
        budget = self.config.list_cache_mb * 1024 * 1024
        if len(body) < LIST_CACHE_MIN or budget <= 0:
            await self.learn(ctype, body)
            compacted = idmap.compact_json(body, self.alias())
            payload = gzip.compress(compacted, compresslevel=5, mtime=0) if wants_gzip else compacted
        else:
            key = (len(body), await loop.run_in_executor(None, zlib.crc32, body), len(self.renumber.alias))
            entry = self._lists.get(key)
            if entry is None:
                lock = self._list_locks.setdefault(key, asyncio.Lock())
                async with lock:
                    entry = self._lists.get(key)
                    if entry is None:
                        later = self.learn_later(body)
                        if not later:
                            await self.learn(ctype, body)
                            key = (key[0], key[1], len(self.renumber.alias))
                        compacted = await loop.run_in_executor(None, idmap.compact_json, body, self.alias())
                        zipped = await loop.run_in_executor(None, _gzip, compacted)
                        entry = (compacted, zipped)
                        if later:
                            await self.learn(ctype, body)     # starts in the background, after the answer is ready
                        self._lists[key] = entry
                        self._lists_bytes += len(compacted) + len(zipped)
                        while self._lists_bytes > budget and len(self._lists) > 1:
                            _, old = self._lists.popitem(last=False)
                            self._lists_bytes -= len(old[0]) + len(old[1])
                self._list_locks.pop(key, None)
            if key in self._lists:
                self._lists.move_to_end(key)
            payload = entry[1] if wants_gzip else entry[0]
        resp = web.Response(status=200, body=payload)
        resp.headers["Content-Type"] = headers.get("Content-Type", "application/json")
        resp.headers["Vary"] = "Accept-Encoding"
        if wants_gzip:
            resp.headers["Content-Encoding"] = "gzip"
        return resp

    # ---- player_api.php --------------------------------------------------

    async def player_api(self, request):
        p = self.expand_ids(request, await self.params(request))
        username, action = p.get("username", ""), p.get("action", "")
        await self.pace.turn(request, username, action)
        if action in DETAIL_ACTIONS:
            async with self.pace.detail(username):
                return await self._answer_player_api(request, p, username, action)
        return await self._answer_player_api(request, p, username, action)

    async def _answer_player_api(self, request, p, username, action):
        if action in EPG_ACTIONS and username and self.config.epg_from_guide:
            try:
                answer = await self.guide_epg(p, action)
            except Exception:
                log.exception("answering %s from the guide failed; asking IPTV Boss", action)
                answer = None
            if answer is not None:
                return answer
        if not action and username:
            # The login answer is kept like a list, so a busy or slow IPTV Boss does not stop an app opening.
            try:
                status, headers, body = await self.fetch_like(request, remember=True)
            except (asyncio.TimeoutError, OSError) as e:
                log.warning("IPTV Boss did not answer a login: %s", e)
                return web.Response(status=502, text="Upstream unavailable")
            return raw_response(status, headers, body)
        watched = action in CATEGORY_ACTIONS or action in LIST_ACTIONS
        plain = self.proxy_ids if action in ID_ACTIONS else self.proxy
        if not username or (not watched and not self.filters(username)):
            return await plain(request)
        try:
            return await self._player_api(request, p)
        except Exception:
            log.exception("filtering player_api %s failed; sending it unfiltered", action)
            return await plain(request)

    async def _player_api(self, request, p):
        username, password, action = p.get("username", ""), p.get("password", ""), p.get("action", "")
        allows = self.allows_fn(username)

        if action in CATEGORY_ACTIONS:
            ctype = CATEGORY_ACTIONS[action]
            status, headers, body = await self.fetch_like(request, remember=True)
            if status != 200:
                return raw_response(status, headers, body)
            rows = json.loads(body)
            if isinstance(rows, list):
                self.record_categories(ctype, self.streams.layout_for_user(username), body, rows)
            if not self.filters(username, ctype):
                return raw_response(status, headers, body)
            return json_response(filter_categories(rows, ctype, allows))

        if action in LIST_ACTIONS:
            ctype = LIST_ACTIONS[action]
            status, headers, body = await self.fetch_like(request, remember=True)
            if status != 200:
                return passthrough_response(status, headers, body)
            if not self.filters(username, ctype):
                # Nothing to filter, so nothing is parsed: the map for this layout loads when it is needed.
                return await self.full_list(request, headers, body, ctype)
            rows = await self.rows_of(ctype, body)
            category = p.get("category_id")
            if category in (None, "") and isinstance(rows, list):
                layout = self.streams.update(ctype, rows, username)
                if layout is not None:
                    self.store.record_layout_categories(ctype, layout, self.streams.layout_categories(ctype, layout))
            if category not in (None, "") and not allows(ctype, category):
                return json_response([])
            return self.json_ids(filter_rows(rows, ctype, allows))

        if action in ("get_short_epg", "get_simple_data_table") and self.filters(username, "live"):
            if not await self.item_allowed("live", p.get("stream_id", ""), username, password, allows):
                return json_response(empty_epg())
            return await self.proxy_ids(request)

        if action == "get_vod_info" and self.filters(username, "vod"):
            if not await self.item_allowed("vod", p.get("vod_id", ""), username, password, allows):
                return json_response({"info": [], "movie_data": []})
            return await self.proxy_ids(request)

        if action == "get_series_info" and self.filters(username, "series"):
            if not await self.item_allowed("series", p.get("series_id", ""), username, password, allows):
                return json_response({"seasons": [], "info": [], "episodes": {}})
            return await self.proxy_ids(request)

        if action in ID_ACTIONS:
            return await self.proxy_ids(request)
        return await self.proxy(request)

    # ---- per-channel guide (get_short_epg, get_simple_data_table) -----------

    async def guide_epg(self, p, action):
        """A channel's listings from the current guide, in IPTV Boss's own format, or None to ask IPTV Boss.

        IPTV Boss answers these from a separate programmes database that it only rebuilds while
        "Universal EPG" output is on, so with that off its answers are frozen at the last rebuild
        and can list events that are not on. The guide players download is rebuilt at every sync
        and already split per channel here, so once it is loaded the answer always comes from it:
        a channel the guide does not carry, or with nothing current, gets an empty listing, exactly
        as a player reading the whole guide would show. IPTV Boss is only asked before the guide
        has loaded (just after a start) or when the channel list cannot be read.

        Every listing carries epg_id "0". Panelr relies on that mark to tell these answers from
        IPTV Boss's (whose epg_id is its guide source number), so it must not change.
        """
        username, password = p.get("username", ""), p.get("password", "")
        stream_id = str(p.get("stream_id", ""))
        if layout_of(stream_id) is None:
            return None
        if self.filters(username, "live") and not await self.item_allowed("live", stream_id, username, password,
                                                                          self.allows_fn(username)):
            return json_response(empty_epg())
        layout = self.streams.layout_for_user(username)
        if layout is None:
            layout = await self.load_epg_ids(username, password)
            if layout is None:
                return None
        epg = self.streams.epg_of(stream_id, layout)
        if not epg and not self.streams.epg_fresh(layout, MAP_MAX_AGE):
            # Not read yet, or a channel added since: the list is read again at most every MAP_MAX_AGE.
            layout = await self.load_epg_ids(username, password, layout) or layout
            epg = self.streams.epg_of(stream_id, layout)
        if epg is None:
            return None
        index = self.fresh_guide(layout, username, password)
        if index is None:
            return None
        if not epg or not index.has(epg):
            return json_response(empty_epg())
        loop = asyncio.get_running_loop()
        programmes = await loop.run_in_executor(None, index.programmes, epg)
        now = time.time()
        if action == "get_short_epg":
            try:
                limit = max(1, min(int(p.get("limit") or SHORT_EPG_DEFAULT), 500))
            except ValueError:
                limit = SHORT_EPG_DEFAULT
            chosen = [x for x in programmes if x["stop"] > now][:limit]
        else:
            chosen = programmes
        return json_response({"epg_listings": [epg_listing(epg, x, action, now) for x in chosen]})

    async def load_epg_ids(self, username, password, layout=None):
        """Read the customer's live list so every stream's guide id is known (layout 0 included). Returns the layout."""
        lock = self._map_locks.setdefault(("epg", layout if layout is not None else username), asyncio.Lock())
        async with lock:
            if layout is not None and self.streams.epg_fresh(layout, MAP_MAX_AGE):
                return layout
            qs = "/player_api.php?" + urlencode({"username": username, "password": password,
                                                 "action": "get_live_streams"})
            status, _, body = await self.fetch("GET", qs)
            if status != 200:
                return layout
            found = self.streams.update("live", await self.rows_of("live", body), username, layout)
            return found if found is not None else layout

    def fresh_guide(self, layout, username, password):
        """The layout's current guide index, without waiting. A check for a newer guide runs in the
        background when the last one is older than MW_EPG_RECHECK_SECONDS (or none is loaded yet)."""
        if username and password:
            self._guide_logins[layout] = (username, password)
        index = self.guides.get(layout)
        if index is not None and self.guides.checked_recently(layout, self.config.epg_recheck_seconds):
            return index
        task = self._guide_refresh.get(layout)
        if task is None or task.done():
            self._guide_refresh[layout] = asyncio.create_task(self._refresh_guide(layout, username, password))
        return index

    def refresh_guides(self):
        """Check every guide in use for a newer one now (called right after a sync). Returns the layouts."""
        started = []
        for layout, (username, password) in list(self._guide_logins.items()):
            self.guides.forget_checked(layout)
            task = self._guide_refresh.get(layout)
            if task is None or task.done():
                self._guide_refresh[layout] = asyncio.create_task(
                    self._refresh_guide(layout, username, password, persist=True))
            started.append(layout)
        return started

    async def api_guides_refresh(self, request):
        """POST /middleware/v1/guides/refresh: a sync has finished, load the new guides now."""
        return json_response({"refreshing": sorted(self.refresh_guides())})

    async def _refresh_guide(self, layout, username, password, persist=False):
        """Bring a layout's guide up to date. With `persist` (a sync has just finished) keep asking
        until IPTV Boss hands over a whole guide: right after a sync it refuses requests for a
        minute or so while it installs the new revision, and one refused try would otherwise leave
        the old guide in place until the next background check."""
        tries = REFRESH_RETRY_LIMIT if persist else 1
        for attempt in range(1, tries + 1):
            try:
                await self.ensure_guide(layout, username, password, recheck=self.config.epg_recheck_seconds)
            except Exception:
                log.exception("refreshing the guide for layout %s failed", layout)
            if self.guides.checked_recently(layout, REFRESH_RETRY_SECONDS * 2) or attempt == tries:
                if persist and attempt > 1:
                    log.info("guide for layout %s brought up to date after %d tries", layout, attempt)
                return
            await asyncio.sleep(REFRESH_RETRY_SECONDS)

    def json_ids(self, data):
        body = json.dumps(data, separators=(",", ":")).encode("utf-8")
        return web.Response(body=idmap.compact_json(body, self.alias()), content_type="application/json")

    async def item_allowed(self, ctype, item_id, username, password, allows):
        if layout_of(item_id) is None:
            return True
        layout = self.streams.layout_for_user(username)
        cats = self.streams.categories_of(ctype, item_id, layout)
        if cats is None:
            layout = await self.ensure_map(ctype, username, password)
            cats = self.streams.categories_of(ctype, item_id, layout)
        return not cats or any(allows(ctype, c) for c in cats)

    # ---- panel_api.php ---------------------------------------------------

    async def panel_api(self, request):
        username = (await self.params(request)).get("username", "")
        if not self.filters(username):
            return await self.proxy_ids(request)
        try:
            status, headers, body = await self.fetch_like(request)
            if status != 200:
                return passthrough_response(status, headers, body)
            return self.json_ids(filter_panel_api(json.loads(body), self.allows_fn(username)))
        except Exception:
            log.exception("filtering panel_api failed; sending it unfiltered")
            return await self.proxy_ids(request)

    # ---- get.php ------------------------------------------------------------

    async def get_php(self, request):
        p = await self.params(request)
        username, password = p.get("username", ""), p.get("password", "")
        if not self.filters(username) and not self.renumber.alias:
            return await self.proxy(request, forbidden=lambda: self.built_playlist(request, username, password))
        try:
            status, headers, body = await self.fetch_like(request)
            if status == 403:
                built = await self.built_playlist(request, username, password)
                if built is not None:
                    status, headers, body = 200, dict(built.headers), built.body
            text = body.decode("utf-8", "replace")
            if status != 200 or not text.lstrip().startswith("#EXTM3U"):
                return raw_response(status, headers, body)
            text = playlist.old_ids(text, self.renumber.alias)
            if not self.filters(username):
                return m3u_response(text, headers)
            layout = await self.ensure_map("live", username, password)
            names = {}
            for row in self.store.categories(layout=layout):
                names.setdefault(row["name"], []).append((row["type"], row["id"]))
            allows = self.allows_fn(username)

            def allows_group(name):
                known = names.get(name)
                return not known or any(allows(t, cid) for t, cid in known)

            return m3u_response(filter_m3u(text, allows_group), headers)
        except Exception:
            log.exception("filtering get.php failed; sending it unfiltered")
            return await self.proxy(request)

    async def built_playlist(self, request, username, password):
        """The customer's playlist, built from IPTV Boss's channel list.

        IPTV Boss writes each customer a playlist file during a sync and refuses get.php until
        that file exists, so anyone created between syncs cannot watch. The channels themselves
        come from the database, so the playlist is built from player_api.php instead and the
        customer is served straight away. Returns None when that cannot be done, which leaves
        IPTV Boss's own answer in place.
        """
        if not username or not password:
            return None
        try:
            rows = {}
            for key, action in (("categories", "get_live_categories"), ("streams", "get_live_streams")):
                qs = "/player_api.php?" + urlencode({"username": username, "password": password, "action": action})
                status, headers, body = await self.fetch("GET", qs)
                if status != 200 or "json" not in headers.get("Content-Type", "").lower():
                    return None
                rows[key] = await self.rows_of("live", body) if key == "streams" else json.loads(body)
            if not isinstance(rows["streams"], list) or not rows["streams"]:
                return None
            extension = "m3u8" if request.query.get("output", "ts").lower() == "m3u8" else "ts"
            text = playlist.build(rows["categories"], rows["streams"], self.public_base(request),
                                  username, password, extension)
        except (asyncio.TimeoutError, OSError, ValueError):
            log.exception("building a playlist for %s failed; leaving IPTV Boss's answer alone", username)
            return None
        log.info("playlist built for %s from the channel list: %d channels (IPTV Boss has no file yet)",
                 username, len(rows["streams"]))
        resp = web.Response(status=200, body=text.encode("utf-8"))
        resp.headers["Content-Type"] = "audio/x-mpegurl; charset=utf-8"
        resp.headers["Content-Disposition"] = 'attachment; filename="playlist.m3u"'
        return resp

    def public_base(self, request):
        """The address the player used, so the URLs in the playlist come back to this server."""
        proto = request.headers.get("X-Forwarded-Proto") or request.scheme
        host = request.headers.get("X-Forwarded-Host") or request.headers.get("Host") or request.url.host
        return "%s://%s" % (proto.split(",")[0].strip(), host.split(",")[0].strip())

    # ---- xmltv.php ----------------------------------------------------------

    async def xmltv(self, request):
        p = await self.params(request)
        username, password = p.get("username", ""), p.get("password", "")
        if not self.filters(username, "live"):
            return await self.proxy(request)
        try:
            layout = await self.ensure_map("live", username, password)
            if layout is not None:
                self._guide_logins[layout] = (username, password)
            index = await self.ensure_guide(layout, username, password) if layout is not None else None
            allows = self.allows_fn(username)
            channels = self.streams.epg_channels(layout, lambda cid: allows("live", cid)) if index else None
            if channels is None:
                return await self.proxy(request)
        except Exception:
            log.exception("building the guide failed; sending it unfiltered")
            return await self.proxy(request)

        gzip_ok = "gzip" in request.headers.get("Accept-Encoding", "").lower()
        resp = web.StreamResponse(status=200)
        resp.headers["Content-Type"] = "application/xml; charset=utf-8"
        resp.headers["Content-Disposition"] = 'attachment; filename="guide.xml"'
        if gzip_ok:
            resp.headers["Content-Encoding"] = "gzip"
        await resp.prepare(request)
        source = index.chunks(channels)
        if gzip_ok:
            source = gzip_stream(source)
        loop = asyncio.get_running_loop()
        done = object()
        while True:
            chunk = await loop.run_in_executor(None, next, source, done)
            if chunk is done:
                break
            if chunk:
                await resp.write(chunk)
        await resp.write_eof()
        return resp

    async def ensure_guide(self, layout, username, password, recheck=None):
        """Rebuild the layout's guide index when IPTV Boss's guide has changed.

        While one request rebuilds, the others keep using the index that is already there. A
        download that is not a whole guide (IPTV Boss answers with an empty body while it is
        writing a new file) is thrown away and the current index stays.
        """
        recheck = self.config.guide_recheck_seconds if recheck is None else recheck
        index = self.guides.get(layout)
        if index and self.guides.checked_recently(layout, recheck):
            return index
        lock = self._guide_locks.setdefault(layout, asyncio.Lock())
        if lock.locked() and index:
            return index
        async with lock:
            index = self.guides.get(layout)
            if index and self.guides.checked_recently(layout, recheck):
                return index
            spool = self.guides.spool()
            raw_path, xml_path = spool.name, spool.name + ".xml"
            try:
                url = self.config.boss_url + "/xmltv.php?" + urlencode({"username": username, "password": password})
                async with self.session.get(url, headers={"Accept-Encoding": "gzip"}, allow_redirects=False) as up:
                    if up.status != 200:
                        return index
                    compressed = up.headers.get("Content-Encoding", "").lower() == "gzip"
                    async for chunk in up.content.iter_chunked(1 << 20):
                        spool.write(chunk)
                spool.close()
                loop = asyncio.get_running_loop()
                # Fingerprint what arrived (usually IPTV Boss's stored .gz, a tenth of the guide), so an
                # unchanged guide is never unpacked or split again; a big one is hundreds of megabytes.
                version = await loop.run_in_executor(None, file_version, raw_path)
                if index and index.version == version:
                    self.guides.mark_checked(layout)
                    return index
                await loop.run_in_executor(None, _unpack, raw_path, xml_path, compressed)
                if not await loop.run_in_executor(None, _whole_guide, xml_path):
                    log.warning("IPTV Boss sent an incomplete guide for layout %s; keeping the current one", layout)
                    return index
                self.guides.mark_checked(layout)
                started = time.time()
                index = await loop.run_in_executor(None, self.guides.install, layout, xml_path, version)
                log.info("guide for layout %s rebuilt: %d channels in %.1fs", layout, len(index.order),
                         time.time() - started)
                return index
            finally:
                spool.close()
                for path in (raw_path, xml_path):
                    try:
                        os.unlink(path)
                    except OSError:
                        pass

    # ---- streams ------------------------------------------------------------

    async def stream(self, request):
        kind = request.match_info["kind"]
        ctype = STREAM_PATHS.get(kind)
        username = request.match_info.get("username", "")
        tail = request.match_info.get("tail", "")
        # Series URLs carry episode ids, which are not IPTV Boss stream ids: never expanded, never refused.
        if kind != "series":
            real = idmap.expand_stream_tail(tail)
            if real is not None:
                tail = real
                head, _, last = request.rel_url.raw_path.rpartition("/")
                query = ("?" + request.rel_url.raw_query_string) if request.rel_url.raw_query_string else ""
                request["mw_path_qs"] = head + "/" + idmap.expand_stream_tail(last) + query
        if ctype and ctype != "series" and self.config.enforce_streams and self.filters(username, ctype):
            item = re.sub(r"\.[A-Za-z0-9]+$", "", tail.rsplit("/", 1)[-1])
            cats = self.streams.categories_of(ctype, item, self.streams.layout_for_user(username))
            if cats:
                allows = self.allows_fn(username)
                if not any(allows(ctype, c) for c in cats):
                    return web.Response(status=403, text="Not in your package")
        # IPTV Boss answers a stream with a redirect to the provider that does not change between
        # revisions, so the last one seen is served while IPTV Boss is busy instead of waiting.
        key = (kind, username, request.match_info.get("password", ""), tail)

        def on_busy():
            location = self._redirects.get(key)
            if location is None:
                return None
            self._redirects.move_to_end(key)
            log.info("IPTV Boss busy; %s served from the remembered redirect", request.rel_url.path)
            return web.Response(status=302, headers={"Location": location})

        def seen(status, headers):
            if status in (301, 302, 307, 308) and headers.get("Location") and self.config.redirect_cache:
                self._redirects[key] = headers["Location"]
                self._redirects.move_to_end(key)
                while len(self._redirects) > self.config.redirect_cache:
                    self._redirects.popitem(last=False)

        def on_slow():
            location = self._redirects.get(key)
            return web.Response(status=302, headers={"Location": location}) if location else None

        return await self.proxy(request, on_busy=on_busy, seen=seen, on_slow=on_slow)

    # ---- panel API ----------------------------------------------------------

    def authorized(self, request):
        given = request.headers.get("X-Middleware-Key", "")
        return bool(given) and hmac.compare_digest(given, self.config.api_key)

    @web.middleware
    async def tidy(self, request, handler):
        """Put right a doubled slash or a space around a login before anything reads the request (tidy.py)."""
        raw_path, raw_query = request.rel_url.raw_path, request.rel_url.raw_query_string
        path = tidy.tidy_path(raw_path)
        player = path.startswith(PLAYER_PATHS)
        query = tidy.tidy_query(raw_query) if player else raw_query
        moved = path != raw_path or query != raw_query
        if moved:
            fixed = request.clone(rel_url=URL(path + ("?" + query if query else ""), encoded=True))
            match = await request.app.router.resolve(fixed)
            match.add_app(request.app)
            match.freeze()
            fixed._match_info = match
            request = fixed
        trimmed = False
        if player and request.method == "POST" and "form" in request.headers.get("Content-Type", "") \
                and request.can_read_body:
            raw = await request.read()
            request["mw_body"] = tidy.tidy_form(raw)
            trimmed = request["mw_body"] is not raw
        if not moved and not trimmed:
            return await handler(request)
        log.info("tidied a request for %s: %s", path.split("/")[1] or "/",
                 "doubled slash" if "//" in raw_path else "spaces around a login")
        return await (self.after_tidy(request) if moved else handler(request))

    async def after_tidy(self, request):
        """The rest of the request's journey, as aiohttp would have run it for the tidied address."""
        async def queued_then_handler(req):
            return await self.queued_logins(req, req.match_info.handler)
        return await self.api_auth(request, queued_then_handler)

    @web.middleware
    async def api_auth(self, request, handler):
        if request.path.startswith("/middleware/v1/") and request.path != "/middleware/v1/health":
            if not self.authorized(request):
                return json_response({"error": "unauthorized",
                                      "message": "A valid X-Middleware-Key header is required."}, 401)
        return await handler(request)

    @web.middleware
    async def queued_logins(self, request, handler):
        """Play a login IPTV Boss has queued (a server sync is running) through its stand-in."""
        if not self.queued.entries or not self.player_request(request):
            return await handler(request)
        username = request.match_info.get("username") or request.query.get("username", "")
        password = request.match_info.get("password") or request.query.get("password", "")
        if not username or username not in self.queued.entries:
            return await handler(request)
        standin = self.queued.lookup(username, password)
        if standin is None:
            return await handler(request)
        if self.queued.due_for_check(username):
            self.queued.checked(username)
            if await self._boss_knows(username, password):
                self.queued.made(username)
                return await handler(request)
        token = queued.swap.set((username, password, standin[0], standin[1]))
        try:
            return await handler(request)
        finally:
            queued.swap.reset(token)

    async def _boss_knows(self, username, password):
        """Has IPTV Boss made this login yet? A quick question; no answer counts as no."""
        qs = "/player_api.php?" + urlencode({"username": username, "password": password})
        try:
            status, headers, body = await asyncio.wait_for(self.fetch("GET", qs), 5)
            if status != 200:
                return False
            info = json.loads(body).get("user_info") or {}
            return str(info.get("auth")) == "1"
        except (asyncio.TimeoutError, OSError, ValueError, AttributeError):
            return False

    async def api_users(self, request):
        """IPTV Boss's user API, passed through. A new user it queues is remembered (see queued.py)."""
        body = await request.read()
        headers = self.forward_headers(request, True)
        try:
            status, up_headers, answer = await self.fetch(request.method, self.path_qs(request), headers, body)
        except (asyncio.TimeoutError, OSError) as e:
            log.warning("IPTV Boss did not answer %s: %s", request.rel_url.path, e)
            return web.Response(status=502, text="Upstream unavailable")
        try:
            if queued.is_queued_answer(status, answer):
                name = self.queued.add(body)
                if name:
                    auth = {k: v for k, v in request.headers.items() if k.lower().startswith("x-iptvboss-api-key")
                            or k.lower() == "authorization"}
                    base = request.rel_url.path.rsplit("/users", 1)[0]
                    asyncio.create_task(self._choose_standins(name, base, auth))
            elif status in (200, 201):
                name = str((json.loads(body) or {}).get("userName") or "")
                if name in self.queued.entries:
                    self.queued.made(name)
        except Exception:
            log.exception("could not note a new user for its stand-in")
        return passthrough_response(status, up_headers, answer)

    async def _choose_standins(self, name, base, auth):
        """Pick, for each layout the queued login is on, an enabled user of that layout to play it through."""
        need = set(self.queued.layouts_needed(name))
        for attempt in range(6):
            found = {}
            try:
                page, pages = 1, 1
                while page <= pages and page < 200 and need - set(found):
                    status, headers, body = await self.fetch(
                        "GET", "%s/users?page=%d&size=100" % (base, page), dict(auth, Accept="application/json"))
                    if status != 200:
                        raise OSError("IPTV Boss answered %s" % status)
                    data = json.loads(body)
                    pages = int(data.get("totalPages") or 1)
                    for user in data.get("items") or []:
                        uname = str(user.get("userName") or "")
                        if not user.get("enabled") or not uname or uname in self.queued.entries:
                            continue
                        for layout, pw in layout_passwords_of(user).items():
                            if layout in need and layout not in found:
                                # A user without category picks, so the queued login sees its own picks only
                                if not self.filters(uname):
                                    found[layout] = [uname, pw]
                    page += 1
            except Exception as e:
                log.warning("choosing a stand-in for %s failed (%s); trying again", name, e)
            if found:
                self.queued.set_standins(name, found)
            if need <= set(found):
                log.info("stand-in ready for the queued login %s", name)
                return
            await asyncio.sleep(20)
        log.warning("no stand-in found for the queued login %s; it waits for IPTV Boss", name)

    async def api_health(self, request):
        boss = "unreachable"
        try:
            async with self.session.get(self.config.boss_url + "/player_api.php",
                                        timeout=ClientTimeout(total=5)) as up:
                boss = "ok" if up.status < 500 else f"error {up.status}"
        except (asyncio.TimeoutError, OSError):
            pass
        return json_response({"status": "ok", "version": __version__, "boss": boss})

    async def api_settings(self, request):
        if request.method == "PUT":
            body = await _json_body(request)
            try:
                self.store.set_new_categories_rule(str(body.get("new_categories", "")))
            except ValueError as e:
                return json_response({"error": "invalid", "message": str(e)}, 422)
        elif request.method != "GET":
            return json_response({"error": "method_not_allowed"}, 405)
        return json_response({"new_categories": self.store.new_categories_rule(),
                              "enforce_streams": self.config.enforce_streams,
                              "category_grace_days": self.config.category_grace_days})

    async def api_categories(self, request):
        ctype = request.query.get("type")
        if ctype and ctype not in TYPES:
            return json_response({"error": "invalid", "message": "type must be live, vod or series"}, 422)
        layout = request.query.get("layout")
        rows = self.store.categories(ctype, request.query.get("include_removed") == "1",
                                     int(layout) if layout and layout.isdigit() else None)
        grouped = {t: [] for t in ((ctype,) if ctype else TYPES)}
        for r in rows:
            grouped[r["type"]].append({k: r[k] for k in ("id", "name", "position", "layout", "first_seen",
                                                          "removed_at")})
        return json_response(grouped)

    async def api_refresh(self, request):
        body = await _json_body(request)
        username, password = str(body.get("username", "")), str(body.get("password", ""))
        if not username or not password:
            return json_response({"error": "invalid", "message": "username and password are required"}, 422)
        told = body.get("layout")
        told = int(told) if isinstance(told, int) or (isinstance(told, str) and told.isdigit()) else None
        if told is not None:
            self.streams.remember_user_layout(username, told)
        counts = {}
        for action, ctype in CATEGORY_ACTIONS.items():
            qs = "/player_api.php?" + urlencode({"username": username, "password": password, "action": action})
            status, _, raw = await self.fetch("GET", qs)
            if status != 200:
                return json_response({"error": "boss", "message": f"IPTV Boss answered {status}"}, 502)
            rows = json.loads(raw)
            if not isinstance(rows, list):
                return json_response({"error": "boss", "message": "IPTV Boss rejected the login"}, 502)
            # The panel knows which layout its service is on and says so; otherwise the login's own ids tell.
            found = await self.ensure_map(ctype, username, password, told)
            layout = told if told is not None else found
            self.record_categories(ctype, layout, raw, rows)
            counts[ctype] = len(rows)
        layout = told if told is not None else self.streams.layout_for_user(username)
        return json_response({"categories": counts, "layout": layout})

    async def api_picks(self, request):
        username = request.match_info["username"]
        if request.method == "DELETE":
            self.store.clear_picks(username)
        elif request.method == "PUT":
            body = await _json_body(request)
            try:
                self.save_picks(username, body)
            except ValueError as e:
                return json_response({"error": "invalid", "message": str(e)}, 422)
        elif request.method != "GET":
            return json_response({"error": "method_not_allowed"}, 405)
        return json_response(self.describe_picks(username))

    def save_picks(self, username, body):
        if not isinstance(body, dict):
            raise ValueError("body must be an object keyed by live, vod and series")
        rule = str(body.get("new_categories", "default"))
        told = body.get("layout")
        told = int(told) if isinstance(told, int) or (isinstance(told, str) and str(told).isdigit()) else None
        if told is not None:
            self.streams.remember_user_layout(username, told)
        layout = told if told is not None else self.streams.layout_for_user(username)
        for ctype in TYPES:
            if ctype not in body:
                continue
            value = body[ctype]
            if value is None:
                self.store.save_picks(username, ctype, "all", [], [], rule)
            elif isinstance(value, list):
                chosen = {str(v) for v in value}
                if layout is not None:
                    known = {r["id"] for r in self.store.categories(ctype, layout=layout)}
                    if known and chosen:
                        # picks of categories Boss no longer has are dropped; none left means everything
                        # (an empty list sent on purpose still means "none of this type")
                        chosen &= known
                        if not chosen:
                            self.store.save_picks(username, ctype, "all", [], [], rule)
                            continue
                    self.store.save_picks(username, ctype, "selected", chosen, known - chosen, rule)
                else:
                    # Which layout this customer is on is not known yet (a brand new line): hide the rest,
                    # rather than excluding another layout's ids by mistake.
                    self.store.save_picks(username, ctype, "selected", chosen, [],
                                          "hide" if rule == "default" else rule)
            elif isinstance(value, dict):
                self.store.save_picks(username, ctype, str(value.get("mode", "selected")),
                                      value.get("included") or [], value.get("excluded") or [],
                                      str(value.get("new_categories", rule)))
            else:
                raise ValueError(f"{ctype} must be null, a list of category ids, or an object")

    def describe_picks(self, username):
        picks = self.store.picks(username)
        rule = self.store.new_categories_rule()
        layout = self.streams.layout_for_user(username)
        out = {"username": username, "default_new_categories": rule, "layout": layout, "types": {}}
        for ctype, pk in picks.items():
            entry = pk.as_dict()
            entry["effective_new_categories"] = pk.rule(rule)
            entry["undecided"] = []
            if pk.filters:
                for row in self.store.categories(ctype, layout=layout):
                    if row["id"] not in pk.included and row["id"] not in pk.excluded:
                        entry["undecided"].append({"id": row["id"], "name": row["name"],
                                                   "first_seen": row["first_seen"]})
            out["types"][ctype] = entry
        return out

    async def api_rename(self, request):
        body = await _json_body(request)
        new = str(body.get("username", "")).strip()
        if not new:
            return json_response({"error": "invalid", "message": "username is required"}, 422)
        self.store.rename_user(request.match_info["username"], new)
        return json_response(self.describe_picks(new))

    # ---- catch-all ------------------------------------------------------------

    async def passthrough(self, request):
        return await self.proxy(request)


def m3u_response(text, headers):
    out = web.Response(status=200, body=text.encode("utf-8"))
    out.headers["Content-Type"] = headers.get("Content-Type", "audio/x-mpegurl; charset=utf-8")
    if headers.get("Content-Disposition"):
        out.headers["Content-Disposition"] = headers["Content-Disposition"]
    return out


def epg_listing(channel_id, x, action, now):
    """One listing as IPTV Boss writes it: UTC times, title and description base64-encoded."""
    def stamp(t):
        return time.strftime("%Y-%m-%d %H:%M:%S", time.gmtime(t))

    def b64(text):
        return base64.b64encode((text or "").encode("utf-8")).decode("ascii")

    row = {"id": zlib.crc32(("%s|%d" % (channel_id, x["start"])).encode("utf-8")) & 0x7FFFFFFF,
           "epg_id": "0", "channel_id": channel_id, "start": stamp(x["start"]), "end": stamp(x["stop"]),
           "lang": x["lang"], "title": b64(x["title"]), "description": b64(x["desc"]),
           "start_timestamp": x["start"], "stop_timestamp": x["stop"]}
    if action == "get_short_epg":
        row["stop"] = stamp(x["stop"])
    else:
        row["now_playing"] = 1 if x["start"] <= now < x["stop"] else 0
        row["has_archive"] = 0
    return row


def _unpack(raw_path, xml_path, compressed):
    if not compressed:
        os.replace(raw_path, xml_path)
        return
    d = zlib.decompressobj(wbits=31)
    with open(raw_path, "rb") as src, open(xml_path, "wb") as dst:
        while True:
            block = src.read(1 << 20)
            if not block:
                break
            data = block
            while data:
                dst.write(d.decompress(data))
                if d.eof:
                    data = d.unused_data
                    d = zlib.decompressobj(wbits=31)
                else:
                    data = b""
        dst.write(d.flush())


def _gzip(data):
    return gzip.compress(data, compresslevel=5, mtime=0)


def _gzip_fast(data):
    return gzip.compress(data, compresslevel=1, mtime=0)


class _Remembered:
    """A list answered from memory while IPTV Boss is busy."""
    __slots__ = ("content_type", "zipped")

    def __init__(self, content_type, zipped):
        self.content_type = content_type
        self.zipped = zipped


def _textual(headers):
    """An answer worth rewriting for a queued login: a playlist, a guide or JSON, never a stream."""
    ctype = headers.get("Content-Type", "").lower()
    return any(t in ctype for t in ("json", "mpegurl", "xml", "text/"))


layout_passwords_of = queued.layout_passwords


def _whole_guide(xml_path):
    """A guide is only worth installing when it is a complete XMLTV file: non-empty and closed with </tv>."""
    try:
        size = os.path.getsize(xml_path)
        if size < 16:
            return False
        with open(xml_path, "rb") as f:
            f.seek(max(0, size - 64))
            return b"</tv>" in f.read()
    except OSError:
        return False


async def _json_body(request):
    try:
        return await request.json()
    except (json.JSONDecodeError, UnicodeDecodeError):
        raise web.HTTPUnprocessableEntity(text=json.dumps({"error": "invalid", "message": "body must be JSON"}),
                                          content_type="application/json")


def create_app(config):
    mw = Middleware(config)
    app = web.Application(middlewares=[mw.tidy, mw.api_auth, mw.queued_logins], client_max_size=16 * 1024 * 1024)
    app["middleware"] = mw
    app.on_startup.append(mw.start)
    app.on_cleanup.append(mw.stop)
    r = app.router
    r.add_get("/middleware/v1/health", mw.api_health)
    r.add_route("*", "/middleware/v1/settings", mw.api_settings)
    r.add_get("/middleware/v1/categories", mw.api_categories)
    r.add_post("/middleware/v1/categories/refresh", mw.api_refresh)
    r.add_route("*", "/middleware/v1/users/{username}/picks", mw.api_picks)
    r.add_post("/middleware/v1/users/{username}/rename", mw.api_rename)
    r.add_post("/middleware/v1/guides/refresh", mw.api_guides_refresh)
    r.add_route("*", "/player_api.php", mw.player_api)
    r.add_route("*", "/panel_api.php", mw.panel_api)
    r.add_route("*", "/get.php", mw.get_php)
    r.add_route("*", "/xmltv.php", mw.xmltv)
    r.add_route("*", r"/{kind:live|movie|series}/{username}/{password}/{tail:.+}", mw.stream)
    r.add_post(r"/{prefix:(?:[A-Za-z0-9_.-]+/)*}users", mw.api_users)
    r.add_route("*", "/{tail:.*}", mw.passthrough)
    return app
