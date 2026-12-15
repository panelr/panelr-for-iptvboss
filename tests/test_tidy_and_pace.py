"""1.4.7: spaces around a login and doubled slashes are put right; lists and details are paced."""
import asyncio
import time

import pytest
from yarl import URL

from middleware import tidy
from middleware.app import create_app
from middleware.config import Config
from tests.conftest import API_KEY, PASSWORD, USER, auth


# ---- tidy.py on its own ---------------------------------------------------------------

def test_trims_login_values_only():
    assert tidy.tidy_query("username=bob%20&password=+pw+&action=get_live_streams") == \
        "username=bob&password=pw&action=get_live_streams"
    assert tidy.tidy_query("username=bob&password=pw&category_id=%20x%20") == \
        "username=bob&password=pw&category_id=%20x%20"


def test_leaves_a_clean_query_byte_for_byte():
    raw = "username=bob&password=p%2Bw&action=get_vod_info&vod_id=1"
    assert tidy.tidy_query(raw) is raw


def test_keeps_characters_inside_a_password():
    assert tidy.tidy_query("username=bob&password=a%2Bb%26c%20") == "username=bob&password=a%2Bb%26c"


def test_merges_doubled_slashes():
    assert tidy.tidy_path("//player_api.php") == "/player_api.php"
    assert tidy.tidy_path("/live//bob/pw//1.ts") == "/live/bob/pw/1.ts"


def test_trims_logins_in_stream_links():
    assert tidy.tidy_path("/live/bob%20/%20pw/123.ts") == "/live/bob/pw/123.ts"
    assert tidy.tidy_path("/movie/bob%20/pw/9.mkv") == "/movie/bob/pw/9.mkv"
    assert tidy.tidy_path("/timeshift/bob%20/pw/60/2026-12-15:10-00/7.ts") == "/timeshift/bob/pw/60/2026-12-15:10-00/7.ts"
    assert tidy.tidy_path("/live/bob/pw/123.ts") == "/live/bob/pw/123.ts"


def test_trims_a_form_body():
    assert tidy.tidy_form(b"username=bob+&password=pw") == b"username=bob&password=pw"
    raw = b"username=bob&password=pw"
    assert tidy.tidy_form(raw) is raw


# ---- through the middleware ----------------------------------------------------------

async def test_login_with_a_trailing_space_signs_in(mw):
    r = await mw.get("/player_api.php", params={"username": USER + " ", "password": PASSWORD + " "})
    assert r.status == 200
    assert (await r.json())["user_info"]["username"] == USER


async def test_list_with_a_space_in_the_login_loads(mw):
    r = await mw.get("/player_api.php", params={"username": " " + USER, "password": PASSWORD,
                                                "action": "get_live_categories"})
    assert r.status == 200
    assert isinstance(await r.json(), list) and await r.json()


async def test_form_login_with_a_space_signs_in(mw):
    r = await mw.post("/player_api.php", data={"username": USER + " ", "password": PASSWORD})
    assert r.status == 200
    assert (await r.json())["user_info"]["username"] == USER


def doubled(mw, path):
    """The address an app builds from a server typed with a trailing slash (the test client refuses to)."""
    return URL.build(scheme="http", host=mw.host, port=mw.port, path=path, encoded=True)


async def test_doubled_slash_reaches_player_api(mw):
    r = await mw.session.get(doubled(mw, "//player_api.php"), params={"username": USER, "password": PASSWORD})
    assert r.status == 200
    assert (await r.json())["user_info"]["auth"] != 0


async def test_stream_link_with_a_space_plays(mw):
    r = await mw.get("/live/%s%%20/%s/1234.ts" % (USER, PASSWORD), allow_redirects=False)
    assert r.status == 302
    assert ("stream", "1234.ts") in mw.boss.requests


async def test_panel_api_untouched_by_tidying(mw):
    r = await mw.get("/middleware/v1/health")
    assert r.status == 200
    r = await mw.session.get(doubled(mw, "//middleware/v1/categories"))
    assert r.status == 401          # still asks for the key after the slash is merged
    r = await mw.session.get(doubled(mw, "//middleware/v1/categories"), headers=auth())
    assert r.status == 200


# ---- pacing ---------------------------------------------------------------------------

@pytest.fixture
async def paced(aiohttp_server, aiohttp_client, boss, tmp_path):
    async def make(**env):
        server = await aiohttp_server(boss.app())
        settings = {"MW_BOSS_URL": str(server.make_url("")).rstrip("/"), "MW_API_KEY": API_KEY,
                    "MW_DATA_DIR": str(tmp_path / "data"), "MW_GUIDE_RECHECK_SECONDS": "0"}
        settings.update(env)
        client = await aiohttp_client(create_app(Config.from_env(settings)))
        client.boss = boss
        return client
    return make


async def test_lists_paced_per_account_after_the_first_few(paced):
    mw = await paced(MW_LIST_PACE_SECONDS="0.2")
    q = {"username": USER, "password": PASSWORD, "action": "get_live_streams"}
    started = time.monotonic()
    async def one():
        r = await mw.get("/player_api.php", params=q)
        await r.read()                                   # an unread big answer can stall the test client
        return r.status
    for _ in range(7):                                   # the first few go straight through
        assert await one() == 200
    quick = time.monotonic() - started
    for _ in range(3):                                   # then one every 0.2 s
        assert await one() == 200
    assert quick < 1.0
    assert time.monotonic() - started >= 0.55             # ten lists: seven at once, then three 0.2 s apart


async def test_other_accounts_not_slowed(paced):
    mw = await paced(MW_LIST_PACE_SECONDS="5")
    mw.boss.users["other"] = {"password": "pw", "layout": 0, "enabled": True}
    q = {"username": USER, "password": PASSWORD, "action": "get_vod_streams"}
    for _ in range(7):
        await (await mw.get("/player_api.php", params=q)).read()
    started = time.monotonic()
    r = await mw.get("/player_api.php", params={"username": "other", "password": "pw", "action": "get_vod_streams"})
    assert r.status == 200
    assert time.monotonic() - started < 2


async def test_details_one_at_a_time_per_account(paced, boss):
    mw = await paced(MW_LIST_PACE_SECONDS="0")
    boss.slow = 0.3
    q = {"username": USER, "password": PASSWORD, "action": "get_vod_info", "vod_id": "1"}
    started = time.monotonic()
    answers = await asyncio.gather(*(mw.get("/player_api.php", params=q) for _ in range(3)))
    assert all(a.status == 200 for a in answers)       # all answered, none refused
    assert time.monotonic() - started >= 0.85           # one after another


async def test_details_limited_across_the_server(paced, boss):
    mw = await paced(MW_LIST_PACE_SECONDS="0", MW_DETAIL_AT_ONCE="2")
    boss.slow = 0.3
    for n in range(4):
        boss.users["u%d" % n] = {"password": "pw", "layout": 0, "enabled": True}
    started = time.monotonic()
    answers = await asyncio.gather(*(mw.get("/player_api.php", params={
        "username": "u%d" % n, "password": "pw", "action": "get_series_info", "series_id": "1"}) for n in range(4)))
    assert all(a.status == 200 for a in answers)
    assert 0.55 <= time.monotonic() - started < 1.2      # two at a time: two rounds


async def test_importers_share_one_slow_lane(paced):
    mw = await paced(MW_IMPORTER_PACE_SECONDS="0.3")
    mw.boss.users["other"] = {"password": "pw", "layout": 0, "enabled": True}
    ua = {"User-Agent": "Emby/4.8 (Emby Server)"}
    started = time.monotonic()
    answers = await asyncio.gather(
        mw.get("/player_api.php", headers=ua, params={"username": USER, "password": PASSWORD, "action": "get_vod_streams"}),
        mw.get("/player_api.php", headers=ua, params={"username": "other", "password": "pw", "action": "get_vod_streams"}),
        mw.get("/player_api.php", headers=ua, params={"username": USER, "password": PASSWORD,
                                                      "action": "get_vod_info", "vod_id": "1"}))
    assert all(a.status == 200 for a in answers)
    assert time.monotonic() - started >= 0.55             # three in one lane, 0.3 s apart


async def test_players_never_enter_the_importer_lane(paced):
    mw = await paced(MW_IMPORTER_PACE_SECONDS="5")
    ua = {"User-Agent": "TiviMate/5.1.6"}
    started = time.monotonic()
    for _ in range(3):
        r = await mw.get("/player_api.php", headers=ua, params={"username": USER, "password": PASSWORD,
                                                                "action": "get_series"})
        assert r.status == 200
    assert time.monotonic() - started < 2


async def test_pacing_can_be_turned_off(paced, boss):
    mw = await paced(MW_LIST_PACE_SECONDS="0", MW_DETAIL_AT_ONCE="0", MW_IMPORTER_PACE_SECONDS="0")
    boss.slow = 0.3
    q = {"username": USER, "password": PASSWORD, "action": "get_vod_info", "vod_id": "1"}
    started = time.monotonic()
    await asyncio.gather(*(mw.get("/player_api.php", params=q) for _ in range(3)))
    assert time.monotonic() - started < 0.8
