"""Auto mode for downloads at once: measuring, finding the fastest number, and the order."""

import asyncio

import pytest
from fastapi.testclient import TestClient

from app import anicli, autotune, db, jobs, locations, main, setup

HEADERS = {"X-Requested-With": "anistash"}
MiB = 1024 ** 2


def test_reads_sizes_from_progress_lines():
    assert autotune.parse_bytes("[download]  50.0% of ~ 10.00MiB at 1.00MiB/s ETA 00:05 (frag 3/9)") == (5 * MiB, 10 * MiB)
    assert autotune.parse_bytes("[download] 100% of 1.50GiB in 00:01:00") == (int(1.5 * 1024 * MiB), int(1.5 * 1024 * MiB))
    assert autotune.parse_bytes("frame= 100 fps=0.0 q=-1.0 size=   20480kB time=00:00:12.00 bitrate=") == (20480000, 0)
    assert autotune.parse_bytes("[info] Downloading 1 format(s): 1080p") is None


def test_meters_count_restarts_and_the_dub():
    autotune.feed(1, 100, 1000)
    autotune.feed(1, 600)
    autotune.feed(1, 50)    # a new file: lower quality, or the dub after the sub
    autotune.feed(1, 400)
    assert autotune.downloaded(1) == 1000 and autotune.arrived() == 1000
    assert autotune.finish(1) == 1000 and autotune.downloaded(1) == 0


class Link:
    """A simulated line: each episode gets at most `per` bytes/s, together at most `cap`."""

    def __init__(self, per, cap):
        self.per, self.cap, self.t, self.got = per, cap, 0.0, {}

    def run(self, ctl, seconds, waiting=10):
        for _ in range(int(seconds / 5)):
            self.t += 5
            each = min(self.per, self.cap / ctl.n)
            self.got = {i: self.got.get(i, 0) + int(each * 5) for i in range(ctl.n)}
            ctl.observe(sum(self.got.values()), self.got)
            ctl.tick(ctl.n, waiting)
        return ctl.n


def controller(link, start=2):
    ctl = autotune.Controller(start=start, clock=lambda: link.t)
    ctl.observe(0, {})
    return ctl


def test_runs_enough_to_fill_the_line_plus_a_spare():
    link = Link(per=3 * MiB, cap=10 * MiB)  # 4 at once fill it (3 would give 9)
    ctl = controller(link)
    link.run(ctl, 600)
    seen = {link.run(ctl, 5) for _ in range(720)}  # the next hour
    assert seen <= {4, 5, 6} and 5 in seen


def test_never_goes_past_the_limit():
    link = Link(per=1 * MiB, cap=1000 * MiB)
    assert link.run(controller(link), 600) == autotune.MAX_AUTO


def test_comes_down_when_the_line_gets_slower():
    link = Link(per=3 * MiB, cap=24 * MiB)
    ctl = controller(link)
    assert link.run(ctl, 600) == 8
    link.cap = 6 * MiB   # someone else is using the line now: 2 at once fill what's left
    link.run(ctl, 1800)
    assert ctl.n <= 3


def test_doesnt_add_more_when_the_queue_is_short():
    link = Link(per=3 * MiB, cap=100 * MiB)
    assert link.run(controller(link), 900, waiting=0) == 2


def test_backs_off_when_the_site_throttles():
    link = Link(per=3 * MiB, cap=100 * MiB)
    ctl = controller(link)
    link.run(ctl, 60)
    before = ctl.n
    ctl.failed()             # the site starts refusing
    assert ctl.n == before - 1
    assert link.run(ctl, 300) == before - 1  # and it doesn't push again for a while
    assert link.run(ctl, 900) > before - 1   # later it tries again


def test_biggest_first_with_learned_sizes():
    queued = [{"id": 1, "batch_id": 10, "mode": "sub"}, {"id": 2, "batch_id": 11, "mode": "sub"},
              {"id": 3, "batch_id": 12, "mode": "both"}, {"id": 4, "batch_id": 10, "mode": "sub"}]
    finished = [{"batch_id": 10, "mode": "sub", "bytes": 200}, {"batch_id": 11, "mode": "sub", "bytes": 900}]
    sizes = autotune.estimates(queued, finished)
    assert sizes[2] == 900 and sizes[1] == sizes[4] == 200
    assert sizes[3] == 2 * 550  # unknown show: the median of what's known, twice for Sub + Dub
    assert autotune.biggest_first(queued, sizes)["id"] == 3
    assert autotune.biggest_first([queued[0], queued[3]], sizes)["id"] == 1  # ties keep queue order


def test_settings_accept_auto_or_one_to_five(isolated):
    assert db.get_setting("concurrency") == "auto"  # new setups start in Auto
    for good in ("auto", 1, "5"):
        setup.save_defaults({"concurrency": good})
    for bad in (0, 6, 9, "fast", None):
        with pytest.raises(setup.SetupError):
            setup.save_defaults({"concurrency": bad})


@pytest.fixture
def media(isolated):
    return asyncio.run(locations.create({"name": "Media", "type": "local", "path": str(isolated / "media")}))


def entry(title, season, episodes):
    return {"query": "show", "index": 2, "title": title, "season": season, "episodes": episodes}


def test_order_in_auto_and_in_fixed_mode(media):
    jobs.enqueue("Small", media["id"], "sub", "best", [entry("Show", 1, ["1", "2"])])
    jobs.enqueue("Big", media["id"], "both", "best", [entry("Show Season 2", 2, ["1"])])
    db.set_settings(concurrency=3)
    assert jobs._next_item()["series_name"] == "Small"   # fixed: queue order
    db.set_settings(concurrency="auto")
    assert jobs._next_item()["series_name"] == "Big"     # auto: Sub + Dub is the biggest job


def test_auto_starts_the_next_download_while_one_converts(media, monkeypatch):
    db.set_settings(setup_complete=True, concurrency="auto", auto_best=1)
    jobs.enqueue("Show", media["id"], "sub", "best", [entry("Show", 1, ["1", "2", "3", "4", "5"])])
    started = []

    async def fake_run(item):
        started.append(item["id"])
        await asyncio.sleep(3600)

    monkeypatch.setattr(jobs, "_run_item", fake_run)

    async def drive():
        worker = asyncio.create_task(jobs.worker())
        await asyncio.sleep(0.1)
        assert len(started) == 1           # Auto starts where it was best: 1 at once
        jobs._set_phase(started[0], "finishing")
        await asyncio.sleep(0.1)
        assert len(started) == 2           # the line is free: the next one downloads meanwhile
        for i in started:
            jobs._set_phase(i, "finishing")
        await asyncio.sleep(0.1)
        assert len(started) == 1 + autotune.FINISHING_EXTRA  # but no more than 1 + 2 in all
        worker.cancel()
        for t in list(jobs._tasks):
            t.cancel()
    asyncio.run(drive())


def test_auto_downloads_a_mixed_queue_and_learns_sizes(media):
    db.set_settings(setup_complete=True, concurrency="auto")
    jobs.enqueue("Show", media["id"], "sub", "best", [entry("Show", 1, ["1", "2", "3"])])
    jobs.enqueue("Other", media["id"], "both", "best", [entry("Show Season 2", 2, ["1"])])

    async def drive():
        worker = asyncio.create_task(jobs.worker())
        for _ in range(300):
            await asyncio.sleep(0.1)
            if not jobs.counts()["queued"] and not jobs.counts()["running"]:
                break
        worker.cancel()
    asyncio.run(drive())
    rows = db.query("SELECT status, bytes FROM items")
    assert all(r["status"] == "done" for r in rows) and all(r["bytes"] > 0 for r in rows)
    with TestClient(main.app, headers=HEADERS) as c:
        c.post("/api/setup/admin", json={"username": "admin", "password": "longenough"})
        sp = c.get("/api/queue").json()["speed"]
        assert sp["auto"] is True and sp["downloading"] == 0


def test_throttling_errors_are_recognised():
    assert autotune.THROTTLED.search("HTTP Error 429: Too Many Requests")
    assert autotune.THROTTLED.search("ERROR: fragment 3 not found")
    assert not autotune.THROTTLED.search(f"{anicli.AniCliError.__name__}: no results")
