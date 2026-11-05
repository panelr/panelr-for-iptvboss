"""IPTV Boss 3.12.22 renumbers ids past 2^31-1; players must keep the ids they already have."""
import copy
import json
import sqlite3

from conftest import BIG_SHIFT, PASSWORD, USER, auth, load
from middleware import idmap
from middleware.renumber import Renumber

Q = f"username={USER}&password={PASSWORD}"
VOD = json.loads(load("get_vod_streams.json"))
SERIES = json.loads(load("get_series.json"))


def memory():
    return Renumber(sqlite3.connect(":memory:", check_same_thread=False, isolation_level=None))


def rows(n=5, big=True, start=1):
    out = []
    for i in range(start, start + n):
        out.append({"num": i, "name": f"Movie {i}", "stream_id": (i * 10000 + (BIG_SHIFT if big else 0)),
                    "category_id": str(100 + i % 2), "container_extension": "mp4", "stream_icon": f"i{i}.jpg"})
    return out


def renumbered(old_rows, mapping):
    new = copy.deepcopy(old_rows)
    for r in new:
        r["stream_id"] = mapping[r["stream_id"]]
    return new


# ---- the memory on its own ------------------------------------------------------------------------

def test_old_boss_lists_are_learned_and_left_alone():
    m = memory()
    old = rows()
    served = copy.deepcopy(old)
    assert m.observe("vod", served) == 0
    assert served == old and m.alias == {} and m.pending == len(old)


def test_renumbered_rows_get_their_old_ids_back():
    m = memory()
    old = rows()
    m.observe("vod", copy.deepcopy(old))
    mapping = {r["stream_id"]: i + 1 for i, r in enumerate(old)}
    new = renumbered(old, mapping)
    assert m.observe("vod", new) == len(old)
    assert [r["stream_id"] for r in new] == [r["stream_id"] for r in old]
    assert m.pending == 0
    # the next answer is translated straight from the remembered aliases
    again = renumbered(old, mapping)
    assert m.observe("vod", again) == 0
    assert [r["stream_id"] for r in again] == [r["stream_id"] for r in old]


def test_aliases_survive_a_restart(tmp_path):
    path = str(tmp_path / "m.db")
    m = Renumber(sqlite3.connect(path, isolation_level=None))
    old = rows()
    m.observe("vod", copy.deepcopy(old))
    m.observe("vod", renumbered(old, {r["stream_id"]: i + 1 for i, r in enumerate(old)}))
    again = Renumber(sqlite3.connect(path, isolation_level=None))
    assert again.alias == m.alias and again.old_id(1) == old[0]["stream_id"]


def test_untouched_small_ids_and_new_items_are_never_aliased():
    m = memory()
    small = rows(3, big=False, start=50)           # ids that fit stay the same in 3.12.22
    old = rows()
    m.observe("vod", copy.deepcopy(old + small))
    mapping = {r["stream_id"]: i + 1 for i, r in enumerate(old)}
    brand_new = {"num": 99, "name": "Movie 1", "stream_id": 77, "category_id": "101",  # same name and category
                 "container_extension": "mkv", "stream_icon": "x.jpg"}                 # as an existing movie
    new = renumbered(old, mapping) + copy.deepcopy(small) + [brand_new]
    m.observe("vod", new)
    ids = [r["stream_id"] for r in new]
    assert ids[:len(old)] == [r["stream_id"] for r in old]
    assert ids[len(old):len(old) + 3] == [r["stream_id"] for r in small]
    assert ids[-1] == 77


def test_a_changed_detail_still_matches_by_name_and_category():
    m = memory()
    old = rows()
    m.observe("vod", copy.deepcopy(old))
    new = renumbered(old, {r["stream_id"]: i + 1 for i, r in enumerate(old)})
    for r in new:
        r["stream_icon"] = "changed.jpg"
    m.observe("vod", new)
    assert [r["stream_id"] for r in new] == [r["stream_id"] for r in old]


def test_identical_twins_pair_up_in_list_order():
    m = memory()
    old = rows(2)
    old[1].update({k: v for k, v in old[0].items() if k != "stream_id"})
    m.observe("vod", copy.deepcopy(old))
    new = renumbered(old, {old[0]["stream_id"]: 10, old[1]["stream_id"]: 11})
    m.observe("vod", new)
    assert sorted(r["stream_id"] for r in new) == sorted(r["stream_id"] for r in old)


def test_nothing_is_matched_while_the_old_ids_are_still_served():
    m = memory()
    old = rows()
    m.observe("vod", copy.deepcopy(old))
    mixed = copy.deepcopy(old) + [dict(old[0], stream_id=5)]       # a copy with a small id next to the original
    m.observe("vod", mixed)
    assert m.alias == {} and mixed[-1]["stream_id"] == 5


def test_types_are_kept_apart():
    m = memory()
    old = rows()
    m.observe("vod", copy.deepcopy(old))
    series = [dict(r, series_id=i + 1) for i, r in enumerate(copy.deepcopy(old))]
    for r in series:
        r.pop("stream_id")
    m.observe("series", series)
    assert m.alias == {}


def test_compacting_puts_old_ids_back():
    old = 2_000_000 * 10000          # layout 0, past the limit
    body = json.dumps({"movie_data": {"stream_id": 12, "name": "x"}}).encode()
    out = json.loads(idmap.compact_json(body, {12: old}))
    assert out["movie_data"]["stream_id"] == idmap.compact(old)
    assert idmap.expand(out["movie_data"]["stream_id"]) == old


# ---- through the middleware ------------------------------------------------------------------------

async def _settle(client):
    """Wait for learning that runs after an answer has gone out."""
    import asyncio
    app_mw = client.server.app["middleware"]
    while app_mw._learning:
        await asyncio.gather(*list(app_mw._learning.values()), return_exceptions=True)
        await asyncio.sleep(0)


async def _ids(client, action, key):
    r = await client.get(f"/player_api.php?{Q}&action={action}")
    assert r.status == 200
    return [row[key] for row in await r.json()]


async def test_players_see_the_same_ids_after_iptv_boss_renumbers(mw):
    mw.boss.big_ids = True
    before_vod = await _ids(mw, "get_vod_streams", "stream_id")
    before_series = await _ids(mw, "get_series", "series_id")
    await _settle(mw)
    assert all(int(i) <= idmap.LIMIT for i in before_vod + before_series)   # compacted, as in 1.4.3

    mw.boss.renumbered = True                     # IPTV Boss is now 3.12.22
    mw.boss.extra_vod = dict(VOD[0], stream_id=999999, name="Added after the update")
    after_vod = await _ids(mw, "get_vod_streams", "stream_id")
    after_series = await _ids(mw, "get_series", "series_id")
    assert after_vod[:-1] == before_vod and after_series == before_series
    assert after_vod[-1] == 999999                # a new movie keeps IPTV Boss's own number


async def test_an_old_id_still_plays_after_the_renumbering(mw):
    mw.boss.big_ids = True
    before = await _ids(mw, "get_vod_streams", "stream_id")
    await _settle(mw)
    mw.boss.renumbered = True
    await _ids(mw, "get_vod_streams", "stream_id")
    r = await mw.get(f"/movie/{USER}/{PASSWORD}/{before[0]}.mp4", allow_redirects=False)
    assert r.status == 302
    sent = [f for kind, f in mw.boss.requests if kind == "stream"][-1]
    assert sent == f"{int(VOD[0]['stream_id']) + BIG_SHIFT}.mp4"     # the old id, which IPTV Boss still accepts


async def test_picks_still_filter_after_the_renumbering(mw):
    mw.boss.big_ids = True
    await _ids(mw, "get_vod_streams", "stream_id")
    await _settle(mw)
    mw.boss.renumbered = True
    r = await mw.post("/middleware/v1/categories/refresh", json={"username": USER, "password": PASSWORD},
                      headers=auth())
    assert r.status == 200
    keep = VOD[0]["category_id"]
    r = await mw.put(f"/middleware/v1/users/{USER}/picks", json={"vod": [keep]}, headers=auth())
    assert r.status == 200
    r = await mw.get(f"/player_api.php?{Q}&action=get_vod_streams")
    got = await r.json()
    assert got and all(row["category_id"] == keep for row in got)
    assert all(int(row["stream_id"]) > 1000 for row in got)          # old ids, not IPTV Boss's new numbers


def test_another_layouts_look_alikes_are_never_taken():
    m = memory()
    max_vod = rows(6)
    m.observe("vod", copy.deepcopy(max_vod))
    # WhisperTV's movie list: its own small ids, two titles that look exactly like Max movies
    other = [dict(r, stream_id=40000000 + i) for i, r in enumerate(rows(20, big=False, start=200))]
    other += [dict(max_vod[0], stream_id=41000002), dict(max_vod[1], stream_id=41000012)]
    served = copy.deepcopy(other)
    m.observe("vod", served)
    assert m.alias == {} and served == other


def test_a_list_mostly_of_new_numbers_keeps_the_layout_the_panel_named():
    from middleware.streams import StreamIndex
    idx = StreamIndex()
    idx.remember_user_layout("u", 3)
    new_layout = [{"stream_id": n, "category_id": "7"} for n in range(1, 40)]   # plain numbers only
    assert idx.update("vod", new_layout, "u") == 3
    assert idx.categories_of("vod", 5, 3) == ["7"]
