"""What IPTV Boss is serving: which category each stream is in, per layout.

IPTV Boss ids end in the layout number: stream 40870002 is layout 2 (until
3.12.22, which gives new items plain numbers, so a list's layout is taken from
most of its ids, the panel, or the customer, never from one id). Maps are
filled from the full lists customers' players already request, and refreshed
on demand when an answer is needed and the map is missing or old.
"""
import time

ID_KEYS = {"live": "stream_id", "vod": "stream_id", "series": "series_id"}


def layout_of(item_id):
    """The layout an id belongs to, or None when it is not an IPTV Boss id. Layout 0 is a real layout."""
    try:
        value = int(str(item_id).split(".")[0])
    except (TypeError, ValueError):
        return None
    return value % 10000


guide_layout = layout_of


def category_of_row(row):
    ids = row.get("category_ids")
    if isinstance(ids, list) and ids:
        return [str(i) for i in ids]
    cid = row.get("category_id")
    return [str(cid)] if cid not in (None, "") else []


class LayoutMap:
    def __init__(self):
        self.categories = {}     # item id -> [category ids]
        self.epg = []            # live only: (category ids, epg channel id) in list order
        self.updated_at = 0.0


class StreamIndex:
    def __init__(self):
        self._maps = {}          # (type, layout) -> LayoutMap
        self._user_layout = {}   # username -> layout
        self._epg_ids = {}       # live stream id -> guide channel id ('' when none), every layout incl. 0
        self._epg_loaded = {}    # guide_layout() -> when its live list was last read

    def update(self, ctype, rows, username=None, layout=None):
        """Replace the map for the layout these rows belong to. Returns the layout, or None.

        A customer's list is one layout. Which one is read from the ids most rows carry (IPTV Boss
        ends an id in its layout number); since IPTV Boss 3.12.22 new and renumbered items carry
        plain numbers, so a layout is only taken from the ids when at least half the rows agree.
        Otherwise the layout the panel named (`layout`) or the one last seen for the customer is used.
        """
        if not isinstance(rows, list) or not rows:
            return None
        key = ID_KEYS[ctype]
        rows = [r for r in rows if isinstance(r, dict)]
        votes = {}
        for row in rows:
            lay = layout_of(row.get(key))
            if lay is not None:
                votes[lay] = votes.get(lay, 0) + 1
        main = max(votes, key=votes.get) if votes else None
        if main is None or votes[main] * 2 < len(rows):
            main = layout if layout is not None else self._user_layout.get(username)
        if main is None:
            return None
        m = LayoutMap()
        for row in rows:
            cats = category_of_row(row)
            m.categories[str(row.get(key))] = cats
            if ctype == "live":
                epg = row.get("epg_channel_id")
                if epg:
                    m.epg.append((cats, str(epg)))
        if ctype == "live":
            self._remember_epg_ids(rows, main)
        m.updated_at = time.time()
        self._maps[(ctype, main)] = m
        if username:
            self._user_layout[username] = main
        return main

    def layout_for_user(self, username):
        return self._user_layout.get(username)

    def remember_user_layout(self, username, layout):
        if username and layout is not None:
            self._user_layout[username] = layout

    def get(self, ctype, layout):
        return self._maps.get((ctype, layout))

    def is_fresh(self, ctype, layout, max_age):
        m = self._maps.get((ctype, layout))
        return m is not None and time.time() - m.updated_at < max_age

    def categories_of(self, ctype, item_id, layout=None):
        """An item's categories, or None when no loaded list has it. Ids are unique across layouts."""
        item_id = str(item_id)
        if layout is not None:
            m = self._maps.get((ctype, layout))
            if m is not None and item_id in m.categories:
                return m.categories[item_id]
        for (t, _), m in self._maps.items():
            if t == ctype and item_id in m.categories:
                return m.categories[item_id]
        return None

    def _remember_epg_ids(self, rows, layout):
        for row in rows:
            sid = row.get("stream_id")
            if sid not in (None, ""):
                self._epg_ids[str(sid)] = str(row.get("epg_channel_id") or "")
        self._epg_loaded[layout] = time.time()

    def epg_of(self, stream_id, layout):
        """The guide channel id of a live stream, '' when it has none, or None when its layout's list is not read."""
        if layout not in self._epg_loaded:
            return None
        return self._epg_ids.get(str(stream_id), "")

    def epg_fresh(self, layout, max_age):
        return time.time() - self._epg_loaded.get(layout, 0) < max_age

    def layout_categories(self, ctype, layout):
        m = self._maps.get((ctype, layout))
        if m is None:
            return set()
        return {c for cats in m.categories.values() for c in cats}

    def epg_channels(self, layout, allows):
        """Guide channel ids for the live streams a customer can see, in list order, without repeats."""
        m = self._maps.get(("live", layout))
        if m is None:
            return None
        seen, ordered = set(), []
        for cats, epg in m.epg:
            if epg in seen:
                continue
            if not cats or any(allows(c) for c in cats):
                seen.add(epg)
                ordered.append(epg)
        return ordered
