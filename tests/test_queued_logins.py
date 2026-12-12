"""A customer who buys while IPTV Boss runs a server sync gets a login IPTV Boss has only queued.
The middleware plays that login through a stand-in until IPTV Boss makes it (Dec 10 2026: "you
buy, you get a login, your login works immediately, 24/7")."""
import asyncio
import json

from conftest import PASSWORD, USER, auth

KEY = {"X-IPTVBoss-Api-Key": "boss-key"}
NEW, NEW_PW = "newbuyer01", "NewPass123"


async def queue_new_login(mw, layout=2):
    """The panel creates a user during a sync; the middleware passes it on and picks a stand-in."""
    mw.boss.users["standin1"] = {"password": "StandPw1", "layout": layout, "enabled": True}
    mw.boss.syncing = True
    body = {"userName": NEW, "enabled": True, "layoutIds": [layout],
            "layoutPasswords": [{"layoutId": layout, "password": NEW_PW}]}
    r = await mw.post("/api/v1/users", data=json.dumps(body), headers=dict(KEY, **{"Content-Type": "application/json"}))
    assert r.status == 202
    for _ in range(50):
        if mw.app["middleware"].queued.lookup(NEW, NEW_PW):
            break
        await asyncio.sleep(0.05)
    return r


async def test_panel_gets_the_boss_answer_unchanged(mw):
    r = await queue_new_login(mw)
    data = await r.json()
    assert data["liveApplied"] is False and data["errorCode"] == "live_apply_deferred"
    assert ("POST", "boss-key") in mw.boss.user_api_calls


async def test_queued_login_can_log_in_at_once(mw):
    await queue_new_login(mw)
    r = await mw.get("/player_api.php", params={"username": NEW, "password": NEW_PW})
    info = (await r.json())["user_info"]
    assert info["auth"] == 1
    assert info["username"] == NEW and info["password"] == NEW_PW       # never the stand-in's
    assert mw.app["middleware"].queued.lookup(NEW, NEW_PW) == ("standin1", "StandPw1")


async def test_queued_login_gets_channel_lists(mw):
    await queue_new_login(mw)
    r = await mw.get("/player_api.php", params={"username": NEW, "password": NEW_PW, "action": "get_live_streams"})
    assert r.status == 200
    rows = await r.json()
    assert isinstance(rows, list) and rows


async def test_queued_login_playlist_carries_its_own_login(mw):
    mw.boss.playlist_with_login = True
    await queue_new_login(mw)
    r = await mw.get("/get.php", params={"username": NEW, "password": NEW_PW, "type": "m3u_plus"})
    text = await r.text()
    assert r.status == 200 and "#EXTM3U" in text
    assert "/live/%s/%s/" % (NEW, NEW_PW) in text
    assert "standin1" not in text and "StandPw1" not in text


async def test_queued_login_streams_through_the_stand_in(mw):
    await queue_new_login(mw)
    r = await mw.get("/live/%s/%s/40870002.ts" % (NEW, NEW_PW), allow_redirects=False)
    assert r.status == 302
    assert "standin1" not in r.headers["Location"]


async def test_wrong_password_is_not_let_in(mw):
    await queue_new_login(mw)
    r = await mw.get("/player_api.php", params={"username": NEW, "password": "wrong"})
    assert (await r.json())["user_info"]["auth"] == 0


async def test_queued_login_uses_its_own_picks(mw):
    await queue_new_login(mw)
    # The panel saved the new line's picks under its own login
    picks = {"live": ["1"], "vod": None, "series": None}
    r = await mw.put("/middleware/v1/users/%s/picks" % NEW, json=picks, headers=auth())
    assert r.status == 200
    r = await mw.get("/player_api.php", params={"username": NEW, "password": NEW_PW, "action": "get_live_categories"})
    cats = await r.json()
    assert cats and all(str(c["category_id"]) == "1" for c in cats)


async def test_stand_in_is_dropped_once_boss_makes_the_login(mw):
    await queue_new_login(mw)
    m = mw.app["middleware"]
    mw.boss.end_sync()
    m.queued._checked.clear()                      # the next request asks IPTV Boss again
    r = await mw.get("/player_api.php", params={"username": NEW, "password": NEW_PW})
    assert (await r.json())["user_info"]["username"] == NEW
    assert NEW not in m.queued.entries


async def test_a_made_user_is_never_played_through_a_stand_in(mw):
    mw.boss.users["standin1"] = {"password": "StandPw1", "layout": 2, "enabled": True}
    body = {"userName": NEW, "layoutPasswords": [{"layoutId": 2, "password": NEW_PW}]}
    r = await mw.post("/api/v1/users", data=json.dumps(body), headers=dict(KEY, **{"Content-Type": "application/json"}))
    assert r.status == 201
    assert NEW not in mw.app["middleware"].queued.entries


async def test_queued_logins_survive_a_restart(mw):
    await queue_new_login(mw)
    from middleware.queued import QueuedLogins
    fresh = QueuedLogins(mw.app["middleware"].config.data_dir)
    assert fresh.lookup(NEW, NEW_PW) == ("standin1", "StandPw1")


async def test_stand_in_is_a_user_without_picks_and_on_the_same_layout(mw):
    m = mw.app["middleware"]
    mw.boss.users["picky"] = {"password": "PickyPw", "layout": 2, "enabled": True}
    mw.boss.users["otherlayout"] = {"password": "OtherPw", "layout": 0, "enabled": True}
    mw.boss.users["disabled"] = {"password": "OffPw", "layout": 2, "enabled": False}
    await mw.put("/middleware/v1/users/picky/picks", json={"live": ["1"], "vod": None, "series": None}, headers=auth())
    await queue_new_login(mw)
    assert m.queued.lookup(NEW, NEW_PW) == ("standin1", "StandPw1")


async def test_existing_customers_are_untouched(mw):
    await queue_new_login(mw)
    r = await mw.get("/player_api.php", params={"username": USER, "password": PASSWORD})
    info = (await r.json())["user_info"]
    assert info["username"] == USER and info["auth"] == 1
