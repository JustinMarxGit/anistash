"""Network shares that drop off: reconnected by themselves, 3 tries at most, then downloads are refused."""

import asyncio
import os

import pytest
from fastapi.testclient import TestClient

from app import auth, config, db, jobs, locations, main

HEADERS = {"X-Requested-With": "anistash"}


def run(coro):
    return asyncio.run(coro)


@pytest.fixture
def nas(isolated, monkeypatch):
    """An SMB location whose mount comes and goes, and a fake helper that remounts it (or can't)."""
    root = isolated / "mnt"
    monkeypatch.setattr(config, "MOUNT_ROOT", root)
    (root / "loc1" / "anime").mkdir(parents=True)
    mounted = set()
    real_ismount = os.path.ismount
    monkeypatch.setattr(os.path, "ismount", lambda p: str(p) in mounted or real_ismount(p))
    state = {"calls": 0, "error": None}

    async def helper(*args, payload=None):
        assert args == ("remount", "1")
        state["calls"] += 1
        if state["error"]:
            raise locations.LocationError(state["error"])
        mounted.add(str(root / "loc1"))
        return {"ok": True}

    monkeypatch.setattr(locations, "_helper", helper)
    db.execute("INSERT INTO locations (id, name, type, config, path, server_path, is_default) "
               "VALUES (1, 'NAS anime', 'smb', '{}', ?, '', 1)", (str(root / "loc1" / "anime"),))
    state["mounted"] = mounted
    state["mount"] = str(root / "loc1")
    return state


def failures():
    return locations.get(1)["mount_failures"]


def test_a_dropped_share_is_remounted(nas):
    assert run(locations.ensure(1)) == "ok"
    assert nas["calls"] == 1 and failures() == 0
    assert run(locations.ensure(1)) == "ok" and nas["calls"] == 1  # mounted now: nothing to do
    assert any(e["action"] == "mount_reconnected" for e in auth.audit_entries())


def test_gives_up_after_three_tries(nas, monkeypatch):
    monkeypatch.setattr(locations, "RETRY_GAPS", (0, 0, 0))
    nas["error"] = "Host is down"
    assert [run(locations.ensure(1)) for _ in range(3)] == ["waiting", "waiting", "gave_up"]
    assert run(locations.ensure(1)) == "gave_up"
    assert nas["calls"] == 3  # it stopped trying
    st = locations.status(locations.get(1))
    assert st["gave_up"] and st["error"] == "Host is down" and not st["mounted"]
    assert any(e["action"] == "mount_gave_up" for e in auth.audit_entries())
    # a person testing it, once the NAS is back, gives it fresh tries
    nas["error"] = None
    run(locations.test(1))
    assert failures() == 0 and not locations.status(locations.get(1))["gave_up"]


def test_tries_are_spaced_out(nas):
    nas["error"] = "Host is down"
    assert run(locations.ensure(1)) == "waiting" and nas["calls"] == 1
    assert run(locations.ensure(1)) == "waiting" and nas["calls"] == 1  # the next try waits a while


def test_back_by_itself_resets_and_restart_gives_fresh_tries(nas, monkeypatch):
    db.execute("UPDATE locations SET mount_failures = 3")
    nas["mounted"].add(nas["mount"])
    assert run(locations.ensure(1)) == "ok" and failures() == 0 and nas["calls"] == 0
    db.execute("UPDATE locations SET mount_failures = 3")
    nas["mounted"].clear()

    async def briefly():
        task = asyncio.create_task(locations.watchdog())
        await asyncio.sleep(0.2)
        task.cancel()
    run(briefly())
    assert nas["calls"] == 1 and failures() == 0  # restarted: tried again, and it worked


def test_local_folders_are_left_alone(isolated, monkeypatch):
    loc = run(locations.create({"name": "Media", "type": "local", "path": str(isolated / "media")}))
    monkeypatch.setattr(locations, "_helper", None)  # would blow up if called
    assert run(locations.ensure(loc["id"])) == "ok"


def admin_client():
    db.set_settings(setup_complete=True)
    auth.create_user("aiko", "correct horse battery", "admin")
    c = TestClient(main.app, headers=HEADERS)
    assert c.post("/api/login", json={"username": "aiko", "password": "correct horse battery"}).status_code == 200
    return c


def queue(c):
    return c.post("/api/queue", json={"series_name": "Show", "location_id": 1, "mode": "sub", "quality": "best",
                                      "entries": [{"query": "show", "index": 2, "title": "Show", "season": 1,
                                                   "episodes": ["1"]}]})


def test_starting_a_download_warns_when_the_share_is_down(nas):
    c = admin_client()
    r = queue(c)  # down, but still reconnecting: queued, with a warning
    assert r.status_code == 200 and r.json()["added"] == 1 and "reconnecting" in r.json()["warning"]
    db.execute("UPDATE locations SET mount_failures = 3, mount_error = 'Host is down'")
    r = queue(c)
    assert r.status_code == 503
    assert "won't work" in r.json()["detail"] and "Settings → Storage" in r.json()["detail"] and "3 times" in r.json()["detail"] and "Host is down" in r.json()["detail"]
    nas["mounted"].add(nas["mount"])
    r = queue(c)
    assert r.status_code == 200 and "warning" not in r.json()


def test_episodes_wait_while_reconnecting_and_fail_after_giving_up(nas):
    db.set_settings(setup_complete=True)
    nas["error"] = "Host is down"
    jobs.enqueue("Show", 1, "sub", "best", [{"query": "show", "index": 2, "title": "Show", "season": 1, "episodes": ["1"]}])
    item = jobs._next_item()
    run(jobs._run_item(item))
    row = db.query_one("SELECT status, detail FROM items WHERE id = ?", (item["id"],))
    assert row["status"] == "queued" and "Waiting for NAS anime" in row["detail"]
    assert jobs._next_item() is None  # its location is paused; others would go ahead

    db.execute("UPDATE locations SET mount_failures = 3")
    run(jobs._run_item(item))
    row = db.query_one("SELECT status, error FROM items WHERE id = ?", (item["id"],))
    assert row["status"] == "failed" and "isn't mounted" in row["error"]


def test_never_writes_into_an_empty_mount_point(nas, isolated):
    src = isolated / "ep.mp4"
    src.write_text("x")
    target = os.path.join(locations.get(1)["path"], "Show", "Season 01", "Show - S01E01")
    with pytest.raises(locations.LocationError):
        jobs._move_into_place([(str(src), ".mp4")], target, locations.get(1))
    assert not os.path.exists(os.path.dirname(target)) and src.exists()
