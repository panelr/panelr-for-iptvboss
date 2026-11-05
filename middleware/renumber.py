"""Keep the ids players already have when IPTV Boss renumbers oversized ones.

IPTV Boss 3.12.22 replaced every stream or series id over 2,147,483,647 with a new,
small number (1, 2, 3 ...). It still plays the old id when a player sends it, but a
player that downloads its lists again would see different numbers, losing favorites
and watch history. Older IPTV Boss versions never renumber.

So the middleware remembers every oversized id it passes on, with the details of the
row it belongs to. When a list arrives in which that id is gone and a new number
carries the same row, the new number is remembered as an alias of the old id, and
players keep receiving the old id (compacted as before, see idmap.py). Ids a player
sends back are the old ones, which every IPTV Boss version accepts, so nothing has
to be translated on the way in.

Nothing here depends on the IPTV Boss version: with no oversized ids and no aliases
it does nothing at all.
"""
import hashlib
import json
import sqlite3
import threading
import time

from . import idmap

ID_KEYS = {"live": "stream_id", "vod": "stream_id", "series": "series_id"}
# Fields that can differ between two answers for the same item without the item changing.
VOLATILE = {"num", "stream_id", "series_id", "vod_id", "rating", "rating_5based", "last_modified"}

SCHEMA = """
CREATE TABLE IF NOT EXISTS id_memory (
    legacy   INTEGER PRIMARY KEY,
    type     TEXT    NOT NULL,
    exact    TEXT    NOT NULL,
    loose    TEXT    NOT NULL,
    seen_at  INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS id_memory_exact ON id_memory(type, exact);
CREATE INDEX IF NOT EXISTS id_memory_loose ON id_memory(type, loose);
CREATE TABLE IF NOT EXISTS id_seen (
    id       INTEGER NOT NULL,
    type     TEXT    NOT NULL,
    PRIMARY KEY (type, id)
);
CREATE TABLE IF NOT EXISTS id_alias (
    public   INTEGER PRIMARY KEY,
    legacy   INTEGER NOT NULL UNIQUE,
    type     TEXT    NOT NULL,
    made_at  INTEGER NOT NULL
);
"""


def _int(value):
    try:
        return int(str(value))
    except (TypeError, ValueError):
        return None


def _digest(text):
    return hashlib.blake2b(text.encode("utf-8"), digest_size=12).hexdigest()


def exact_print(row):
    """Every steady detail of a row, hashed: what makes two rows the same item."""
    return _digest(json.dumps({k: v for k, v in row.items() if k not in VOLATILE}, sort_keys=True,
                              separators=(",", ":"), default=str))


def loose_print(row):
    """Name and category only, hashed, for when IPTV Boss changed some other detail at the same time."""
    return _digest("%s|%s" % (str(row.get("name", "")).strip().lower(), row.get("category_id", "")))


class Renumber:
    """`db` is the middleware's database file (its own connection, so a long write never holds up the
    rest of the middleware) or an open sqlite3 connection (tests)."""

    def __init__(self, db):
        if isinstance(db, str):
            db = sqlite3.connect(db, check_same_thread=False, isolation_level=None, timeout=30)
            db.execute("PRAGMA journal_mode=WAL")
        self._db = db
        self._lock = threading.Lock()
        self._db.executescript(SCHEMA)
        self.alias = {p: l for p, l in self._db.execute("SELECT public, legacy FROM id_alias")}
        self._aliased = set(self.alias.values())
        self._known = {l: (t, e, s) for l, t, e, s in self._db.execute(
            "SELECT legacy, type, exact, loose FROM id_memory")}   # old id -> (type, exact, loose)
        self._seen = {}            # type -> small ids that sat next to oversized ones (loaded when needed)

    def close(self):
        self._db.close()

    @property
    def pending(self):
        """Remembered oversized ids with no alias yet."""
        return len(self._known) - len(self._aliased & self._known.keys())

    @property
    def active(self):
        """Whether answers need looking at: aliases to apply, or oversized ids remembered."""
        return bool(self.alias) or self.pending > 0

    def old_id(self, value):
        """The id players know for an IPTV Boss id (itself when it was never renumbered)."""
        n = _int(value)
        if n is None:
            return value
        old = self.alias.get(n)
        if old is None:
            return value
        return old if isinstance(value, int) else str(old)

    def seen(self, ctype):
        if ctype not in self._seen:
            self._seen[ctype] = {i for (i,) in self._db.execute("SELECT id FROM id_seen WHERE type = ?", (ctype,))}
        return self._seen[ctype]

    def translate(self, ctype, rows):
        """Give each row the id players know, without learning anything (a list already observed)."""
        key = ID_KEYS.get(ctype)
        if not key or not self.alias or not isinstance(rows, list):
            return
        for r in rows:
            if isinstance(r, dict):
                old = self.alias.get(_int(r.get(key)))
                if old is not None:
                    r[key] = old if isinstance(r.get(key), int) else str(old)

    def observe(self, ctype, rows):
        """Learn from a list IPTV Boss sent, then give each row the id players know. Rows are changed in place.

        Oversized ids are remembered with their row. A row whose number is new to the middleware and whose
        details match a remembered oversized id that is no longer in the list becomes that id's alias.
        Only what changed is written. Returns how many aliases were made.
        """
        key = ID_KEYS.get(ctype)
        if not key or not isinstance(rows, list):
            return 0
        items = [(r, _int(r.get(key))) for r in rows if isinstance(r, dict)]
        items = [(r, n) for r, n in items if n is not None]
        if not items:
            return 0
        now = int(time.time())
        made = 0
        with self._lock:
            if any(n > idmap.LIMIT for _, n in items):
                self._remember(ctype, items, now)
            elif self.pending:
                made = self._match(ctype, items, now)
        if self.alias:
            for r, n in items:
                old = self.alias.get(n)
                if old is not None:
                    r[key] = old if isinstance(r.get(key), int) else str(old)
        return made

    def _remember(self, ctype, items, now):
        """An older IPTV Boss: remember every oversized id, and the small ids next to them, so that after a
        renumbering an untouched small id is never mistaken for a renumbered one."""
        changed = []
        for r, n in items:
            if n > idmap.LIMIT:
                entry = (ctype, exact_print(r), loose_print(r))
                if self._known.get(n) != entry:
                    self._known[n] = entry
                    changed.append((n,) + entry + (now,))
        seen = self.seen(ctype)
        small = [n for _, n in items if n <= idmap.LIMIT and n not in seen]
        if not changed and not small:
            return
        self._db.execute("BEGIN")
        try:
            self._db.executemany(
                "INSERT INTO id_memory(legacy, type, exact, loose, seen_at) VALUES(?, ?, ?, ?, ?) "
                "ON CONFLICT(legacy) DO UPDATE SET type = excluded.type, exact = excluded.exact, "
                "loose = excluded.loose, seen_at = excluded.seen_at", changed)
            self._db.executemany("INSERT OR IGNORE INTO id_seen(id, type) VALUES(?, ?)", [(n, ctype) for n in small])
            self._db.execute("COMMIT")
        except Exception:
            self._db.execute("ROLLBACK")
            raise
        seen.update(small)

    def _match(self, ctype, items, now):
        present = {n for _, n in items}
        waiting = sorted((l, e, s) for l, (t, e, s) in self._known.items()
                         if t == ctype and l not in self._aliased and l not in present)
        if not waiting:
            return 0
        by_exact, by_loose = {}, {}
        for legacy, exact, loose in waiting:
            by_exact.setdefault(exact, []).append(legacy)
            by_loose.setdefault(loose, []).append(legacy)
        seen = self.seen(ctype)
        fresh = [(r, n) for r, n in items if n not in seen and n not in self.alias]
        taken, used, made = set(), set(), []
        # Exact matches first, so a looser match never takes an id another row fits exactly.
        for prints, fn in ((by_exact, exact_print), (by_loose, loose_print)):
            for r, n in fresh:
                if n in taken:
                    continue
                queue = prints.get(fn(r))
                while queue and queue[0] in used:
                    queue.pop(0)
                if queue:
                    legacy = queue.pop(0)
                    made.append((n, legacy))
                    taken.add(n)
                    used.add(legacy)
        # A renumbering replaces a whole layout's oversized ids at once, so most new numbers in the list match.
        # A few matches only are look-alikes (another layout carrying the same title): nothing is changed then.
        if not made or len(made) * 2 < len(fresh):
            return 0
        self._db.execute("BEGIN")
        try:
            self._db.executemany("INSERT OR IGNORE INTO id_alias(public, legacy, type, made_at) VALUES(?, ?, ?, ?)",
                                 [(p, l, ctype, now) for p, l in made])
            self._db.execute("COMMIT")
        except Exception:
            self._db.execute("ROLLBACK")
            raise
        for p, l in made:
            self.alias[p] = l
            self._aliased.add(l)
        return len(made)
