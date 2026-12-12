"""IPTV Boss can be slow rather than busy: during a sync its database jams and every answer takes
30 seconds or fails (Dec 10 2026, about 9 minutes). Players that already have a list get it after
a few seconds, and the lists kept for that survive a restart."""
import asyncio
import dataclasses
import time

from conftest import PASSWORD, USER
from middleware import app as app_module
from middleware.app import Middleware


def creds(**extra):
    q = {"username": USER, "password": PASSWORD}
    q.update(extra)
    return q


async def _remembered(mw, **params):
    first = await mw.get("/player_api.php", params=creds(**params))
    assert first.status == 200
    body = await first.read()
    await asyncio.sleep(0.3)          # kept in the background after the answer
    return body


async def test_slow_boss_serves_the_last_good_list(mw, monkeypatch):
    monkeypatch.setattr(app_module, "SLOW_ANSWER_SECONDS", 0.5)
    body = await _remembered(mw, action="get_live_streams")
    mw.boss.slow = 3.0
    t = time.monotonic()
    r = await mw.get("/player_api.php", params=creds(action="get_live_streams"))
    assert r.status == 200
    assert time.monotonic() - t < 1.5
    assert await r.read() == body


async def test_a_quick_boss_answer_is_used_as_before(mw, monkeypatch):
    monkeypatch.setattr(app_module, "SLOW_ANSWER_SECONDS", 2.0)
    await _remembered(mw, action="get_live_categories")
    mw.boss.slow = 0.2
    mw.boss.extra_live_category = ({"category_id": "999", "category_name": "New", "parent_id": 0},
                                   {"stream_id": 999, "category_id": "999", "name": "x"})
    r = await mw.get("/player_api.php", params=creds(action="get_live_categories"))
    assert b'"999"' in await r.read()


async def test_the_slow_answer_still_becomes_the_saved_list(mw, monkeypatch):
    monkeypatch.setattr(app_module, "SLOW_ANSWER_SECONDS", 0.3)
    await _remembered(mw, action="get_live_categories")
    mw.boss.slow = 1.0
    mw.boss.extra_live_category = ({"category_id": "999", "category_name": "New", "parent_id": 0},
                                   {"stream_id": 999, "category_id": "999", "name": "x"})
    r = await mw.get("/player_api.php", params=creds(action="get_live_categories"))
    assert b'"999"' not in await r.read()        # the saved one, at once
    await asyncio.sleep(1.5)                      # IPTV Boss's own answer arrives and is kept
    mw.boss.busy_until = time.monotonic() + 3.0
    r = await mw.get("/player_api.php", params=creds(action="get_live_categories"))
    assert b'"999"' in await r.read()


async def test_a_list_never_answered_before_waits_for_a_slow_boss(mw, monkeypatch):
    monkeypatch.setattr(app_module, "SLOW_ANSWER_SECONDS", 0.3)
    mw.boss.slow = 1.0
    r = await mw.get("/player_api.php", params=creds(action="get_vod_streams"))
    assert r.status == 200
    assert await r.read() != b""


async def test_last_good_lists_survive_a_restart(mw):
    m = mw.app["middleware"]
    m.config = dataclasses.replace(m.config, busy_wait_seconds=5)
    body = await _remembered(mw, action="get_live_streams")
    m._save_good_index()
    fresh = Middleware(m.config)
    assert fresh._load_good() >= 1
    key = next(k for k in m._good if "get_live_streams" in k[1])
    saved = fresh._remembered(key)
    assert saved is not None
    import gzip
    assert gzip.decompress(saved.zipped) == body
    fresh.store.close()
    fresh.renumber.close()


async def test_files_no_longer_needed_are_removed_on_load(mw, tmp_path):
    m = mw.app["middleware"]
    await _remembered(mw, action="get_live_streams")
    m._save_good_index()
    import os
    stray = os.path.join(m._good_dir, "1-2.gz")
    open(stray, "wb").write(b"x\n")
    fresh = Middleware(m.config)
    fresh._load_good()
    assert not os.path.exists(stray)
    fresh.store.close()
    fresh.renumber.close()


async def test_stream_uses_the_remembered_redirect_when_boss_is_slow(mw, monkeypatch):
    monkeypatch.setattr(app_module, "SLOW_ANSWER_SECONDS", 0.5)
    path = "/live/%s/%s/40870002.ts" % (USER, PASSWORD)
    first = await mw.get(path, allow_redirects=False)
    assert first.status == 302
    mw.boss.slow = 3.0
    t = time.monotonic()
    r = await mw.get(path, allow_redirects=False)
    assert r.status == 302
    assert r.headers["Location"] == first.headers["Location"]
    assert time.monotonic() - t < 1.5


async def test_a_new_stream_waits_for_a_slow_boss(mw, monkeypatch):
    monkeypatch.setattr(app_module, "SLOW_ANSWER_SECONDS", 0.3)
    mw.boss.slow = 1.0
    r = await mw.get("/live/%s/%s/40880002.ts" % (USER, PASSWORD), allow_redirects=False)
    assert r.status == 302


async def test_login_is_answered_from_memory_when_boss_is_slow(mw, monkeypatch):
    monkeypatch.setattr(app_module, "SLOW_ANSWER_SECONDS", 0.5)
    body = await _remembered(mw)
    assert b"user_info" in body
    mw.boss.slow = 3.0
    t = time.monotonic()
    r = await mw.get("/player_api.php", params=creds())
    assert r.status == 200
    assert await r.read() == body
    assert time.monotonic() - t < 1.5


async def test_a_wrong_password_is_not_let_in_from_memory(mw, monkeypatch):
    monkeypatch.setattr(app_module, "SLOW_ANSWER_SECONDS", 0.5)
    await _remembered(mw)
    mw.boss.slow = 1.0
    r = await mw.get("/player_api.php", params={"username": USER, "password": "wrong"})
    assert b'"auth": 0' in await r.read() or b'"auth":0' in await r.read()
