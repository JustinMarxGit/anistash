"""Bugs found by going through the code in December 2026. Nearly all failed before their fix; the rest guard what a fix could break."""

import asyncio
import io
import json
import os

import pytest

from app import auth, db, follows, jellyfin_auth, jobs, locations, mediaserver, recommend, setup, shows
from tests import test_follows, test_mounts, test_queue
from tests.test_follows import ENTRY, queued_episodes
from tests.test_queue import _helper_module, entry

# Fixtures shared with those files
setup_done, nas, location = test_follows.setup_done, test_mounts.nas, test_queue.location


def run(coro):
    return asyncio.run(coro)


def follow(**kw):
    return run(follows.create(ENTRY, "Show", 1, "sub", "best", None, new_seasons=False, **kw))["id"]


# Downloads ---------------------------------------------------------------------------------------

@pytest.mark.parametrize("remove", [lambda batch: jobs.clear_finished(), jobs.remove_batch])
def test_a_follow_remembers_cancelled_episodes_after_clearing(setup_done, remove):
    fid = follow()
    run(follows.check(fid))
    batch = jobs.snapshot()[0]["id"]
    jobs.cancel_batch(batch)
    remove(batch)
    assert run(follows.check(fid)) == "Up to date"
    assert queued_episodes(fid) == []


def test_a_follow_still_retries_failures_after_clearing(setup_done):
    fid = follow()
    run(follows.check(fid))
    db.execute("UPDATE items SET status = 'failed'")
    jobs.clear_finished()
    assert run(follows.check(fid)).startswith("Queued")


def _run_with(monkeypatch, on_finalize):
    """Runs the queue until it's idle, calling on_finalize() while the first episode is being checked."""
    real, seen = jobs.postprocess.finalize, []

    def finalize(*args):
        if not seen:
            seen.append(1)
            on_finalize()
        return real(*args)
    monkeypatch.setattr(jobs.postprocess, "finalize", finalize)
    db.set_settings(setup_complete=True, concurrency=2)

    async def drive():
        worker = asyncio.create_task(jobs.worker())
        for _ in range(200):
            await asyncio.sleep(0.05)
            if seen and not jobs._running and not jobs._queued(1):
                break
        worker.cancel()
    run(drive())


def test_cancel_while_converting_keeps_the_file_out_of_the_library(location, isolated, monkeypatch):
    jobs.enqueue("Show", location["id"], "sub", "best", [entry(episodes=["1"])])
    item = jobs.snapshot()[0]["items"][0]["id"]
    _run_with(monkeypatch, lambda: jobs.cancel_item(item))
    assert jobs.snapshot()[0]["items"][0]["status"] == "cancelled"
    assert not (isolated / "media" / "Show").exists()


def test_retry_right_after_cancel_starts_over_once(location, isolated, monkeypatch):
    jobs.enqueue("Show", location["id"], "sub", "best", [entry(episodes=["1"])])
    item = jobs.snapshot()[0]["items"][0]["id"]

    def cancel_and_retry():
        jobs.cancel_item(item)
        jobs.retry_item(item)
        assert not jobs._queued(1)  # not while the cancelled run still uses its folder
    _run_with(monkeypatch, cancel_and_retry)
    assert jobs.snapshot()[0]["items"][0]["status"] == "done"
    assert (isolated / "media" / "Show" / "Season 02" / "Show - S02E01.mp4").exists()


def test_downloads_resume_after_the_service_stops(location, monkeypatch):
    jobs.enqueue("Show", location["id"], "sub", "best", [entry(episodes=["1"])])
    db.set_settings(setup_complete=True)

    async def hang(*args, **kw):
        await asyncio.sleep(60)
    monkeypatch.setattr(jobs.anicli, "resolve_index", hang)

    async def drive():
        asyncio.create_task(jobs.worker())
        await asyncio.sleep(0.2)  # returning cancels what's running, like the server stopping
    run(drive())
    assert jobs.snapshot()[0]["items"][0]["status"] == "queued"


def test_specials_get_their_own_numbers():
    entries = [{"season": 0, "part": 1, "special": True, "episodes": e} for e in (["1"], ["1", "2"], ["1"])]
    shows.set_offsets(entries)
    assert [e["offset"] for e in entries] == [0, 1, 3]


# Shares that are down --------------------------------------------------------------------------------

def test_a_follow_waits_for_its_share(nas):
    fid = follow()
    assert run(follows.check(fid)) == "Waiting for NAS anime to reconnect"
    assert queued_episodes(fid) == []


def test_episodes_queued_blind_are_checked_when_the_share_is_back(location, isolated, monkeypatch):
    season = isolated / "media" / "Show" / "Season 02"
    season.mkdir(parents=True)
    (season / "Show - S02E01.mp4").write_text("mine")
    result = jobs.enqueue("Show", location["id"], "sub", "best", [entry()], share_up=False)
    assert result["added"] == 2
    _run_with(monkeypatch, lambda: None)
    assert [i["status"] for i in jobs.snapshot()[0]["items"]] == ["skipped", "done"]
    assert (season / "Show - S02E01.mp4").read_text() == "mine"


def test_a_followed_location_cannot_be_pulled_away(nas):
    follow()
    with pytest.raises(locations.LocationError, match="Unfollow"):
        run(locations.remove(1))
    assert locations.get(1)


def test_reset_with_a_followed_show(setup_done):
    run(follows.check(follow()))
    setup.reset()
    assert not locations.all_locations() and not db.query("SELECT 1 FROM follows")


# Following -------------------------------------------------------------------------------------------

def _seasons(monkeypatch, *seasons):
    async def found(*args):
        return {"series_name": "Show", "seasons": [
            {"query": "show", "index": i, "title": t, "season": s, "part": p, "offset": 0, "special": False, "episodes": e}
            for i, (t, s, p, e) in enumerate(seasons, 1)]}
    monkeypatch.setattr(follows.shows, "seasons", found)


def test_an_unfollowed_season_stays_unfollowed(setup_done, monkeypatch):
    _seasons(monkeypatch, ("Show Season 2", 2, 1, ["1"]), ("Show Season 3", 3, 1, ["1"]))
    first = run(follows.create(ENTRY, "Show", 1, "sub", "best", None))["id"]
    (third,) = run(follows.find_new_seasons(first))
    follows.remove(third["id"])
    assert run(follows.find_new_seasons(first)) == []


def test_part_two_waits_until_its_numbering_is_known(setup_done, monkeypatch):
    first = run(follows.create(ENTRY, "Show", 1, "sub", "best", None))["id"]
    _seasons(monkeypatch, ("Show Season 2", 2, 1, []), ("Show Season 2 Part 2", 2, 2, ["1"]))
    assert run(follows.find_new_seasons(first)) == []
    _seasons(monkeypatch, ("Show Season 2", 2, 1, ["1"]), ("Show Season 2 Part 2", 2, 2, ["1"]))
    assert len(run(follows.find_new_seasons(first))) == 1


# Remembered answers ----------------------------------------------------------------------------------

def test_a_busy_anilist_is_not_remembered_as_no_taste(isolated, monkeypatch):
    class Client:
        async def post(self, *args, **kw):
            import httpx
            return httpx.Response(429, json={"data": None})
    monkeypatch.setattr(recommend.net, "client", lambda name: Client())
    assert run(recommend._taste_media(["Show"])) == []
    assert not db.query("SELECT 1 FROM cache WHERE key LIKE 'anilist:taste:%'")


def test_fixing_the_media_server_key_forgets_the_old_refusal(isolated):
    setup.save_media_server("jellyfin", "http://jf", "wrong")
    db.execute("INSERT INTO cache (key, value, expires_at) VALUES ('media-users:jellyfin', ?, 9999999999)",
               (json.dumps({"_failed": "rejected"}),))
    setup.save_media_server("jellyfin", "http://jf", "right")
    assert not db.query("SELECT 1 FROM cache WHERE key LIKE 'media-users:%'")


def test_a_scan_being_sent_survives_the_next_episode(isolated, monkeypatch):
    sent = []

    async def flush():
        await asyncio.sleep(0.1)
        sent.append(1)
    monkeypatch.setattr(mediaserver, "DEBOUNCE", 0)
    monkeypatch.setattr(mediaserver, "flush", flush)

    async def drive():
        timer = asyncio.create_task(mediaserver._flush_later())
        await asyncio.sleep(0.05)
        timer.cancel()
        await asyncio.sleep(0.15)
    run(drive())
    assert sent == [1]


# Security --------------------------------------------------------------------------------------------

def test_guesses_sent_all_at_once_still_hit_the_lockout(isolated, monkeypatch):
    reached = []

    async def authenticate(name, password):
        reached.append(password)
        await asyncio.sleep(0.05)
    monkeypatch.setattr(jellyfin_auth, "available", lambda: True)
    monkeypatch.setattr(jellyfin_auth, "authenticate", authenticate)

    async def attack():
        return await asyncio.gather(*(jellyfin_auth.login("kai", str(i), "10.0.0.9") for i in range(50)),
                                    return_exceptions=True)
    assert all(isinstance(r, auth.AuthError) for r in run(attack()))
    assert len(reached) == auth.USER_LIMIT
    assert not jellyfin_auth._checking


def test_console_password_reset_works_for_a_jellyfin_account(isolated, monkeypatch):
    auth.set_admin("admin", "first long password")
    db.execute("UPDATE users SET auth_source = 'jellyfin', external_id = 'j-1'")
    for _ in range(auth.IP_LIMIT):
        auth.fail("someone", "10.0.0.9")
    monkeypatch.setattr("sys.stdin", io.StringIO("second long password\n"))
    assert setup.main(["reset-password"]) == 0
    assert auth.login("admin", "second long password", "10.0.0.9")


@pytest.fixture
def helper(tmp_path, monkeypatch):
    module = _helper_module()
    monkeypatch.setattr(module, "app_ids", lambda: (os.getuid(), os.getgid()))
    monkeypatch.setattr(module, "LOCAL_PATH_PREFIXES", (f"{tmp_path}/srv/",))
    for name in ("UNIT_DIR", "CREDS_DIR", "MOUNT_ROOT"):
        (tmp_path / name).mkdir()
        monkeypatch.setattr(module, name, str(tmp_path / name))
    monkeypatch.setattr(module, "run", lambda *a, **kw: module.subprocess.CompletedProcess(a, 0, "", ""))
    monkeypatch.setattr(module.os.path, "ismount", lambda p: True)
    return module


def _call(fn, spec):
    with pytest.raises(SystemExit) as done:
        fn(spec)
    assert done.value.code == 0


def test_helper_never_follows_a_link_to_create_a_folder(helper, tmp_path):
    (tmp_path / "srv").mkdir()
    (tmp_path / "system").mkdir()
    (tmp_path / "srv" / "link").symlink_to(tmp_path / "system")
    with pytest.raises(helper.Invalid):
        helper.prepare_local({"path": f"{tmp_path}/srv/link/evil.service.d"})
    assert not os.listdir(tmp_path / "system")
    _call(helper.prepare_local, {"path": f"{tmp_path}/srv/media/anime"})
    assert (tmp_path / "srv" / "media" / "anime").is_dir()


def test_helper_mounts_never_allow_setuid_or_devices(helper, tmp_path):
    nfs = {"id": 1, "type": "nfs", "server": "nas", "export": "/x"}
    for bad in ("suid", "vers=4,dev", "bind"):
        with pytest.raises(helper.Invalid):
            helper.mount({**nfs, "options": bad})
    _call(helper.mount, {**nfs, "options": "vers=4.2,soft"})
    unit = (tmp_path / "UNIT_DIR" / "mnt-anistash-loc1.mount").read_text()
    assert "Options=_netdev,nofail,vers=4.2,soft,nosuid,nodev,noexec\n" in unit


def test_helper_keeps_a_saved_password_for_its_own_server(helper, tmp_path):
    smb = {"id": 2, "type": "smb", "server": "nas", "share": "media", "username": "me"}
    _call(helper.mount, {**smb, "password": "s3cret"})
    _call(helper.mount, {**smb, "share": "other"})  # same server: no need to type it again
    assert "password=s3cret" in (tmp_path / "CREDS_DIR" / "2").read_text()
    with pytest.raises(helper.Invalid, match="password again"):
        helper.mount({**smb, "server": "evil"})
